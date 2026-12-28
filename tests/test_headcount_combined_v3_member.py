"""The existing Headcount transport consumes one actual combined V3 charge."""
import hashlib
import json
from dataclasses import replace

import httpx
import pytest
from test_shared_index_reset_migration import JAN, bootstrap
from test_shared_index_v3_slots import _admission

from job_scout.headcount_hourly_list_receipt import HeadcountCombinedV3ListEvidence
from job_scout.headcount_hourly_session import JournalBoundHeadcountListSession
from job_scout.headcountlabs import HeadcountLabsDiscovery, HeadcountLabsStopError
from job_scout.storage.shared_index_journal import IndexQuotaJournal
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


@pytest.mark.parametrize('case', ['success','unknown','wrong_grant','wrong_query','wrong_permit',
    'no_claim','expired_claim','denied','changed_transport','wrong_floor','wrong_month','bad_counter'])
def test_combined_one_charge_one_headcount_get(monkeypatch,tmp_path,case):
    fixture,key,_,witness=bootstrap(monkeypatch)
    fixture.migration_allowed=True
    IndexQuotaJournal(fixture).migrate_after_reset(fixture.pin(),key=key,now=JAN,witness=witness)
    plan=SlotQuotaPlan(JAN.replace(minute=0),(PlannedQuotaAttempt('yubhub',10),
        PlannedQuotaAttempt('headcountlabs',40),PlannedQuotaAttempt('pegel',10)))
    admission=_admission(plan,JAN)
    monkeypatch.setattr(fixture,'authorize_checkpoint',lambda at,*,operation:
        at==fixture.pin() and operation in {'v3_charge','v3_settle'})
    charge,floor=IndexQuotaJournal(fixture).charge_recurring_v3_plan(fixture.pin(),plan,key=key,now=JAN,admission=admission)
    permit=charge.reservations[1]
    assert permit.source=='headcountlabs' and permit.max_records==40
    url=httpx.URL('https://api.headcountlabs.com/v1/jobs',params={'limit':40,'country':'US'})
    secret='synthetic-only'
    evidence=HeadcountCombinedV3ListEvidence(plan,admission,charge,permit,url,
        dict(admission.source_grants)[ProposedSource.HEADCOUNT],hashlib.sha256(str(url).encode()).hexdigest(),
        hashlib.sha256(secret.encode()).hexdigest(),floor,JAN,True,True)
    if case=='wrong_grant':
        evidence=replace(evidence,source_grant_sha256='f'*64)
    elif case=='wrong_permit':
        evidence=replace(evidence,permit=charge.reservations[0])
    elif case=='wrong_floor':
        evidence=replace(evidence,floor=replace(floor,day='2026-12-31'))
    elif case=='wrong_month':
        evidence=replace(evidence,floor=replace(floor,month='2026-12'))
    elif case=='bad_counter':
        evidence=replace(evidence,floor=replace(floor,requests=-1))
    calls=[];settlements=[];claims=set();current=[JAN]
    def handle(_transport,request):
        calls.append(request.url)
        assert request.url==url
        headers={'content-type':'application/json','X-Data-Requests-Window':'day',
            'X-Data-Requests-Used':'2','X-Data-Requests-Limit':'1000','X-Data-Requests-Remaining':'998',
            'X-Data-Records-Used':'5','X-Data-Records-Limit':'100000','X-Data-Records-Remaining':'99995',
            'X-Data-Records-Reset':'2027-02-01T00:00:00Z'}
        if case!='unknown':
            headers['X-Data-Records-Charged']='2'
        return httpx.Response(200,headers=headers,stream=httpx.ByteStream(json.dumps({'data':[{},{}]}).encode()))
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',handle)
    store=SourceDiscoveryStore(SQLiteRepository(tmp_path/'source.db'))
    def settle(*,permit,actual_records,floor):
        settlements.append(actual_records)
        return IndexQuotaJournal(fixture).settle_v3(fixture.pin(),((permit,actual_records),),key=key,now=current[0],floor=floor)
    def claim(ev,p):
        assert ev is evidence and p==permit
        if p.token in claims:
            return False
        claims.add(p.token)
        if case=='expired_claim':
            current[0]=admission.expires_at
        if case=='changed_transport':
            client.headers['Cookie']='synthetic'
        return True
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as client:
        def make_runner():
            session=JournalBoundHeadcountListSession(evidence=evidence,store=store,client=client,clock=lambda:current[0],
                settle_confirmed=settle,authorize_combined=lambda *_: case!='denied',
                claim_combined_send=None if case=='no_claim' else claim)
            return HeadcountLabsDiscovery(client,store,api_key=secret,enabled=True,max_records_per_run=40,
                max_requests_per_run=1,delay_seconds=0,clock=lambda:current[0],shared_index_session=session)
        def request(runner):
            return runner._request_json('/v1/jobs',params={'limit':40,'country':'CA' if case=='wrong_query' else 'US'},
                now=current[0],expect_records=True,known_used=floor.records)
        if case=='success':
            body,used=request(make_runner())
            assert len(body['data'])==2 and used==5 and settlements==[2]
            assert fixture.pin().head!=charge.checkpoint_head
        else:
            with pytest.raises((HeadcountLabsStopError,ValueError)): request(make_runner())
            assert settlements==[]
        before=len(calls)
        with pytest.raises((HeadcountLabsStopError,ValueError)): request(make_runner())
        assert len(calls)==before==(1 if case in {'success','unknown'} else 0)
