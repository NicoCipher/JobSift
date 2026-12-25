"""Direct employer and indexed lead routes share one review and delivery receipt."""
from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_teamtailor_private_review import BOARD, DETAIL, POST, URL, page
from test_teamtailor_publication_proof import ANCHOR, APPLY, FORM
from test_workable_private_review import KEY

from job_scout import headcountlabs, source_discovery
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

FEED = f"https://{BOARD}.teamtailor.com/jobs.rss"
OTHER_URL = URL.replace(POST, "123457")
OTHER_APPLY = OTHER_URL + "/applications/new"


def feed_item(url, *, remote="fully", hours=1):
    return (f"<item><guid>{uuid4()}</guid><link>{url}</link><title>Software Engineer</title>"
            f"<pubDate>{format_datetime(NOW-timedelta(hours=hours))}</pubDate>"
            f"<remoteStatus>{remote}</remoteStatus></item>")


@pytest.mark.parametrize("scenario", ["board_only", "both", "same_post", "stale", "stale_detail", "closed", "throttle", "index_throttle", "deferred_index", "index_outage", "core_budget", "index_wrong_region", "index_wrong_role", "index_wrong_mode", "index_stale", "index_closed", "index_broken", "index_nonlisted", "index_not_current", "index_malformed_check", "index_duplicate_closed", "index_sibling_closed", "index_form_closed", "index_stale_employer", "index_closed_employer"])
def test_existing_discovery_combines_both_methods_safely(repo, monkeypatch, tmp_path, scenario):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, cap=5 if scenario in {"deferred_index", "core_budget"} else 7)
    grant = replace(grant, provider_boards=(("teamtailor", frozenset({BOARD})),), board_discovery_enabled=True)
    same_board_index = scenario.startswith("index_") and scenario not in {"index_throttle", "index_outage"}
    has_index = same_board_index or scenario in {"both", "same_post", "index_throttle", "deferred_index"}
    record = _hcl_record("indexed", URL, "teamtailor", country="US", source_posting_id=POST)
    record["postings"][0]["application_url"]["value"] = APPLY
    if scenario in {"index_wrong_region", "index_closed", "index_broken", "index_nonlisted", "index_malformed_check", "index_duplicate_closed", "index_sibling_closed"}:
        record["locations"][0]["value"]["country"] = "GB"
    if scenario == "index_wrong_role":
        record["title"]["value"] = "Graphic Designer"
    if scenario == "index_wrong_mode":
        record["work_arrangement"]["value"] = "hybrid"
    if scenario in {"index_stale", "index_stale_employer", "index_closed_employer"}:
        record["stale"] = True
    if scenario == "index_not_current":
        record["currentness"] = "not_current"
    if scenario in {"index_closed", "index_broken"}:
        record["postings"][0]["latest_application_check"]["result"] = scenario.removeprefix("index_")
    if scenario == "index_nonlisted":
        record["postings"][0]["posting_status"] = "removed"
    if scenario == "index_malformed_check":
        record["postings"][0]["latest_application_check"] = "invalid"
    second = _hcl_record("second", OTHER_URL, "teamtailor", country="US", source_posting_id="123457")
    second["postings"][0]["application_url"]["value"] = OTHER_APPLY
    records = [record, second] if scenario == "deferred_index" else [record] if has_index else []
    if scenario in {"index_duplicate_closed", "index_sibling_closed"}:
        sibling = _hcl_record("indexed" if scenario == "index_sibling_closed" else "sibling", OTHER_URL if scenario == "index_sibling_closed" else URL, "teamtailor", country="US", source_posting_id="123457" if scenario == "index_sibling_closed" else POST)
        sibling["postings"][0]["latest_application_check"]["result"] = "closed"
        records.append(sibling)
    if scenario == "core_budget":
        records = [_hcl_record(f"core-{n}", f"https://job-boards.greenhouse.io/10alabs/jobs/{90000+n}", "greenhouse", source_posting_id=str(90000+n)) for n in range(5)]
    calls = []
    def respond(req):
        calls.append(str(req.url))
        assert req.method == "GET"
        if req.url.host == "boards-api.greenhouse.io":
            return httpx.Response(404)
        if str(req.url) == FEED:
            if scenario == "throttle":
                return httpx.Response(429, headers={"Retry-After": "120"})
            url = URL if scenario == "same_post" or same_board_index else OTHER_URL
            return httpx.Response(200, text="<rss><channel>" + feed_item(url, hours=73 if scenario == "stale" else 1)
                                  + feed_item(URL.replace(POST,"999999"), remote="hybrid") + "</channel></rss>")
        if str(req.url) == URL:
            if scenario == "index_throttle":
                return httpx.Response(429, headers={"Retry-After":"120"})
            if scenario == "index_stale_employer":
                date = (NOW-timedelta(hours=73)).isoformat()
                return page({**DETAIL, "datePosted":date}, published=date, extra=ANCHOR)
            return page(DETAIL, extra=ANCHOR)
        if str(req.url) == OTHER_URL:
            date = (NOW-timedelta(hours=73)).isoformat() if scenario == "stale_detail" else DETAIL["datePosted"]
            return page({**DETAIL, "identifier": {**DETAIL["identifier"], "value": "123457"},
                         "datePosted":date,
                         "description": "<p>Build distributed backend systems. All team sessions are virtual.</p>"},
                        published=date, extra=f'<a href="{OTHER_APPLY}">Apply</a>')
        if str(req.url) in {OTHER_APPLY, APPLY}:
            return httpx.Response(410) if scenario in {"closed", "index_form_closed", "index_closed_employer"} else httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        assert req.url.host == "api.headcountlabs.com"
        if req.url.path == "/v1/usage/analytics":
            if scenario == "index_outage":
                return httpx.Response(503)
            return httpx.Response(200,json={"data":[]})
        if req.url.path == "/v1/jobs/count":
            return httpx.Response(200,json={"count":len(records)})
        return httpx.Response(200,json={"data":records,"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=brief,delay_seconds=0,clock=lambda:NOW)
    report = source_discovery.run_once(
        database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=20 if scenario == "core_budget" else 28,enable_headcountlabs=True,now=NOW,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant,
    )
    expected = {"board_only":1,"both":2,"same_post":1,"stale":0,"stale_detail":0,"closed":0,"throttle":0,"index_throttle":0,"deferred_index":2,"index_outage":1,"core_budget":1, "index_wrong_region":1, "index_wrong_role":1, "index_wrong_mode":1, "index_stale":1, "index_closed":0, "index_broken":0, "index_nonlisted":0, "index_not_current":0, "index_malformed_check":0, "index_duplicate_closed":0, "index_sibling_closed":0, "index_form_closed":0, "index_stale_employer":0, "index_closed_employer":0}[scenario]
    assert calls.count(FEED)==(0 if scenario == "index_throttle" else 1)
    assert len([url for url in calls if "teamtailor.com" in url]) <= grant.max_requests
    assert report["headcountlabs"]["teamtailor_publication_prepared"] == expected
    assert sheet.append_calls == 0
    if expected:
        independent = SQLiteRepository(repo.path,initialized_only=True)
        batch = DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count == expected
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert sheet.append_calls==1
    if scenario == "core_budget":
        assert len([url for url in calls if "boards-api.greenhouse.io" in url]) == 2
        assert report["headcountlabs"]["employer_requests_sent"] == 5
        assert report["headcountlabs"]["board_publication_requests"] == 3
        assert report["headcountlabs"]["retry_required"] == 3
    if scenario == "index_outage":
        assert report["headcountlabs"]["status"] == "stopped"
        assert calls.count(OTHER_URL) == calls.count(OTHER_APPLY) == 1
    if scenario == "deferred_index":
        assert calls.count(URL) == calls.count(APPLY) == calls.count(OTHER_URL) == calls.count(OTHER_APPLY) == 1
        assert report["headcountlabs"]["board_publication_requests"] == 3
        assert report["headcountlabs"]["retry_required"] == 0
    if scenario == "same_post" or same_board_index and expected:
        assert calls.count(URL)==calls.count(APPLY)==1
    if same_board_index and not expected:
        assert calls.count(URL) == (1 if scenario in {"index_form_closed", "index_stale_employer", "index_closed_employer"} else 0)
        assert calls.count(APPLY) == (1 if scenario in {"index_form_closed", "index_closed_employer"} else 0)
    if scenario in {"stale","throttle"}:
        assert not any(url in calls for url in (URL,APPLY,OTHER_URL,OTHER_APPLY))
    if scenario == "stale_detail":
        assert OTHER_URL in calls and OTHER_APPLY not in calls
    if scenario == "index_throttle":
        assert URL in calls and all(url not in calls for url in (FEED, APPLY, OTHER_URL, OTHER_APPLY))
