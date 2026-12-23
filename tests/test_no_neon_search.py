from datetime import UTC, datetime

import httpx
import pytest

from job_scout.production_registry import ProductionTarget
from validation.no_neon_discovery.search import (
    BRIEF,
    DEFAULT_REGISTRY,
    Meter,
    collect_review,
    review_board_urls,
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

def test_supplemental_review_skips_known_and_duplicate_boards():
    first = "https://job-boards.greenhouse.io/example-test/jobs/123"
    known = "https://job-boards.greenhouse.io/smartsheet/jobs/8347710"
    called = []

    def inspect(target, brief, now):
        called.append(target.target_identity)
        return {"board": target.target_identity, "status": "success", "requests": 1}

    report = review_board_urls([first, known, first], DEFAULT_REGISTRY, BRIEF, job_search=inspect)
    assert called == ["greenhouse:example-test"]
    assert [row["status"] for row in report["boards"]] == ["success", "already_known", "already_known"]
    assert report["boards"][0]["board_scope"] == "unadmitted_candidate"
    assert report["links_published"] == 0


def test_supplemental_review_rejects_impostor_and_unbounded_batch():
    def forbidden(*args):
        pytest.fail("unexpected request")

    for urls in (
        ["https://job-boards.greenhouse.io.example.test/example/jobs/123"],
        ["https://job-boards.greenhouse.io/example-test/jobs/123", "http://example.invalid"],
        ["abc"] * 4,
    ):
        with pytest.raises(ValueError):
            review_board_urls(urls, DEFAULT_REGISTRY, BRIEF, job_search=forbidden)


def test_supplemental_board_roots_support_company_lists_without_admission():
    checked = []

    def inspect(target, brief, now):
        checked.append((target.target_identity, target.coordinates))
        return {"status": "success", "requests": 1}

    report = review_board_urls([
        "https://job-boards.greenhouse.io/example-test",
        "https://jobs.ashbyhq.com/example-test/",
        "https://jobs.eu.lever.co/example-test",
    ], DEFAULT_REGISTRY, BRIEF, job_search=inspect)
    assert checked == [
        ("greenhouse:example-test", {"board": "example-test"}),
        ("ashby:example-test", {"board": "example-test"}),
        ("lever:eu:example-test", {"instance": "eu", "site": "example-test"}),
    ]
    assert report["links_published"] == 0
    assert all(board["board_scope"] == "unadmitted_candidate" for board in report["boards"])


def test_board_roots_share_budget_with_posting_urls_and_reject_invalid_batch():
    seen = []

    def inspect(target, brief, now):
        seen.append(target.target_identity)
        return {"status": "success", "requests": 1}

    first = "https://job-boards.greenhouse.io/example-test"
    report = review_board_urls([
        first, first.upper().replace("HTTPS", "https") + "/jobs/123",
        "https://boards.greenhouse.io/SMARTSHEET",
    ], DEFAULT_REGISTRY, BRIEF, job_search=inspect)
    assert seen == ["greenhouse:example-test"]
    assert [row["status"] for row in report["boards"]] == [
        "success", "already_known", "already_known",
    ]
    seen.clear()
    for bad in (
        "https://job-boards.eu.greenhouse.io/example-test",
        "https://jobs.ashbyhq.com.example.invalid/example-test",
        "https://jobs.lever.co/example-test?unexpected=1",
        "https://jobs.lever.co/example-test%2Fextra",
    ):
        with pytest.raises(ValueError):
            review_board_urls([first, bad], DEFAULT_REGISTRY, BRIEF, job_search=inspect)
        assert not seen


def test_smartrecruiters_supplemental_root_and_posting_share_one_exact_review():
    def inspect(target, brief, now):
        return collect_review(target, brief, now, lambda: httpx.MockTransport(handle))

    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"limit": 100, "offset": 0, "totalFound": 0, "content": []})

    report = review_board_urls([
        "https://jobs.smartrecruiters.com/ServiceNow",
        "https://JOBS.smartrecruiters.com/SERVICENOW/",
        "https://jobs.smartrecruiters.com/ServiceNow/744000148862459-software-engineer",
    ], DEFAULT_REGISTRY, BRIEF, now=NOW, job_search=inspect)

    assert [r["board"] for r in report["boards"]] == ["smartrecruiters:servicenow"] * 3
    assert [r["status"] for r in report["boards"]] == ["success", "already_known", "already_known"]
    assert report["boards"][0]["board_scope"] == "unadmitted_candidate"
    assert report["links_published"] == 0
    [request] = calls
    assert request.method == "GET"
    assert request.url.host == "api.smartrecruiters.com"
    assert request.url.path == "/v1/companies/servicenow/postings"
    assert request.url.params["destination"] == "PUBLIC"


@pytest.mark.parametrize("unbound", [
    "https://jobs.smartrecruiters.com.example.test/ServiceNow",
    "https://careers.smartrecruiters.com/ServiceNow",
    "https://jobs.smartrecruiters.com/ServiceNow/744000148862459-role/extra",
    "https://jobs.smartrecruiters.com/ServiceNow/744000148862459-role%2Fextra",
    "https://jobs.smartrecruiters.com/ServiceNow%2FExtra",
    "https://jobs.smartrecruiters.com/ServiceNow?tenant=Elsewhere",
])
def test_smartrecruiters_candidate_guard_rejects_ambiguous_or_unbound_input(unbound):
    def forbidden(*args):
        pytest.fail("invalid candidate set must not attempt any review")

    with pytest.raises(ValueError):
        review_board_urls([
            "https://jobs.ashbyhq.com/fixture-board", unbound,
        ], DEFAULT_REGISTRY, BRIEF, now=NOW, job_search=forbidden)
