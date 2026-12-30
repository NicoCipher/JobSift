"""Eight-hour slots must not systematically skip stable exact employer vacancies."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_pinpoint_discovery_preparation import FORM
from test_pinpoint_private_review import BOARD, DETAIL, URL, page
from test_workable_private_review import KEY

from job_scout import (
    headcountlabs,
    pinpoint_private_review,
    source_discovery,
    teamtailor_private_review,
)
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage import daily_batches, sqlite
from job_scout.storage.daily_batches import DailyBatchStore

FEED=f"https://{BOARD}.pinpointhq.com/postings.json"
IDS=[str(UUID(int=900+i)) for i in range(8)]


@pytest.mark.parametrize("cap",[5,15])
@pytest.mark.parametrize("stride",[1,2])
def test_normal_entrypoint_visits_every_stable_listing_within_grant_checks(repo,monkeypatch,tmp_path,cap,stride):  # noqa: F811
    brief,sheet,dest,base=mixed_setup(repo,monkeypatch,tmp_path,cap=cap)
    tt_boards=frozenset({"tt-a","tt-b","tt-c"})
    monkeypatch.setattr(teamtailor_private_review,"TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS",tt_boards)
    monkeypatch.setattr(pinpoint_private_review,"PINPOINT_PRIVATE_REVIEW_ALLOWED_BOARDS",frozenset({BOARD}))
    grants=(("pinpoint",frozenset({BOARD})),("teamtailor",tt_boards))
    slot=int(NOW.timestamp())//(8*3600)//stride
    group_count=4 if cap==5 else 2
    revisit_hours=group_count*8*stride
    slot-=slot%group_count  # Pinpoint is the stable first board/group.
    at={"value":datetime.fromtimestamp(slot*8*3600*stride,tz=UTC)+timedelta(minutes=44)}
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return at["value"].astimezone(tz) if tz else at["value"].replace(tzinfo=None)
    monkeypatch.setattr(daily_batches,"datetime",Clock)
    monkeypatch.setattr(sqlite,"datetime",Clock)
    attempted=[];calls=[]
    rows=[{"path":f"/en/postings/{post}","url":f"https://{BOARD}.pinpointhq.com/en/postings/{post}",
           "title":"Senior Software Engineer","job":{"id":str(900+i)},"workplace_type":"remote"} for i,post in enumerate(IDS)]
    def respond(req):
        url=str(req.url);calls.append(url)
        if url==FEED:
            # Reverse source order periodically; exact coordinate sort is stable.
            return httpx.Response(200,json={"data":rows if len(attempted)%2 else rows[::-1]})
        if req.url.host==f"{BOARD}.pinpointhq.com":
            post=req.url.path.split('/')[3] if req.url.path.endswith('/applications/new') else req.url.path.rsplit('/',1)[-1]
            if req.url.path.endswith('/applications/new'):
                return httpx.Response(200,text=FORM.replace(URL,f"https://{BOARD}.pinpointhq.com/en/postings/{IDS[3]}"),headers={"content-type":"text/html"})
            attempted.append(post)
            if post!=IDS[3]:return httpx.Response(410)
            now=at["value"]
            detail={**DETAIL,"identifier":{"value":post},"datePosted":(now-timedelta(hours=1)).isoformat(),
                    "validThrough":(now+timedelta(days=1)).isoformat(),"hiringOrganization":{"name":"Fixture"}}
            return page(detail,link=url+"/applications/new")
        if req.url.host in {f"{board}.teamtailor.com" for board in tt_boards}:
            assert req.url.path=="/jobs.rss"
            return httpx.Response(200,text="<rss><channel></channel></rss>")
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":0})
        raise AssertionError("empty index must not fetch jobs")
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=brief,delay_seconds=0,clock=lambda:at["value"])
    first=at["value"]
    for visit in range(8):
        at["value"]=first+timedelta(hours=revisit_hours*visit)
        grant=replace(base,provider_boards=grants,board_discovery_enabled=True,expires_at=at["value"]+timedelta(hours=1),
                      reservation_id=str(uuid4()),reservation_sha256="a"*64,rotation_stride=stride,expected_region="us" if stride==2 else None)
        before=len(calls)
        result=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
            output=tmp_path/"report.json",max_health_checks=60,enable_headcountlabs=True,now=at["value"],
            headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
            deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
        employer=[x for x in calls[before:] if "pinpointhq.com" in x or "teamtailor.com" in x]
        assert len(employer)<=max(3,cap//2) and employer.count(FEED)==1
        assert employer.count("https://tt-a.teamtailor.com/jobs.rss")==int(cap==15)
        # Every spillover remains inside the existing reserved allowance and
        # visits each approved board at most once, without moving the primary.
        assert all(employer.count(f"https://{board}.teamtailor.com/jobs.rss")<=1 for board in tt_boards)
        batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
        if batch:
            assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert result["headcountlabs"]["board_publication_requests"]==len(employer)
        assert result["headcountlabs"]["ideal_board_revisit_hours"]==revisit_hours
        assert not result["headcountlabs"]["ideal_board_revisit_exceeds_freshness"]
    assert set(attempted)==set(IDS)
    assert sheet.append_calls==1
