"""Precharged V3 keyless source members with socket-denied typed response fixtures."""
import hashlib
import json
import socket
from datetime import timedelta

import httpx
import pytest
from test_shared_index_reset_migration import JAN, bootstrap
from test_shared_index_v3_slots import _admission

from job_scout.keyless_hourly_session import KeylessHourlySession, KeylessSourceGrant, _url
from job_scout.storage.shared_index_journal import IndexJournalHeld, IndexQuotaJournal
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan
from job_scout.storage.shared_quota_v2_preview import ProposedSource


@pytest.mark.parametrize('source,case', [
    ('yubhub','success'),('pegel','success'),('yubhub','unknown'),('pegel','unknown'),
    ('yubhub','throttled'),('pegel','overrun'),('yubhub','denied'),('pegel','wrong_query'),
    ('yubhub','expired_callback'),('pegel','mutated_client'),
    ('yubhub','late_cooldown'),('pegel','cookie_throttle'),
])
def test_precharged_combined_keyless_plan(monkeypatch,source,case):
    fixture,key,_,witness=bootstrap(monkeypatch)
    fixture.migration_allowed=True
    IndexQuotaJournal(fixture).migrate_after_reset(fixture.pin(),key=key,now=JAN,witness=witness)
    plan=SlotQuotaPlan(JAN.replace(minute=0),(PlannedQuotaAttempt('headcountlabs',40),
        PlannedQuotaAttempt('yubhub',10),PlannedQuotaAttempt('pegel',10)))
    admission=_admission(plan,JAN)
    monkeypatch.setattr(fixture,'authorize_checkpoint',lambda at,*,operation:
        at==fixture.pin() and operation in {'v3_charge','v3_settle','v3_cooldown'})
    charge,floor=IndexQuotaJournal(fixture).charge_recurring_v3_plan(fixture.pin(),plan,key=key,now=JAN,admission=admission)
    permit=next(p for p in charge.reservations if p.source==source)
    kind=ProposedSource(source);region='us' if source=='yubhub' else 'europe'
    url=_url(kind,region)
    grant=KeylessSourceGrant(kind,region,dict(admission.source_grants)[kind],
        hashlib.sha256(str(url).encode()).hexdigest() if case!='wrong_query' else 'f'*64,JAN+timedelta(minutes=2))
    calls=[]; settlements=[]; cooldowns=[]; claims=set(); now=[JAN]
    def json_response(body):
        return httpx.Response(200,headers={'Content-Type':'application/json'},stream=httpx.ByteStream(json.dumps(body).encode()))
    def handle(_transport,request):
        calls.append(request.url)
        assert request.method=='GET' and request.url==url
        if case in {'throttled','late_cooldown','cookie_throttle'}:
            if case=='late_cooldown':
                now[0]=grant.expires_at-timedelta(seconds=10)
            headers={'Retry-After':'30'}
            if case=='cookie_throttle':
                headers.update({'Set-Cookie':'fixture=synthetic','Content-Encoding':'gzip'})
            return httpx.Response(429,headers=headers)
        if case=='unknown':
            return httpx.Response(200,content=b'{"data":null}')
        if source=='yubhub':
            row={'id':'fixture','title':'Software Engineer','company':'Fixture','location':'Remote, United States',
                'work_arrangement':'remote','source_url':'https://job-boards.greenhouse.io/fixture/jobs/123'}
            return json_response({'data':{'jobs':[row]}})
        row={'id':'fixture','title':'Software Engineer','company':{'slug':'acme','name':'Acme'},
            'location':'Remote, Germany','remoteModeTier':'remote-only','status':'active',
            'postedAt':JAN.isoformat(),'atsUrl':'https://job-boards.greenhouse.io/acme/jobs/123',
            'pegelUrl':'https://pegel.berlin/jobs/fixture'}
        rows=[row]*(11 if case=='overrun' else 1)
        return json_response({'data':rows,'publicationEligibilityVersion':1,
            'pagination':{'page':1,'pageSize':10,'totalCount':len(rows),'totalPages':1}})
    def settle(actual,records,observed_floor,at):
        settlements.append(records)
        assert actual==permit and observed_floor==floor
        return IndexQuotaJournal(fixture).settle_v3(fixture.pin(),((actual,records),),key=key,now=at,floor=observed_floor)
    def cooldown(actual,observed_at,seconds):
        cooldowns.append(seconds)
        if case=='late_cooldown':
            now[0]=grant.expires_at+timedelta(seconds=10)
        return IndexQuotaJournal(fixture).source_cooldown_v3(fixture.pin(),plan,actual,key=key,
            now=now[0],observed_at=observed_at,retry_after_seconds=seconds,admission=admission)
    def deny_network(*_a,**_k):
        pytest.fail('network forbidden')
    monkeypatch.setattr(socket.socket,'connect',deny_network)
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',handle)
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as client:
        def authorize(*_):
            if case=='expired_callback':
                now[0]=grant.expires_at
            if case=='mutated_client':
                client.headers['Cookie']='synthetic'
            return case!='denied'
        def claim_send(actual_grant,actual_plan,actual_admission,actual_charge,actual_permit):
            assert (actual_grant,actual_plan,actual_admission,actual_charge,actual_permit)==(grant,plan,admission,charge,permit)
            if actual_permit.token in claims:
                return False
            claims.add(actual_permit.token)
            return True
        def make_session():
            return KeylessHourlySession(grant=grant,plan=plan,admission=admission,charge=charge,permit=permit,
                floor=floor,client=client,authorize=authorize,claim_send=claim_send,settle_confirmed=settle,
                cooldown_confirmed=cooldown,clock=lambda:now[0])
        session=make_session()
        if case=='success':
            report=session.fetch()
            assert report.raw_records==1 and report.checkpoint_sha==fixture.pin().head
            assert len(report.leads)==1 and report.leads[0].origin_source==source
            assert settlements==[1] and cooldowns==[]
            assert report.leads[0].discovery_evidence['authoritative_publication_date'] is False
        else:
            with pytest.raises(IndexJournalHeld): session.fetch()
            assert settlements==([11] if case=='overrun' else [])
            assert cooldowns==([600] if case in {'throttled','late_cooldown'} else [60] if case=='cookie_throttle' else [])
            if cooldowns:
                assert fixture.pin().head!=charge.checkpoint_head
        with pytest.raises(IndexJournalHeld): session.fetch()
        held_calls=len(calls)
        with pytest.raises(IndexJournalHeld): make_session().fetch()
        assert len(calls)==held_calls
        assert len(calls)==(0 if case in {'denied','wrong_query','expired_callback','mutated_client'} else 1)
