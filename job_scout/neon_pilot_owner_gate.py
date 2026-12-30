"""Exact owner-approved first-attempt pilot run verification, not a launcher.

This local preparation cannot authorize a real run: its dedicated main-only
protected environment and immutable workflow must be independently created,
reviewed and pinned by the owner. No genesis environment fallback. The public
GitHub API does not document the allow-admin-bypass setting; the owner must
independently verify it off in the actual configuration, pin that environment's
current updated_at and keep configuration unchanged through the one run.
Even then an actual same-run owner approval record is mandatory.
"""
from __future__ import annotations

import hmac
import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from hashlib import sha256

from job_scout.headcount_hourly_session import _direct_client
from job_scout.index_journal_genesis import _api
from job_scout.managed_receipt_release import ManagedReleaseApproval, StaticAutomaticReleaseApproval
from job_scout.neon_pilot_tag_claim import PILOT_TAG, OneUsePilotTagClaim
from job_scout.neon_provider_backed_pilot import (
    DirectNativePilotApproval,
    DirectNativePilotScope,
    _digest,
    _direct_intent_valid,
    _hold,
    _prepared_evidence_valid,
    _scope_valid,
    _utc,
    release_provider_backed_pilot,
)
from job_scout.storage.shared_index_github_fixture import OWNER_ID

_REPO = 'NicoCipher/JobSift'
_REPO_ID = 1356268330
_WORKFLOW = '.github/workflows/neon-provider-backed-pilot.yml'
_ENVIRONMENT = 'jobsift-neon-provider-pilot-dec27'
_PILOT_ENV_ID = 32329363592
_CREATION_RULE_ID = 30653862
_IMMUTABLE_RULE_ID = 30653804
_PREFIX = '/repos/' + _REPO


def _owner(record):
    return (type(record) is dict and type(record.get('id')) is int and record['id'] == OWNER_ID
            and record.get('login') == 'NicoCipher')


def _repo(record):
    return (type(record) is dict and type(record.get('id')) is int and record['id'] == _REPO_ID
            and record.get('full_name') == _REPO and _owner(record.get('owner')))


def _positive_id(value):
    if type(value) is not str or not value.isascii() or not value.isdecimal() or value.startswith('0') or len(value) > 19:
        _hold()
    return int(value)


@dataclass(frozen=True, repr=False)
class _OwnerRunGate:
    scope: object = field(repr=False)
    approval: ManagedReleaseApproval | StaticAutomaticReleaseApproval | DirectNativePilotApproval = field(repr=False)
    verified_at: datetime
    clock: object = field(repr=False, compare=False)

    def __call__(self, scope, approval):
        try:
            now = self.clock()
            return (scope == self.scope and type(approval) is type(self.approval) and type(approval) in (ManagedReleaseApproval, StaticAutomaticReleaseApproval, DirectNativePilotApproval) and approval == self.approval
                    and hmac.compare_digest(_digest(asdict(approval)), scope.receipt_sha256)
                    and _utc(now) and self.verified_at <= now and _scope_valid(scope, now))
        except Exception:  # noqa: BLE001 -- local authorization fails closed.
            return False


def verify_pilot_owner_run(client, env, *, scope, approval, clock):
    """Authenticate the actual immutable run and exact protected owner approval.

    The protected workflow must bind its private exact scope, receipt and
    approved environment settings independently (including no admin bypass,
    no secret shadows or other access paths). Never read untrusted PR inputs
    as proof. The returned local callable is used by the pilot for per-effect
    equality/deadline checks; it does not mint a claim or open any database.
    """
    try:
        now = clock()
        transport = client._transport
        if (not _scope_valid(scope, now) or type(approval) not in (ManagedReleaseApproval, StaticAutomaticReleaseApproval, DirectNativePilotApproval)
                or not hmac.compare_digest(_digest(asdict(approval)), scope.receipt_sha256)
                or not _direct_client(client, transport)):
            _hold()
        run = _positive_id(scope.run_id)
        workflow = _positive_id(env.get('JOBSIFT_NEON_PILOT_WORKFLOW_ID'))
        environment = _positive_id(env.get('JOBSIFT_NEON_PILOT_ENV_ID'))
        if environment != _PILOT_ENV_ID:
            _hold()
        fixed = {'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'GITHUB_REPOSITORY': _REPO, 'GITHUB_REPOSITORY_ID': str(_REPO_ID),
            'GITHUB_REPOSITORY_OWNER_ID': str(OWNER_ID), 'GITHUB_ACTOR_ID': str(OWNER_ID),
            'GITHUB_ACTOR': 'NicoCipher', 'GITHUB_TRIGGERING_ACTOR': 'NicoCipher',
            'GITHUB_REF': 'refs/heads/main', 'GITHUB_RUN_ATTEMPT': '1',
            'GITHUB_RUN_ID': scope.run_id, 'JOBSIFT_NEON_PILOT_RUN_ID': scope.run_id,
            'GITHUB_SHA': scope.head_sha, 'GITHUB_WORKFLOW_SHA': scope.head_sha,
            'JOBSIFT_NEON_PILOT_HEAD': scope.head_sha,
            'GITHUB_WORKFLOW_REF': f'{_REPO}/{_WORKFLOW}@refs/heads/main',
            'JOBSIFT_NEON_PILOT_APPROVAL_SHA256': scope.approval_sha256,
            'JOBSIFT_NEON_PILOT_SCOPE_SHA256': _digest(asdict(scope))}
        if any(env.get(name) != value for name, value in fixed.items()):
            _hold()
        token = env.get('GITHUB_TOKEN')
        latest = now

        def get(path, *, array=False):
            nonlocal latest
            at = clock()
            if not _scope_valid(scope, at) or at < latest or not _direct_client(client, transport):
                _hold()
            result = _api(client, token, 'GET', _PREFIX + path, array=array, require_uncached=True)
            finished = clock()
            if not _scope_valid(scope, finished) or finished < at:
                _hold()
            latest = finished
            return result

        info = get(f'/actions/runs/{run}')
        if (type(info.get('id')) is not int or info['id'] != run
                or type(info.get('workflow_id')) is not int or info['workflow_id'] != workflow
                or type(info.get('run_attempt')) is not int or info['run_attempt'] != 1
                or info.get('event') != 'workflow_dispatch' or info.get('head_branch') != 'main'
                or info.get('head_sha') != scope.head_sha or info.get('path') not in {_WORKFLOW, _WORKFLOW + '@main'}
                or info.get('status') != 'in_progress' or 'conclusion' not in info or info['conclusion'] is not None
                or not _repo(info.get('repository')) or not _repo(info.get('head_repository'))
                or not _owner(info.get('actor')) or not _owner(info.get('triggering_actor'))):
            _hold()
        ref = get('/git/ref/heads/main')
        if (ref.get('ref') != 'refs/heads/main' or type(ref.get('object')) is not dict
                or ref['object'].get('type') != 'commit' or ref['object'].get('sha') != scope.head_sha):
            _hold()
        settings = get('/environments/' + _ENVIRONMENT)
        updated = env.get('JOBSIFT_NEON_PILOT_ENV_UPDATED_AT')
        if (type(settings.get('id')) is not int or settings['id'] != environment or settings.get('name') != _ENVIRONMENT
                or type(updated) is not str or not updated or settings.get('updated_at') != updated
                or ('can_admins_bypass' in settings and settings['can_admins_bypass'] is not False)
                or settings.get('deployment_branch_policy') != {'protected_branches': False, 'custom_branch_policies': True}):
            _hold()
        rules = settings.get('protection_rules')
        if (type(rules) is not list or len(rules) != 2 or any(type(rule) is not dict for rule in rules)
                or {rule.get('type') for rule in rules} != {'required_reviewers', 'branch_policy'}):
            _hold()
        required = next(rule for rule in rules if rule['type'] == 'required_reviewers')
        reviewers = required.get('reviewers')
        if (required.get('prevent_self_review') is not False or type(reviewers) is not list or len(reviewers) != 1
                or type(reviewers[0]) is not dict or reviewers[0].get('type') != 'User'
                or not _owner(reviewers[0].get('reviewer'))):
            _hold()
        restriction = get('/environments/' + _ENVIRONMENT + '/deployment-branch-policies')
        policies = restriction.get('branch_policies')
        if (type(restriction.get('total_count')) is not int or restriction['total_count'] != 1
                or type(policies) is not list or len(policies) != 1 or type(policies[0]) is not dict
                or policies[0].get('name') != 'main' or policies[0].get('type') != 'branch'):
            _hold()
        reviews = get(f'/actions/runs/{run}/approvals', array=True)
        if type(reviews) is not list or len(reviews) != 1 or type(reviews[0]) is not dict:
            _hold()
        row = reviews[0]
        targets = row.get('environments')
        if (row.get('state') != 'approved' or not _owner(row.get('user')) or type(targets) is not list
                or len(targets) != 1 or type(targets[0]) is not dict or type(targets[0].get('id')) is not int
                or targets[0]['id'] != environment or targets[0].get('name') != _ENVIRONMENT
                or targets[0].get('updated_at') != updated):
            _hold()
        return _OwnerRunGate(scope, approval, latest, clock)
    except Exception:  # noqa: BLE001 -- never expose private approval or token.
        _hold()



def release_owner_approved_provider_pilot(*, scope, approval, prepared_evidence, github_client, meter_client, env, clock,
                                          load_binding, dial, driver, monotonic=time.monotonic):
    """Compose the actual owner gate, immutable claim and existing counted writer.

    Preparation only until a dedicated exact protected job and tag rules are
    approved and independently configured. The caller may not inject a second
    authorization or consume callback. Source and candidate preparation remain
    outside this already-prepared-receipt pilot.
    """
    try:
        create = _positive_id(env.get('JOBSIFT_NEON_PILOT_CREATION_RULE'))
        immutable = _positive_id(env.get('JOBSIFT_NEON_PILOT_IMMUTABLE_RULE'))
        if (create, immutable) != (_CREATION_RULE_ID, _IMMUTABLE_RULE_ID) or env.get('JOBSIFT_NEON_PILOT_RULES_SHA256') != _digest({
                'tag': PILOT_TAG, 'creation': create, 'immutable': immutable}):
            _hold()
        direct = type(scope) is DirectNativePilotScope
        if (direct and (prepared_evidence is not None or not _direct_intent_valid(scope, approval, clock()))
                or not direct and not _prepared_evidence_valid(scope, approval, prepared_evidence, clock())):
            _hold()
        authorize = verify_pilot_owner_run(github_client, env, scope=scope, approval=approval, clock=clock)
        consume_once = OneUsePilotTagClaim(client=github_client, env=env,
            creation_rule_id=create, immutable_rule_id=immutable, approval=approval, authorize=authorize, clock=clock)
        if type(approval) in (StaticAutomaticReleaseApproval, DirectNativePilotApproval):
            # Only the authenticated exact owner-run receipt can bind the
            # original static file scope. Keep any pre-existing different
            # binding held; do not derive authority from workflow inputs.
            from job_scout.strict_generation_scope import Binding
            from job_scout.strict_release_guard import active_binding, binding_files

            binding = Binding(approval.client_id, approval.destination_id, approval.plan_id,
                              "file", approval.brief_revision_id, approval.brief_sha256)
            previous = os.environ.get("JOBSIFT_STRICT_DELIVERY_BINDING")
            if previous is not None and active_binding() != binding:
                _hold()
            if authorize(scope, approval) is not True:
                _hold()
            files = binding_files(binding)
            if files is None or sha256(files.brief_json).hexdigest() != binding.digest:
                _hold()
            os.environ["JOBSIFT_STRICT_DELIVERY_BINDING"] = json.dumps(asdict(binding), sort_keys=True)
            try:
                return release_provider_backed_pilot(scope=scope, approval=approval, prepared_evidence=prepared_evidence,
                    clock=clock, monotonic=monotonic, authorize=authorize, consume_once=consume_once,
                    meter_client=meter_client, meter_api_key=env.get('JOBSIFT_NEON_PILOT_METER_KEY'),
                    load_binding=load_binding, dial=dial, driver=driver)
            finally:
                if previous is None:
                    os.environ.pop("JOBSIFT_STRICT_DELIVERY_BINDING", None)
                else:
                    os.environ["JOBSIFT_STRICT_DELIVERY_BINDING"] = previous
        return release_provider_backed_pilot(scope=scope, approval=approval, prepared_evidence=prepared_evidence,
            clock=clock, monotonic=monotonic,
            authorize=authorize, consume_once=consume_once, meter_client=meter_client,
            meter_api_key=env.get('JOBSIFT_NEON_PILOT_METER_KEY'), load_binding=load_binding, dial=dial, driver=driver)
    except Exception:  # noqa: BLE001 -- no private details or alternate path.
        _hold()
