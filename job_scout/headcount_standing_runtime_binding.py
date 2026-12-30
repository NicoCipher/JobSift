"""Bind an unchanged, previously owner-approved setup to a separately approved runtime.

A historical setup is evidence, never permission to change the current run head.
The caller must independently establish and check the owner's runtime binding.
This verifier only reads GitHub provenance; it cannot grant standing custody.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import stat
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_scout.index_journal_genesis import _api, _require
from job_scout.index_recurring_run_scope import (
    OWNER_ID,
    REPOSITORY,
    REPOSITORY_ID,
    WORKFLOW,
    VerifiedRecurringRun,
)
from job_scout.publication_grant_policy import _unique
from job_scout.storage.shared_index_journal import IndexJournalHeld, _sha

SETUP_WORKFLOW = '.github/workflows/review-source-search.yml'
_FIELDS = frozenset({
    'version', 'repository_id', 'owner_id', 'setup_workflow', 'setup_run_id',
    'setup_head', 'setup_artifact_id', 'setup_archive_sha256', 'bundle_sha256',
    'source_policy_sha256', 'cost_policy_sha256', 'runtime_head', 'runtime_workflow',
    'setup_environment_id', 'runtime_environment_id', 'runtime_environment_sha256','journal_rules_sha256',
    'runtime_ref', 'operation', 'owner_covenant', 'daily_usage_check', 'issued_at', 'expires_at',
})


@dataclass(frozen=True, repr=False)
class VerifiedStandingRuntimeBinding:
    setup_head: str
    runtime_head: str
    source_policy_sha256: str
    cost_policy_sha256: str
    bundle_sha256: str
    issued_at: datetime
    expires_at: datetime
    record_sha256: str
    setup_environment_id: int
    runtime_environment_id: int
    daily_usage_check: str
    runtime_environment_sha256: str
    journal_rules_sha256: str


@dataclass(frozen=True, repr=False)
class VerifiedRuntimeBindingSetupRun:
    """A separately authenticated owner-approved setup job, never source admission."""
    run_id: int
    head: str
    original_hour: datetime
    verified_at: datetime


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def _utc_time(value):
    _require(type(value) is str)
    at = datetime.fromisoformat(value)
    _require(at.tzinfo is UTC and at.isoformat() == value)
    return at


def _parse_binding(*, raw, expected_sha256, bundle_sha256, run, now, authorize, issuing=False):
    try:
        _require(type(raw) is bytes and 0 < len(raw) <= 4096 and _sha(expected_sha256, 64)
                 and hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256)
                 and type(run) is (VerifiedRuntimeBindingSetupRun if issuing else VerifiedRecurringRun) and type(now) is datetime and now.tzinfo is UTC
                 and run.original_hour <= run.verified_at <= now < run.original_hour + timedelta(hours=1))
        p = json.loads(raw, object_pairs_hook=_unique)
        _require(type(p) is dict and set(p) == _FIELDS and _canonical(p) == raw)
        _require(p['version'] == 'jobsift-standing-runtime-binding-v1'
                 and type(p['repository_id']) is int and p['repository_id'] == REPOSITORY_ID
                 and type(p['owner_id']) is int and p['owner_id'] == OWNER_ID
                 and p['setup_workflow'] == SETUP_WORKFLOW and p['runtime_workflow'] == WORKFLOW
                 and p['runtime_ref'] == 'refs/heads/main' and p['operation'] == 'source_only'
                 and p['owner_covenant']=='exclusive-free-only-maintain-protection-pause-on-change-v1'
                 and p['daily_usage_check']=='one-zero-record-per-utc-day-same-month'
                 and p['runtime_head'] == run.head and _sha(p['runtime_head'], 40)
                 and _sha(p['setup_head'], 40) and p['setup_head'] != run.head
                 and all(type(p[k]) is int and p[k] > 0 for k in ('setup_run_id', 'setup_artifact_id',
                                                               'setup_environment_id', 'runtime_environment_id'))
                 and all(_sha(p[k], 64) for k in ('setup_archive_sha256', 'bundle_sha256',
                                                  'source_policy_sha256', 'cost_policy_sha256','runtime_environment_sha256','journal_rules_sha256'))
                 and p['bundle_sha256'] == bundle_sha256)
        issued, expires = _utc_time(p['issued_at']), _utc_time(p['expires_at'])
        _require(issued <= now < expires <= issued + timedelta(days=30))
        # Independent owner approval must be established before contacting even
        # the metadata endpoints. Never accept a policy-derived default flag.
        _require(callable(authorize) and authorize(run, raw, expected_sha256) is True)
        return p, VerifiedStandingRuntimeBinding(p['setup_head'], run.head, p['source_policy_sha256'],
            p['cost_policy_sha256'], bundle_sha256, issued, expires, expected_sha256,
            p['setup_environment_id'], p['runtime_environment_id'],p['daily_usage_check'],
            p['runtime_environment_sha256'],p['journal_rules_sha256'])
    except Exception:  # noqa: BLE001 -- only aggregate hold state.
        raise IndexJournalHeld('standing runtime binding held') from None


def verify_runtime_binding(*, raw, expected_sha256, bundle_sha256, run, now, client, token, authorize):
    """Verify actual historical setup provenance once under independent owner approval."""
    try:
        p, result = _parse_binding(raw=raw, expected_sha256=expected_sha256, bundle_sha256=bundle_sha256,
            run=run, now=now, authorize=authorize, issuing=True)
        issued = result.issued_at
        run_data = _api(client, token, 'GET', f'/repos/{REPOSITORY}/actions/runs/{p["setup_run_id"]}',
                        require_uncached=True)
        _require(type(run_data) is dict and run_data.get('id') == p['setup_run_id']
                 and run_data.get('run_attempt') == 1 and run_data.get('event') == 'workflow_dispatch'
                 and run_data.get('path') == SETUP_WORKFLOW and run_data.get('head_branch') == 'main'
                 and run_data.get('head_sha') == p['setup_head'] and run_data.get('status') == 'completed'
                 and run_data.get('conclusion') == 'success' and run_data.get('repository', {}).get('id') == REPOSITORY_ID
                 and run_data.get('actor', {}).get('id') == OWNER_ID
                 and run_data.get('triggering_actor', {}).get('id') == OWNER_ID)
        created, updated = (_utc_time(run_data.get(k, '').replace('Z', '+00:00')) for k in
                            ('created_at', 'updated_at'))
        _require(created <= updated <= issued)
        artifact = _api(client, token, 'GET', f'/repos/{REPOSITORY}/actions/artifacts/{p["setup_artifact_id"]}',
                        require_uncached=True)
        origin = artifact.get('workflow_run', {})
        _require(artifact.get('id') == p['setup_artifact_id']
                 and artifact.get('name') == 'jobsift-standing-free-only-setup'
                 and artifact.get('digest') == 'sha256:' + p['setup_archive_sha256']
                 and origin.get('id') == p['setup_run_id'] and origin.get('repository_id') == REPOSITORY_ID
                 and origin.get('head_repository_id') == REPOSITORY_ID and origin.get('head_branch') == 'main'
                 and origin.get('head_sha') == p['setup_head']
                 and created <= _utc_time(artifact.get('created_at', '').replace('Z', '+00:00')) <= updated)
        # Artifact expiration cannot turn a raw local record into provenance;
        # independently preserved exact archive + owner pin is needed when no
        # authenticated historical metadata remains. This path holds if absent.
        _require(authorize(run, raw, expected_sha256) is True)
        return result
    except Exception:  # noqa: BLE001 -- no private policy or metadata in logs.
        raise IndexJournalHeld('standing runtime binding held') from None


def extract_standing_setup_archive(setup_archive, *, expected_archive_sha256):
    """Bounded exact, opaque two-member source-setup archive."""
    _require(type(setup_archive) is bytes and 0<len(setup_archive)<=65536
             and _sha(expected_archive_sha256,64)
             and hashlib.sha256(setup_archive).hexdigest()==expected_archive_sha256)
    with zipfile.ZipFile(io.BytesIO(setup_archive)) as archive:
        members=archive.infolist()
        limits={'jobsift-standing-free-only.enc':11000,'jobsift-standing-free-only.sha256':64}
        _require(len(members)==2 and {item.filename for item in members}==set(limits)
                 and all(not item.is_dir() and not stat.S_ISLNK(item.external_attr >> 16)
                         and 0<item.file_size<=limits[item.filename] for item in members))
        envelope=archive.read('jobsift-standing-free-only.enc').decode('ascii')
        digest=archive.read('jobsift-standing-free-only.sha256').decode('ascii')
    _require(_sha(digest,64) and hashlib.sha256(envelope.encode()).hexdigest()==digest)
    return envelope,digest


def prepare_runtime_binding_receipt(*, raw, expected_sha256, bundle_sha256, run, now, client, token,
                                    authorize, checkpoint_key, setup_archive):
    """Produce an inert encrypted receipt after actual protected setup provenance.

    The owner independently authorizes and pins the resulting envelope before the
    runtime may consume it. A later invocation never needs the expired ZIP again.
    """
    try:
        from job_scout.headcount_self_service_scope import seal_policy_record
        from job_scout.headcount_standing_setup import open_standing_setup_bundle
        binding = verify_runtime_binding(raw=raw, expected_sha256=expected_sha256, bundle_sha256=bundle_sha256,
            run=run, now=now, client=client, token=token, authorize=authorize)
        owner = json.loads(raw)
        envelope,digest=extract_standing_setup_archive(setup_archive,expected_archive_sha256=owner['setup_archive_sha256'])
        _require(digest==bundle_sha256)
        raw_source, source_sha, raw_cost, cost_sha=open_standing_setup_bundle(envelope,expected_sha256=digest,
            checkpoint_key=checkpoint_key,source_head=binding.setup_head)
        cost=json.loads(raw_cost)
        _require(json.loads(raw_source)['environment_id']==binding.setup_environment_id
                 and source_sha==binding.source_policy_sha256 and cost_sha==binding.cost_policy_sha256
                 and _utc_time(cost['issued_at'])<=binding.issued_at<binding.expires_at<=_utc_time(cost['expires_at']))
        record = {'version':'jobsift-standing-runtime-binding-receipt-v1', 'approved_head':run.head, 'owner_binding':json.loads(raw),
                  'owner_binding_sha256':binding.record_sha256}
        envelope = seal_policy_record(record, checkpoint_key=checkpoint_key, source_head=run.head)
        return envelope, hashlib.sha256(envelope.encode()).hexdigest()
    except Exception:  # noqa: BLE001 -- encrypted evidence only.
        raise IndexJournalHeld('standing runtime binding held') from None


def open_runtime_binding_receipt(*, envelope, expected_sha256, bundle_sha256, run, now, checkpoint_key, authorize):
    """Open exact owner-pinned receipt; no historical GitHub metadata call per run."""
    try:
        from job_scout.headcount_self_service_scope import open_policy_record
        _require(type(envelope) is str and 0<len(envelope)<=32768 and _sha(expected_sha256,64)
                 and hmac.compare_digest(hashlib.sha256(envelope.encode()).hexdigest(),expected_sha256)
                 and callable(authorize) and authorize(run,envelope,expected_sha256) is True)
        record = open_policy_record(envelope, checkpoint_key=checkpoint_key, source_head=run.head)
        _require(type(record) is dict and set(record)=={'version','approved_head','owner_binding','owner_binding_sha256'}
                 and record['approved_head']==run.head
                 and record['version']=='jobsift-standing-runtime-binding-receipt-v1')
        raw=_canonical(record['owner_binding'])
        _, result=_parse_binding(raw=raw, expected_sha256=record['owner_binding_sha256'], bundle_sha256=bundle_sha256,
            run=run, now=now, authorize=lambda *_:authorize(run,envelope,expected_sha256) is True)
        return result
    except Exception:  # noqa: BLE001 -- encrypted evidence only.
        raise IndexJournalHeld('standing runtime binding held') from None
