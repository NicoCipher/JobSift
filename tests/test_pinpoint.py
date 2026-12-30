import json
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from job_scout.collectors.pinpoint import PinpointCollector
from job_scout.domain.models import CollectionStatus, RemoteStatus, SourceTarget
from job_scout.production_registry import ProductionTarget

NOW = datetime(2026, 12, 12, 19, tzinfo=UTC)
ORIGIN = "https://example.pinpointhq.com"
ID = "da09d9d9-2981-48d3-bb05-021850c1ba5a"
PATH = f"/en/postings/{ID}"
ROW = {
    "id": "42",
    "path": PATH,
    "url": ORIGIN + PATH,
    "job": {"id": "517"},
    "title": "Software Engineer",
    "workplace_type": "remote",
    "deadline_at": "2026-12-12T08:00:00Z",
}
DETAIL = {
    "@type": "JobPosting",
    "identifier": {"value": ID},
    "title": ROW["title"],
    "datePosted": "2026-12-11T09:00:00+01:00",
    "jobLocationType": "TELECOMMUTE",
    "jobLocation": {"address": {"addressCountry": "US"}},
    "applicantLocationRequirements": {"@type": "Country", "name": "United States"},
}


def collect(rows=None, details=None, detail_status=200, budget=12, link=None, *,
            feed_status=200, detail_headers=None):
    calls = []

    def route(request):
        calls.append(str(request.url))
        if request.url.path == "/postings.json":
            return httpx.Response(feed_status, json={"data": [ROW] if rows is None else rows})
        value = DETAIL if details is None else details
        target = request.url.path + "/applications/new" if link is None else link
        return httpx.Response(
            detail_status,
            headers=detail_headers,
            text=f'<script type="application/ld+json">{json.dumps(value)}</script>'
            f'<a href="{target}">Apply</a>',
        )

    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        result = PinpointCollector(client, budget=budget, clock=lambda: NOW).collect(
            SourceTarget(board_id="example", company="Example"),
        )
    return result, calls


def test_exact_posting_and_country_evidence():
    result, calls = collect()
    assert calls == [ORIGIN + "/postings.json", ORIGIN + PATH]
    assert result.status is CollectionStatus.SUCCESS
    job = result.jobs[0]
    assert job.source_job_id == ID
    assert job.raw_metadata["requisition_group"] == "517"
    assert job.eligible_countries == {"United States"}
    assert job.remote_status is RemoteStatus.REMOTE
    assert job.posted_at is None
    assert job.raw_metadata["latest_opening_date"] == "2026-12-11T08:00:00+00:00"
    assert str(job.apply_url) == ORIGIN + PATH + "/applications/new"


@pytest.mark.parametrize("stamp", [
    "2026-12-11", "2026-12-13T01:00:00Z", None,
    "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59",
])
def test_deadline_and_ambiguous_dates_do_not_establish_freshness(stamp):
    result, _ = collect(details={**DETAIL, "datePosted": stamp})
    assert result.jobs[0].posted_at is None
    assert result.jobs[0].raw_metadata["latest_opening_date"] is None


def test_exact_variant_id_and_application_url_are_required():
    for options in [
        {"details": {**DETAIL, "identifier": {"value": "other"}}},
        {"link": "https://example.invalid" + PATH + "/applications/new"},
        {"details": {**DETAIL, "jobLocationType": "HYBRID"}},
    ]:
        result, _ = collect(**options)
        assert result.status is CollectionStatus.PARTIAL
        assert result.jobs[0].posted_at is None
        assert result.jobs[0].apply_url is None


def test_unconfirmed_country_is_not_global():
    result, _ = collect(
        details={
            **DETAIL,
            "applicantLocationRequirements": {"@type": "Country", "name": "Canada"},
        }
    )
    assert not result.jobs[0].eligible_countries


def test_throttle_does_not_repeat_for_same_feed():
    path = PATH[:-1] + "b"
    result, calls = collect(
        rows=[ROW, {**ROW, "path": path, "url": ORIGIN + path}],
        detail_status=429,
    )
    assert len(calls) == 2
    assert result.status is CollectionStatus.PARTIAL
    assert all(j.apply_url is None for j in result.jobs)


def test_publisher_not_contacted_and_production_registry_stays_closed():
    result, calls = collect(rows=[{**ROW, "url": "https://example.invalid" + PATH}])
    assert calls == [ORIGIN + "/postings.json"]
    assert result.status is CollectionStatus.PARTIAL
    with pytest.raises(ValidationError):
        ProductionTarget(source="pinpoint", board_id="example", company="Example")


@pytest.mark.parametrize("status", [201, 206, 302])
def test_partial_responses_do_not_verify_pinpoint_feed_or_detail(status):
    board, calls = collect(feed_status=status)
    assert board.status is CollectionStatus.PROVIDER_ERROR
    assert not board.jobs and len(calls) == 1
    detail, calls = collect(detail_status=status)
    assert detail.status is CollectionStatus.PARTIAL
    assert detail.jobs[0].apply_url is None and len(calls) == 2


def test_pinpoint_honors_retry_after_without_other_detail_requests():
    path = PATH[:-1] + "b"
    result, calls = collect(
        rows=[ROW, {**ROW, "path": path, "url": ORIGIN + path}],
        detail_status=503, detail_headers={"Retry-After": "90"},
    )
    assert len(calls) == 2
    assert result.status is CollectionStatus.PARTIAL
    assert all(j.apply_url is None for j in result.jobs)
