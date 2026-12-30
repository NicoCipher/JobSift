"""Source-only settled page, exact authorized registry and disposable verifier."""
import hashlib
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_headcountlabs_verify import _hcl_record

from job_scout import headcount_source_only_verification as source_only
from job_scout.domain.models import SearchBrief
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingSourceOnlyScope,
)
from job_scout.headcount_source_only_verification import verify_settled_source_only_page
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.private_link_report import (
    generate_recipient_key,
    open_private_link_report,
    recipient_public_key,
)
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_journal import IndexJournalHeld


@pytest.mark.parametrize('case', ['success', 'denied', 'unadmitted', 'closed', 'rate_limited', 'ambiguous_first', 'closed_first', 'detail_unknown'])
def test_real_private_source_only_verification(monkeypatch, case):
    now = datetime.now(UTC)
    run = VerifiedRecurringRun(123,'a'*40,now.replace(minute=0,second=0,microsecond=0),'primary',now)
    brief=SearchBrief.model_validate({'client_id':'synthetic','target_roles':['Software Engineer'],
        'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'review'},
        'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'review'},
        'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
    posting = '744000151'
    url=f'https://jobs.smartrecruiters.com/AcmeCo/{posting}-software-engineer'
    lead=extract_headcountlabs_lead(_hcl_record('fixture',url,'smartrecruiters',employer='AcmeCo',
        source_posting_id=posting),region='us',allowed_countries={'US'},brief=brief)
    assert lead.ats_candidate and not lead.rejection_reason
    identity = lead.ats_candidate['target_identity'] if case!='unadmitted' else 'greenhouse:other'
    companies={identity:'AcmeCo'}
    leads=(lead,)
    second_posting='744000152'
    second_url=f'https://jobs.smartrecruiters.com/OtherCo/{second_posting}-software-engineer'
    if case in {'ambiguous_first','closed_first','detail_unknown'}:
        other=extract_headcountlabs_lead(_hcl_record('fixture2',second_url,'smartrecruiters',employer='OtherCo',
            source_posting_id=second_posting),region='us',allowed_countries={'US'},brief=brief)
        companies[other.ats_candidate['target_identity']]='OtherCo'
        leads=(lead,other)
    registry=provisioning_payload_sha256(companies)
    snapshot=RecurringRegistrySnapshot(tuple(companies.items()),'b'*64,None,registry,'core',False,now)
    key=generate_recipient_key(); recipient=recipient_public_key(key)
    deadline=min(now+timedelta(minutes=5),run.original_hour+timedelta(hours=1))
    scope=VerifiedStandingSourceOnlyScope(run,'c'*64,deadline,
        provisioning_payload_sha256(brief.model_dump(mode='json')),_stable_brief_fingerprint(brief),
        'd'*64,1,hashlib.sha256(recipient.encode()).hexdigest(),'us',50,True,True,True,True,True,
        registry,snapshot,now,'e'*64)
    page=RecurringDiscoveryPage(run.original_hour,leads,(),(),_scope=scope)
    calls=[]
    def response(_transport,request):
        calls.append(str(request.url))
        assert request.method=='GET' and request.url.host in {'api.smartrecruiters.com','jobs.smartrecruiters.com'}
        second=second_posting in str(request.url)
        actual_posting=second_posting if second else posting
        actual_url=second_url if second else url
        board='OtherCo' if second else 'AcmeCo'
        if request.url.host=='api.smartrecruiters.com':
            if not second and case=='detail_unknown':
                return httpx.Response(503)
            return httpx.Response(200,json={'id':actual_posting,'name':'Senior Software Engineer','active':True,
                'releasedDate':(now-timedelta(hours=8)).isoformat(),'postingUrl':actual_url,'applyUrl':actual_url+'/apply',
                'company':{'identifier':board,'name':board},
                'location':{'country':'us','remote':True,'city':'Remote'},
                'jobAd':{'sections':{'jobDescription':{'text':'Remote software engineer role'}}}})
        if case=='ambiguous_first' and not second:
            return httpx.Response(200,text='<p>Form unproven</p>',headers={'Content-Type':'text/html'})
        if case=='closed' or (case=='closed_first' and not second):
            return httpx.Response(410)
        if case=='rate_limited':
            return httpx.Response(429,headers={'Retry-After':'60'})
        return httpx.Response(200,text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',headers={'Content-Type':'text/html'})
    def no_network(*_a,**_k):
        pytest.fail('network forbidden')
    monkeypatch.setattr(socket.socket,'connect',no_network)
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',response)
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as client:
        args={'page':page,'scope':scope,'brief':brief,'client':client,'recipient':recipient,
            'authorize':lambda _scope: case!='denied','clock':lambda:now}
        with pytest.raises(IndexJournalHeld):
            verify_settled_source_only_page(**(args|{'scope':replace(scope,recipient_sha256='f'*64)}))
        assert calls==[]
        # The composed host entry must hold before index requests whenever the
        # downstream private recipient or authorization is not available.
        producer_calls=[]
        def produce(*_a,**_k):
            producer_calls.append(True)
            from job_scout.storage.shared_index_journal import ConfirmedQuotaSettlement
            return RecurringDiscoveryPage(run.original_hour,leads,(),(),_scope=scope,
                _settlement=ConfirmedQuotaSettlement('e'*40,1,0))
        monkeypatch.setattr(source_only,'produce_recurring_page',produce)
        with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as journal, \
                httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as provider:
            host_args={'scope':scope,'brief':brief,'journal_client':journal,'provider_client':provider,
                'installation_token':'fixture','account_key':'fixture','checkpoint_key':b'x'*32,
                'employer_client':client,'recipient':recipient,'authorize':lambda _scope:False,'clock':lambda:now}
            with pytest.raises(IndexJournalHeld): source_only.run_recurring_source_only(**host_args)
            assert producer_calls==[]
            # Ambient remote persistence is forbidden even if both credentials
            # are present and the separate source authorization is valid.
            with monkeypatch.context() as remote:
                remote.setenv('TURSO_DATABASE_URL','libsql://fixture.invalid')
                remote.setenv('TURSO_AUTH_TOKEN','synthetic')
                with pytest.raises(IndexJournalHeld):
                    source_only.run_recurring_source_only(**(host_args|{'authorize':lambda _scope:True}))
                with pytest.raises(IndexJournalHeld):
                    verify_settled_source_only_page(**(args|{'authorize':lambda _scope:True}))
                assert producer_calls==[] and calls==[]
            if case=='success':
                composed=source_only.run_recurring_source_only(**(host_args|{'authorize':lambda _scope:True}))
                assert composed.verified==1 and composed.employer_requests==2 and producer_calls==[True]
                assert composed.receipt.state=='settled' and composed.receipt.checkpoint_sha=='e'*40
                assert composed.receipt.slot.original_hour==run.original_hour
                assert composed.receipt.slot.source_scope_sha256==scope.source_config_sha256
                assert len(composed.receipt.terminal_evidence_sha256)==64
                calls.clear()
        if case=='denied':
            with pytest.raises(IndexJournalHeld): verify_settled_source_only_page(**args)
            assert calls==[]
            return
        report=verify_settled_source_only_page(**args)
        if case in {'success','closed_first'}:
            assert report.verified==1 and report.employer_requests==(2 if case=='success' else 4)
            rows=open_private_link_report(key,report.ciphertext,run_id=run.run_id,attempt=1)
            assert len(rows)==1 and rows[0].disposition=='employer_verified' and rows[0].url==(url if case=='success' else second_url)+'/apply'
            assert url not in repr(report)
        else:
            assert report.verified==0 and report.ciphertext is None
        expected_calls={'unadmitted':0,'ambiguous_first':3,'closed_first':4,'detail_unknown':1}.get(case,2)
        assert len(calls)==expected_calls
        with pytest.raises(IndexJournalHeld): verify_settled_source_only_page(**args)
        assert len(calls)==expected_calls
