"""One exact neutral ref create, with no live GitHub or database access."""
import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest

from job_scout import neon_pilot_tag_claim as claim
from job_scout.neon_project_meter import FreePlanObservation, ProjectTransferObservation
from job_scout.neon_provider_backed_pilot import (
    ProviderPilotHeld,
    ProviderPilotScope,
    _observation_digest,
)

NOW = datetime(2026, 12, 27, 20, 33, tzinfo=UTC)
SCOPE = ProviderPilotScope('fixture-org', 'withered-sound-28731894', '123', 'a'*40, 'b'*64,
    'c'*64, 'd'*64, 'e'*64, NOW, NOW+timedelta(minutes=5), 5_000_000, 'f'*64, 'a'*64, 'b'*64)
PLAN = FreePlanObservation(SCOPE.org_id, NOW)
METER = ProjectTransferObservation(SCOPE.org_id, SCOPE.project_id, datetime(2026, 12, 1, tzinfo=UTC),
    datetime(2027, 1, 1, tzinfo=UTC), NOW, NOW, 4_700_000_000, 4_583_726_838)


def marker(sha=claim._ROOT):
    return {'ref': claim.PILOT_TAG, 'object': {'type': 'commit', 'sha': sha}}


def rule(which):
    create = which == 1
    return {'id': which, 'source_type': 'Repository', 'source': claim.REPOSITORY_NAME,
        'target': 'tag', 'enforcement': 'active',
        'conditions': {'ref_name': {'include': [claim.PILOT_TAG], 'exclude': []}},
        'rules': [{'type': typ} for typ in (['creation'] if create else ['update', 'deletion'])],
        'updated_at': '2026-12-27T20:30:00Z',
        'bypass_actors': [{'actor_id': int(claim.APP_ID), 'actor_type': 'Integration', 'bypass_mode': 'always'}]
            if create else []}


@pytest.mark.parametrize('failure', [None, 'existing', 'conflict', 'wrong-rule', 'unknown-bypass', 'wrong-ref', 'readback', 'witness', 'witness-changed-after', 'witness-wrong-scope', 'witness-visible-conflict', 'witness-expired', 'witness-cache'])
def test_one_use_claim_ref_and_fail_closed(monkeypatch, failure):
    calls = []
    created = False
    monkeypatch.setattr(claim, '_install_token', lambda *_: 'ghs_fixture')
    env = {}
    if failure and failure.startswith('witness'):
        evidence = {'mode': claim._OWNER_MODE, 'scope_sha256': claim._digest(asdict(SCOPE)),
            'approval_sha256': SCOPE.approval_sha256, 'owner_id': claim.OWNER_ID,
            'repository_id': int(claim.REPOSITORY_ID), 'repository_name': claim.REPOSITORY_NAME,
            'tag': claim.PILOT_TAG, 'target': claim._ROOT, 'writer_app_id': int(claim.APP_ID),
            'captured_at': NOW.isoformat().replace('+00:00', 'Z'),
            'expires_at': SCOPE.deadline.isoformat().replace('+00:00', 'Z'), 'rules': [rule(1), rule(2)]}
        if failure == 'witness-wrong-scope':
            evidence['scope_sha256'] = '0'*64
        if failure == 'witness-expired':
            evidence['expires_at'] = NOW.isoformat().replace('+00:00', 'Z')
        raw = json.dumps(evidence, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        env = {'JOBSIFT_NEON_PILOT_RULES_MODE': claim._OWNER_MODE,
               'JOBSIFT_NEON_PILOT_OWNER_RULE_WITNESS': raw,
               'JOBSIFT_NEON_PILOT_OWNER_RULE_WITNESS_SHA256': hashlib.sha256(raw.encode()).hexdigest()}

    def respond(_transport, request):
        nonlocal created
        path, method = request.url.path, request.method
        calls.append((method, path))
        assert request.headers['authorization'] == 'Bearer ghs_fixture'
        if path == '/installation/token' and method == 'DELETE':
            return httpx.Response(204)
        if path == claim._REPO:
            data = {'id': int(claim.REPOSITORY_ID), 'full_name': claim.REPOSITORY_NAME,
                    'private': False, 'owner': {'id': claim.OWNER_ID}}
        elif path.endswith('/git/commits/' + claim._ROOT):
            data = {'sha': claim._ROOT, 'parents': []}
        elif '/rulesets/' in path:
            which = int(path[-1])
            data = rule(which)
            if failure == 'wrong-rule' and which == 2:
                data['bypass_actors'] = rule(1)['bypass_actors']
            if failure == 'unknown-bypass' and which == 1:
                del data['bypass_actors']
            if failure and failure.startswith('witness'):
                assert request.headers['cache-control'] == 'no-cache, no-store'
                if failure == 'witness-visible-conflict' and which == 2:
                    data['bypass_actors'] = rule(1)['bypass_actors']
                else:
                    del data['bypass_actors']
                if failure == 'witness-changed-after' and created:
                    data['updated_at'] = '2026-12-27T20:31:00Z'
                if failure == 'witness-cache':
                    return httpx.Response(200, json=data, headers={'age':'100'})
        elif '/git/matching-refs/' in path:
            data = [marker()] if failure == 'existing' else []
        elif path.endswith('/git/refs') and method == 'POST':
            assert request.read() == claim._api.__globals__['_canonical']({'ref': claim.PILOT_TAG, 'sha': claim._ROOT})
            created = True
            if failure == 'conflict':
                return httpx.Response(422, json={'message': 'conflict'})
            return httpx.Response(201, json=marker('f'*40) if failure == 'wrong-ref' else marker())
        elif '/git/ref/' in path:
            assert created
            data = marker('f'*40) if failure == 'readback' else marker()
        else:
            pytest.fail('unexpected route')
        return httpx.Response(200, json=data)

    with patch.object(httpx.HTTPTransport, 'handle_request', respond), \
         patch('socket.socket.connect', side_effect=AssertionError('network forbidden')), \
         httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False) as client:
        bound = claim.OneUsePilotTagClaim(client=client, env=env, creation_rule_id=1, immutable_rule_id=2,
            approval='fixture', authorize=lambda scope, approval: scope == SCOPE and approval == 'fixture', clock=lambda: NOW)
        if failure in (None, 'witness'):
            receipt = bound(SCOPE, METER, PLAN, NOW)
            assert receipt.scope == SCOPE and receipt.observation_sha256 == _observation_digest(METER, PLAN)
        else:
            with pytest.raises(ProviderPilotHeld):
                bound(SCOPE, METER, PLAN, NOW)
        count = len(calls)
        with pytest.raises(ProviderPilotHeld):
            bound(SCOPE, METER, PLAN, NOW)
        assert len(calls) == count
    posts = [row for row in calls if row[0] == 'POST']
    assert len(posts) == (0 if failure in ('existing', 'wrong-rule', 'unknown-bypass', 'witness-wrong-scope', 'witness-visible-conflict',
                            'witness-expired', 'witness-cache') else 1)
    assert all(method != 'PATCH' and (method != 'DELETE' or path == '/installation/token') for method, path in calls)
