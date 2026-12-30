"""Actual dedicated runtime custody and current authenticated quota evidence.

An owner covenant is not a fresh claim about external account activity or
secret-shadow metadata. The same *effective* account key, current runtime
identity, original setup, scoped writer and ready-day ledger are verified.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from job_scout.headcount_standing_runtime_binding import VerifiedStandingRuntimeBinding
from job_scout.index_journal_genesis import _api, _require, _verify_rules
from job_scout.index_recurring_checkpoint import resolve_recurring_predecessor
from job_scout.index_recurring_run_scope import REPOSITORY, VerifiedRecurringRun
from job_scout.storage.shared_index_github_fixture import APP_ID
from job_scout.storage.shared_index_journal import (
    IndexJournalHeld,
    VerifiedFreeOnlyLedgerObservation,
    VerifiedPriorDayLedgerObservation,
    _sha,
)

RUNTIME_NAME='jobsift-standing-source-runtime'
RUNTIME_ID=32448480455
JOB_NAME='standing_source'


@dataclass(frozen=True,repr=False)
class VerifiedRuntimeEnvironment:
    run: VerifiedRecurringRun
    environment_id: int
    observed_at: datetime
    receipt_sha256: str = field(repr=False)
    protection_sha256: str = field(repr=False)


@dataclass(frozen=True,repr=False)
class VerifiedStandingRuntimeCustody:
    """Current evidence plus the separately protected owner covenant."""
    run: VerifiedRecurringRun
    binding: VerifiedStandingRuntimeBinding
    environment: VerifiedRuntimeEnvironment
    account_binding: str = field(repr=False)
    key_updated_at: datetime  # historical setup key timestamp; not a current metadata claim
    source_config_sha256: str = field(repr=False)
    ledger: VerifiedFreeOnlyLedgerObservation = field(repr=False)
    observed_at: datetime
    expires_at: datetime
    writer_token_sha256: str = field(repr=False)

    @property
    def environment_id(self): return self.environment.environment_id

    @property
    def checkpoint_head(self): return self.ledger.checkpoint_head

    @property
    def floor(self): return self.ledger.floor

    @property
    def conservative_records(self): return self.ledger.conservative_records


def verify_runtime_environment(client, token, env, *, run, receipt_sha256, clock):
    """Exact current job and actual main-only environment metadata, fail closed."""
    try:
        at=clock()
        _require(type(run) is VerifiedRecurringRun and type(at) is datetime and at.tzinfo is UTC
                 and run.original_hour<=run.verified_at<=at<run.original_hour+timedelta(hours=1)
                 and env.get('GITHUB_JOB')==JOB_NAME and env.get('JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED')=='true'
                 and _sha(receipt_sha256,64)
                 and env.get('JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA')==receipt_sha256)
        metadata_sha=read_runtime_environment_metadata(client,token)
        jobs=_api(client,token,'GET',f'/repos/{REPOSITORY}/actions/runs/{run.run_id}/jobs?filter=latest',require_uncached=True)
        rows=jobs.get('jobs')
        _require(type(rows) is list and len(rows)==jobs.get('total_count') and len(rows)<=32)
        target=[j for j in rows if j.get('name')==JOB_NAME]
        _require(len(target)==1 and target[0].get('status')=='in_progress' and target[0].get('run_id')==run.run_id
                 and target[0].get('head_sha')==run.head and target[0].get('run_attempt')==1)
        ended=clock(); _require(at<=ended<run.original_hour+timedelta(hours=1))
        return VerifiedRuntimeEnvironment(run,RUNTIME_ID,ended,receipt_sha256,metadata_sha)
    except Exception:  # noqa: BLE001 -- no metadata or private inputs in logs.
        raise IndexJournalHeld('standing runtime custody held') from None


def _metadata_digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()


def _timestamp(value):
    _require(type(value) is str)
    at=datetime.fromisoformat(value)
    _require(at.tzinfo is UTC)
    return at.isoformat()


def read_runtime_environment_metadata(client,token):
    """Read current public protection facts and immutable version stamp.

    Some REST versions do not expose administrator bypass or branch-policy
    type. The owner separately verifies those settings once and covenants to
    maintain them; compare actual change timestamps/rule IDs and hold on any
    visible contradiction, never assert fresh hidden metadata.
    """
    actual=_api(client,token,'GET',f'/repos/{REPOSITORY}/environments/{RUNTIME_NAME}',require_uncached=True)
    rules=actual.get('protection_rules')
    _require(actual.get('id')==RUNTIME_ID and actual.get('name')==RUNTIME_NAME
             and type(rules) is list and len(rules)<=1
             and all(r.get('type')=='branch_policy' and type(r.get('id')) is int and r['id']>0 for r in rules)
             and actual.get('can_admins_bypass',False) is False
             and actual.get('deployment_branch_policy')=={'protected_branches':False,'custom_branch_policies':True})
    policies=_api(client,token,'GET',f'/repos/{REPOSITORY}/environments/{RUNTIME_NAME}/deployment-branch-policies',
                  require_uncached=True)
    branches=policies.get('branch_policies')
    _require(policies.get('total_count')==1 and type(branches) is list and len(branches)==1
             and type(branches[0].get('id')) is int and branches[0]['id']>0
             and branches[0].get('name')=='main' and branches[0].get('type','branch')=='branch')
    return _metadata_digest({'environment_id':RUNTIME_ID,'updated_at':_timestamp(actual['updated_at']),
        'rules':[(r['id'],r['type']) for r in rules],'branch_policy_id':branches[0]['id'],'branch_name':'main'})


def _exact_writer_rules(client,token):
    """Live rule types/active IDs/change timestamps; hidden ACL stays owner-pinned."""
    _verify_rules(client,token,require_uncached=True)
    from job_scout.storage.shared_index_journal import JOURNAL_REF, REPOSITORY_NAME
    result=[]
    for rule_id,expected_rules,expected_bypass in (
            (30622569,{'deletion','non_fast_forward','required_linear_history'},[]),
            (30622677,{'update'},[{'actor_id':int(APP_ID),'actor_type':'Integration','bypass_mode':'always'}])):
        data=_api(client,token,'GET',f'/repos/{REPOSITORY_NAME}/rulesets/{rule_id}',require_uncached=True)
        _require(data.get('id')==rule_id and data.get('target')=='branch' and data.get('enforcement')=='active'
                 and ('bypass_actors' not in data or data['bypass_actors']==expected_bypass)
                 and data.get('conditions')=={'ref_name':{'include':[JOURNAL_REF],'exclude':[]}}
                 and type(data.get('rules')) is list and {r.get('type') for r in data['rules']}==expected_rules
                 and len(data['rules'])==len(expected_rules))
        result.append({'id':rule_id,'rules':sorted(expected_rules),'ref':JOURNAL_REF,
                       'updated_at':_timestamp(data['updated_at'])})
    return _metadata_digest(result)


def establish_current_custody(*, run,binding,environment,source_policy,account_key,checkpoint_key,writer_client,
                              writer_token,clock,authorize,provider_client=None):
    """Read actual authenticated ready-day ledger after exact current custody.

    The original owner binding and current protected runtime pin are the
    standing commitment. No per-run assertions of outside activity or billing
    freshness are created; unknown ledger day/pending charges still hold.
    """
    try:
        now=clock()
        _require(type(binding) is VerifiedStandingRuntimeBinding and type(environment) is VerifiedRuntimeEnvironment
                 and environment.run is run and binding.runtime_head==run.head
                 and binding.runtime_environment_id==environment.environment_id==RUNTIME_ID
                 and binding.runtime_environment_sha256==environment.protection_sha256
                 and type(now) is datetime and now.tzinfo is UTC
                 and binding.issued_at<=environment.observed_at<=now<binding.expires_at
                 and now-environment.observed_at<=timedelta(minutes=5)
                 and type(account_key) is str and bool(account_key) and type(checkpoint_key) is bytes and len(checkpoint_key)==32
                 and type(source_policy) is dict and source_policy.get('approved_head')==binding.setup_head
                 and _sha(source_policy.get('account_binding'),64) and _sha(source_policy.get('source_config_sha256'),64)
                 and hmac.compare_digest(hmac.new(checkpoint_key,account_key.encode(),hashlib.sha256).hexdigest(),
                                         source_policy['account_binding'])
                 and authorize(run,binding,environment) is True)
        updated=datetime.fromisoformat(source_policy['key_updated_at'])
        _require(updated.tzinfo is UTC and updated.isoformat()==source_policy['key_updated_at'])
        _require(_exact_writer_rules(writer_client,writer_token)==binding.journal_rules_sha256)
        pin,ledger=resolve_recurring_predecessor(writer_client,writer_token,checkpoint_key,
            standing_writer_scope_verified=True,protected_history_continuity_verified=True,clock=clock,read_ready_or_prior_day=True)
        if type(ledger) is VerifiedPriorDayLedgerObservation:
            _require(provider_client is not None and authorize(run,binding,environment) is True)
            ledger=refresh_standing_day(run=run,binding=binding,environment=environment,pin=pin,prior=ledger,
                account_key=account_key,checkpoint_key=checkpoint_key,writer_client=writer_client,writer_token=writer_token,
                provider_client=provider_client,clock=clock,authorize=authorize)
        at=clock()
        _require(type(ledger) is VerifiedFreeOnlyLedgerObservation and now<=ledger.observed_at<=at<min(binding.expires_at,run.original_hour+timedelta(hours=1))
                 and authorize(run,binding,environment) is True)
        return VerifiedStandingRuntimeCustody(run,binding,environment,source_policy['account_binding'],updated,
            source_policy['source_config_sha256'],ledger,at,min(binding.expires_at,run.original_hour+timedelta(hours=1),
            environment.observed_at+timedelta(minutes=30)),hashlib.sha256(writer_token.encode()).hexdigest())
    except Exception:  # noqa: BLE001 -- current source and account held without details.
        raise IndexJournalHeld('standing runtime custody held') from None


def refresh_standing_day(*,run,binding,environment,pin,prior,account_key,checkpoint_key,writer_client,
                         writer_token,provider_client,clock,authorize):
    """Exactly one zero-record usage observation after authenticated prior-day proof.

    The custody grant, exact current source policy and actual journal reserve it
    before egress. A new month cannot use this path; the original explicit
    January rollover still holds. Unknown or pending prior state never reaches it.
    """
    from job_scout.headcount_daily_bootstrap import DailyHeadcountBootstrapSession
    from job_scout.headcount_hourly_session import _direct_client
    from job_scout.headcount_recurring_source import MAX_RECORDS, _writer
    from job_scout.storage.shared_index_journal import IndexQuotaJournal
    from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan
    from job_scout.storage.shared_index_v3_slot_checkpoint import V3SlotAdmission, v3_plan_digest
    from job_scout.storage.shared_quota_v2_preview import ProposedSource
    now=clock(); deadline=min(binding.expires_at,environment.observed_at+timedelta(minutes=30),
                              run.original_hour+timedelta(hours=1))
    _require(type(prior) is VerifiedPriorDayLedgerObservation and prior.admission_authority is False
             and prior.checkpoint_head==pin.head and prior.month==now.strftime('%Y-%m')
             and prior.day<now.date().isoformat() and prior.observed_at<=now<deadline
             and binding.daily_usage_check=='one-zero-record-per-utc-day-same-month'
             and authorize(run,binding,environment) is True and provider_client is not writer_client
             and _direct_client(provider_client,provider_client._transport))
    plan=SlotQuotaPlan(run.original_hour,(PlannedQuotaAttempt('headcountlabs',MAX_RECORDS),))
    admission=V3SlotAdmission(run.original_hour,v3_plan_digest(plan),
        ((ProposedSource.HEADCOUNT,binding.source_policy_sha256),),run.verified_at,deadline)

    def writer(current,operation):
        _require(clock()<deadline and authorize(run,binding,environment) is True
                 and _exact_writer_rules(writer_client,writer_token)==binding.journal_rules_sha256)
        return _writer(writer_client,writer_token,run,current,operation,clock(),deadline,clock)

    transport=writer(pin,'bootstrap_charge')
    charge=IndexQuotaJournal(transport).continuity_bootstrap_charge(pin,key=checkpoint_key,now=clock(),
        standing_account_scope_verified=True,v3_admission=admission)
    _require(charge.denial is None and len(charge.reservations)==1)
    charged=transport.confirmed_successor_pin(); settled=[]

    def settle(*,permit,actual_records,floor):
        successor=writer(charged,'bootstrap_settle')
        result=IndexQuotaJournal(successor).bootstrap_settle(charged,permit,key=checkpoint_key,
            actual_records=actual_records,now=clock(),floor=floor,v3_admission=admission)
        if result.settled_count==1 and result.held_count==0 and result.admission_authority is False:
            settled.append(successor.confirmed_successor_pin())
        return result

    _require(authorize(run,binding,environment) is True)
    DailyHeadcountBootstrapSession(charge=charge,account_key_sha256=hashlib.sha256(account_key.encode()).hexdigest(),
        original_hour=run.original_hour,verified_at=run.verified_at,deadline=deadline,standing_account_scope_verified=True,
        client=provider_client,clock=clock,settle_confirmed=settle).observe_and_settle(account_key)
    _require(len(settled)==1 and authorize(run,binding,environment) is True)
    new_pin,ready=resolve_recurring_predecessor(writer_client,writer_token,checkpoint_key,
        standing_writer_scope_verified=True,protected_history_continuity_verified=True,clock=clock,read_ready_floor=True)
    _require(new_pin==settled[0] and type(ready) is VerifiedFreeOnlyLedgerObservation and ready.checkpoint_head==new_pin.head)
    return ready
