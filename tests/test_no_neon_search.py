from datetime import UTC, datetime

import httpx
import pytest

from job_scout.production_registry import ProductionTarget
from validation.no_neon_discovery.search import (
    BRIEF,
    DEFAULT_REGISTRY,
    Meter,
    collect_review,
    search,
)

NOW = datetime(2026, 12, 19, tzinfo=UTC)


def test_search_continues_when_discovery_unavailable():
    def companies(**kwargs):
        assert kwargs["max_health_checks"] == 3
        raise OSError("CDX unavailable")

    def jobs(target, brief, now):
        assert now == NOW
        assert brief.target_roles
        return {"status": "success", "requests": 1, "board": target.target_identity}

    def get(url):
        return httpx.Response(429, request=httpx.Request("GET", url))
    report = search(
        DEFAULT_REGISTRY, BRIEF, now=NOW, company_search=companies, job_search=jobs, europe_get=get,
        optional_search=lambda source, brief, now: {"status": "mock_optional", "requests": 0}
    )
    assert report["companies"]["status"] == "failed"
    assert report["providers"]["workable"]["status"] == "success"
    assert report["providers"]["smartrecruiters"]["board"] == "smartrecruiters:servicenow"
    assert report["providers"]["teamtailor"]["status"] == "rate_limited"
    assert report["providers"]["gem"]["status"] == "mock_optional"
    assert set(report["providers"]) == {
        "greenhouse", "ashby", "lever", "workday", "smartrecruiters", "workable",
        "pinpoint", "breezy", "personio", "teamtailor", "recruitee", "gem",
    }
    assert report["links_published"] == 0 and report["delivery_history_checked"] is False


def test_meter_counts_attempts_and_blocks_second_request_and_other_hosts():
    target = ProductionTarget(
        target_identity="greenhouse:sample", source="greenhouse",
        coordinates={"board": "sample"}, company_hint="Sample",
    )
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(302, headers={"location": "https://other.example/"})

    with httpx.Client(transport=Meter(target, httpx.MockTransport(respond))) as client:
        with pytest.raises(httpx.ConnectError, match="non-board"):
            client.get("https://other.example/")
        url = "https://boards-api.greenhouse.io/v1/boards/sample/jobs"
        assert client.get(url).status_code == 302
        with pytest.raises(httpx.ConnectError, match="budget"):
            client.get(url)
    assert len(sent) == 1


def test_real_collector_and_policy_report_with_mock_public_feed():
    from job_scout.search_brief import load_search_brief

    target = ProductionTarget(
        target_identity="greenhouse:sample", source="greenhouse",
        coordinates={"board": "sample"}, company_hint="Sample",
    )
    payload = {"jobs": [{
        "id": 123,
        "title": "Senior Software Engineer",
        "absolute_url": "https://job-boards.greenhouse.io/sample/jobs/123",
        "location": {"name": "Remote, United States"},
        "first_published": "2026-12-18T20:00:00Z",
        "content": "This is a fully remote software engineering role in the United States.",
    }]}
    report = collect_review(
        target, load_search_brief(BRIEF), NOW,
        lambda: httpx.MockTransport(lambda _: httpx.Response(200, json=payload)),
    )
    assert (report["status"], report["requests"], report["normalized"]) == ("success", 1, 1)
    assert len(report["review_only"]) == 1
    assert report["review_only"][0]["delivery_disposition"] == "unverified_review_only"
