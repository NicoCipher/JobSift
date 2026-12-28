"""Parse the recurring Headcount standing authorization on the protected runner.

No issuer or authority is created here. An independently authenticated launcher
must obtain the actual unchanged account metadata, registered active profile,
registry and protected rule witnesses before invoking this parser. It must also
establish executable downstream verification before any charge. A source-only
wake which would drop the resulting page is not eligible.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from job_scout.domain.models import SearchBrief
from job_scout.headcount_hourly_runtime_scope import (
    BASELINE_AT,
    BASELINE_HEAD,
    BASELINE_RUN_ID,
    FIRST_PIN,
    KEY_UPDATE_MINUTE,
)
from job_scout.headcount_recurring_registry import validate_recurring_registry_snapshot
from job_scout.headcount_recurring_source import MAX_RECORDS, VerifiedStandingHeadcountScope
from job_scout.index_recurring_run_scope import (
    OWNER_ID,
    REPOSITORY_ID,
    WORKFLOW,
    VerifiedRecurringRun,
)
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.publication_grant_policy import _unique
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_github_fixture import APP_ID, INSTALLATION_ID
from job_scout.storage.shared_index_journal import JOURNAL_REF, IndexJournalHeld, _sha
from job_scout.storage.shared_index_journal import REPOSITORY_ID as JOURNAL_REPO_ID


@dataclass(frozen=True)
class CurrentRecurringAccountWitness:
    """Must come from independently obtained current provider/GitHub facts."""
    observed_at: datetime
    paid_off_at: datetime
    key_updated_at: datetime
    environment_id: int
    no_credential_shadow: bool
    sole_account_consumer: bool
    paid_usage_off: bool
    other_sources_held: bool
    exact_writer_and_rules: bool
    protected_history: bool


@dataclass(frozen=True)
class CurrentRecurringProfileWitness:
    """Current registered profile/registry plus executable downstream authority."""
    observed_at: datetime
    profile_control_sha256: str = field(repr=False)
    approved_registry_sha256: str = field(repr=False)
    stored_brief_sha256: str = field(repr=False)
    stable_brief_sha256: str = field(repr=False)
    managed_revision: int
    active: bool
    downstream_verification_admitted: bool


_FIELDS = frozenset({'version','source_repository_id','owner_id','workflow','approved_head','environment_id',
    'baseline_run_id','baseline_head','baseline_at','secret_name','key_updated_at','app_id','installation_id',
    'journal_repository_id','journal_ref','journal_root','journal_root_parent','journal_root_digest',
    'account_binding','sole_account_consumer','paid_usage_off','other_sources_held','region','max_records',
    'stored_brief_sha256','stable_brief_sha256','managed_revision','profile_control_sha256','approved_registry_sha256',
    'issued_at','expires_at'})


def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()


def _utc(value):
    return type(value) is datetime and value.tzinfo is UTC


def _time(value):
    if type(value) is not str:
        raise ValueError('standing scope held')
    at=datetime.fromisoformat(value)
    if not _utc(at) or at.isoformat()!=value:
        raise ValueError('standing scope held')
    return at


def parse_standing_headcount_policy(raw, *, expected_sha256, run, now, account_key, checkpoint_key, brief,
                                    account_witness, profile_witness, registry_snapshot):
    """Validate the independently approved, revocable current standing policy.

    The pinned hash is supplied by protected owner configuration. Witnesses
    must be actually established outside this parser, never minted from the
    policy's own flags or a provider's untrusted response. This function calls
    no services and cannot enable a schedule or admit a database connection.
    """
    try:
        if (type(raw) is not bytes or not 0<len(raw)<=8192 or not _sha(expected_sha256,64)
                or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(),expected_sha256)
                or type(run) is not VerifiedRecurringRun or not _utc(now)
                or not run.original_hour<=run.verified_at<=now<run.original_hour+timedelta(hours=1)
                or type(account_witness) is not CurrentRecurringAccountWitness
                or type(profile_witness) is not CurrentRecurringProfileWitness or type(brief) is not SearchBrief
                or type(account_key) is not str or not account_key or type(checkpoint_key) is not bytes
                or len(checkpoint_key)!=32):
            raise ValueError('standing scope held')
        p=json.loads(raw,object_pairs_hook=_unique)
        if type(p) is not dict or set(p)!=_FIELDS or _canonical(p)!=raw:
            raise ValueError('standing scope held')
        fixed={'version':'jobsift-recurring-headcount-v1','source_repository_id':REPOSITORY_ID,'owner_id':OWNER_ID,
            'workflow':WORKFLOW,'approved_head':run.head,'environment_id':account_witness.environment_id,
            'baseline_run_id':BASELINE_RUN_ID,'baseline_head':BASELINE_HEAD,'baseline_at':BASELINE_AT.isoformat(),
            'secret_name':'HEADCOUNTLABS_API_KEY','key_updated_at':account_witness.key_updated_at.isoformat(),
            'app_id':int(APP_ID),'installation_id':int(INSTALLATION_ID),'journal_repository_id':int(JOURNAL_REPO_ID),
            'journal_ref':JOURNAL_REF,'journal_root':FIRST_PIN.head,'journal_root_parent':FIRST_PIN.parent,
            'journal_root_digest':FIRST_PIN.ciphertext_sha256,'sole_account_consumer':True,'paid_usage_off':True,
            'other_sources_held':True,'region':'us','max_records':MAX_RECORDS,
            'stored_brief_sha256':profile_witness.stored_brief_sha256,'stable_brief_sha256':profile_witness.stable_brief_sha256,
            'managed_revision':profile_witness.managed_revision,'profile_control_sha256':profile_witness.profile_control_sha256,
            'approved_registry_sha256':profile_witness.approved_registry_sha256}
        if any(type(p[k]) is not type(v) or p[k]!=v for k,v in fixed.items()):
            raise ValueError('standing scope held')
        issued,expires=_time(p['issued_at']),_time(p['expires_at'])
        snapshot=validate_recurring_registry_snapshot(registry_snapshot,
            expected_registry_sha256=p['approved_registry_sha256'],now=now,issued_at=issued)
        if (not _utc(account_witness.observed_at) or not _utc(account_witness.paid_off_at)
                or not _utc(account_witness.key_updated_at) or not _utc(profile_witness.observed_at)
                or not BASELINE_AT<=issued<=now<expires<=issued+timedelta(days=1)
                or account_witness.key_updated_at.replace(second=0,microsecond=0)!=KEY_UPDATE_MINUTE
                or account_witness.key_updated_at>=BASELINE_AT or type(account_witness.environment_id) is not int
                or account_witness.environment_id<=0 or not issued<=account_witness.observed_at<=now
                or not issued<=account_witness.paid_off_at<=now or not issued<=profile_witness.observed_at<=now
                or any(now-at>timedelta(minutes=30) for at in (account_witness.observed_at,account_witness.paid_off_at,
                                                              profile_witness.observed_at))
                or any(v is not True for v in (account_witness.no_credential_shadow,account_witness.sole_account_consumer,
                    account_witness.paid_usage_off,account_witness.other_sources_held,account_witness.exact_writer_and_rules,
                    account_witness.protected_history,profile_witness.active,profile_witness.downstream_verification_admitted))
                or not all(_sha(p[k],64) for k in ('stored_brief_sha256','stable_brief_sha256','profile_control_sha256',
                                                 'approved_registry_sha256','account_binding'))
                or type(p['managed_revision']) is not int or p['managed_revision']<1
                or not hmac.compare_digest(hmac.new(checkpoint_key,account_key.encode(),hashlib.sha256).hexdigest(),p['account_binding'])
                or provisioning_payload_sha256(brief.model_dump(mode='json'))!=p['stored_brief_sha256']
                or _stable_brief_fingerprint(brief)!=p['stable_brief_sha256']):
            raise ValueError('standing scope held')
        deadline=min(expires,run.original_hour+timedelta(hours=1),
                     account_witness.observed_at+timedelta(minutes=30),account_witness.paid_off_at+timedelta(minutes=30),
                     profile_witness.observed_at+timedelta(minutes=30),snapshot.observed_at+timedelta(minutes=30))
        if not now<deadline:
            raise ValueError('standing scope held')
        return VerifiedStandingHeadcountScope(run,p['account_binding'],deadline,p['stored_brief_sha256'],
            p['stable_brief_sha256'],p['profile_control_sha256'],p['managed_revision'],'us',MAX_RECORDS,True,True,True,True,True,
            approved_registry_sha256=p['approved_registry_sha256'],registry_snapshot=snapshot,registry_issued_at=issued,
            standing_policy_sha256=expected_sha256)
    except Exception:  # noqa: BLE001 -- never print private account, profile or policy.
        raise IndexJournalHeld('recurring standing scope held') from None
