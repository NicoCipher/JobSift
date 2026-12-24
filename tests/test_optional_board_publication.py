"""Pinpoint and Gem direct-board discoveries use the same existing receipt."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_gem_private_review import API as GEM_API
from test_gem_private_review import PAYLOAD as GEM_PAYLOAD
from test_gem_private_review import URL as GEM_URL
from test_gem_publication_proof import FORM as GEM_FORM
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_pinpoint_discovery_preparation import FORM as PIN_FORM
from test_pinpoint_private_review import BOARD as PIN_BOARD
from test_pinpoint_private_review import DETAIL as PIN_DETAIL
from test_pinpoint_private_review import POST as PIN_POST
from test_pinpoint_private_review import URL as PIN_URL
from test_pinpoint_private_review import page as pin_page
from test_workable_private_review import KEY

from job_scout import headcountlabs, source_discovery
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

PIN_FEED=f"https://{PIN_BOARD}.pinpointhq.com/postings.json"
PIN_APPLY=PIN_URL+"/applications/new"
GEM_FEED="https://api.gem.com/job_board/v0/gem-fixture/job_posts/"


@pytest.mark.parametrize("provider,scenario", [("pinpoint","good"),("pinpoint","same_post"),("pinpoint","stale_detail"),("pinpoint","wrong_title"),
    ("pinpoint","duplicate"),("gem","good"),("gem","same_post"),("gem","stale_list"),("gem","alias"),("gem","changed_parent"),("gem","throttle")])
def test_optional_provider_board_uses_existing_scoped_runtime(repo,monkeypatch,tmp_path,provider,scenario):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=7)
    board=PIN_BOARD if provider=="pinpoint" else "gem-fixture"
    grant=replace(grant,provider_boards=((provider,frozenset({board})),),board_discovery_enabled=True)
    pin_row={"path":f"/en/postings/{PIN_POST}","url":PIN_URL,"title":PIN_DETAIL["title"],"job":{"id":"123"},"workplace_type":"remote"}
    gem_row=dict(GEM_PAYLOAD)
    record = _hcl_record("indexed-same", PIN_URL if provider=="pinpoint" else GEM_URL, provider,
                         country="US", source_posting_id=PIN_POST if provider=="pinpoint" else "post_001")
    record["postings"][0]["application_url"]["value"] = PIN_APPLY if provider=="pinpoint" else GEM_URL
    calls=[]
    def respond(req):
        calls.append(str(req.url)); assert req.method=="GET"
        if str(req.url)==PIN_FEED:
            return httpx.Response(200,json={"data":[pin_row,pin_row] if scenario=="duplicate" else [pin_row]})
        if str(req.url)==PIN_URL:
            detail={**PIN_DETAIL,"hiringOrganization":{"name":"Fixture"}}
            if scenario=="stale_detail": detail["datePosted"]=(NOW-timedelta(hours=73)).isoformat()
            if scenario=="wrong_title": detail["title"]="Senior Backend Engineer"
            return pin_page(detail,link=PIN_APPLY)
        if str(req.url)==PIN_APPLY:
            return httpx.Response(200,text=PIN_FORM,headers={"content-type":"text/html"})
        if str(req.url)==GEM_FEED:
            if scenario=="throttle": return httpx.Response(429,headers={"Retry-After":"60"})
            rows=[gem_row]
            if scenario=="stale_list": rows=[{**gem_row,"first_published_at":(NOW-timedelta(hours=73)).isoformat()}]
            if scenario=="alias": rows.append({**gem_row,"id":"alias","absolute_url":GEM_URL.replace("post_001","alias")})
            return httpx.Response(200,json=rows)
        if str(req.url)==GEM_API:
            return httpx.Response(200,json={**GEM_PAYLOAD,**({"internal_job_id":"changed"} if scenario=="changed_parent" else {})})
        if str(req.url)==GEM_URL:
            return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics": return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count": return httpx.Response(200,json={"count":1 if scenario=="same_post" else 0})
        assert req.url.path=="/v1/jobs" and scenario=="same_post"
        return httpx.Response(200,json={"data":[record],"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=brief,delay_seconds=0,clock=lambda:NOW)
    report=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=28,enable_headcountlabs=True,now=NOW,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
    provider_calls=[url for url in calls if "pinpointhq.com" in url or "gem.com" in url]
    if scenario!="same_post":
        assert provider_calls[0]==(PIN_FEED if provider=="pinpoint" else GEM_FEED)
    expected=1 if scenario in {"good","same_post"} else 0
    assert report["headcountlabs"][f"{provider}_publication_prepared"]==expected, (provider_calls, report["headcountlabs"])
    assert report["headcountlabs"]["board_publication_requests"]==(1 if scenario=="same_post" else len(provider_calls))
    assert sheet.append_calls==0
    if expected:
        detail_calls=[PIN_URL,PIN_APPLY] if provider=="pinpoint" else [GEM_API,GEM_URL]
        feed=PIN_FEED if provider=="pinpoint" else GEM_FEED
        assert provider_calls==(detail_calls+[feed] if scenario=="same_post" else [feed]+detail_calls)
        independent=SQLiteRepository(repo.path,initialized_only=True)
        batch=DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count==1
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert sheet.append_calls==1
    else:
        assert (PIN_APPLY if provider=="pinpoint" else GEM_URL) not in provider_calls


@pytest.mark.parametrize("scenario", ["both_open", "first_throttled"])
def test_one_reserved_slice_reaches_two_approved_boards(repo,monkeypatch,tmp_path,scenario):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=15)
    grant=replace(grant,provider_boards=(("pinpoint",frozenset({PIN_BOARD})),("gem",frozenset({"gem-fixture"}))),board_discovery_enabled=True)
    calls=[]
    def respond(req):
        url=str(req.url);calls.append(url);assert req.method=="GET"
        if url==GEM_FEED:
            if scenario=="first_throttled":return httpx.Response(429,headers={"Retry-After":"60"})
            return httpx.Response(200,json=[GEM_PAYLOAD])
        if url==GEM_API:return httpx.Response(200,json=GEM_PAYLOAD)
        if url==GEM_URL:return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html"})
        if url==PIN_FEED:
            return httpx.Response(200,json={"data":[{"path":f"/en/postings/{PIN_POST}","url":PIN_URL,"title":PIN_DETAIL["title"],"job":{"id":"123"},"workplace_type":"remote"}]})
        if url==PIN_URL:return pin_page({**PIN_DETAIL,"hiringOrganization":{"name":"Fixture"}},link=PIN_APPLY)
        if url==PIN_APPLY:return httpx.Response(200,text=PIN_FORM,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":0})
        raise AssertionError("empty index must not fetch records")
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=brief,delay_seconds=0,clock=lambda:NOW)
    report=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=60,enable_headcountlabs=True,now=NOW,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
    assert calls.count(GEM_FEED)==calls.count(PIN_FEED)==1
    provider_calls=[url for url in calls if "pinpointhq.com" in url or "gem.com" in url]
    expected=2 if scenario=="both_open" else 1
    assert len(provider_calls)==(6 if expected==2 else 4)
    assert report["headcountlabs"]["board_publication_requests"]==len(provider_calls)
    assert report["headcountlabs"]["board_scope_count"]==2
    assert report["headcountlabs"]["ideal_board_revisit_hours"]==8
    assert report["headcountlabs"]["pinpoint_publication_prepared"]==1
    assert report["headcountlabs"]["gem_publication_prepared"]==expected-1
    batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
    assert batch.selected_count==expected and sheet.append_calls==0
    assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
    assert sheet.append_calls==1


@pytest.mark.parametrize("first_status", [200,429])
def test_unused_reserved_board_checks_reach_next_approved_group(repo,monkeypatch,tmp_path,first_status):  # noqa: F811
    """A quiet/throttled first group must not waste the already reserved seven GETs."""
    from datetime import UTC, datetime

    from test_teamtailor_board_publication import feed_item
    from test_teamtailor_private_review import BOARD as TT_BOARD
    from test_teamtailor_private_review import DETAIL as TT_DETAIL
    from test_teamtailor_private_review import URL as TT_URL
    from test_teamtailor_private_review import page as tt_page
    from test_teamtailor_publication_proof import ANCHOR
    from test_teamtailor_publication_proof import APPLY as TT_APPLY
    from test_teamtailor_publication_proof import FORM as TT_FORM

    from job_scout.storage import daily_batches, sqlite

    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=15)
    slot=int(NOW.timestamp())//(8*3600)
    slot+=(-slot)%2
    at=datetime.fromtimestamp(slot*8*3600,tz=UTC)+timedelta(minutes=44)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return at.astimezone(tz) if tz else at.replace(tzinfo=None)
    monkeypatch.setattr(daily_batches,"datetime",Clock)
    monkeypatch.setattr(sqlite,"datetime",Clock)
    grant=replace(grant,board_discovery_enabled=True,expires_at=at+timedelta(hours=1))
    tt_feed=f"https://{TT_BOARD}.teamtailor.com/jobs.rss"
    calls=[]
    def respond(req):
        url=str(req.url);calls.append(url);assert req.method=="GET"
        if url==GEM_FEED:
            return httpx.Response(first_status,json=[])
        if url==PIN_FEED:return httpx.Response(200,json={"data":[]})
        if url==tt_feed:return httpx.Response(200,text="<rss><channel>"+feed_item(TT_URL)+"</channel></rss>")
        if url==TT_URL:
            detail={**TT_DETAIL,"datePosted":(at-timedelta(hours=1)).isoformat()}
            return tt_page(detail,published=detail["datePosted"],modified=at.isoformat(),extra=ANCHOR)
        if url==TT_APPLY:return httpx.Response(200,text=TT_FORM,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":0})
        pytest.fail("empty index must not fetch jobs")
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=brief,delay_seconds=0,clock=lambda:at)
    report=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=60,enable_headcountlabs=True,now=at,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
    employer=[u for u in calls if "api.headcountlabs.com" not in u]
    assert employer==[GEM_FEED,PIN_FEED,tt_feed,TT_URL,TT_APPLY],(employer,report["headcountlabs"])
    assert report["headcountlabs"]["board_publication_requests"]==5
    assert report["headcountlabs"]["teamtailor_publication_prepared"]==1
    batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
    assert batch.selected_count==1 and sheet.append_calls==0
    assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
    assert sheet.append_calls==1
