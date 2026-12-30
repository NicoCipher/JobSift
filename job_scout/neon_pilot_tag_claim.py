"""One fixed atomic pilot claim, separate from both existing quota ledgers.

PREPARATION ONLY: these two exact tag restrictions and a protected pilot run
must be independently owner-approved and configured before use. Merely
constructing the callback or possessing the existing journal App is not
admission. No job, candidate, approval digest, or usage is published to Git.
A single lightweight tag points to a pre-existing neutral root; it is never
updated, deleted, reset, or recovered as a successful claim after ambiguity.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from threading import Lock
from uuid import uuid4

from job_scout.headcount_hourly_session import _direct_client
from job_scout.index_journal_genesis import _api, _install_token
from job_scout.neon_github_journal_transport import _bad_constant, _unique
from job_scout.neon_provider_backed_pilot import (
    ConsumedProviderPilot,
    HourAlreadyClaimed,
    ScheduledNativeScope,
    _digest,
    _free_plan_valid,
    _hold,
    _observation_digest,
    _observation_valid,
)
from job_scout.storage.shared_index_github_fixture import APP_ID, OWNER_ID
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    REPOSITORY_ID,
    REPOSITORY_NAME,
)

PILOT_TAG = 'refs/tags/jobsift-neon-pilot-dec27'
_REPO = '/repos/' + REPOSITORY_NAME
_REF_SUFFIX = PILOT_TAG.removeprefix('refs/')
_ROOT = INITIAL_README_HEAD


def _verify_tag_rule(rule, *, rule_id, create, owner_observed=None, pattern=PILOT_TAG):
    """Missing bypass identities hold unless separately approved owner witness."""
    if (type(rule) is not dict or type(rule.get('id')) is not int or rule['id'] != rule_id
            or rule.get('source_type') != 'Repository' or rule.get('source') != REPOSITORY_NAME
            or rule.get('target') != 'tag' or rule.get('enforcement') != 'active'
            or rule.get('conditions') != {'ref_name': {'include': [pattern], 'exclude': []}}):
        _hold()
    rules = rule.get('rules')
    types = ['creation'] if create else ['deletion', 'update']
    bypass = ([{'actor_id': int(APP_ID), 'actor_type': 'Integration', 'bypass_mode': 'always'}]
              if create else [])
    if (type(rules) is not list or any(type(entry) is not dict or set(entry) != {'type'} for entry in rules)
            or sorted(entry['type'] for entry in rules) != types):
        _hold()
    if 'bypass_actors' in rule:
        if rule['bypass_actors'] != bypass:
            _hold()
    elif owner_observed is None:
        _hold()
    if owner_observed is not None:
        # The witness confirms the owner's recent manual full view, not a
        # cryptographic claim that GitHub's hidden fields cannot change.
        D = ('id', 'source_type', 'source', 'target', 'enforcement', 'conditions', 'rules', 'updated_at')
        if any(key not in rule or rule[key] != owner_observed[key] for key in D):
            _hold()


_OWNER_MODE = 'owner-supervised-visible-metadata-v1'
_RULE_FIELDS = {'id', 'source_type', 'source', 'target', 'enforcement', 'conditions', 'rules',
                'bypass_actors', 'updated_at'}
_WITNESS_FIELDS = {'mode', 'scope_sha256', 'approval_sha256', 'owner_id', 'repository_id',
                   'repository_name', 'tag', 'target', 'writer_app_id', 'captured_at', 'expires_at', 'rules'}


def _timestamp(value):
    if type(value) is not str or not value.endswith('Z'):
        _hold()
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not UTC or parsed.isoformat().replace('+00:00', 'Z') != value:
        _hold()
    return parsed


def _owner_rule_witness(env, scope, *, creation_rule, immutable_rule, now):
    """Explicit limited-trust mode; strict full-API rule proof is still default.

    The actual owner must have inspected both full active rules in their own
    authorized current UI and approved the limited trust model for this exact
    run. The protected immutable host supplies the witness and pinned digest;
    the application never creates its own witness from omitted fields.
    """
    mode = env.get('JOBSIFT_NEON_PILOT_RULES_MODE')
    key = 'JOBSIFT_NEON_PILOT_OWNER_RULE_WITNESS'
    digest = env.get(key + '_SHA256')
    raw = env.get(key)
    if mode in (None, '') and raw is None and digest is None:
        return None
    if mode != _OWNER_MODE or type(raw) is not str or not 0 < len(raw) <= 8192 or type(digest) is not str:
        _hold()
    data = json.loads(raw, object_pairs_hook=_unique, parse_constant=_bad_constant)
    canonical = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    if (canonical != raw or not hmac.compare_digest(hashlib.sha256(raw.encode()).hexdigest(), digest)
            or type(data) is not dict or set(data) != _WITNESS_FIELDS):
        _hold()
    exact = {'mode': _OWNER_MODE, 'scope_sha256': _digest(asdict(scope)), 'approval_sha256': scope.approval_sha256,
             'owner_id': OWNER_ID, 'repository_id': int(REPOSITORY_ID), 'repository_name': REPOSITORY_NAME,
             'tag': PILOT_TAG, 'target': _ROOT, 'writer_app_id': int(APP_ID)}
    if any(type(data[key]) is not type(value) or data[key] != value for key, value in exact.items()):
        _hold()
    captured, expires = _timestamp(data['captured_at']), _timestamp(data['expires_at'])
    if (not captured <= now < expires == scope.deadline or now - captured > timedelta(minutes=5)
            or expires > captured + timedelta(minutes=5)):
        _hold()
    rules = data['rules']
    if (type(rules) is not list or len(rules) != 2 or any(type(rule) is not dict or set(rule) != _RULE_FIELDS for rule in rules)):
        _hold()
    for rule, rule_id, create in zip(rules, (creation_rule, immutable_rule), (True, False), strict=True):
        if _timestamp(rule['updated_at']) > captured:
            _hold()
        _verify_tag_rule(rule, rule_id=rule_id, create=create)
    # Return protected full evidence, not a newly minted permission.
    return rules


def _exact_marker(result, tag=PILOT_TAG):
    if (type(result) is not dict or result.get('ref') != tag
            or type(result.get('object')) is not dict or result['object'].get('type') != 'commit'
            or result['object'].get('sha') != _ROOT):
        _hold()


def _reserved_since_checkpoint(scope, records):
    prefix = "refs/tags/jobsift-neon-hour-"
    seen = set()
    if type(records) is not list:
        _hold()
    for record in records:
        ref = record["ref"]
        hour = datetime.strptime(ref.removeprefix(prefix), "%Y%m%dT%HZ").replace(tzinfo=UTC)
        _exact_marker(record, prefix + hour.strftime("%Y%m%dT%HZ"))
        if (hour < scope.original_hour.replace(day=1, hour=0)
                or hour > scope.original_hour or hour in seen):
            _hold()
        seen.add(hour)
    if scope.original_hour in seen:
        raise HourAlreadyClaimed("scheduled hour already claimed")
    # All revisions have a fixed one MB envelope. Retain ambiguous attempts.
    return sum(1_000_000 for hour in seen if hour >= scope.reconciled_before)


class OneUsePilotTagClaim:
    """Consumes only an already independently authenticated exact pilot scope.

    `authorize` must be the protected run's real owner/receipt gate, not a
    caller's assertion. `rules` are the exact IDs from the separate approved
    tag setup. The existing App installation is independently checked by the
    existing mint routine; no other repository accessor or token accepted.
    """

    def __init__(self, *, client, env, creation_rule_id, immutable_rule_id, approval, authorize, clock):
        self._client = client
        self._transport = client._transport
        self._env = env
        self._rules = (creation_rule_id, immutable_rule_id)
        self._approval = approval
        self._authorize = authorize
        self._clock = clock
        self._lock = Lock()
        self._attempted = False

    def _tag_policy(self, scope, now):
        create, immutable = self._rules
        return PILOT_TAG, PILOT_TAG, _owner_rule_witness(
            self._env, scope, creation_rule=create, immutable_rule=immutable, now=now)

    def __call__(self, scope, observation, free_plan, observed):
        # A rejected/unknown attempt cannot be replaced by a later retry.
        with self._lock:
            if self._attempted:
                _hold()
            self._attempted = True
        try:
            clock, client = self._clock, self._client
            create, immutable = self._rules
            latest = observed

            def current():
                nonlocal latest
                now = clock()
                if (not latest <= now or not _observation_valid(scope, observation, now)
                        or not _free_plan_valid(scope, free_plan, now)
                        or self._authorize(scope, self._approval) is not True
                        or not _direct_client(client, self._transport)):
                    _hold()
                latest = now
                return now

            if (type(create) is not int or type(immutable) is not int or min(create, immutable) <= 0
                    or create == immutable or not callable(self._authorize)
                    or not free_plan.captured_at <= observation.captured_at <= observed):
                _hold()
            tag, pattern, witness = self._tag_policy(scope, current())
            suffix = tag.removeprefix("refs/")
            token = _install_token(client, self._env, current())
            try:
                current()
                repo = _api(client, token, 'GET', _REPO)
                if (type(repo.get('id')) is not int or repo['id'] != int(REPOSITORY_ID)
                        or repo.get('full_name') != REPOSITORY_NAME or repo.get('private') is not False
                        or type(repo.get('owner')) is not dict or repo['owner'].get('id') != OWNER_ID):
                    _hold()
                current()
                root = _api(client, token, 'GET', _REPO + '/git/commits/' + _ROOT)
                if root.get('sha') != _ROOT or root.get('parents') != []:
                    _hold()
                def verify_rules():
                    if self._tag_policy(scope, current()) != (tag, pattern, witness):
                        _hold()
                    for index, (rule_id, creation) in enumerate(((create, True), (immutable, False))):
                        current()
                        rule = _api(client, token, 'GET', _REPO + '/rulesets/' + str(rule_id), require_uncached=True)
                        _verify_tag_rule(rule, rule_id=rule_id, create=creation, pattern=pattern,
                                         owner_observed=None if witness is None else witness[index])
                verify_rules()
                current()
                if type(scope) is ScheduledNativeScope:
                    month = scope.original_hour.strftime("%Y%m")
                    prefix = pattern.removeprefix("refs/")[:-1] + month
                    records = _api(client, token, 'GET', _REPO + '/git/matching-refs/' + prefix,
                                   array=True, require_uncached=True, require_complete=True,
                                   cap=1024 * 1024)
                    reserved = _reserved_since_checkpoint(scope, records)
                    if not _observation_valid(scope, observation, current(), prior_reservations=reserved):
                        _hold()
                elif _api(client, token, 'GET', _REPO + '/git/matching-refs/' + suffix,
                          array=True, require_uncached=True) != []:
                    _hold()
                current()
                # Atomic create-if-absent. Never PATCH, force, or retry. A lost
                # response or another winner's tag is not successful admission.
                result = _api(client, token, 'POST', _REPO + '/git/refs', expected=201,
                              body={'ref': tag, 'sha': _ROOT})
                _exact_marker(result, tag)
                current()
                _exact_marker(_api(client, token, 'GET', _REPO + '/git/ref/' + suffix, require_uncached=True), tag)
                verify_rules()  # A changed rule consumes the attempt and holds before Neon.
            finally:
                # Short-lived App token never leaves the protected operation.
                _api(client, token, 'DELETE', '/installation/token', expected=204)
            consumed_at = current()
            return ConsumedProviderPilot(scope, _observation_digest(observation, free_plan),
                                         consumed_at, str(uuid4()))
        except HourAlreadyClaimed:
            raise
        except Exception:  # noqa: BLE001 -- never expose private scope/token/response or retry.
            _hold()
