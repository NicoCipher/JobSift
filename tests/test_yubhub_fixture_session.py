"""Exact typed YubHub mock source, shared quota, and employer qualification proof."""

from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import pytest
from test_free_job_indexes import _eu_brief, _us_brief
from test_shared_quota_v2_fixture import EGRESS, NOW, _seed_fixture

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.free_job_indexes import fetch_yubhub, verify_free_index_leads
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.source_discovery import candidate_from_url
from job_scout.sourcing_plan import evaluate_recent_inventory
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.yubhub_fixture_session import (
    TrustedYubHubFixtureEvidence,
    YubHubFixturePage,
    YubHubFixtureSession,
)

US=YubHubFixturePage("us","/search",(("q","software engineer"),("country","US"),("arrangement","remote")))
EU=YubHubFixturePage("europe","/search",(("q","software engineer"),("country","DE"),("arrangement","remote")))
FACET=YubHubFixturePage("europe","/stats/by-facet/skill/python",())
SOURCE=ProposedSource.YUBHUB


def _evidence(*pages,ordinal=1):
    return TrustedYubHubFixtureEvidence(SOURCE,EGRESS[SOURCE],ordinal,pages)


def _row(ident,board,posting,loc):
    return {"id":ident,"title":"Software Engineer","company":"Fixture","location":loc,
            "work_arrangement":"remote","source_url":f"https://job-boards.greenhouse.io/{board}/jobs/{posting}",
            "enriched_at":int(NOW.timestamp()*1000)}


def test_exact_yubhub_us_eu_shared_source_quota_and_disposable_delivery(tmp_path, monkeypatch):
    from job_scout.storage import daily_batches

    class FixtureDeliveryTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", FixtureDeliveryTime)
    guard,store,_,_,_=_seed_fixture(tmp_path,records=4,requests=3)
    us=_row("synthetic-us","fixtureus",101,"Remote, United States")
    eu=_row("synthetic-eu","fixtureeu",202,"Remote, Germany")
    unadmitted=_row("synthetic-held","fixtureheld",303,"Remote, Germany")
    alternate={**us,"id":"synthetic-alt","source_url":None,"apply_url":us["source_url"]}
    for lead in (us,eu):
        candidate=candidate_from_url(lead["source_url"])
        store.observe_candidate(**candidate,discovery_source="fixture-reviewed",crawl_id="synthetic",
            query_id="fixture",captured_at="20261225084300",discovered_url=lead["source_url"],observed_at=NOW)
        store.record_health(target_identity=candidate["target_identity"],checked_at=NOW,result={
            "classification":"active","request_count":1,"http_status":200,"current_postings":1,
            "inventory_exact":True,"error":None})
    approved={target.target_identity:target.company_hint for target in store.admitted_targets(now=NOW)}
    session=YubHubFixtureSession(guard,_evidence(US,EU))
    index_calls=[]
    def index(request):
        assert request.url.host=="api.yubhub.co" and request.url.path=="/search"
        assert not any(h in request.headers for h in ("Authorization","Cookie","X-API-Key"))
        if request.url.params["country"]=="US":
            assert guard.diagnostics()["yub_pending"]==4
            rows=[us,alternate]
        else:
            assert request.url.params["country"]=="DE"
            assert guard.diagnostics()["yub_pending"]==2
            rows=[eu,unadmitted]
        index_calls.append(request.method)
        return httpx.Response(200,json={"data":{"jobs":rows}})
    with httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as client:
        fetched=fetch_yubhub(client,store=store,now=NOW,enabled=True,facets=(),
            searches=(("us",dict(US.query)),("europe",dict(EU.query))),
            max_records=4,max_requests=2,fixture_session=session)
    assert fetched.requests_made==len(index_calls)==2 and fetched.raw_rows==4
    state=guard.diagnostics()
    assert state["yub_confirmed"]==4 and state["yub_pending"]==0 and state["yub_requests"]==2
    assert state["hcl_requests"]==1 and state["pegel_requests"]==0
    admitted=[replace(lead,employer=approved[lead.ats_candidate["target_identity"]]) for lead in fetched.leads if lead.ats_candidate
              and lead.ats_candidate["target_identity"] in approved]
    assert [lead.record_id for lead in admitted]==["synthetic-us","synthetic-eu"]
    employer_calls=[]
    def employer(request):
        jobs={"/v1/boards/fixtureus/jobs/101":us,"/v1/boards/fixtureeu/jobs/202":eu}
        row=jobs[request.url.path]
        employer_calls.append(request.method)
        return httpx.Response(200,json={"id":int(row["source_url"].split("/")[-1]),
            "title":"Software Engineer","location":{"name":row["location"]},
            "absolute_url":row["source_url"],"content":"<p>Remote engineering role. Build backend software and APIs.</p>",
            "first_published":(NOW-timedelta(hours=6)).isoformat()})
    with httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as client:
        outcomes=verify_free_index_leads(admitted,client=client,now=NOW,
            us_brief=_us_brief(),europe_brief=_eu_brief(),max_employer_requests=2)
    assert len(employer_calls)==2 and all(item.verification_status=="fixture_strong_match" for item in outcomes)
    assert {item.region for item in outcomes}=={"us","europe"}
    for outcome in outcomes:
        assert outcome.origin_source=="yubhub" and outcome.job is not None
        assert outcome.job.source=="greenhouse"
        assert outcome.job.raw_metadata["free_index_discovery"]["index_source"]=="yubhub"
        assert "headcountlabs_discovery" not in outcome.job.raw_metadata
        assert outcome.job.posted_at==NOW-timedelta(hours=6)
    repo=store.repository
    repo.upsert_jobs([item.job for item in outcomes])
    batches=DailyBatchStore(repo)
    for region,brief in (("us",_us_brief()),("europe",_eu_brief())):
        _,ids=evaluate_recent_inventory(repository=repo,brief=brief,retention_hours=72,evaluated_at=NOW)
        assert len(ids)==1
        path=tmp_path/f"fictional-{region}.csv"
        def prepare(key, brief=brief, path=path, ids=ids):
            return prepare_daily_batch(repository=repo,request=DailyBatchRequest(
                client_id=brief.client_id,destination=str(path),idempotency_key=key,
                requested_quota=2,include_needs_review=False,max_jobs_per_employer_per_batch=2,
                max_posting_age_hours=72,unknown_posting_age_policy="reject",
                freshness_evaluated_at=NOW,evidence_scope_id=key,evaluation_id=key,
                candidate_job_ids=ids,evidence_sha256=batches.evidence_digest(brief.client_id,ids)))
        batch=prepare(f"fictional-{region}")
        assert len(batch.items)==1
        assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id).status=="delivered"
        original=path.read_bytes()
        assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id).status=="delivered"
        assert path.read_bytes()==original
        assert not prepare(f"fictional-{region}-next").items


@pytest.mark.parametrize("case",["lost","malformed","duplicates","overreturn","429"])
def test_unknown_charge_overreturn_and_source_cooldown(tmp_path,case):
    guard,store,clock,_,_=_seed_fixture(tmp_path,records=3,requests=3)
    session=YubHubFixtureSession(guard,_evidence(FACET))
    calls=[]
    def response(request):
        assert request.url.path==FACET.path
        calls.append(request.method)
        if case=="lost":
            raise httpx.ReadTimeout("synthetic",request=request)
        if case=="malformed":
            return httpx.Response(200,json={"jobs":[]})
        if case=="duplicates":
            return httpx.Response(200,content=b'{"data":{"jobs":[],"jobs":[{}]}}')
        if case=="429":
            return httpx.Response(429,headers={"Retry-After":"1"})
        return httpx.Response(200,json={"data":{"jobs":[{}, {}, {}]}})
    with httpx.Client(transport=httpx.MockTransport(response),trust_env=False) as client:
        result=fetch_yubhub(client,store=store,now=NOW,enabled=True,
            facets=(("europe","skill","python"),),searches=(),max_requests=1,max_records=2,fixture_session=session)
        assert result.requests_made==1 and not result.leads
        again=fetch_yubhub(client,store=store,now=NOW,enabled=True,
            facets=(("europe","skill","python"),),searches=(),max_requests=1,max_records=1,fixture_session=session)
        assert again.requests_made==0
    state=guard.diagnostics()
    if case=="overreturn":
        assert state["halted"] and state["yub_confirmed"]==3 and result.raw_rows==3
    else:
        assert state["yub_pending"]==2 and state["yub_confirmed"]==0
    assert len(calls)==1
    if case=="429":
        assert result.cooldown_applied
        clock[0]+=timedelta(seconds=599)
        with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("cooldown GET")),trust_env=False) as mock:
            denied=fetch_yubhub(mock,store=store,now=NOW+timedelta(minutes=15),enabled=True,
                facets=(("europe","skill","python"),),searches=(),max_records=1,max_requests=1,
                fixture_session=YubHubFixtureSession(guard,_evidence(FACET,ordinal=2)))
        assert denied.requests_made==0 and guard.diagnostics()["yub_requests"]==1
        clock[0]+=timedelta(seconds=1)
        with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(200,json={"data":{"jobs":[]}})),trust_env=False) as mock:
            allowed=fetch_yubhub(mock,store=store,now=clock[0],enabled=True,
                facets=(("europe","skill","python"),),searches=(),max_records=1,max_requests=1,
                fixture_session=YubHubFixtureSession(guard,_evidence(FACET,ordinal=2)))
        assert allowed.requests_made==1 and guard.diagnostics()["yub_pending"]==2


def test_wrong_source_region_endpoint_query_and_replay_before_send(tmp_path):
    guard,store,_,_,_=_seed_fixture(tmp_path,records=3,requests=3)
    for bad in (replace(_evidence(US),source=ProposedSource.PEGEL),
                replace(_evidence(US),egress_scope_sha256=EGRESS[ProposedSource.PEGEL]),
                _evidence(YubHubFixturePage("us","/facet/skill/python.json",()))):
        with pytest.raises(ValueError,match="authority"):
            YubHubFixtureSession(guard,bad)
    session=YubHubFixtureSession(guard,_evidence(US))
    params={**dict(US.query),"page":1,"perPage":1}
    with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("fixture GET")),trust_env=False) as mock:
        for url,query,region in (
            ("https://feeds.yubhub.co/facet/skill/python.json",params,"us"),
            ("https://api.yubhub.co/search",{**params,"token":"canary"},"us"),
            ("https://api.yubhub.co/search",params,"europe"),
        ):
            assert session.reserve(mock,store,url,query,region=region) is None
        permit=session.reserve(mock,store,"https://api.yubhub.co/search",params,region="us")
    assert permit
    wrong=httpx.Response(200,request=httpx.Request("GET","https://other.example"),json={"data":{"jobs":[]}})
    correct=httpx.Response(200,request=httpx.Request("GET","https://api.yubhub.co/search",params=params),
                          json={"data":{"jobs":[]}})
    assert not session.settle(permit,wrong)
    assert not session.settle(permit,correct)
    assert guard.diagnostics()["yub_pending"]==1


def test_repeated_same_typed_page_in_one_session_no_second_request(tmp_path):
    guard,store,_,_,_=_seed_fixture(tmp_path,records=3,requests=3)
    session=YubHubFixtureSession(guard,_evidence(FACET))
    calls=[]
    def handler(request):
        calls.append(request.method)
        return httpx.Response(200,json={"data":{"jobs":[]}})
    with httpx.Client(transport=httpx.MockTransport(handler),trust_env=False) as mock:
        result=fetch_yubhub(mock,store=store,now=NOW,enabled=True,
            facets=(("europe","skill","python"),("europe","skill","python")),searches=(),
            max_records=2,max_requests=2,fixture_session=session)
    assert calls==["GET"] and result.requests_made==1
    assert guard.diagnostics()["yub_requests"]==1


@pytest.mark.parametrize("unexpected",[False,True])
def test_failed_fetch_observation_cannot_be_replaced_by_later_exact_response(tmp_path,unexpected):
    guard,store,_,_,_=_seed_fixture(tmp_path,records=3,requests=3)
    session=YubHubFixtureSession(guard,_evidence(US,EU))
    attempts=[]
    def lose(request):
        permit,expected_url=session._inflight
        assert request.url==expected_url and guard.diagnostics()["yub_pending"]==2
        attempts.append((permit,request))
        if unexpected:
            raise RuntimeError("synthetic unexpected transport failure")
        raise httpx.ReadTimeout("synthetic lost response",request=request)
    with httpx.Client(transport=httpx.MockTransport(lose),trust_env=False) as client:
        def fetch():
            return fetch_yubhub(client,store=store,now=NOW,enabled=True,facets=(),
                searches=(("us",dict(US.query)),("europe",dict(EU.query))),
                max_requests=1,max_records=2,fixture_session=session)
        if unexpected:
            with pytest.raises(RuntimeError,match="synthetic unexpected"):
                fetch()
        else:
            result=fetch()
            assert result.requests_made==1 and result.error=="network_error:ReadTimeout"
        assert len(attempts)==1
        permit,request=attempts[0]
        later=httpx.Response(200,request=request,json={"data":{"jobs":[]}})
        assert not session.settle(permit,later)
        assert not session.settle(permit,later)
        assert fetch().requests_made==0
    state=guard.diagnostics()
    assert state["yub_pending"]==2 and state["yub_confirmed"]==0 and state["yub_requests"]==1
