"""Protected one-search authorization, not automatic standing permission.

A fixed, owner-approved policy replaces per-run configuration. Each actual GitHub
owner dispatch and personal environment approval is still checked independently.
The owner attests current account/profile facts for this invocation; unattended
execution must instead obtain fresh independent witnesses. No provider calls here.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.headcount_manual_continuation_scope import (
    BASELINE_AT,
    BASELINE_HEAD,
    BASELINE_RUN_ID,
    FIRST_PIN,
    OWNER_ID,
    REPOSITORY_ID,
    RUNTIME_ENVIRONMENT_ID,
    WORKFLOW,
    VerifiedManagedContinuationScope,
    VerifiedManualContinuationRun,
    verify_manual_owner_run,
)
from job_scout.index_journal_genesis import _require, _sha
from job_scout.publication_grant_policy import _unique
from job_scout.storage.shared_index_journal import IndexCheckpointPin

_PREFIX = 'JOBSIFT_INDEX_HCL_SELF_SERVICE'


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def account_binding(checkpoint_key, account_key):
    _require(type(checkpoint_key) is bytes and len(checkpoint_key) == 32
             and type(account_key) is str and bool(account_key))
    return hmac.new(checkpoint_key, b'jobsift-owner-source-self-service-v1\0' + account_key.encode(),
                    hashlib.sha256).hexdigest()


def _policy_fields(*, source_head, stored, stable, profile, revision, recipient, account_key, checkpoint_key):
    _require(all(_sha(value, 64) for value in (stored, stable, profile)) and _sha(source_head,40)
             and type(revision) is int and 1 <= revision < 10**9 and type(recipient) is str and bool(recipient))
    return {'version': 'jobsift-owner-source-self-service-v1', 'repository_id': int(REPOSITORY_ID),
             'owner_id': int(OWNER_ID), 'workflow': WORKFLOW, 'ref': 'refs/heads/main', 'approved_head': source_head,
             'runtime_environment_id': RUNTIME_ENVIRONMENT_ID, 'baseline_run_id': BASELINE_RUN_ID,
             'baseline_head': BASELINE_HEAD, 'baseline_at': BASELINE_AT.isoformat(), 'journal_root': FIRST_PIN.head,
             'journal_root_parent': FIRST_PIN.parent, 'journal_root_digest': FIRST_PIN.ciphertext_sha256,
             'account_binding': account_binding(checkpoint_key, account_key), 'stored_sha256': stored,
             'stable_sha256': stable, 'profile_control_sha256': profile, 'managed_revision': revision,
             'recipient_sha256': hashlib.sha256(recipient.encode()).hexdigest(), 'region': 'us', 'max_records': 50,
             'max_list_requests': 1, 'max_employer_requests': 5, 'other_sources_held': True,
             'no_paid_usage': True, 'sole_account_consumer': True, 'no_unjournaled_activity': True,
             'no_unresolved_external_requests': True, 'no_credential_shadow': True, 'source_only': True,
             'january_migration_mode': 'owner_explicit_reset_only_2027-01-01'}


def _envelope_material(checkpoint_key, source_head):
    _require(type(checkpoint_key) is bytes and len(checkpoint_key)==32 and _sha(source_head,40))
    label=b'jobsift-owner-source-self-service-policy-envelope-v1'
    key=hmac.new(checkpoint_key,label+b'\0key',hashlib.sha256).digest()
    aad=label+b'\0'+REPOSITORY_ID.encode()+b'\0'+source_head.encode()
    return key,aad


def seal_policy_record(policy, *, checkpoint_key, source_head):
    """Return only opaque purpose-separated authenticated policy bytes."""
    _require(type(policy) is dict and policy.get('approved_head')==source_head)
    raw=_canonical(policy).encode('ascii')
    _require(0<len(raw)<=8192)
    key,aad=_envelope_material(checkpoint_key,source_head)
    nonce=os.urandom(12)
    return 'v1.'+base64.urlsafe_b64encode(nonce+AESGCM(key).encrypt(nonce,raw,aad)).decode('ascii').rstrip('=')


def open_policy_record(envelope, *, checkpoint_key, source_head):
    from cryptography.exceptions import InvalidTag
    try:
        _require(type(envelope) is str and envelope.startswith('v1.') and 0<len(envelope)<=11000)
        encoded=envelope[3:]
        ciphertext=base64.b64decode(encoded+'='*(-len(encoded)%4),altchars=b'-_',validate=True)
        _require(28<len(ciphertext)<=8220 and base64.urlsafe_b64encode(ciphertext).decode('ascii').rstrip('=')==encoded)
        key,aad=_envelope_material(checkpoint_key,source_head)
        raw=AESGCM(key).decrypt(ciphertext[:12],ciphertext[12:],aad).decode('ascii')
        policy=json.loads(raw,object_pairs_hook=_unique)
        _require(type(policy) is dict and _canonical(policy)==raw and policy.get('approved_head')==source_head)
        return policy
    except (InvalidTag,ValueError,TypeError,UnicodeError):
        from job_scout.index_journal_genesis import GenesisHeld
        raise GenesisHeld('self-service policy held') from None


def build_self_service_policy(*, source_head, stored, stable, profile, revision, recipient, account_key,
                              checkpoint_key, issued_at, expires_at):
    """Pure builder for the independently owner-authorized, no-source setup job."""
    _require(type(issued_at) is datetime and issued_at.tzinfo is UTC and type(expires_at) is datetime
             and expires_at.tzinfo is UTC and BASELINE_AT<=issued_at<expires_at<=issued_at+timedelta(days=30))
    return {**_policy_fields(source_head=source_head,stored=stored,stable=stable,profile=profile,revision=revision,
              recipient=recipient,account_key=account_key,checkpoint_key=checkpoint_key),
            'issued_at':issued_at.isoformat(),'expires_at':expires_at.isoformat()}


def verify_self_service_policy(env, run, *, created, stored, stable, profile, recipient, account_key,
                               checkpoint_key, source_head, now):
    """Validate one explicitly attested owner run against fixed protected configuration."""
    raw = env.get(_PREFIX + '_POLICY', '')
    digest = env.get(_PREFIX + '_POLICY_SHA', '')
    _require(type(run) is VerifiedManualContinuationRun and type(raw) is str and 0 < len(raw.encode()) <= 11000
             and _sha(digest, 64) and hmac.compare_digest(hashlib.sha256(raw.encode()).hexdigest(), digest)
             and env.get(_PREFIX + '_MODE') == 'true' and env.get(_PREFIX + '_OWNER_ATTESTS') == 'true'
             and env.get('JOBSIFT_INDEX_HCL_FIRST_MODE') != 'true'
             and env.get('JOBSIFT_INDEX_HCL_CONTINUATION_MODE') != 'true'
             and type(created) is datetime and created.tzinfo is UTC
             and type(now) is datetime and now.tzinfo is UTC
             and run.original_hour <= created <= run.verified_at <= now
             and now < min(run.original_hour + timedelta(hours=1), created + timedelta(minutes=30))
             and type(recipient) is str and bool(recipient)
             and _sha(source_head, 40) and env.get(_PREFIX + '_HEAD') == source_head
             and all(_sha(x, 64) for x in (stored, stable, profile)))
    policy = open_policy_record(raw,checkpoint_key=checkpoint_key,source_head=source_head)
    revision = env.get('JOBSIFT_INDEX_HCL_CONTINUATION_MANAGED_REVISION', '')
    _require(type(revision) is str and revision.isascii() and revision.isdecimal() and 1 <= len(revision) <= 9
             and not revision.startswith('0'))
    fixed = _policy_fields(source_head=source_head,stored=stored,stable=stable,profile=profile,revision=int(revision),
                            recipient=recipient,account_key=account_key,checkpoint_key=checkpoint_key)
    _require(set(policy) == set(fixed) | {'issued_at', 'expires_at'}
             and all(type(policy[k]) is type(v) and policy[k] == v for k, v in fixed.items()))
    issued, expires = (datetime.fromisoformat(policy[k]) for k in ('issued_at', 'expires_at'))
    _require(issued.tzinfo is UTC and expires.tzinfo is UTC
             and issued.isoformat() == policy['issued_at'] and expires.isoformat() == policy['expires_at']
             and BASELINE_AT <= issued <= created <= now < expires <= issued + timedelta(days=30))
    deadline = min(expires, run.original_hour + timedelta(hours=1), created + timedelta(minutes=30))
    _require(now < deadline)
    return VerifiedManagedContinuationScope(run, stored, stable, profile, int(revision), deadline, digest)


def check_workflow_attestation(env):
    """Read only the actual workflow-dispatch event payload (never caller policy flags alone)."""
    path = Path(env.get('GITHUB_EVENT_PATH', ''))
    _require(path.is_absolute() and path.is_file() and path.stat().st_size <= 64 * 1024)
    event = json.loads(path.read_text(), object_pairs_hook=_unique)
    _require(type(event) is dict and type(event.get('inputs')) is dict)
    inputs = event['inputs']
    _require(inputs.get('headcount_self_service') == 'true'
             and inputs.get('owner_attests_current_continuity') == 'true'
             and inputs.get('headcount_january_reset_migration') in (None,'false','true')
             and ((inputs.get('headcount_january_reset_migration') == 'true')
                  == (env.get('JOBSIFT_INDEX_HCL_JANUARY_MIGRATION') == 'true'))
             and all(inputs.get(field) in (None,'false') for field in (
                 'headcount_self_service_setup','headcount_journal_first','headcount_journal_continuation',
                 'known_board_review','headcountlabs_usage_diagnostic','headcountlabs_check','headcountlabs_form_check',
                 'headcountlabs_optional_index_check','optional_publication_kreative_four','optional_publication_kreative_identity'))
             and all(inputs.get(field) in (None,'') for field in ('private_link_report_recipient','board_urls',
                 'headcountlabs_europe_rehearsal','optional_publication_scopes')))


def verify_self_service_run(client, env, *, now, predecessor):
    """The protected writer must authenticate current lineage before calling this seam."""
    _require(env.get(_PREFIX + '_MODE') == 'true' and env.get(_PREFIX + '_OWNER_ATTESTS') == 'true'
             and env.get('JOBSIFT_INDEX_HCL_FIRST_MODE') != 'true'
             and env.get('JOBSIFT_INDEX_HCL_CONTINUATION_MODE') != 'true'
             and type(predecessor) is IndexCheckpointPin and _sha(predecessor.head, 40)
             and _sha(predecessor.parent, 40) and _sha(predecessor.ciphertext_sha256, 64)
             and predecessor.head not in (FIRST_PIN.head, FIRST_PIN.parent, predecessor.parent))
    check_workflow_attestation(env)
    run_id, head, original, created = verify_manual_owner_run(client, env, now=now)
    return VerifiedManualContinuationRun(run_id, head, original, now, predecessor), created
