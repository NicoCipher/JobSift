"""One-time free-only policy preparation, not an issuer or source authorization.

The provider's current paid-enrollment state is confirmed at setup. Subsequent
runs require independently checked current account identity, uninterrupted
exclusive-use authority and exact authenticated quota continuity. The existing
90,000-record internal ceiling remains authoritative below the provider's
100,000 free records. No billing API, provider request, or permission mutation
is performed here. A known account change or unresolved usage holds the run.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_scout.headcount_usage_fields import FREE_TIER_RECORD_ALLOWANCE
from job_scout.headcountlabs import DAILY_REQUEST_CAP, MONTHLY_RECORD_CAP
from job_scout.publication_grant_policy import _unique
from job_scout.storage.shared_index_journal import IndexJournalHeld, _sha
from job_scout.storage.shared_index_quota import MAX_RUN_RECORDS, ProviderFloor


@dataclass(frozen=True, repr=False)
class VerifiedFreeOnlySetup:
    """Independently verified exact owner/account setup facts, never a raw input flag."""
    account_binding: str
    key_updated_at: datetime
    source_config_sha256: str
    observed_at: datetime
    provider_records: int
    provider_free_limit: int
    paid_off_confirmed: bool
    sole_consumer_owner_confirmed: bool
    owner_setup_authorized: bool


@dataclass(frozen=True, repr=False)
class CurrentFreeOnlyContinuity:
    """Current authenticated account and ledger evidence, not a fresh billing claim."""
    account_binding: str
    key_updated_at: datetime
    source_config_sha256: str
    observed_at: datetime
    checkpoint_head: str
    floor: ProviderFloor
    conservative_records: int  # existing journal aggregate, including reserved maxima
    exact_account_and_writer: bool
    no_credential_shadow: bool
    exclusive_use_authority_current: bool
    current_period_reconciled: bool
    all_outstanding_usage_accounted: bool
    no_known_account_configuration_change: bool
    owner_policy_current: bool


@dataclass(frozen=True, repr=False)
class VerifiedStandingFreeOnlyPolicy:
    policy_sha256: str
    account_binding: str
    source_config_sha256: str
    confirmed_paid_off_at_setup: datetime
    current_checkpoint_head: str
    expires_at: datetime
    monthly_record_ceiling: int
    planned_records: int
    floor: ProviderFloor
    conservative_records: int
    owner_policy_issued_at: datetime
    owner_policy_expires_at: datetime


_FIELDS=frozenset({'version','account_binding','key_updated_at','source_config_sha256','setup_observed_at',
    'setup_provider_records','provider_free_limit','monthly_record_ceiling','max_run_records',
    'paid_off_confirmed_at_setup','exclusive_job_sift_use','stop_on_unknown_usage','issued_at','expires_at'})


def _held():
    raise IndexJournalHeld('standing free-only policy held')


def _utc(value):
    return type(value) is datetime and value.tzinfo is UTC


def _time(value):
    if type(value) is not str:
        _held()
    parsed=datetime.fromisoformat(value)
    if not _utc(parsed) or parsed.isoformat()!=value:
        _held()
    return parsed


def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode('ascii')


def prepare_standing_free_only_policy(setup, *, issued_at, expires_at, authorize):
    """Prepare canonical policy only after independent owner/setup authorization.

    The protected owner must pin the resulting digest and provision any actual
    policy separately. This function cannot install the record or start a run.
    """
    try:
        if (type(setup) is not VerifiedFreeOnlySetup or not _utc(issued_at) or not _utc(expires_at)
                or not _utc(setup.observed_at) or not _utc(setup.key_updated_at)
                or not setup.key_updated_at<=setup.observed_at<=issued_at<expires_at<=issued_at+timedelta(days=30)
                or issued_at-setup.observed_at>timedelta(minutes=30)
                or not _sha(setup.account_binding,64) or not _sha(setup.source_config_sha256,64)
                or type(setup.provider_records) is not int or not 0<=setup.provider_records<=MONTHLY_RECORD_CAP
                or type(setup.provider_free_limit) is not int or setup.provider_free_limit!=FREE_TIER_RECORD_ALLOWANCE
                or any(flag is not True for flag in (setup.paid_off_confirmed,setup.sole_consumer_owner_confirmed,
                    setup.owner_setup_authorized)) or authorize(setup,issued_at,expires_at) is not True):
            _held()
        return _canonical({'version':'jobsift-standing-free-only-v1','account_binding':setup.account_binding,
            'key_updated_at':setup.key_updated_at.isoformat(),'source_config_sha256':setup.source_config_sha256,
            'setup_observed_at':setup.observed_at.isoformat(),'setup_provider_records':setup.provider_records,
            'provider_free_limit':FREE_TIER_RECORD_ALLOWANCE,'monthly_record_ceiling':MONTHLY_RECORD_CAP,
            'max_run_records':MAX_RUN_RECORDS,'paid_off_confirmed_at_setup':True,'exclusive_job_sift_use':True,
            'stop_on_unknown_usage':True,'issued_at':issued_at.isoformat(),'expires_at':expires_at.isoformat()})
    except Exception:  # noqa: BLE001 -- account metadata and policy remain private.
        _held()


def verify_standing_free_only_policy(raw, *, expected_sha256, current, now, account_key, checkpoint_key,
                                     planned_records, runtime_binding=None):
    """Validate only standing cost protection, never a source/egress grant.

    The authenticated quota journal still independently reserves the amount
    before any provider egress. A valid record cannot bypass its hard ceiling,
    current period, bootstrap, replay, unknown-result or pending-charge guards.
    """
    try:
        from job_scout.headcount_standing_runtime_custody import VerifiedStandingRuntimeCustody
        is_custody=type(current) is VerifiedStandingRuntimeCustody
        if is_custody:
            if (runtime_binding is not current.binding or current.run.head!=runtime_binding.runtime_head
                    or not current.observed_at<=now<current.expires_at
                    or current.ledger.admission_authority is not False
                    or runtime_binding.cost_policy_sha256!=expected_sha256):
                _held()
        elif runtime_binding is not None and type(current) is not CurrentFreeOnlyContinuity:
            _held()
        if (type(raw) is not bytes or not 0<len(raw)<=8192 or not _sha(expected_sha256,64)
                or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(),expected_sha256)
                or (not is_custody and type(current) is not CurrentFreeOnlyContinuity) or not _utc(now)
                or not _utc(current.observed_at) or not _utc(current.key_updated_at)
                or not current.observed_at<=now<=current.observed_at+timedelta(minutes=30)
                or current.observed_at.date()!=now.date()
                or type(account_key) is not str or not account_key or type(checkpoint_key) is not bytes
                or len(checkpoint_key)!=32 or type(planned_records) is not int or not 1<=planned_records<=MAX_RUN_RECORDS
                or not _sha(current.checkpoint_head,40) or not _sha(current.account_binding,64)
                or not _sha(current.source_config_sha256,64)
                or (not is_custody and any(flag is not True for flag in (current.exact_account_and_writer,current.no_credential_shadow,
                    current.exclusive_use_authority_current,current.current_period_reconciled,
                    current.all_outstanding_usage_accounted,current.no_known_account_configuration_change,
                    current.owner_policy_current)))):
            _held()
        record=json.loads(raw,object_pairs_hook=_unique)
        if type(record) is not dict or set(record)!=_FIELDS or _canonical(record)!=raw:
            _held()
        fixed={'version':'jobsift-standing-free-only-v1','account_binding':current.account_binding,
            'key_updated_at':current.key_updated_at.isoformat(),'source_config_sha256':current.source_config_sha256,
            'provider_free_limit':FREE_TIER_RECORD_ALLOWANCE,'monthly_record_ceiling':MONTHLY_RECORD_CAP,
            'max_run_records':MAX_RUN_RECORDS,'paid_off_confirmed_at_setup':True,'exclusive_job_sift_use':True,
            'stop_on_unknown_usage':True}
        if any(type(record[k]) is not type(v) or record[k]!=v for k,v in fixed.items()):
            _held()
        issued,expires,setup_at=(_time(record[k]) for k in ('issued_at','expires_at','setup_observed_at'))
        if (not current.key_updated_at<=setup_at<=issued<=current.observed_at<=now<expires<=issued+timedelta(days=30)
                or issued-setup_at>timedelta(minutes=30)
                or not hmac.compare_digest(hmac.new(checkpoint_key,account_key.encode(),hashlib.sha256).hexdigest(),current.account_binding)
                or type(record['setup_provider_records']) is not int or not 0<=record['setup_provider_records']<=MONTHLY_RECORD_CAP):
            _held()
        floor=current.floor
        if (type(floor) is not ProviderFloor or floor.day!=now.date().isoformat() or floor.month!=now.strftime('%Y-%m')
                or type(floor.records) is not int or not 0<=floor.records<=MONTHLY_RECORD_CAP
                or type(floor.requests) is not int or not 0<=floor.requests<DAILY_REQUEST_CAP
                or type(current.conservative_records) is not int or not floor.records<=current.conservative_records
                or current.conservative_records+planned_records>MONTHLY_RECORD_CAP
                or (floor.month==setup_at.strftime('%Y-%m') and floor.records<record['setup_provider_records'])):
            _held()
        return VerifiedStandingFreeOnlyPolicy(expected_sha256,current.account_binding,current.source_config_sha256,
            setup_at,current.checkpoint_head,min(expires,current.observed_at+timedelta(minutes=30),
                now.replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1),
                *([current.expires_at] if is_custody else [])),MONTHLY_RECORD_CAP,planned_records,floor,current.conservative_records,issued,expires)
    except Exception:  # noqa: BLE001 -- fail closed, no private account or policy output.
        _held()
