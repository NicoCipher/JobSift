"""Exact standing environment/credential/ledger evidence, no live source."""
import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from job_scout import headcount_standing_runtime_custody as custody
from job_scout.headcount_standing_runtime_binding import VerifiedStandingRuntimeBinding
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.storage.shared_index_journal import (
    IndexJournalHeld,
    VerifiedFreeOnlyLedgerObservation,
)
from job_scout.storage.shared_index_quota import ProviderFloor


def fixtures():
    now=datetime(2026,12,29,1,30,tzinfo=UTC)
    run=VerifiedRecurringRun(99,'b'*40,now.replace(minute=0),'primary',now)
    env={'GITHUB_JOB':custody.JOB_NAME,'JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED':'true',
         'JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA':'f'*64}
    meta={'id':custody.RUNTIME_ID,'name':custody.RUNTIME_NAME,'protection_rules':[],
          'can_admins_bypass':False,'updated_at':now.isoformat(),'deployment_branch_policy':{'protected_branches':False,'custom_branch_policies':True}}
    branches={'total_count':1,'branch_policies':[{'id':12,'name':'main','type':'branch'}]}
    jobs={'total_count':1,'jobs':[{'name':custody.JOB_NAME,'status':'in_progress','run_id':99,
                                  'head_sha':run.head,'run_attempt':1}]}
    return now,run,env,meta,branches,jobs


@pytest.mark.parametrize('case',['success','wrong_env','review_required','admin_bypass','wrong_branch','wrong_job','wrong_pin'])
def test_actual_runtime_environment_fails_closed(case):
    now,run,env,meta,branches,jobs=fixtures()
    if case=='wrong_env': meta['id']=1
    if case=='review_required': meta['protection_rules']=[{}]
    if case=='admin_bypass': meta['can_admins_bypass']=True
    if case=='wrong_branch': branches['branch_policies'][0]['name']='*'
    if case=='wrong_job': jobs['jobs'][0]['run_attempt']=2
    if case=='wrong_pin': env['JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA']='d'*64
    args={'client':None,'token':'fixture','env':env,'run':run,'receipt_sha256':'f'*64,'clock':lambda:now}
    with patch.object(custody,'_api',side_effect=[meta,branches,jobs]) as api:
        if case=='success':
            evidence=custody.verify_runtime_environment(**args)
            assert evidence.environment_id==custody.RUNTIME_ID and evidence.run is run and api.call_count==3
        else:
            with pytest.raises(IndexJournalHeld): custody.verify_runtime_environment(**args)
            if case=='wrong_pin': api.assert_not_called()


@pytest.mark.parametrize('case',['success','wrong_key','denied','pending','stale','wrong_runtime'])
def test_current_custody_is_effective_key_not_fake_no_shadow(case):
    now,run,_,_,_,_=fixtures()
    binding=VerifiedStandingRuntimeBinding('a'*40,run.head,'c'*64,'d'*64,'e'*64,
        now-timedelta(hours=2),now+timedelta(hours=2),'f'*64,123,custody.RUNTIME_ID,'one-zero-record-per-utc-day-same-month','1'*64,'2'*64)
    env=custody.VerifiedRuntimeEnvironment(run,custody.RUNTIME_ID,now,'f'*64,'1'*64)
    key=b'\x01'*32; account='fixture-key'
    source={'approved_head':binding.setup_head,'account_binding':hmac.new(key,account.encode(),hashlib.sha256).hexdigest(),
            'source_config_sha256':'d'*64,'key_updated_at':(now-timedelta(days=2)).isoformat()}
    if case=='wrong_runtime': source['approved_head']='9'*40
    ledger=VerifiedFreeOnlyLedgerObservation('a'*40,ProviderFloor(now.date().isoformat(),now.strftime('%Y-%m'),288,1),300,
        now-timedelta(minutes=1) if case=='stale' else now)
    args={'run':run,'binding':binding,'environment':env,'source_policy':source,'account_key':'other' if case=='wrong_key' else account,
          'checkpoint_key':key,'writer_client':None,'writer_token':'fixture-writer','clock':lambda:now,'authorize':lambda *_:case!='denied'}
    with patch.object(custody,'_exact_writer_rules',return_value='2'*64) as rules, patch.object(custody,'resolve_recurring_predecessor',
            side_effect=IndexJournalHeld('fixture') if case=='pending' else None,return_value=(None,ledger)):
        if case=='success':
            checked=custody.establish_current_custody(**args)
            assert checked.ledger is ledger and checked.account_binding==source['account_binding']
            assert not hasattr(checked,'no_credential_shadow') and checked.writer_token_sha256==hashlib.sha256(b'fixture-writer').hexdigest()
            rules.assert_called_once()
        else:
            with pytest.raises(IndexJournalHeld): custody.establish_current_custody(**args)
            if case in {'wrong_key','denied','wrong_runtime'}: rules.assert_not_called()


def test_prior_day_can_refresh_only_in_same_month_and_ready_day_is_not_recharged():
    from test_shared_index_slot_checkpoint import _seed

    from job_scout.storage.shared_index_journal import (
        VerifiedPriorDayLedgerObservation,
        _ready_or_prior_day_floor,
    )

    now=datetime(2027,1,1,10,1,tzinfo=UTC)
    checkpoint=_seed()
    ready=_ready_or_prior_day_floor(checkpoint,head='a'*40,now=now)
    assert type(ready) is VerifiedFreeOnlyLedgerObservation and ready.floor.day==now.date().isoformat()
    previous=_ready_or_prior_day_floor(checkpoint,head='a'*40,now=now+timedelta(days=1))
    assert type(previous) is VerifiedPriorDayLedgerObservation and previous.admission_authority is False
    with pytest.raises(IndexJournalHeld):
        _ready_or_prior_day_floor(checkpoint,head='a'*40,now=now+timedelta(days=32))


def test_daily_standing_custody_real_disposable_charge_usage_settlement():
    import json
    import socket

    import httpx
    from test_headcount_recurring_source import Fixture
    from test_shared_index_journal import NOW

    from job_scout import headcount_recurring_source as source
    from job_scout.headcount_usage_fields import _TIME_BASIS, _month_reset
    from job_scout.storage.shared_index_checkpoint_encryption import open_counter_checkpoint
    from job_scout.storage.shared_index_counter_snapshot import encode_counter_checkpoint
    from job_scout.storage.shared_index_journal import (
        JOURNAL_REF,
        REPOSITORY_ID,
        _ready_or_prior_day_floor,
    )

    now=NOW+timedelta(days=1); key=b'\x15'*32; account='fixture-key'; fixture=Fixture(key)
    run=VerifiedRecurringRun(99,'b'*40,now.replace(minute=0),'primary',now)
    binding=VerifiedStandingRuntimeBinding('a'*40,run.head,'c'*64,'d'*64,'e'*64,
        now-timedelta(hours=2),now+timedelta(hours=2),'f'*64,123,custody.RUNTIME_ID,
        'one-zero-record-per-utc-day-same-month','1'*64,'2'*64)
    env=custody.VerifiedRuntimeEnvironment(run,custody.RUNTIME_ID,now,'f'*64,'1'*64)
    calls=[]
    def current(*_args,**_kwargs):
        record=fixture.read_checkpoint(); pin=fixture.pin()
        state=encode_counter_checkpoint(open_counter_checkpoint(record.ciphertext,key=key,repository_id=REPOSITORY_ID,
                                                                ref=JOURNAL_REF,parent=record.parent))
        return pin,_ready_or_prior_day_floor(state,head=pin.head,now=now)
    pin,prior=current()
    def handler(_transport,request):
        assert request.url.path=='/v1/usage/analytics' and fixture.creations==1
        calls.append(request.url.path)
        fields={'content-type':'application/json','X-Data-Requests-Window':'day','X-Data-Requests-Used':'1',
            'X-Data-Requests-Limit':'1000','X-Data-Requests-Remaining':'999','X-Data-Records-Used':'0',
            'X-Data-Records-Limit':'100000','X-Data-Records-Remaining':'100000','X-Data-Records-Charged':'0',
            'X-Data-Records-Reset':_month_reset(now).strftime('%Y-%m-%dT%H:%M:%SZ')}
        body={'query_timestamp':now.isoformat(),'time_basis':_TIME_BASIS,'group_by':None,'data':[]}
        return httpx.Response(200,headers=fields,stream=httpx.ByteStream(json.dumps(body).encode()))
    with patch.object(httpx.HTTPTransport,'handle_request',handler), \
         patch.object(socket.socket,'connect',side_effect=AssertionError('no network')), \
         patch.object(custody,'resolve_recurring_predecessor',side_effect=current), \
         patch.object(custody,'_exact_writer_rules',return_value='2'*64), \
         patch.object(source,'_writer',return_value=fixture), \
         httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as provider, \
         httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as github:
        args={'run':run,'binding':binding,'environment':env,'pin':pin,'prior':prior,'account_key':account,
              'checkpoint_key':key,'writer_client':github,'writer_token':'fixture','provider_client':provider,
              'clock':lambda:now,'authorize':lambda *_:True}
        ready=custody.refresh_standing_day(**args)
        assert ready.floor.day==now.date().isoformat() and ready.floor.requests==1
        assert calls==['/v1/usage/analytics'] and fixture.creations==2 and ready.checkpoint_head==fixture.pin().head
        with pytest.raises(IndexJournalHeld): custody.refresh_standing_day(**args)
        assert calls==['/v1/usage/analytics'] and fixture.creations==2
