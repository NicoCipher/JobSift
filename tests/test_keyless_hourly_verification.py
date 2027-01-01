"""Actual V3 settled-page to existing employer verification, socket-denied."""
import hashlib
import json
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _eu_brief, _us_brief
from test_shared_index_reset_migration import JAN, bootstrap
from test_shared_index_v3_slots import _admission
from test_yubhub_isolated_diagnostic import row

from job_scout.domain.models import UnknownEligibilityPolicy
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.keyless_hourly_session import KeylessHourlySession, KeylessSourceGrant, _url
from job_scout.keyless_hourly_verification import KeylessEmployerScope, fetch_and_verify_keyless
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.source_discovery import candidate_from_url
from job_scout.storage.shared_index_journal import IndexJournalHeld, IndexQuotaJournal
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan
from job_scout.storage.shared_quota_v2_preview import ProposedSource


@pytest.mark.parametrize('source', ['yubhub','pegel'])
@pytest.mark.parametrize('case',['success','closed','stale','rate','no_form','parseable_rate','denied','unapproved','duplicate','budget','preflight_expire','reserve_expire','reserve_mutate','unknown_region','unknown_remote','aging','conflict','page_hook','page_transport'])
def test_v3_settled_keyless_existing_native_verifier(monkeypatch,tmp_path,source,case):
    fixture,key,_,witness=bootstrap(monkeypatch)
    fixture.migration_allowed=True
    IndexQuotaJournal(fixture).migrate_after_reset(fixture.pin(),key=key,now=JAN,witness=witness)
    plan=SlotQuotaPlan(JAN.replace(minute=0),(PlannedQuotaAttempt('headcountlabs',50),
        PlannedQuotaAttempt(source,10)))
    admission=_admission(plan,JAN)
    monkeypatch.setattr(fixture,'authorize_checkpoint',lambda at,*,operation:
        at==fixture.pin() and operation in {'v3_charge','v3_settle'})
    charge,floor=IndexQuotaJournal(fixture).charge_recurring_v3_plan(fixture.pin(),plan,key=key,now=JAN,admission=admission)
    permit=charge.reservations[1];kind=ProposedSource(source);region='us' if source=='yubhub' else 'europe'
    url=_url(kind,region)
    grant=KeylessSourceGrant(kind,region,dict(admission.source_grants)[kind],
        hashlib.sha256(str(url).encode()).hexdigest(),JAN+timedelta(minutes=10))
    brief=_us_brief() if region=='us' else _eu_brief()
    if case=='unknown_region':
        brief=brief.model_copy(update={'target_market':brief.target_market.model_copy(
            update={'unknown_policy':UnknownEligibilityPolicy.ALLOW})})
    if case=='unknown_remote':
        brief=brief.model_copy(update={'work_mode':brief.work_mode.model_copy(
            update={'unknown_policy':UnknownEligibilityPolicy.ALLOW})})
    index_row=row(1)
    canonical=index_row['source_url']
    if region=='europe':
        index_row={'id':'fixture','title':'Senior Software Engineer','company':{'slug':'synthetic','name':'Synthetic'},
            'location':'Remote, Germany','remoteModeTier':'remote-only','status':'active','postedAt':JAN.isoformat(),
            'atsUrl':canonical,'pegelUrl':'https://pegel.berlin/jobs/fixture'}
    identity=candidate_from_url(canonical)['target_identity']
    approved={identity:'Synthetic'} if case!='unapproved' else {'lever:global:other':'Other'}
    registry=RecurringRegistrySnapshot(tuple(sorted(approved.items())),'b'*64,None,
        provisioning_payload_sha256(approved),'core',False,JAN)
    scope=KeylessEmployerScope(grant.grant_sha256,registry.approved_registry_sha256,
        provisioning_payload_sha256(brief.model_dump(mode='json')),_stable_brief_fingerprint(brief),
        JAN,JAN+timedelta(minutes=5),1 if case=='budget' else 4)
    requests=[];claims=set();employer=[];reserved=[];current=[JAN]
    def response(status,body,media='application/json',headers=None):
        return httpx.Response(status,headers={'content-type':media,**(headers or {})},
            stream=httpx.ByteStream(body if isinstance(body,bytes) else json.dumps(body).encode()))
    def handle(_transport,request):
        if request.url==url:
            requests.append(request.url)
            rows=[index_row,index_row] if case=='duplicate' else [index_row]
            if case=='conflict':
                rows.append({**index_row,**({'work_arrangement':'onsite'} if source=='yubhub' else {'status':'expired'})})
            return response(200,{'data':{'jobs':rows}} if source=='yubhub' else
                {'data':rows,'publicationEligibilityVersion':1,
                 'pagination':{'page':1,'pageSize':10,'totalCount':len(rows),'totalPages':1}})
        employer.append(request.url)
        if request.url.host=='api.smartrecruiters.com':
            if case=='closed':
                return response(410,{})
            if case=='rate':
                return response(429,{})
            posting=str(canonical.split('/')[-1].split('-')[0])
            return response(200,{'id':posting,'name':'Senior Software Engineer','active':True,
                'releasedDate':(JAN-timedelta(hours=80 if case=='stale' else 72 if case=='aging' else 2)).isoformat(),
                'postingUrl':canonical,'applyUrl':canonical+'/apply','company':{'identifier':'Synthetic','name':'Synthetic'},
                'location':{'country':None if case=='unknown_region' else 'us' if region=='us' else 'de',
                    'remote':None if case=='unknown_remote' else True,'city':'Remote'},
                'jobAd':{'sections':{'jobDescription':{'text':'Remote software engineering role'}}}},
                headers={'Retry-After':'30'} if case=='parseable_rate' else None)
        assert request.url.host=='jobs.smartrecruiters.com'
        if case=='aging':
            current[0]=JAN+timedelta(seconds=1)
        form=b'<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>'
        return response(200,form if case!='no_form' else b'<p>Apply</p>','text/html')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',handle)
    def settle(actual,records,observed_floor,at):
        return IndexQuotaJournal(fixture).settle_v3(fixture.pin(),((actual,records),),key=key,now=at,floor=observed_floor)
    def claim_posting(_session,_scope,_page,identity):
        if identity in claims:
            return False
        claims.add(identity)
        return True
    def reserve(_session,_scope,_page,req):
        reserved.append(req.url)
        if case=='reserve_expire':
            current[0]=scope.expires_at
        if case=='reserve_mutate':
            native.headers['Cookie']='fixture'
        return True
    with (httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as index,
          httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as native):
        session=KeylessHourlySession(grant=grant,plan=plan,admission=admission,charge=charge,permit=permit,
            floor=floor,client=index,authorize=lambda *_:True,claim_send=lambda *_:True,settle_confirmed=settle,
            cooldown_confirmed=lambda *_:None,clock=lambda:current[0])
        def verify_authority(*args):
            if args[-1] is not None:
                if case=='page_hook':
                    native.event_hooks['request'].append(lambda _request:None)
                if case=='page_transport':
                    native._transport=httpx.HTTPTransport(retries=0,verify=True)
            if case=='preflight_expire':
                current[0]=scope.expires_at
            return case!='denied'
        def run():
            return fetch_and_verify_keyless(session=session,scope=scope,brief=brief,registry=registry,client=native,
                authorize=verify_authority,claim_posting=claim_posting,reserve_request=reserve,clock=lambda:current[0])
        if case in {'denied','preflight_expire'} or (region=='europe' and case in {'unknown_region','unknown_remote'}):
            with pytest.raises(IndexJournalHeld): run()
            assert requests==employer==reserved==[]
        elif case in {'page_hook','page_transport'}:
            with pytest.raises(IndexJournalHeld): run()
            assert len(requests)==1 and not employer and not reserved
        elif case in {'reserve_expire','reserve_mutate'}:
            with pytest.raises(IndexJournalHeld): run()
            assert len(requests)==1 and not employer and len(reserved)==1
        else:
            report=run()
            assert len(requests)==1 and employer==reserved
            if case in {'success','duplicate'}:
                assert report.verified==1 and len(employer)==2
                assert report.rows[0].url==canonical+'/apply'
                assert report.rows[0].attribution==('Data by YubHub' if source=='yubhub' else 'Source: Pegel')
                assert report.rows[0].attribution_url==('https://yubhub.co' if source=='yubhub' else 'https://pegel.berlin/jobs/fixture')
                assert len(report.observations)==1
                native=report.observations[0]
                assert native.source==source and native.source_record_id
                assert native.attribution==report.rows[0].attribution
                assert native.attribution_url==report.rows[0].attribution_url
                assert native.job.description_text=='Remote software engineering role'
                from job_scout.export.csv_exporter import export_row
                exported=export_row(native.job)
                assert exported["Job Platform"]=="Smartrecruiters"
                assert exported["Job Link"]==str(native.job.apply_url)
                assert exported["Job Description"]==("Remote software engineering role\n\nData by YubHub (https://yubhub.co)" if source=="yubhub" else "Remote software engineering role")
                assert export_row(native.job)==exported
                if source=="yubhub":
                    bad=native.job.model_copy(update={"raw_metadata":{"free_index_discovery":{"index_source":"yubhub"}}})
                    with pytest.raises(ValueError,match="credit evidence"):
                        export_row(bad)
                    from types import SimpleNamespace

                    from job_scout.orchestration.daily_batch import _freshness_disposition
                    assert _freshness_disposition(None,SimpleNamespace(
                        job=bad,lifecycle_blocks_publication=False,greenhouse_pair_held=False,
                    ))=="provider_publication_paused"
                assert native.job.raw_metadata["free_index_discovery"]["index_source"]==source
                assert native.job.id==native.match.job_id
                assert native.form.status=='visible_application_controls'
                assert native.form.form_url==report.rows[0].url and native.form.body_sha256
                assert native.detail_observed_at<=native.match.evaluated_at<=native.form_observed_at
                assert canonical not in repr(report)
                if source=="yubhub" and case=="success":
                    _rehearse_shared_delivery(monkeypatch,tmp_path,native,brief)
            else:
                assert report.verified==0 and not report.rows and not report.observations
                if case=='conflict':
                    assert not employer
            before=len(employer)
            with pytest.raises(IndexJournalHeld): run()
            assert len(employer)==before and len(requests)==1

def _rehearse_shared_delivery(monkeypatch,tmp_path,native,brief):
    """Use the existing inventory and receipt writer on actual settled-page fixture evidence."""
    from collections import Counter
    from datetime import datetime

    from job_scout.domain.daily_batch import DailyBatchRequest
    from job_scout.headcountlabs_verify import _commit_admitted_core_jobs
    from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
    from job_scout.sourcing_plan import evaluate_recent_inventory
    from job_scout.storage import daily_batches
    from job_scout.storage.daily_batches import DailyBatchStore
    from job_scout.storage.sqlite import SQLiteRepository

    class FixtureDateTime(datetime):
        @classmethod
        def now(cls,tz=None):
            return JAN.replace(tzinfo=None) if tz is None else JAN.astimezone(tz)

    monkeypatch.setattr(daily_batches,"datetime",FixtureDateTime)
    repo=SQLiteRepository(tmp_path/"keyless-native.sqlite")
    job=native.job
    identity=(job.source,job.source_board_id,job.source_job_id)
    assert _commit_admitted_core_jobs(repo,{identity:job},Counter())==1
    _,ids=evaluate_recent_inventory(repository=repo,brief=brief,retention_hours=72,evaluated_at=JAN)
    assert ids==[job.id] or tuple(ids)==(job.id,)
    store=DailyBatchStore(repo)
    request=DailyBatchRequest(
        client_id=brief.client_id,destination=str(tmp_path/"keyless-native.csv"),
        idempotency_key="keyless-native",requested_quota=1,include_needs_review=False,
        max_posting_age_hours=72,unknown_posting_age_policy="reject",
        freshness_evaluated_at=JAN,evidence_scope_id="keyless-native",evaluation_id="keyless-native",
        candidate_job_ids=ids,evidence_sha256=store.evidence_digest(brief.client_id,ids),
    )
    batch=prepare_daily_batch(repository=repo,request=request)
    assert batch.selected_count==1
    frozen=store.export_rows(batch.batch_id)
    assert frozen[0]["Job Link"]==native.form.form_url
    assert frozen[0]["Job Description"].endswith("Data by YubHub (https://yubhub.co)")
    assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id).status=="delivered"
    assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id).status=="delivered"
    assert store.export_rows(batch.batch_id)==frozen
    assert (tmp_path/"keyless-native.csv").read_text().count(native.form.form_url)==1
    assert _commit_admitted_core_jobs(repo,{identity:job},Counter())==0
    next_request=request.model_copy(update={"idempotency_key":"keyless-native-next",
        "evidence_sha256":store.evidence_digest(brief.client_id,ids)})
    assert prepare_daily_batch(repository=repo,request=next_request).selected_count==0
