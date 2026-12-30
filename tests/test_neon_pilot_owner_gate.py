"""Exact owner review and environment, never real GitHub or Neon access."""
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest

from job_scout import neon_pilot_owner_gate as gate
from job_scout.managed_receipt_release import ManagedReleaseApproval
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, ProviderPilotScope, _digest

NOW = datetime(2026, 12, 27, 20, 33, tzinfo=UTC)
END = NOW + timedelta(minutes=5)
APPROVAL = ManagedReleaseApproval(client_id='fixture', profile_id='profile', destination_id='dest',
    destination_sha256='e'*64, spreadsheet_id='fixture-sheet', sheet_id=1, batch_id='batch',
    generation_id='generation', evaluation_id='eval', expires_at=END, action='append_one')
SCOPE = ProviderPilotScope('fixture-org', 'withered-sound-28731894', '123', 'a'*40, 'b'*64,
    'c'*64, _digest(asdict(APPROVAL)), 'e'*64, NOW, END, 5_000_000, 'f'*64, 'a'*64, 'b'*64)
UPDATED = '2026-12-27T20:30:00Z'
OWNER = {'id': gate.OWNER_ID, 'login': 'NicoCipher'}
REPO = {'id': gate._REPO_ID, 'full_name': gate._REPO, 'owner': OWNER}
ENV = {'id': gate._PILOT_ENV_ID, 'name': gate._ENVIRONMENT, 'updated_at': UPDATED}


def environ():
    return {'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
        'GITHUB_REPOSITORY': gate._REPO, 'GITHUB_REPOSITORY_ID': str(gate._REPO_ID),
        'GITHUB_REPOSITORY_OWNER_ID': str(gate.OWNER_ID), 'GITHUB_ACTOR_ID': str(gate.OWNER_ID),
        'GITHUB_ACTOR': 'NicoCipher', 'GITHUB_TRIGGERING_ACTOR': 'NicoCipher', 'GITHUB_REF': 'refs/heads/main',
        'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_RUN_ID': SCOPE.run_id, 'JOBSIFT_NEON_PILOT_RUN_ID': SCOPE.run_id,
        'GITHUB_SHA': SCOPE.head_sha, 'GITHUB_WORKFLOW_SHA': SCOPE.head_sha, 'JOBSIFT_NEON_PILOT_HEAD': SCOPE.head_sha,
        'GITHUB_WORKFLOW_REF': f'{gate._REPO}/{gate._WORKFLOW}@refs/heads/main',
        'JOBSIFT_NEON_PILOT_APPROVAL_SHA256': SCOPE.approval_sha256,
        'JOBSIFT_NEON_PILOT_SCOPE_SHA256': _digest(asdict(SCOPE)), 'JOBSIFT_NEON_PILOT_WORKFLOW_ID': '12345',
        'JOBSIFT_NEON_PILOT_ENV_ID': str(ENV['id']), 'JOBSIFT_NEON_PILOT_ENV_UPDATED_AT': UPDATED,
        'GITHUB_TOKEN': 'fixture'}


@pytest.mark.parametrize('failure', [None, 'wrong-run', 'wrong-head', 'bad-reviewer', 'bad-branch', 'no-approval', 'bypass', 'changed-env'])
def test_exact_live_gate_fails_closed(failure):
    calls = []
    moment = [NOW]

    def respond(_transport, request):
        assert request.method == 'GET' and request.headers['authorization'] == 'Bearer fixture'
        path = request.url.path
        calls.append(path)
        if path.endswith('/actions/runs/123'):
            data = {'id': 123, 'workflow_id': 12345, 'run_attempt': 2 if failure == 'wrong-run' else 1,
                'event': 'workflow_dispatch', 'head_branch': 'main', 'head_sha': SCOPE.head_sha,
                'path': gate._WORKFLOW, 'status': 'in_progress', 'conclusion': None,
                'repository': REPO, 'head_repository': REPO, 'actor': OWNER, 'triggering_actor': OWNER}
        elif path.endswith('/git/ref/heads/main'):
            data = {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': 'f'*40 if failure == 'wrong-head' else SCOPE.head_sha}}
        elif path.endswith('/environments/' + gate._ENVIRONMENT):
            data = {**ENV, 'deployment_branch_policy': {'protected_branches': False, 'custom_branch_policies': True},
                'protection_rules': [{'type': 'branch_policy'}, {'type': 'required_reviewers', 'prevent_self_review': False,
                    'reviewers': [{'type': 'User', 'reviewer': OWNER if failure != 'bad-reviewer' else {'id': 1, 'login': 'other'}}]}]}
            if failure == 'bypass':
                data['can_admins_bypass'] = True
            if failure == 'changed-env':
                data['updated_at'] = '2026-12-27T20:32:00Z'
        elif path.endswith('/deployment-branch-policies'):
            data = {'total_count': 1, 'branch_policies': [{'type': 'tag' if failure == 'bad-branch' else 'branch', 'name': 'main'}]}
        elif path.endswith('/actions/runs/123/approvals'):
            data = [] if failure == 'no-approval' else [{'state': 'approved', 'user': OWNER, 'environments': [ENV]}]
        else:
            pytest.fail('unexpected route')
        return httpx.Response(200, json=data)

    with patch.object(httpx.HTTPTransport, 'handle_request', respond), \
         patch('socket.socket.connect', side_effect=AssertionError('network forbidden')), \
         httpx.Client(transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False) as client:
        env = environ()
        if failure is None:
            authorize = gate.verify_pilot_owner_run(client, env, scope=SCOPE, approval=APPROVAL, clock=lambda: moment[0])
            assert authorize(SCOPE, APPROVAL)
            assert not authorize(replace(SCOPE, head_sha='f'*40), APPROVAL)
            assert not authorize(SCOPE, replace(APPROVAL, sheet_id=2))
            count = len(calls)
            moment[0] = END
            assert not authorize(SCOPE, APPROVAL)
            assert len(calls) == count == 5
        else:
            with pytest.raises(ProviderPilotHeld):
                gate.verify_pilot_owner_run(client, env, scope=SCOPE, approval=APPROVAL, clock=lambda: moment[0])
