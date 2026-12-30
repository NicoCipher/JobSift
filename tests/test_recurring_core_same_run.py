"""One admitted fixture page to the existing compact receipt; no repeated detail."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_headcountlabs_verify import _hcl_record
from test_private_delivery_receiver import BOARD, CANONICAL, FORM, POST, Gateway

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.models import Job, SearchBrief
from job_scout.headcount_precharged_verification import (
    CorePageGrant,
    recurring_profile_control_sha256,
    route_precharged_core_page,
)
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingHeadcountScope,
)
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import OperatorClientStore, provisioning_payload_sha256
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_index_journal import IndexJournalHeld
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


@pytest.mark.parametrize('provider,case',[('smartrecruiters',case) for case in ('success','closed_first','uncertain','profile_drift','profile_drift_detail','malformed','cookie')]+[('lever','success'),('lever','malformed'), ('lever','closed_banner'), ('smartrecruiters','closed_banner')])
def test_core_compact_same_run_receipt_and_no_repeat(tmp_path,provider,case):
    now=datetime.now(UTC)
    hour=now.replace(minute=0,second=0,microsecond=0)
    expiry=min(now+timedelta(minutes=10),hour+timedelta(hours=1))
    if expiry-now<timedelta(seconds=3):
        pytest.skip('fixture starts at hourly boundary')
    brief=SearchBrief.model_validate({'client_id':'fixture','target_roles':['Software Engineer'],'preferred_terms':['software'],
        'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'reject'},
        'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'reject'},
        'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
    repo=SQLiteRepository(tmp_path/'fixture.db')
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    gateway=Gateway()
    dest=ClientSheetDestinationStore(repo).register_google_sheet(client_id=brief.client_id,destination_id='fixture-dest',
        display_name='Fixture',spreadsheet='fixture-sheet',tab_name='Jobs',
        column_mapping={'Job Title':'Role','Company Name':'Company','Job Link':'URL'},gateway=gateway)
    profile=ClientDeliveryProfileStore(repo).upsert(client_id=brief.client_id,destination_id=dest.destination_id,
        sourcing_plan_id='fixture-plan',daily_quota=1,timezone='UTC',status='active',delivery_mode='review')
    managed=OperatorClientStore(repo).upsert(client_id=brief.client_id,display_name='Fixture',destination_id=dest.destination_id,
        destination_name='Fixture',sourcing_plan_id='fixture-plan',brief=brief)
    first_post=POST if provider=='smartrecruiters' else '22222222-2222-2222-2222-222222222222'
    second_post='7000000001' if provider=='smartrecruiters' else '33333333-3333-3333-3333-333333333333'
    base_url=CANONICAL if provider=='smartrecruiters' else f'https://jobs.lever.co/acme/{first_post}'
    approved={(f'smartrecruiters:{BOARD}' if provider=='smartrecruiters' else 'lever:global:acme'):'Fictional'}
    digest=provisioning_payload_sha256(approved)
    snapshot=RecurringRegistrySnapshot(tuple(approved.items()),'a'*64,None,digest,'core',False,now)
    run=VerifiedRecurringRun(123,'b'*40,hour,'manual',now)
    scope=VerifiedStandingHeadcountScope(run,'c'*64,expiry,managed.brief_sha256,_stable_brief_fingerprint(brief),
        recurring_profile_control_sha256(profile,dest.config_sha256),managed.brief_revision,'us',50,True,True,True,True,True,digest,snapshot,now)
    grant=CorePageGrant(brief.client_id,delivery_profile_control_id(brief.client_id,dest.destination_id),dest.destination_id,
        dest.config_sha256,digest,expiry,5,str(uuid4()),'e'*64)
    posts=[first_post,second_post] if case in ('closed_first','malformed','cookie') else [first_post]
    leads=[]
    for posting in posts:
        url=base_url.replace(first_post,posting)
        raw=_hcl_record('index-'+posting,url,provider,country='US',source_posting_id=posting)
        raw['postings'][0]['application_url']['value']=url+'/apply'
        leads.append(extract_headcountlabs_lead(raw,region='us',allowed_countries={'US'},brief=brief))
    settled=RecurringDiscoveryPage(hour,tuple(leads),(),(),_scope=scope)
    calls=[]
    def handler(request):
        assert request.method=='GET'
        assert not any(h in request.headers for h in ('cookie','authorization','proxy-authorization'))
        calls.append(str(request.url))
        posting=next(p for p in posts if p in str(request.url))
        url=base_url.replace(first_post,posting)
        if request.url.host in ('api.smartrecruiters.com','api.lever.co'):
            detail_post=second_post if case=='malformed' and posting==first_post else posting
            description='Develop software remotely. Fictional private body. '+'Build software. '*40
            if provider=='smartrecruiters':
                body={'id':detail_post,'name':'Senior Software Engineer','active':True,
                    'releasedDate':(now-timedelta(hours=8)).isoformat(),'postingUrl':url,'applyUrl':url+'/apply',
                    'company':{'identifier':BOARD,'name':'Fictional'},'location':{'country':'us','remote':True,'city':'Remote'},
                    'jobAd':{'sections':{'jobDescription':{'text':description}}}}
            else:
                body={'id':detail_post,'text':'Senior Software Engineer','hostedUrl':url,'applyUrl':url+'/apply',
                    'workplaceType':'remote','country':'US','categories':{'location':'Remote, US'},
                    'descriptionPlain':description,'createdAt':int((now-timedelta(hours=8)).timestamp()*1000)}
            if case=='profile_drift_detail':
                ClientDeliveryProfileStore(repo).update_controls(profile,daily_quota=2)
            headers={'set-cookie':'fixture_session=synthetic; Path=/'} if case=='cookie' and posting==first_post else {}
            return httpx.Response(200,json=body,headers=headers)
        if case=='closed_first' and posting==first_post:
            return httpx.Response(410)
        if case=='uncertain':
            return httpx.Response(200,text='<script>hydrate()</script>',headers={'content-type':'text/html'})
        if case=='closed_banner':
            closed = '<p>This job posting has <strong>expired</strong>.</p>' if provider=='lever' else (
                '<p>Applications are no&nbsp;longer <span>being accepted</span>.</p>'
            )
            return httpx.Response(200,text=FORM+closed,headers={'content-type':'text/html'})
        if case=='profile_drift':
            ClientDeliveryProfileStore(repo).update_controls(profile,daily_quota=2)
        return httpx.Response(200,text=FORM,headers={'content-type':'text/html'})
    with httpx.Client(transport=httpx.MockTransport(handler),trust_env=False) as client:
        def invoke():
            return route_precharged_core_page(settled,scope,repository=repo,grant=grant,approved_companies=approved,
                brief=brief,client=client,now=now,clock=lambda:datetime.now(UTC),prepare_core=True)
        if case in ('profile_drift','profile_drift_detail'):
            with pytest.raises(IndexJournalHeld): invoke()
            assert len(calls)==(1 if case=='profile_drift_detail' else 2)
            assert DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri) is None
            assert gateway.appends==0
            return
        result=invoke()
        assert result['employer_requests_sent']==len(calls)==(4 if case=='closed_first' else 1 if case in ('malformed','cookie') else 2)
        assert not client.cookies
        before=len(calls)
        with pytest.raises(IndexJournalHeld): invoke()
        assert len(calls)==before
    if case in ('uncertain','malformed','cookie','closed_banner'):
        assert result['core_prepared']==0
        assert DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri) is None
        assert gateway.appends==0
        return
    assert result['core_prepared']==1
    batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
    assert batch.selected_count==1
    proof=batch.request.employer_publication_proofs[0]
    assert proof.provider_posting_id==posts[-1]
    assert len(proof.artifact_sha256)==64 and proof.artifact_sha256!='0'*64
    with repo.connect() as c:
        job=Job.model_validate_json(c.execute('SELECT payload_json FROM jobs').fetchone()['payload_json'])
    assert job.description_text is None and job.description_html is None
    assert proof.matches(job)
    assert gateway.appends==0
    gateway.lose_ack=True
    first=finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway)
    assert first.status in ('failed','delivered')
    assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=gateway).status=='delivered'
    assert gateway.appends==1
