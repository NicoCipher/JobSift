"""Broad disposable automatic provider coverage through the existing pipeline."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_optional_publication_evidence import (
    ANCHOR,
    BREEZY_APPLY,
    BREEZY_DETAIL,
    BREEZY_FEED,
    BREEZY_POST,
    BREEZY_URL,
    FORM,
    GEM_API,
    GEM_FEED,
    GEM_FORM,
    GEM_PAYLOAD,
    GEM_URL,
    PERSONIO_APPLY,
    PERSONIO_FEED,
    PERSONIO_URL,
    PIN_APPLY,
    PIN_DETAIL,
    PIN_FEED,
    PIN_FORM,
    PIN_POST,
    PIN_URL,
    REC_APPLY,
    REC_FEED,
    REC_FORM,
    REC_URL,
    SCOPES,
    TT_APPLY,
    TT_DETAIL,
    TT_FEED,
    TT_FORM,
    TT_URL,
    WK_DETAIL,
    WK_URL,
    WK_WIDGET,
    Fixture,
    breezy_page,
    feed_item,
    personio_page,
    pin_page,
    rec_page,
    tt_page,
)
from test_personio_private_review import record as personio_record
from test_teamtailor_private_review import POST as TT_POST
from test_workable_private_review import KEY

from job_scout import (
    breezy_private_review,
    delivery_profiles,
    gem_private_review,
    headcountlabs,
    live_runner,
    personio_private_review,
    pinpoint_private_review,
    source_discovery,
    teamtailor_private_review,
    workable_private_review,
)
from job_scout.orchestration import daily_batch as delivery
from job_scout.storage import daily_batches, sqlite
from job_scout.storage.daily_batches import DailyBatchStore


@pytest.mark.parametrize("route",["board","index","both"])
@pytest.mark.parametrize("sets_cookie",[False,True])
def test_all_seven_optional_providers_run_automatic_shared_pipeline(repo,monkeypatch,tmp_path,route,sets_cookie):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=15)
    scopes=[(provider,frozenset({board})) for provider,board,country in [line.split('|') for line in SCOPES]]
    for provider,boards in scopes:
        modules={"teamtailor":teamtailor_private_review,"pinpoint":pinpoint_private_review,"gem":gem_private_review,
                 "personio":personio_private_review,"breezy":breezy_private_review,"workable":workable_private_review}
        if provider in modules:
            name="WORKABLE_SCOPED_REVIEW_ALLOWED_BOARDS" if provider=="workable" else f"{provider.upper()}_PRIVATE_REVIEW_ALLOWED_BOARDS"
            monkeypatch.setattr(modules[provider],name,boards)
    for key,value in {"JOBSIFT_WORKABLE_CANARY_ENABLED":"true","JOBSIFT_WORKABLE_PUBLISH_ENABLED":"true",
        "JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID":brief.client_id,"JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID":dest.destination_id}.items():monkeypatch.setenv(key,value)
    profiles=delivery_profiles.ClientDeliveryProfileStore(repo);old=profiles.get(brief.client_id,dest.destination_id)
    profiles.upsert(client_id=old.client_id,destination_id=old.destination_id,sourcing_plan_id=old.sourcing_plan_id,
        daily_quota=20,timezone=old.timezone,status="active",delivery_mode="auto")
    slot=int(NOW.timestamp())//(8*3600);slot+=(-slot)%4
    start=datetime.fromtimestamp(slot*8*3600,tz=UTC)+timedelta(minutes=50)
    clock={"now":start}
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock["now"].astimezone(tz) if tz else clock["now"].replace(tzinfo=None)
    for mod in (daily_batches,sqlite,live_runner,delivery_profiles):monkeypatch.setattr(mod,"datetime",Clock)
    calls=[];fixture=Fixture()
    index_leads=[]
    for provider,url,post,apply,title in [
        ("breezy",BREEZY_URL,BREEZY_POST,BREEZY_APPLY,"Senior Software Engineer"),
        ("gem",GEM_URL,"post_001",GEM_URL,"Senior Software Engineer"),
        ("pinpoint",PIN_URL,PIN_POST,PIN_APPLY,"Senior Software Engineer"),
        ("teamtailor",TT_URL,TT_POST,TT_APPLY,"Senior Software Engineer"),
        ("recruitee",REC_URL,"2886556",REC_APPLY,"Full-Stack Software Engineer"),
        ("workable",WK_URL,"WORKABLE001",WK_URL+"/apply","Senior Software Engineer")]:
        row=_hcl_record("indexed-"+provider,url,provider,country="US",source_posting_id=post,title=title)
        row["postings"][0]["application_url"]["value"]=apply
        index_leads.append(row)
    index_leads.insert(3,personio_record(country="US"))
    def respond(req):
        url=str(req.url);calls.append(url);assert req.method=="GET"
        if url==PIN_FEED:return httpx.Response(200,json={"data":[{"path":f"/en/postings/{PIN_POST}","url":PIN_URL,"title":PIN_DETAIL["title"],"job":{"id":"123"},"workplace_type":"remote"}]})
        if url==PIN_URL:return pin_page({**PIN_DETAIL,"hiringOrganization":{"name":"Pinpoint Fixture"}},link=PIN_APPLY)
        if url==PIN_APPLY:return httpx.Response(200,text=PIN_FORM,headers={"content-type":"text/html"})
        if url==GEM_FEED:return httpx.Response(200,json=[GEM_PAYLOAD])
        if url==GEM_API:return httpx.Response(200,json=GEM_PAYLOAD)
        if url==GEM_URL:return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html"})
        if url==TT_FEED:return httpx.Response(200,text="<rss><channel>"+feed_item(TT_URL)+"</channel></rss>")
        if url==TT_URL:return tt_page({**TT_DETAIL,"identifier":{**TT_DETAIL["identifier"],"name":"Teamtailor Fixture"},"hiringOrganization":{"name":"Teamtailor Fixture"}},extra=ANCHOR)
        if url==TT_APPLY:return httpx.Response(200,text=TT_FORM,headers={"content-type":"text/html"})
        if url==REC_FEED:return httpx.Response(200,text=f"<jobs><job><reference>offer-synthetic:2886556</reference><company_id>131599</company_id><title>Full-Stack Software Engineer</title><remote>true</remote><hybrid>false</hybrid><url>{REC_URL}</url><posted>2026-12-22T07:00:00+00:00</posted></job></jobs>")
        if url in {REC_URL,REC_APPLY}:return httpx.Response(200,text=rec_page(day=(clock["now"]-timedelta(days=1 if clock["now"].hour>=12 else 2)).date().isoformat(),extra=REC_FORM if url==REC_APPLY else "",detail_changes={"applicantLocationRequirements":[{"@type":"Country","name":"United States"}],"description":"<p>Build commerce software. Fully remote in United States.</p>"}),headers={"content-type":"text/html"})
        if url==PERSONIO_FEED:return httpx.Response(200,text="<workzag-jobs><position><id>1234567</id><name>Senior Software Engineer</name></position></workzag-jobs>")
        if url==PERSONIO_URL:return personio_page(age=1,country="US")
        if url==PERSONIO_APPLY:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        if url==BREEZY_FEED:return httpx.Response(200,json=[{"id":BREEZY_POST,"friendly_id":BREEZY_POST+"-software-engineer","name":"Senior Software Engineer","locations":[{"is_remote":True}]}])
        if url==BREEZY_URL:return breezy_page({**BREEZY_DETAIL,"hiringOrganization":{"name":"Breezy Fixture"},"jobLocation":{"address":{"addressCountry":"US"}},"applicantLocationRequirements":{"@type":"Country","name":"United States"}},link=BREEZY_APPLY)
        if url==BREEZY_APPLY:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        if url in {WK_WIDGET,WK_DETAIL,WK_URL,WK_URL+"/apply"}:return fixture.handler(req)
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":len(index_leads) if route!="board" else 0})
        assert route!="board" and req.url.path=="/v1/jobs"
        return httpx.Response(200,json={"data":index_leads,"next_cursor":None})
    def public_response(req):
        is_employer = req.url.host != "api.headcountlabs.com"
        if is_employer:
            assert "cookie" not in req.headers and "authorization" not in req.headers
        response = respond(req)
        if is_employer and sets_cookie:
            response.headers["Set-Cookie"] = "anonymous_fixture=1; Path=/; Secure"
        return response
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(public_response),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=brief,delay_seconds=0,clock=lambda:clock["now"])
    observed=set();results=[]; selected_total=0; initial_rows=len(sheet.values)
    slot_count=2 if route=="index" else 4
    for n in range(slot_count):
        clock["now"]=start+timedelta(hours=(16 if route=="index" else 8)*n)
        g=replace(grant,provider_boards=tuple(scopes),board_discovery_enabled=route!="index",rotation_stride=2 if route=="index" else 1,expected_region="us" if route=="index" else None,expires_at=clock["now"]+timedelta(hours=1),
                  reservation_id=str(uuid4()),reservation_sha256="a"*64,config=replace(grant.config,prepare_for_auto_profile=True))
        before=len(calls);append_before=sheet.append_calls
        def deny_gateway(*_a,**_k):pytest.fail("acquisition touched a sheet")
        with monkeypatch.context() as patch:
            patch.setattr(live_runner,"GoogleSheetsGateway",deny_gateway);patch.setattr(delivery,"GoogleSheetsGateway",deny_gateway)
            r=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
                output=tmp_path/"report.json",max_health_checks=60,enable_headcountlabs=True,now=clock["now"],
                headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
                deferred_review_binding=(g.client_id,g.profile_id,KEY),publication_preparation_grant=g)
        rr=r["headcountlabs"];results.append(rr)
        ats_calls=[u for u in calls[before:] if "api.headcountlabs.com" not in u]
        if route=="both":
            assert len(ats_calls)<=g.max_requests
        elif route=="index":
            assert len(ats_calls)==(12 if n==0 else 4), (n,ats_calls,rr)
            assert rr["retry_required"]==int(n==0)
        else:
            assert rr["board_scope_count"]==7 and rr["ideal_board_revisit_hours"]==32
            assert len(ats_calls)==(6 if n<3 else 4)
        assert sheet.append_calls==append_before
        batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
        if route=="both" and batch is None:
            continue
        assert batch is not None, (n, rr, calls[before:], observed)
        selected_ids={item.representative_job_id for item in batch.items}
        observed.update(p.source for p in batch.request.employer_publication_proofs if p.job_id in selected_ids)
        selected_total+=batch.selected_count
        assert batch.request.managed_proof_delivery_mode=="auto"
        with monkeypatch.context() as patch:
            patch.setattr(live_runner,"GoogleSheetsGateway",lambda:sheet);patch.setattr(delivery,"GoogleSheetsGateway",lambda:sheet)
            live_runner.run_once(replace(g.config,prepare_for_auto_profile=False),repository=repo,brief_override=brief,plan_id_override=old.sourcing_plan_id,
                brief_revision_id_override=batch.request.brief_revision_id,brief_sha256_override=batch.request.brief_sha256)
        assert DailyBatchStore(repo).get(batch.batch_id).status=="delivered"
    assert observed==set(dict(scopes)), (observed,results)
    if route=="both":
        assert 1 <= sheet.append_calls <= slot_count
        feeds = {TT_FEED, PIN_FEED, GEM_FEED, REC_FEED, BREEZY_FEED, PERSONIO_FEED, WK_WIDGET}
        assert feeds.intersection(calls)
        assert len({tuple(row) for row in sheet.values[initial_rows:]}) == 7
        assert any("/v1/jobs?" in url for url in calls)
    else:
        assert sheet.append_calls==slot_count
    assert selected_total==7 and len(sheet.values)-initial_rows==7
