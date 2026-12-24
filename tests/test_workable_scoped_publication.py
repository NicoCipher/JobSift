"""Both Workable discovery routes reuse one actual bounded widget observation."""
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_workable_private_review import KEY
from test_workable_publication_proof import DETAIL, FORM, URL, WIDGET, Fixture

from job_scout import headcountlabs, source_discovery, workable_private_review
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

OTHER=URL.replace("WORKABLE001","WORKABLE002")
OTHER_DETAIL=DETAIL.replace("WORKABLE001","WORKABLE002")


@pytest.mark.parametrize("scenario",["index_only","board_only","same_post","both","blocked","stale","unknown","boardless","mixed_shortlink","wrong_shortlink","throttle"])
def test_shared_workable_scope_reuses_widget_and_receipt(repo,monkeypatch,tmp_path,scenario):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=8)
    monkeypatch.setattr(workable_private_review,"WORKABLE_SCOPED_REVIEW_ALLOWED_BOARDS",frozenset({"flosum"}))
    for key,value in {"JOBSIFT_WORKABLE_CANARY_ENABLED":"true","JOBSIFT_WORKABLE_PUBLISH_ENABLED":"false" if scenario=="blocked" else "true",
        "JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID":brief.client_id,"JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID":dest.destination_id}.items():
        monkeypatch.setenv(key,value)
    index=scenario in {"index_only","same_post","both","boardless","mixed_shortlink","wrong_shortlink","blocked"}
    direct=scenario not in {"index_only","boardless","mixed_shortlink","wrong_shortlink","blocked"}
    grant=replace(grant,provider_boards=(("workable",frozenset({"flosum"})),),board_discovery_enabled=direct)
    index_url="https://apply.workable.com/j/WORKABLE001/apply" if scenario=="boardless" else URL
    record=_hcl_record("indexed-workable",index_url,"workable",country="US",source_posting_id="WORKABLE001")
    record["postings"][0]["application_url"]["value"]=index_url if scenario=="boardless" else URL+"/apply"
    if scenario in {"mixed_shortlink","wrong_shortlink"}:
        record["postings"][0]["application_url"]["value"] = "https://apply.workable.com/j/" + ("WORKABLE001" if scenario == "mixed_shortlink" else "WORKABLE002") + "/apply/"
    fixture=Fixture()
    calls=[]
    def respond(req):
        calls.append(str(req.url));assert req.method=="GET"
        if str(req.url)==WIDGET:
            if scenario=="throttle":return httpx.Response(429,headers={"Retry-After":"60"})
            return httpx.Response(200,json={"jobs":[fixture.row]+([fixture.row|{"shortcode":"WORKABLE002","title":"Senior Backend Software Engineer"}] if scenario=="both" else [])})
        if str(req.url)==DETAIL:
            detail=dict(fixture.detail)
            if scenario in {"stale","unknown"}:detail["published"]="2026-12-01T00:00:00Z" if scenario=="stale" else "2026-12-23"
            return httpx.Response(200,json=detail)
        if str(req.url)==OTHER_DETAIL:
            return httpx.Response(200,json={**fixture.detail,"shortcode":"WORKABLE002","title":"Senior Backend Software Engineer","description":"<p>Develop databases. All meetings virtual.</p>"})
        if str(req.url) in {URL,OTHER}:return httpx.Response(200,text=f'<a href="{req.url}/apply">Apply</a>',headers={"content-type":"text/html"})
        if str(req.url) in {URL+"/apply",OTHER+"/apply"}:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":1 if index else 0})
        return httpx.Response(200,json={"data":[record] if index else [],"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=brief,delay_seconds=0,clock=lambda:NOW)
    def invoke():return source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=32,enable_headcountlabs=True,now=NOW,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
    if scenario=="blocked":
        from job_scout.deferred_review_store import PrivateReviewUnavailable
        with pytest.raises(PrivateReviewUnavailable):invoke()
        assert calls==[]
        return
    result=invoke()
    provider_calls=[x for x in calls if "workable.com" in x]
    expected=2 if scenario=="both" else 1 if scenario in {"index_only","board_only","same_post","mixed_shortlink"} else 0
    assert result["headcountlabs"]["workable_publication_prepared"]==expected, provider_calls
    assert sheet.append_calls==0
    if expected:
        assert provider_calls[:4]==[WIDGET,DETAIL,URL,URL+"/apply"]
        assert provider_calls.count(WIDGET)==1 and provider_calls.count(DETAIL)==1
        assert len(provider_calls)==(7 if scenario=="both" else 4)
        independent=SQLiteRepository(repo.path,initialized_only=True)
        batch=DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count==expected
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert sheet.append_calls==1
    elif scenario in {"stale","unknown"}:assert provider_calls==[WIDGET,DETAIL]
    elif scenario=="throttle":assert provider_calls==[WIDGET]
    else:assert provider_calls==[]
