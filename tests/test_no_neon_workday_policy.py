"""No-network, one-request fixtures for the manual Workday review lane."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.domain.models import CollectionStatus, SourceTarget, WorkdayTargetConfig
from validation.no_neon_discovery.workday_policy import collect_workday_list_only

NOW = datetime(2026, 12, 18, tzinfo=UTC)
CONFIG = WorkdayTargetConfig(
    host="fixture.wd5.myworkdayjobs.com", tenant="fixture", site="_careers",
)
TARGET = SourceTarget(board_id=CONFIG.board_id, company="Fixture company", workday=CONFIG)
BASE = "https://fixture.wd5.myworkdayjobs.com"
ROW = {"title": "Software Engineer", "externalPath": "/job/Remote/SWE_R1",
       "postedOn": "Posted Today", "locationsText": "United States"}
LIST_BODY = {"total": 25, "jobPostings": [ROW]}


def get(response, target=TARGET):
    requests = []

    def handle(request):
        requests.append(request)
        return response

    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        result = collect_workday_list_only(target, client, observed_at=NOW)
    return result, requests


def test_one_page_never_confers_freshness_or_delivery():
    result, calls = get(httpx.Response(200, json=LIST_BODY))
    [request] = calls
    assert request.method == "POST"
    assert str(request.url) == f"{BASE}/wday/cxs/fixture/_careers/jobs"
    assert json.loads(request.content) == {
        "appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "",
    }
    assert result.status is CollectionStatus.PARTIAL
    assert result.raw_postings_received == 1
    [job] = result.jobs
    assert str(job.canonical_url) == f"{BASE}/_careers/job/Remote/SWE_R1"
    assert job.posted_at is None
    assert job.apply_url is None
    assert not job.eligible_countries
    assert job.raw_metadata["list_advertised_posted"] == "Posted Today"
    assert job.raw_metadata["first_publication_verified"] is False


@pytest.mark.parametrize(("status", "headers"), [
    (429, {}), (429, {"Retry-After": "30"}), (503, {"Retry-After": "120"}),
])
def test_throttle_defers_without_retry(status, headers):
    result, calls = get(httpx.Response(status, headers=headers))
    assert result.status is CollectionStatus.RATE_LIMITED
    assert len(calls) == 1
    assert not result.jobs
    assert "no retry" in result.errors[0]


def test_redirect_not_followed():
    reply = httpx.Response(307, headers={"Location": BASE + "/other"})
    result, calls = get(reply)
    assert result.status is CollectionStatus.PROVIDER_ERROR
    assert len(calls) == 1


@pytest.mark.parametrize("path", ["/job/%2E%2E/else", "/job/x%2Fy", "/job/x?y", "/job/%ff"])
def test_unsafe_path_drops_row(path):
    body = {"total": 1, "jobPostings": [{**ROW, "externalPath": path}]}
    result, calls = get(httpx.Response(200, json=body))
    assert result.status is CollectionStatus.PARTIAL
    assert not result.jobs
    assert len(calls) == 1


def test_duplicate_rows_never_win_on_order():
    body = {"total": 2, "jobPostings": [ROW, {**ROW, "title": "Conflicting"}]}
    result, calls = get(httpx.Response(200, json=body))
    assert result.status is CollectionStatus.PARTIAL
    assert not result.jobs
    assert len(calls) == 1


def test_invalid_host_not_contacted():
    config = CONFIG.model_copy(update={"host": "unapproved.example"})
    target = SourceTarget(company="Fixture", board_id=config.board_id, workday=config)
    result, calls = get(httpx.Response(200, json=LIST_BODY), target=target)
    assert result.status is CollectionStatus.INVALID_TARGET
    assert not calls


def test_empty_first_page_stays_incomplete():
    result, calls = get(httpx.Response(200, json={"total": 0, "jobPostings": []}))
    assert result.status is CollectionStatus.PARTIAL
    assert result.raw_postings_received == 0
    assert not result.jobs
    assert len(calls) == 1


def test_oversize_reply_never_parsed():
    result, calls = get(httpx.Response(200, content=b" " * (262_144 + 1)))
    assert result.status is CollectionStatus.PARSE_FAILURE
    assert not result.jobs
    assert len(calls) == 1


@pytest.mark.parametrize(("status", "value", "hours"), [
    (429, None, 1),
    (429, "invalid", 1),
    (429, "30", 1),
    (429, "7200", 2),
    (503, "Fri, 18 Dec 2026 03:00:00 GMT", 3),
    (429, "Thu, 17 Dec 2026 23:00:00 GMT", 1),
])
def test_manual_runtime_reports_cooldown_without_retry(status, value, hours):
    from job_scout.production_registry import ProductionTarget
    from job_scout.search_brief import load_search_brief
    from validation.no_neon_discovery.search import BRIEF, collect_review

    target = ProductionTarget(
        target_identity=f"workday:{CONFIG.board_id}", source="workday",
        coordinates={"host": CONFIG.host, "tenant": CONFIG.tenant, "site": CONFIG.site},
        company_hint="Fixture",
    )
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, headers={"Retry-After": value} if value else {})

    report = collect_review(
        target, load_search_brief(BRIEF), NOW, lambda: httpx.MockTransport(handle),
    )
    assert report["status"] == "rate_limited"
    assert report["requests"] == len(calls) == 1
    assert report["retry_not_before"] == (NOW + timedelta(hours=hours)).isoformat()
    assert report["review_only"] == []


def test_oversized_valid_delay_never_wraps_to_a_shorter_cooldown():
    from validation.no_neon_discovery.workday_policy import workday_defer_until

    assert workday_defer_until("999999999999", NOW) == datetime.max.replace(tzinfo=UTC)
