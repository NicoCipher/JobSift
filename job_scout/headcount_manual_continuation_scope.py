"""Exact separately authorized manual Headcount continuation, never standing authority."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from job_scout.headcount_hourly_runtime_scope import (
    BASELINE_AT,
    BASELINE_HEAD,
    BASELINE_RUN_ID,
    FIRST_PIN,
    KEY_UPDATE_MINUTE,
    OWNER_ID,
    REPOSITORY,
    REPOSITORY_ID,
    RUNTIME_ENVIRONMENT_ID,
    WORKFLOW,
    _continuity_time,
)
from job_scout.index_journal_genesis import _api, _object, _require, _sha
from job_scout.publication_grant_policy import _unique
from job_scout.storage.shared_index_journal import IndexCheckpointPin

_PREFIX = 'JOBSIFT_INDEX_HCL_CONTINUATION'


@dataclass(frozen=True)
class VerifiedManualContinuationRun:
    run_id: int
    head: str
    original_hour: datetime
    verified_at: datetime
    predecessor: IndexCheckpointPin


@dataclass(frozen=True, repr=False)
class VerifiedManagedContinuationScope:
    run: VerifiedManualContinuationRun
    stored_sha256: str
    stable_sha256: str
    profile_control_sha256: str
    managed_revision: int
    deadline: datetime
    attestation_sha256: str = field(repr=False)


def verify_manual_owner_run(client, env, *, now):
    """Check the actual main-branch run and personal protected approval."""
    head, run = env.get('GITHUB_SHA',''), env.get('GITHUB_RUN_ID','')
    _require(type(now) is datetime and now.tzinfo is UTC
             and env.get('GITHUB_ACTIONS')=='true' and env.get('GITHUB_EVENT_NAME')=='workflow_dispatch'
             and env.get('GITHUB_REPOSITORY')==REPOSITORY and env.get('GITHUB_REPOSITORY_ID')==REPOSITORY_ID
             and env.get('GITHUB_REPOSITORY_OWNER_ID')==OWNER_ID and env.get('GITHUB_ACTOR_ID')==OWNER_ID
             and env.get('GITHUB_ACTOR')==env.get('GITHUB_TRIGGERING_ACTOR')=='NicoCipher'
             and env.get('GITHUB_REF')=='refs/heads/main' and env.get('GITHUB_RUN_ATTEMPT')=='1'
             and env.get('GITHUB_WORKFLOW_REF')==f'{REPOSITORY}/{WORKFLOW}@refs/heads/main'
             and _sha(head,40) and head==env.get('GITHUB_WORKFLOW_SHA')
             and run.isascii() and run.isdecimal() and 1<=len(run)<=19 and not run.startswith('0'))
    token=env.get('GITHUB_TOKEN','')
    record=_api(client,token,'GET',f'/repos/{REPOSITORY}/actions/runs/{run}')
    _require(type(record.get('id')) is int and str(record['id'])==run and record.get('run_attempt')==1
             and record.get('event')=='workflow_dispatch' and record.get('head_branch')=='main'
             and record.get('head_sha')==head and record.get('path')==WORKFLOW and record.get('status')=='in_progress'
             and _object(record.get('repository')).get('id')==int(REPOSITORY_ID)
             and _object(record.get('head_repository')).get('id')==int(REPOSITORY_ID)
             and _object(record.get('actor')).get('id')==int(OWNER_ID)
             and _object(record.get('triggering_actor')).get('id')==int(OWNER_ID))
    created=datetime.fromisoformat(record['created_at'])
    _require(created.tzinfo is UTC and created<=now)
    original=created.replace(minute=0,second=0,microsecond=0)
    _require(original<=now<original+timedelta(hours=1) and original.date()==now.date())
    ref=_api(client,token,'GET',f'/repos/{REPOSITORY}/git/ref/heads/main')
    _require(ref.get('ref')=='refs/heads/main' and _object(ref.get('object')).get('sha')==head)
    # Owner approval on the exact existing isolated environment is mandatory;
    # never infer approval from dispatch or a caller's environment variables.
    approvals=_api(client,token,'GET',f'/repos/{REPOSITORY}/actions/runs/{run}/approvals',array=True)
    _require(type(approvals) is list and len(approvals)==1)
    approval=_object(approvals[0]); environments=approval.get('environments')
    _require(approval.get('state')=='approved' and _object(approval.get('user')).get('id')==int(OWNER_ID)
             and type(environments) is list and len(environments)==1
             and _object(environments[0]).get('id')==RUNTIME_ENVIRONMENT_ID
             and _object(environments[0]).get('name')=='jobsift-index-journal-genesis-dec27')
    return int(run),head,original,created


def verify_manual_continuation_run(client, env, *, now):
    """Only the original protected manual mode and exact independently pinned successor."""
    head, run = env.get('GITHUB_SHA',''), env.get('GITHUB_RUN_ID','')
    pin = IndexCheckpointPin(env.get(_PREFIX+'_PIN_HEAD',''), env.get(_PREFIX+'_PIN_PARENT',''),
                             env.get(_PREFIX+'_PIN_DIGEST',''))
    _require(env.get(_PREFIX+'_MODE')=='true' and env.get('JOBSIFT_INDEX_HCL_FIRST_MODE')!='true'
             and env.get('JOBSIFT_INDEX_HCL_SELF_SERVICE_MODE')!='true'
             and head==env.get(_PREFIX+'_HEAD') and run==env.get(_PREFIX+'_RUN_ID')
             and _sha(pin.head,40) and _sha(pin.parent,40) and _sha(pin.ciphertext_sha256,64)
             and pin.head not in (FIRST_PIN.head,FIRST_PIN.parent,pin.parent))
    run_id,head,original,_created=verify_manual_owner_run(client,env,now=now)
    return VerifiedManualContinuationRun(run_id,head,original,now,pin)


def verify_manual_continuity(env, run, *, stored, stable, profile, now):
    """One-run freshly owner-attested continuity, not provider identity or standing permission."""
    raw=env.get(_PREFIX+'_CONTINUITY','')
    digest=env.get(_PREFIX+'_CONTINUITY_SHA','')
    _require(type(run) is VerifiedManualContinuationRun and type(raw) is str and 0<len(raw.encode())<=8192
             and _sha(digest,64) and hashlib.sha256(raw.encode()).hexdigest()==digest)
    data=json.loads(raw,object_pairs_hook=_unique)
    _require(type(data) is dict and json.dumps(data,sort_keys=True,separators=(',',':'),ensure_ascii=True)==raw)
    revision=env.get(_PREFIX+'_MANAGED_REVISION','')
    _require(type(revision) is str and revision.isascii() and revision.isdecimal() and 1<=len(revision)<=9
             and not revision.startswith('0') and all(_sha(x,64) for x in (stored,stable,profile)))
    expected={'mode':'owner-attested-manual-continuation-v1','repository_id':int(REPOSITORY_ID),'run_id':run.run_id,
        'run_head':run.head,'run_attempt':1,'ref':'refs/heads/main','pin_head':run.predecessor.head,
        'pin_parent':run.predecessor.parent,'pin_digest':run.predecessor.ciphertext_sha256,
        'baseline_run_id':BASELINE_RUN_ID,'baseline_head':BASELINE_HEAD,'baseline_at':BASELINE_AT.isoformat(),
        'runtime_environment_id':RUNTIME_ENVIRONMENT_ID,'secret_name':'HEADCOUNTLABS_API_KEY',
        'no_credential_shadow':True,'sole_account_consumer_confirmed':True,'no_intervening_source_run':True,
        'other_sources_held':True,'owner_paid_usage_off_confirmed':True,'owner_profile_unchanged_confirmed':True,
        'stored_sha256':stored,'stable_sha256':stable,'profile_control_sha256':profile,'managed_revision':int(revision)}
    times={'key_updated_at','metadata_checked_at','paid_off_checked_at','profile_checked_at'}
    _require(set(data)==set(expected)|times and all(type(data[k]) is type(v) and data[k]==v for k,v in expected.items()))
    key,metadata,paid,profile_at=(_continuity_time(data[x]) for x in ('key_updated_at','metadata_checked_at',
                                                                    'paid_off_checked_at','profile_checked_at'))
    _require(key.replace(second=0,microsecond=0)==KEY_UPDATE_MINUTE and key<BASELINE_AT
             and type(now) is datetime and now.tzinfo is UTC and run.original_hour<=run.verified_at<=now
             and all(BASELINE_AT<=at<=now and now-at<=timedelta(minutes=30) for at in (metadata,paid,profile_at)))
    deadline=min(run.original_hour+timedelta(hours=1),metadata+timedelta(minutes=30),paid+timedelta(minutes=30),
                 profile_at+timedelta(minutes=30))
    _require(now<deadline)
    return VerifiedManagedContinuationScope(run,stored,stable,profile,int(revision),deadline,digest)
