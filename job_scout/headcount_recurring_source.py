"""Recurring Headcount accounting and compact discovery, shared for all wake modes.

This is the source stage only. A trusted protected caller must verify the
standing account, exact run and isolated App installation before construction;
no credential loader, scheduler setting, database or Sheet writer is supplied.
The twelve ATS adapters consume the resulting leads through the existing shared
verification path; presence in this observation does not imply authorization.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

import httpx

from job_scout.domain.models import RemoteStatus, RuleIntent, SearchBrief, UnknownEligibilityPolicy
from job_scout.headcount_daily_bootstrap import DailyHeadcountBootstrapSession
from job_scout.headcount_first_journal_run import MAX_RECORDS, _request_parameters
from job_scout.headcount_hourly_list_receipt import (
    HeadcountHourlyListEvidence,
    HeadcountStandingFreeOnlyListEvidence,
)
from job_scout.headcount_hourly_session import JournalBoundHeadcountListSession, _direct_client
from job_scout.headcount_recurring_registry import (
    RecurringRegistrySnapshot,
    validate_recurring_registry_snapshot,
)
from job_scout.headcountlabs import (
    LEAD_LIST_FIELDS,
    HeadcountLabsDiscovery,
    HeadcountLabsLead,
    _default_candidate_extractor,
    _prefer_admitted_sibling,
    extract_headcountlabs_lead,
    unwrap_field,
)
from job_scout.index_journal_genesis import _verify_rules
from job_scout.index_recurring_checkpoint import resolve_recurring_predecessor
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_github_hosted import (
    IndexGitHubHostedTransport,
    VerifiedIndexHostedWriter,
)
from job_scout.storage.shared_index_journal import (
    ConfirmedQuotaSettlement,
    IndexJournalHeld,
    IndexQuotaJournal,
    _sha,
)
from job_scout.storage.shared_index_quota import QuotaDenial
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

ATS_PROVIDERS = ('greenhouse','ashby','lever','smartrecruiters','workday','workable',
                 'personio','teamtailor','recruitee','pinpoint','breezy','gem')


@dataclass(frozen=True)
class VerifiedStandingHeadcountScope:
    """Independently verified protected runtime scope; no grant from construction."""
    run: VerifiedRecurringRun
    account_binding: str = field(repr=False)
    expires_at: datetime
    stored_brief_sha256: str = field(repr=False)
    stable_brief_sha256: str = field(repr=False)
    profile_control_sha256: str = field(repr=False)
    managed_revision: int
    region: str
    max_records: int
    exact_installation_verified: bool
    protected_history_verified: bool
    sole_account_consumer_verified: bool
    paid_usage_off_verified: bool
    other_indexes_held: bool
    approved_registry_sha256: str | None = field(default=None, repr=False)
    registry_snapshot: RecurringRegistrySnapshot | None = field(default=None, repr=False)
    registry_issued_at: datetime | None = field(default=None, repr=False)
    standing_policy_sha256: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class VerifiedStandingSourceOnlyScope:
    """Independent source authority, never a managed delivery grant."""
    run: VerifiedRecurringRun
    account_binding: str = field(repr=False)
    expires_at: datetime
    stored_brief_sha256: str = field(repr=False)
    stable_brief_sha256: str = field(repr=False)
    source_config_sha256: str = field(repr=False)
    source_revision: int
    recipient_sha256: str = field(repr=False)
    region: str
    max_records: int
    exact_installation_verified: bool
    protected_history_verified: bool
    sole_account_consumer_verified: bool
    paid_usage_off_verified: bool
    other_indexes_held: bool
    approved_registry_sha256: str = field(repr=False)
    registry_snapshot: RecurringRegistrySnapshot = field(repr=False)
    registry_issued_at: datetime
    standing_policy_sha256: str = field(repr=False)
    free_only_cost_policy: object | None = field(default=None,repr=False)
    runtime_custody: object | None = field(default=None,repr=False)


class _VerificationClaim:
    """The in-memory page is never reusable; durable source replay is held separately."""

    def __init__(self):
        self.lock = Lock()
        self.used = False

    def take(self):
        with self.lock:
            if self.used:
                raise IndexJournalHeld('recurring verification held')
            self.used = True


@dataclass(frozen=True)
class RecurringDiscoveryPage:
    original_hour: datetime
    leads: tuple[HeadcountLabsLead, ...] = field(repr=False)
    present: tuple[tuple[str,int], ...]
    selected: tuple[tuple[str,int], ...]
    result: str = 'complete_list_observation'
    native_candidates: tuple[tuple[str,int], ...] = ()
    _scope: VerifiedStandingHeadcountScope | VerifiedStandingSourceOnlyScope | None = field(default=None, repr=False, compare=False)
    _claim: _VerificationClaim = field(default_factory=_VerificationClaim, repr=False, compare=False)
    _settlement: ConfirmedQuotaSettlement | None = field(default=None,repr=False,compare=False)


def _coverage(page, leads):
    # Fixed keys; no provider ID, board, title, employer or link in aggregate.
    present = dict.fromkeys(ATS_PROVIDERS,0)
    selected = dict.fromkeys(ATS_PROVIDERS,0)
    native = dict.fromkeys(ATS_PROVIDERS,0)
    for record in page:
        sources={p.get('source') for p in record['postings'] if isinstance(p.get('source'),str)}
        for provider in sources.intersection(present):
            present[provider]+=1
    # These optional adapters deliberately preserve exact native coordinates
    # under the unsupported_source marker, rather than admitting a board.
    # Count them separately; neither presence nor exact coordinates authorize
    # an employer request or represent verified/deliverable inventory.
    optional = {'personio','teamtailor','recruitee','pinpoint','breezy','gem'}
    for lead in leads:
        if not lead.rejection_reason and lead.source_platform in selected:
            selected[lead.source_platform]+=1
        elif (lead.source_platform in optional and lead.rejection_reason == 'unsupported_source'
                and lead.ats_candidate is None and lead.private_review_url and lead.provider_posting_id):
            native[lead.source_platform]+=1
    return tuple(present.items()),tuple(selected.items()),tuple(native.items())


def _writer(client,token,run,pin,operation,now,deadline,clock):
    until=min(now+timedelta(minutes=5),deadline,run.original_hour+timedelta(hours=1))
    if not now<until:
        raise IndexJournalHeld('recurring source held')
    proof=VerifiedIndexHostedWriter(pin,operation,run.run_id,run.head,hashlib.sha256(token.encode()).hexdigest(),
        client._transport,now,until,True,True,True)
    return IndexGitHubHostedTransport(proof=proof,token=token,client=client,clock=clock)


def source_only_local_environment():
    """Reject ambient remote storage or delivery settings before charging a source."""
    return (os.environ.get("JOBSIFT_PERSISTENCE_BACKEND", "sqlite") == "sqlite"
            and not any(os.environ.get(name) for name in (
                "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "NEON_DATABASE_URL", "DATABASE_URL",
                "GOOGLE_SERVICE_ACCOUNT_JSON", "JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON",
                "JOBSIFT_EUROPE_SHEET_REGISTRATION_JSON", "JOBSIFT_SHEET_ID", "JOBSIFT_SHEET_TAB",
            )))


def produce_recurring_page(scope, *, journal_client, installation_token, provider_client, account_key,
                           checkpoint_key, brief, clock):
    """One shared-hour charged compact list, daily analytics only when newly due.

    No read of Neon, no Google API, no employer request here. Any unknown
    settlement or stale scope holds; a replay returns no second list.
    """
    try:
        now=clock()
        from job_scout.headcount_standing_free_only_policy import VerifiedStandingFreeOnlyPolicy
        from job_scout.headcountlabs import MONTHLY_RECORD_CAP

        cost = scope.free_only_cost_policy if type(scope) is VerifiedStandingSourceOnlyScope else None
        if cost is None:
            paid_guard = scope.paid_usage_off_verified is True
        else:
            paid_guard = (type(cost) is VerifiedStandingFreeOnlyPolicy and scope.paid_usage_off_verified is False
                and cost.account_binding==scope.account_binding and cost.source_config_sha256==scope.source_config_sha256
                and cost.monthly_record_ceiling==MONTHLY_RECORD_CAP and type(cost.planned_records) is int
                and cost.planned_records==MAX_RECORDS and type(cost.expires_at) is datetime
                and cost.expires_at.tzinfo is UTC and scope.expires_at<=cost.expires_at
                and _sha(cost.current_checkpoint_head,40) and _sha(cost.policy_sha256,64))
        from job_scout.headcount_standing_runtime_custody import VerifiedStandingRuntimeCustody
        custody=scope.runtime_custody if type(scope) is VerifiedStandingSourceOnlyScope else None
        custody_valid=(type(custody) is VerifiedStandingRuntimeCustody and custody.run is scope.run
                       and custody.account_binding==scope.account_binding and custody.source_config_sha256==scope.source_config_sha256
                       and custody.writer_token_sha256==hashlib.sha256(installation_token.encode()).hexdigest()
                       and custody.observed_at<=now<custody.expires_at and custody.checkpoint_head==cost.current_checkpoint_head)
        if (type(scope) not in (VerifiedStandingHeadcountScope, VerifiedStandingSourceOnlyScope)
                or type(scope.run) is not VerifiedRecurringRun
                or type(now) is not datetime or now.tzinfo is not UTC or type(scope.expires_at) is not datetime
                or scope.expires_at.tzinfo is not UTC or not scope.run.original_hour<=scope.run.verified_at<=now<scope.expires_at
                or now>=scope.run.original_hour+timedelta(hours=1) or type(brief) is not SearchBrief
                or not _sha(scope.stored_brief_sha256,64) or not _sha(scope.stable_brief_sha256,64)
                or (type(scope) is VerifiedStandingHeadcountScope and (
                    not _sha(scope.profile_control_sha256,64) or type(scope.managed_revision) is not int
                    or scope.managed_revision<1))
                or (type(scope) is VerifiedStandingSourceOnlyScope and (
                    not _sha(scope.source_config_sha256,64) or not _sha(scope.recipient_sha256,64)
                    or type(scope.source_revision) is not int or scope.source_revision<1
                    or not _sha(scope.standing_policy_sha256,64) or not source_only_local_environment()))
                or scope.region!='us' or type(scope.max_records) is not int or scope.max_records!=MAX_RECORDS
                or provisioning_payload_sha256(brief.model_dump(mode='json'))!=scope.stored_brief_sha256
                or _stable_brief_fingerprint(brief)!=scope.stable_brief_sha256
                or brief.target_market.intent is not RuleIntent.MUST or brief.target_market.countries!={'United States'}
                or brief.target_market.unknown_policy is UnknownEligibilityPolicy.ALLOW
                or brief.work_mode.intent is not RuleIntent.MUST or brief.work_mode.modes!={RemoteStatus.REMOTE}
                or brief.work_mode.unknown_policy is UnknownEligibilityPolicy.ALLOW
                or brief.posting_freshness.max_age_hours!=72
                or brief.posting_freshness.unknown_policy is not UnknownEligibilityPolicy.REJECT
                or any(value is not True for value in (scope.exact_installation_verified,scope.protected_history_verified,
                    scope.other_indexes_held)) or (scope.sole_account_consumer_verified is not True and not custody_valid) or not paid_guard
                or type(checkpoint_key) is not bytes or len(checkpoint_key)!=32 or type(account_key) is not str
                or not account_key or ',' in account_key or any(ch.isspace() for ch in account_key)
                or not _sha(scope.account_binding,64) or not hmac.compare_digest(
                    hmac.new(checkpoint_key,account_key.encode(),hashlib.sha256).hexdigest(), scope.account_binding)
                or not _direct_client(journal_client,journal_client._transport)
                or not _direct_client(provider_client,provider_client._transport)):
            raise IndexJournalHeld('recurring source held')
        snapshot=validate_recurring_registry_snapshot(scope.registry_snapshot,
            expected_registry_sha256=scope.approved_registry_sha256,now=now,issued_at=scope.registry_issued_at)
        if scope.expires_at>snapshot.observed_at+timedelta(minutes=30):
            raise IndexJournalHeld('recurring source held')
        run=scope.run
        deadline=min(scope.expires_at,run.original_hour+timedelta(hours=1))
        plan=SlotQuotaPlan(run.original_hour,(PlannedQuotaAttempt('headcountlabs',MAX_RECORDS),))
        v3_admission=None
        if scope.standing_policy_sha256 is not None:
            from job_scout.storage.shared_index_v3_slot_checkpoint import (
                V3SlotAdmission,
                v3_plan_digest,
            )
            from job_scout.storage.shared_quota_v2_preview import ProposedSource
            if not _sha(scope.standing_policy_sha256,64):
                raise IndexJournalHeld('recurring source held')
            v3_admission=V3SlotAdmission(run.original_hour,v3_plan_digest(plan),
                ((ProposedSource.HEADCOUNT,scope.standing_policy_sha256),),run.verified_at,deadline)
        def writer(pin,operation):
            _verify_rules(journal_client,installation_token)
            return _writer(journal_client,installation_token,run,pin,operation,clock(),deadline,clock)
        pin=resolve_recurring_predecessor(journal_client,installation_token,checkpoint_key,
            standing_writer_scope_verified=True,protected_history_continuity_verified=True,clock=clock)
        if cost is not None:
            # A standing cost witness refers to the authenticated ready
            # current-day predecessor. Never bootstrap or rebase it silently.
            if pin.head!=cost.current_checkpoint_head:
                raise IndexJournalHeld('recurring source held')
        else:
            bootstrap_writer=writer(pin,'bootstrap_charge')
            bootstrap=IndexQuotaJournal(bootstrap_writer).continuity_bootstrap_charge(pin,key=checkpoint_key,now=clock(),
                standing_account_scope_verified=True,v3_admission=v3_admission)
            if bootstrap.reservations:
                charged=bootstrap_writer.confirmed_successor_pin()
                settled=[]
                def bootstrap_settle(*,permit,actual_records,floor):
                    transport=writer(charged,'bootstrap_settle')
                    result=IndexQuotaJournal(transport).bootstrap_settle(charged,permit,key=checkpoint_key,
                        actual_records=actual_records,now=clock(),floor=floor,v3_admission=v3_admission)
                    if result.settled_count==1 and result.held_count==0:
                        settled.append(transport.confirmed_successor_pin())
                    return result
                DailyHeadcountBootstrapSession(charge=bootstrap,account_key_sha256=hashlib.sha256(account_key.encode()).hexdigest(),
                    original_hour=run.original_hour,verified_at=run.verified_at,deadline=deadline,
                    standing_account_scope_verified=True,client=provider_client,clock=clock,
                    settle_confirmed=bootstrap_settle).observe_and_settle(account_key)
                if len(settled)!=1:
                    raise IndexJournalHeld('recurring source held')
                pin=settled[0]
            elif bootstrap.denial is not QuotaDenial.REPLAY_OR_ORDER or bootstrap.checkpoint_head!=pin.head:
                # An unresolved bootstrap or unrelated denial must not reach list.
                raise IndexJournalHeld('recurring source held')
        if clock()>=deadline:
            raise IndexJournalHeld('recurring source held')
        params=_request_parameters(brief,clock(),continuation=True)
        charge_writer=writer(pin,'charge')
        charge,floor=IndexQuotaJournal(charge_writer).charge_recurring_headcount(pin,plan,key=checkpoint_key,now=clock(),
            standing_account_scope_verified=True,v3_admission=v3_admission,
            **({"standing_free_only_policy":cost} if cost is not None else {}))
        if charge.denial is not None or len(charge.reservations)!=1:
            raise IndexJournalHeld('recurring source held')
        charged=charge_writer.confirmed_successor_pin()
        settled_receipts=[]
        def settle_confirmed(*,permit,actual_records,floor):
            transport=writer(charged,'settle')
            result=IndexQuotaJournal(transport).settle(charged,((permit,actual_records),),key=checkpoint_key,now=clock(),floor=floor,v3_admission=v3_admission)
            if (type(result) is ConfirmedQuotaSettlement and result.settled_count==1 and result.held_count==0
                    and result.admission_authority is False
                    and transport.confirmed_successor_pin().head==result.checkpoint_head):
                settled_receipts.append(result)
            return result
        evidence_type=HeadcountStandingFreeOnlyListEvidence if cost is not None else HeadcountHourlyListEvidence
        evidence=evidence_type(plan,charge,httpx.URL('https://api.headcountlabs.com/v1/jobs',params=params),
            hashlib.sha256(account_key.encode()).hexdigest(),floor,run.verified_at,True,True,cost is None,
            **({"free_only_cost_policy":cost} if cost is not None else {}))
        with TemporaryDirectory(prefix='jobsift-recurring-source-') as tmp:
            store=SourceDiscoveryStore(SQLiteRepository(Path(tmp)/'source.sqlite3'))
            session=JournalBoundHeadcountListSession(evidence=evidence,store=store,client=provider_client,clock=clock,
                settle_confirmed=settle_confirmed,send_deadline=deadline)
            discovery=HeadcountLabsDiscovery(provider_client,store,api_key=account_key,enabled=True,us_brief=brief,
                max_records_per_run=MAX_RECORDS,max_requests_per_run=1,delay_seconds=0,shared_index_session=session)
            body,_=discovery._request_json('/v1/jobs',params=params,now=clock(),expect_records=True,known_used=floor.records)
            page=body['data']
            if session._phase!='complete' or len(settled_receipts)!=1 or len(page)>MAX_RECORDS or not all(
                    type(record) is dict and set(LEAD_LIST_FIELDS)<=record.keys()
                    and isinstance(record['currentness'],str) and type(record['stale']) is bool
                    and isinstance(record['job_id'],str) and bool(record['job_id'])
                    and isinstance(unwrap_field(record['locations']),list) and isinstance(record['postings'],list)
                    and all(isinstance(posting,dict) for posting in record['postings']) for record in page):
                raise IndexJournalHeld('recurring source held')
            admitted=set(snapshot.approved_companies())
            leads=tuple(_prefer_admitted_sibling(
                record, extract_headcountlabs_lead(record,region='us',allowed_countries={'US'},brief=brief),
                region='us',allowed_countries={'US'},brief=brief,
                candidate_extractor=_default_candidate_extractor,admitted=admitted,
            ) for record in page)
            present, selected, native = _coverage(page,leads)
            return RecurringDiscoveryPage(run.original_hour,leads,present,selected,native_candidates=native,_scope=scope,
                _settlement=settled_receipts[0])
    except Exception:  # noqa: BLE001 -- money and private provider data remain held on unknown outcomes.
        raise IndexJournalHeld('recurring source held') from None
