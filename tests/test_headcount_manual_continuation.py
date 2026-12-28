"""Exact manual continuation replay; no network, Neon, Sheet or new collector."""
import base64
import hashlib
import json
import os
import socket
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from test_headcount_first_journal_run import Fixture
from test_shared_index_slot_checkpoint import _seed

from job_scout import headcount_first_journal_run as runner
from job_scout import headcount_manual_continuation_scope as scope
from job_scout import headcount_self_service_scope as self_scope
from job_scout import private_link_report as crypto
from job_scout.domain.models import SearchBrief
from job_scout.headcount_usage_fields import _TIME_BASIS, _month_reset
from job_scout.index_journal_genesis import GenesisHeld
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.private_delivery_evidence import open_private_delivery_evidence
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_checkpoint_encryption import (
    open_counter_checkpoint,
    seal_counter_checkpoint,
)
from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_journal import (
    JOURNAL_REF,
    REPOSITORY_ID,
    IndexCheckpointRecord,
)
from job_scout.storage.shared_index_quota import ProviderFloor


@pytest.mark.parametrize("ready",[True,False])
@pytest.mark.parametrize("self_service",[True,False])
@pytest.mark.parametrize("v3",[True,False])
def test_manual_continuation_existing_pipeline_positive_and_no_replay(ready,self_service,v3):
    now=datetime.now(UTC)
    hour=now.replace(minute=0,second=0,microsecond=0)
    key=os.urandom(32)
    seed_at=now if ready else now-timedelta(days=1)
    with patch('test_shared_index_slot_checkpoint.NOW',seed_at), patch('test_shared_index_slot_checkpoint._floor',
                return_value=ProviderFloor(seed_at.date().isoformat(),seed_at.strftime('%Y-%m'),0,0)):
        fixture=Fixture(key)
        rows=decode_counter_checkpoint(_seed())
        if v3:
            # Synthetic codec image for the current wall clock only; the actual
            # January receipt and migration are tested separately.
            from test_shared_counter_v3_codec import _v2
            rows=_v2(rows)
        fixture.record=IndexCheckpointRecord('a'*40,'b'*40,seal_counter_checkpoint(rows,
            key=key,repository_id=REPOSITORY_ID,ref=JOURNAL_REF,parent='b'*40))
    run=scope.VerifiedManualContinuationRun(12345,'c'*40,hour,now,fixture.pin())
    brief=SearchBrief.model_validate({'client_id':'synthetic-continuation','target_roles':['Software Engineer'],
        'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'review'},
        'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'review'},
        'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
    stored=provisioning_payload_sha256(brief.model_dump(mode='json'));stable=_stable_brief_fingerprint(brief);profile='e'*64
    recipient=crypto.generate_recipient_key();calls=[]
    url='https://jobs.smartrecruiters.com/Example0/7000000000-role'
    stale_urls = [f'https://jobs.smartrecruiters.com/Example0/700000000{i}-role' for i in (1,2,3)]
    prefix='JOBSIFT_INDEX_HCL_CONTINUATION'
    policy={'mode':'owner-attested-manual-continuation-v1','repository_id':int(scope.REPOSITORY_ID),'run_id':run.run_id,
        'run_head':run.head,'run_attempt':1,'ref':'refs/heads/main','pin_head':run.predecessor.head,
        'pin_parent':run.predecessor.parent,'pin_digest':run.predecessor.ciphertext_sha256,
        'baseline_run_id':scope.BASELINE_RUN_ID,'baseline_head':scope.BASELINE_HEAD,'baseline_at':scope.BASELINE_AT.isoformat(),
        'runtime_environment_id':scope.RUNTIME_ENVIRONMENT_ID,'secret_name':'HEADCOUNTLABS_API_KEY',
        'no_credential_shadow':True,'sole_account_consumer_confirmed':True,'no_intervening_source_run':True,
        'other_sources_held':True,'owner_paid_usage_off_confirmed':True,'owner_profile_unchanged_confirmed':True,
        'stored_sha256':stored,'stable_sha256':stable,'profile_control_sha256':profile,'managed_revision':1,
        'key_updated_at':scope.KEY_UPDATE_MINUTE.isoformat(),'metadata_checked_at':now.isoformat(),
        'paid_off_checked_at':now.isoformat(),'profile_checked_at':now.isoformat()}
    raw=json.dumps(policy,sort_keys=True,separators=(',',':'),ensure_ascii=True)
    def handler(_transport,request):
        calls.append((request.url.host,request.url.path))
        if request.url.host=='api.headcountlabs.com':
            analytics=request.url.path=='/v1/usage/analytics'
            assert fixture.creations==(1 if analytics or ready else 3)
            headers={'content-type':'application/json','X-Data-Requests-Window':'day','X-Data-Requests-Used':'1' if analytics else '2',
                'X-Data-Requests-Limit':'1000','X-Data-Requests-Remaining':'999' if analytics else '998','X-Data-Records-Used':'0' if analytics else '4',
                'X-Data-Records-Limit':'100000','X-Data-Records-Remaining':'100000' if analytics else '99996',
                'X-Data-Records-Charged':'0' if analytics else '4','X-Data-Records-Reset':_month_reset(now).strftime('%Y-%m-%dT%H:%M:%SZ')}
            if analytics:
                body={'query_timestamp':datetime.now(UTC).isoformat(),'time_basis':_TIME_BASIS,'group_by':None,'data':[]}
            else:
                assert request.url.params['limit']=='50'
                assert request.url.params['title_advanced']=='(software) AND engineer'
                def record(index, exact_url, age):
                    return {'job_id': f'synthetic-{index}', 'employer_name':{'state':'known','value':'Example 0'},
                        'title':{'state':'known','value':'Senior Software Engineer'},'work_arrangement':{'state':'known','value':'remote'},
                        'locations':[{'state':'known','value':{'country':'US'}}],'currentness':'current','stale':False,
                        'postings':[{'source':'smartrecruiters','posting_status':'listed','posting_url':{'state':'known','value':exact_url},
                                     'application_url':{'state':'known','value':exact_url+'/apply'},
                                     'source_posted_at':(now-timedelta(hours=age)).isoformat()}]}
                body={'data':[record(i, stale_url, 80) for i, stale_url in enumerate(stale_urls, 1)]+[record(0, url, 8)]}
            return httpx.Response(200,headers=headers,stream=httpx.ByteStream(json.dumps(body).encode()))
        assert fixture.creations==(2 if ready else 4)
        if request.url.host=='api.smartrecruiters.com':
            posting=request.url.path.rsplit('/',1)[-1]
            selected_url=next(u for u in [url, *stale_urls] if posting in u)
            age=8 if selected_url==url else 80
            return httpx.Response(200,json={'id':posting,'name':'Senior Software Engineer','active':True,
                'releasedDate':(now-timedelta(hours=age)).isoformat(),'postingUrl':selected_url,'applyUrl':selected_url+'/apply',
                'company':{'identifier':'Example0','name':'Example 0'},'location':{'country':'us','remote':True,'city':'Remote'},
                'jobAd':{'sections':{'jobDescription':{'text':'Remote software engineer role'}}}})
        if request.url.host=='jobs.smartrecruiters.com':
            return httpx.Response(200,headers={'content-type':'text/html'},text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>')
        pytest.fail('unexpected transport')
    with tempfile.TemporaryDirectory() as tmp:
        env={'RUNNER_TEMP':tmp,'GITHUB_ACTIONS':'true','GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_REPOSITORY':'NicoCipher/JobSift',
             'GITHUB_REPOSITORY_ID':'1356268330','GITHUB_REPOSITORY_OWNER':'NicoCipher','GITHUB_WORKFLOW':'Review source search',
             'GITHUB_WORKFLOW_REF':'NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main',
             'GITHUB_REF':'refs/heads/main','GITHUB_SHA':run.head,'GITHUB_WORKFLOW_SHA':run.head,'GITHUB_RUN_ID':str(run.run_id),
             'GITHUB_RUN_ATTEMPT':'1',prefix+'_MODE':'true','JOBSIFT_INDEX_HCL_FIRST_MODE':'false',
             prefix+'_RECIPIENT':crypto.recipient_public_key(recipient),prefix+'_MANAGED_BRIEF':base64.b64encode(json.dumps(brief.model_dump(mode='json')).encode()).decode(),
             prefix+'_BRIEF_SHA':stored,prefix+'_STABLE_SHA':stable,prefix+'_PROFILE_SHA':profile,prefix+'_MANAGED_REVISION':'1',
             prefix+'_CONTINUITY':raw,prefix+'_CONTINUITY_SHA':hashlib.sha256(raw.encode()).hexdigest(),
             'JOBSIFT_INDEX_JOURNAL_AEAD_KEY':base64.b64encode(key).decode(),'HEADCOUNTLABS_API_KEY':'synthetic-key'}
        if self_service:
            env[prefix+'_MODE']='false'
            env.pop(prefix+'_CONTINUITY');env.pop(prefix+'_CONTINUITY_SHA')
            event=Path(tmp,'event.json');event.write_text(json.dumps({'inputs':{
                'headcount_self_service':'true','owner_attests_current_continuity':'true'}}))
            public=crypto.recipient_public_key(recipient)
            self_policy={'version':'jobsift-owner-source-self-service-v1','repository_id':int(scope.REPOSITORY_ID),
                'owner_id':int(scope.OWNER_ID),'workflow':scope.WORKFLOW,'ref':'refs/heads/main','approved_head':run.head,
                'runtime_environment_id':scope.RUNTIME_ENVIRONMENT_ID,'baseline_run_id':scope.BASELINE_RUN_ID,
                'baseline_head':scope.BASELINE_HEAD,'baseline_at':scope.BASELINE_AT.isoformat(),
                'journal_root':scope.FIRST_PIN.head,'journal_root_parent':scope.FIRST_PIN.parent,
                'journal_root_digest':scope.FIRST_PIN.ciphertext_sha256,
                'account_binding':self_scope.account_binding(key,'synthetic-key'),'stored_sha256':stored,
                'stable_sha256':stable,'profile_control_sha256':profile,'managed_revision':1,
                'recipient_sha256':hashlib.sha256(public.encode()).hexdigest(),'region':'us','max_records':50,
                'max_list_requests':1,'max_employer_requests':5,'other_sources_held':True,'no_paid_usage':True,
                'sole_account_consumer':True,'no_unjournaled_activity':True,
                'no_unresolved_external_requests':True,'no_credential_shadow':True,'source_only':True,
                'january_migration_mode':'owner_explicit_reset_only_2027-01-01','issued_at':(now-timedelta(minutes=1)).isoformat(),
                'expires_at':(now+timedelta(hours=1)).isoformat()}
            raw_self=self_scope.seal_policy_record(self_policy,checkpoint_key=key,source_head=run.head)
            env.update({'GITHUB_EVENT_PATH':str(event),'JOBSIFT_INDEX_HCL_SELF_SERVICE_MODE':'true','JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD':run.head,
                        'JOBSIFT_INDEX_HCL_SELF_SERVICE_OWNER_ATTESTS':'true',
                        'JOBSIFT_INDEX_HCL_SELF_SERVICE_RECIPIENT':public,
                        'JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY':raw_self,
                        'JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY_SHA':hashlib.sha256(raw_self.encode()).hexdigest()})
        verified_owner=(run.run_id,run.head,run.original_hour,now)
        with patch.dict(os.environ,{},clear=True),patch.object(socket.socket,'connect',side_effect=AssertionError('no network')), \
             patch('socket.getaddrinfo',side_effect=AssertionError('no DNS')),patch.object(httpx.HTTPTransport,'handle_request',handler), \
             patch.object(runner,'verify_source_checkout',return_value=run.head), \
             patch.object(runner,'verify_manual_owner_run',return_value=verified_owner), \
             patch.object(self_scope,'verify_manual_owner_run',return_value=verified_owner), \
             patch.object(runner,'verify_manual_continuation_run',return_value=run),patch.object(runner,'_install_token',return_value='ghs_synthetic'), \
             patch.object(runner,'_verify_rules'),patch.object(runner,'_api'),patch.object(runner,'_writer',return_value=fixture), \
             patch.object(runner,'resolve_recurring_predecessor',side_effect=lambda *_a,**_k:fixture.pin()):
            summary = {}
            assert runner._source(env, summary_out=summary)
            assert summary == {"records":4,"form_capable":4,"detail_checks":3,"native_stale":2,"form_checks":1,"verified_candidate":1}
            first_detail=next(path for host,path in calls if host=="api.smartrecruiters.com")
            assert first_detail.endswith("/7000000000")
            artifact=Path(tmp,'jobsift-continuation-managed-delivery.enc')
            evidence=open_private_delivery_evidence(recipient,artifact.read_bytes(),run_id=run.run_id,attempt=1,head_sha=run.head)
            assert evidence.job.source_job_id=='7000000000'
            before=list(calls);artifact.unlink()
            prior_rows=open_counter_checkpoint(fixture.record.ciphertext,key=key,repository_id=REPOSITORY_ID,
                ref=JOURNAL_REF,parent=fixture.record.parent)
            with pytest.raises(GenesisHeld):
                runner._source(env)
            assert calls==before
            after_rows=open_counter_checkpoint(fixture.record.ciphertext,key=key,repository_id=REPOSITORY_ID,
                ref=JOURNAL_REF,parent=fixture.record.parent)
            # A fresh authenticated tip can record a denial's floor-only timestamp;
            # no second debit, reservation, provider call or candidate is permitted.
            def logical(rows):
                result=[]
                for r in rows:
                    content=r.crawl_id
                    if r.query_id=='__state__':
                        data=json.loads(content)
                        data.pop('last_at')
                        content=json.dumps(data,sort_keys=True)
                    result.append((r.discovery_source,r.query_id,content,r.page,r.pages))
                return result
            assert logical(prior_rows)==logical(after_rows)
    assert fixture.creations<=(2 if ready else 4)+int(self_service)
    assert [host for host,_ in calls]==(['api.headcountlabs.com'] if ready else ['api.headcountlabs.com']*2)+['api.smartrecruiters.com']*3+['jobs.smartrecruiters.com']


@pytest.mark.parametrize('failure',[None,'first_pin','cross_mode','foreign_owner','missing_approval'])
def test_exact_manual_run_owner_and_distinct_pin(failure):
    now=datetime.now(UTC);prefix='JOBSIFT_INDEX_HCL_CONTINUATION';head='c'*40;run='12345'
    env={'GITHUB_ACTIONS':'true','GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_REPOSITORY':scope.REPOSITORY,
        'GITHUB_REPOSITORY_ID':scope.REPOSITORY_ID,'GITHUB_REPOSITORY_OWNER_ID':scope.OWNER_ID,
        'GITHUB_ACTOR_ID':scope.OWNER_ID,'GITHUB_ACTOR':'NicoCipher','GITHUB_TRIGGERING_ACTOR':'NicoCipher',
        'GITHUB_REF':'refs/heads/main','GITHUB_RUN_ATTEMPT':'1','GITHUB_WORKFLOW_REF':f'{scope.REPOSITORY}/{scope.WORKFLOW}@refs/heads/main',
        'GITHUB_SHA':head,'GITHUB_WORKFLOW_SHA':head,'GITHUB_RUN_ID':run,prefix+'_MODE':'true',prefix+'_HEAD':head,
        prefix+'_RUN_ID':run,prefix+'_PIN_HEAD':'a'*40,prefix+'_PIN_PARENT':'b'*40,prefix+'_PIN_DIGEST':'d'*64,
        'GITHUB_TOKEN':'fixture'}
    if failure=='first_pin':
        env[prefix+'_PIN_HEAD']=scope.FIRST_PIN.head
    if failure=='cross_mode':
        env['JOBSIFT_INDEX_HCL_FIRST_MODE']='true'
    calls=[]
    def api(_client,_token,method,path,**kwargs):
        assert method=='GET';calls.append(path)
        if path.endswith('/actions/runs/'+run):
            return {'id':int(run),'run_attempt':1,'event':'workflow_dispatch','head_branch':'main','head_sha':head,
                'path':scope.WORKFLOW,'status':'in_progress','repository':{'id':int(scope.REPOSITORY_ID)},
                'head_repository':{'id':int(scope.REPOSITORY_ID)},'actor':{'id':1 if failure=='foreign_owner' else int(scope.OWNER_ID)},
                'triggering_actor':{'id':int(scope.OWNER_ID)},'created_at':now.isoformat()}
        if path.endswith('/git/ref/heads/main'):
            return {'ref':'refs/heads/main','object':{'sha':head}}
        if path.endswith('/approvals'):
            return [] if failure=='missing_approval' else [{'state':'approved','user':{'id':int(scope.OWNER_ID)},
                'environments':[{'id':scope.RUNTIME_ENVIRONMENT_ID,'name':'jobsift-index-journal-genesis-dec27'}]}]
        pytest.fail('unexpected request')
    with patch.object(scope,'_api',api),patch.object(socket.socket,'connect',side_effect=AssertionError('no network')):
        if failure is None:
            assert scope.verify_manual_continuation_run(None,env,now=now).predecessor.head=='a'*40
            assert len(calls)==3
        else:
            with pytest.raises(GenesisHeld):
                scope.verify_manual_continuation_run(None,env,now=now)
            if failure in {'first_pin','cross_mode'}:
                assert calls==[]


def test_continuation_ranking_preserves_duplicate_and_non_form_slots():
    now = datetime.now(UTC)
    brief = SearchBrief.model_validate({'client_id':'synthetic-continuation','target_roles':['Software Engineer']})

    def lead(name, number, age, source='smartrecruiters'):
        url=f'https://jobs.smartrecruiters.com/Example0/{number}-role'
        posting={'source':source,'posting_status':'listed','posting_url':{'state':'known','value':url},
                 'application_url':{'state':'known','value':url+'/apply'}}
        if age is not None:
            posting['source_posted_at']=(now-timedelta(hours=age)).isoformat()
        return runner.extract_headcountlabs_lead({'job_id':name,'employer_name':{'state':'known','value':'Example 0'},
            'title':{'state':'known','value':'Senior Software Engineer'},'work_arrangement':{'state':'known','value':'remote'},
            'locations':[{'state':'known','value':{'country':'US'}}],'currentness':'current','stale':False,
            'postings':[posting]},region='us',allowed_countries={'US'},brief=brief)

    old=lead('old','7000000001',80)
    duplicated_a=lead('dupe-a','7000000002',10)
    unsupported=lead('unsupported','7000000003',2,source='other')
    unknown=lead('unknown','7000000004',None)
    duplicated_b=lead('dupe-b','7000000002',3)
    fresh=lead('fresh','7000000005',1)
    before=[old,duplicated_a,unsupported,unknown,duplicated_b,fresh]
    ranked,count=runner._rank_continuation_leads(before,now)
    assert count==3
    assert ranked==[fresh,duplicated_a,unsupported,unknown,duplicated_b,old]
    assert before==[old,duplicated_a,unsupported,unknown,duplicated_b,fresh]


def test_continuation_counts_never_include_report_identity():
    routing={'jobs':[{'employer_requests':1,'freshness_status':'stale_over_72h',
                      'employer':'synthetic private identifier','url':'https://example.invalid/private'}]}
    result=runner._continuation_counts(5,2,{'detail':1,'form':0},{'employer':1},routing,False)
    assert result=={'records':5,'form_capable':2,'detail_checks':1,'native_stale':1,'form_checks':0,'verified_candidate':0}
    assert 'private' not in json.dumps(result)
    assert runner._continuation_counts(5,2,{"detail":4,"form":0},{"employer":4},routing,False)=={}

    assert runner._continuation_counts(5,2,{"detail":1,"form":0},{"employer":1},{},True)=={}
    assert runner._continuation_counts(5,2,{"detail":1,"form":0},{"employer":1},{"jobs":{}},True)=={}
    assert runner._continuation_counts(5,2,{"detail":1,"form":0},{"employer":1},{"jobs":[{"employer_requests":1}]},True)=={}
    assert runner._continuation_counts(5,2,{},False,routing,True)=={}



def test_continuation_title_query_preserves_all_role_terms_in_any_order():
    now = datetime.now(UTC)
    brief = SearchBrief.model_validate({'client_id':'synthetic-continuation',
        'target_roles':['Software Engineer','Backend Engineer','Frontend Engineer','Full Stack Engineer','Mobile Engineer']})
    before=runner._request_parameters(brief,now)
    after=runner._request_parameters(brief,now,continuation=True)
    assert after.pop('title_advanced')=='(software OR backend OR frontend OR (full AND stack) OR mobile) AND engineer'
    assert before.pop('title_advanced')==runner.build_title_advanced(brief)
    assert before==after
    unusual=SearchBrief.model_validate({'client_id':'synthetic-continuation','target_roles':['Research Scientist']})
    assert runner._continuation_title_query(unusual)==runner.build_title_advanced(unusual)


def _mixed_record():
    url='https://jobs.smartrecruiters.com/Example0/7000000000-role'
    return {'job_id':'fictional-mixed','employer_name':{'state':'known','value':'Example 0'},
            'title':{'state':'known','value':'Senior Software Engineer'},'work_arrangement':{'state':'known','value':'remote'},
            'locations':[{'state':'known','value':{'country':'US'}}],'currentness':'current','stale':False,
            'postings':[{'source':'greenhouse','posting_status':'listed','source_posting_id':'123',
                         'application_url':{'state':'known','value':'https://job-boards.greenhouse.io/example/jobs/123'}},
                        {'source':'smartrecruiters','posting_status':'listed','source_posting_id':'7000000000',
                         'posting_url':{'state':'known','value':url},'application_url':{'state':'known','value':url+'/apply'},
                         'latest_application_check':{'result':'available'}}]}


@pytest.mark.parametrize('reverse',[False,True])
def test_mixed_index_postings_no_longer_shadow_one_exact_private_candidate(reverse):
    brief=SearchBrief.model_validate({'client_id':'fictional','target_roles':['Software Engineer']})
    record=_mixed_record()
    if reverse:record['postings'].reverse()
    before=runner.extract_headcountlabs_lead(record,region='us',allowed_countries={'US'},brief=brief)
    if not reverse:assert before.source_platform=='greenhouse' and not runner._private_form_capable_leads([before])
    lead=runner._private_continuation_lead(record,brief)
    assert lead.source_platform=='smartrecruiters' and lead.provider_posting_id=='7000000000'
    assert runner._private_form_capable_leads([lead])==[lead]
    assert len(record['postings'])==2


@pytest.mark.parametrize('failure',['closed_alias','closed_tracking_alias','closed_whitespace_alias','duplicate','missing_url_negative','wrong_raw_id','mixed_urls',
                                   'two_candidates','wrong_region','role_miss','not_remote','stale','malformed_check'])
def test_mixed_index_postings_hold_contradictory_or_ineligible_siblings(failure):
    brief=SearchBrief.model_validate({'client_id':'fictional','target_roles':['Software Engineer']})
    record=_mixed_record();private=record['postings'][1]
    if failure in {'closed_alias','closed_tracking_alias','closed_whitespace_alias'}:
        suffix={'closed_alias':'','closed_tracking_alias':'?utm_source=example','closed_whitespace_alias':' '}[failure]
        record['postings'].append({'source':'greenhouse','posting_status':'closed',
             'application_url':{'state':'known','value':'https://jobs.smartrecruiters.com/example0/7000000000-role/apply'+suffix}})
    if failure=='duplicate':record['postings'].append(dict(private))
    if failure=='missing_url_negative':record['postings'].append({'source':'smartrecruiters','source_posting_id':'7000000000','posting_status':'closed'})
    if failure=='wrong_raw_id':private['source_posting_id']='7000000001'
    if failure=='mixed_urls':private['application_url']={'state':'known','value':'https://jobs.smartrecruiters.com/Example0/7000000001-role/apply'}
    if failure=='two_candidates':record['postings'].append({'source':'lever','posting_status':'listed','source_posting_id':'12345678-1234-1234-1234-123456789abc',
                           'application_url':{'state':'known','value':'https://jobs.lever.co/Example0/12345678-1234-1234-1234-123456789abc/apply'}})
    if failure=='wrong_region':record['locations']=[{'state':'known','value':{'country':'DE'}}]
    if failure=='role_miss':record['title']={'state':'known','value':'Marketing Manager'}
    if failure=='not_remote':record['work_arrangement']={'state':'known','value':'hybrid'}
    if failure=='stale':record['stale']=True
    if failure=='malformed_check':private['latest_application_check']='unknown'
    for order in (record['postings'],list(reversed(record['postings']))):
        lead=runner._private_continuation_lead({**record,'postings':order},brief)
        assert not runner._private_form_capable_leads([lead])
