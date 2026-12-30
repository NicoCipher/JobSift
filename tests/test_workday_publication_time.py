"""Workday publication evidence parity across the board and individual verifier.

The observed provider contract is date-only. Offset-bearing forms are synthetic
boundary controls, not claims about currently observed Workday payloads.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from job_scout.collectors.workday import WorkdayCollector
from job_scout.domain.models import CollectionStatus, SourceTarget, WorkdayTargetConfig
from job_scout.exact_core_posting import (
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
)
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import verify_single_posting

NOW = datetime(2026, 12, 23, 8, tzinfo=UTC)
CONFIG = WorkdayTargetConfig(
    host="acme.wd5.myworkdayjobs.com", tenant="acme", site="Careers",
)
TARGET = SourceTarget(board_id=CONFIG.board_id, company="Acme", workday=CONFIG)
PATH = "/job/Remote-US/Platform-Engineer_R-99"
POSTING_URL = f"https://{CONFIG.host}/{CONFIG.site}{PATH}"
CXS = f"https://{CONFIG.host}/wday/cxs/{CONFIG.tenant}/{CONFIG.site}"


@pytest.mark.parametrize(
    ("start_date", "expected", "freshness"),
    [
        ("2026-12-22", "2026-12-22T00:00:00+00:00", "fresh_72h"),
        ("2026-12-19", "2026-12-19T00:00:00+00:00", "stale_over_72h"),
        ("2026-12-24", "2026-12-24T00:00:00+00:00", "future_timestamp"),
        ("2026-12-20T13:30:00+05:30", "2026-12-20T08:00:00+00:00", "fresh_72h"),
        ("2026-12-20T12:59:59+05:00", "2026-12-20T07:59:59+00:00", "stale_over_72h"),
        ("2026-12-20T03:00:00-05:00", "2026-12-20T08:00:00+00:00", "fresh_72h"),
        ("2026-12-23T03:30:00-05:00", "2026-12-23T08:30:00+00:00", "future_timestamp"),
        ("2026-12-23T08:00:00Z", "2026-12-23T08:00:00+00:00", "fresh_72h"),
        ("2026-12-22T12:00:00", None, "unknown_posting_age"),
        ("2026-12-22T12:00:00+25:00", None, "unknown_posting_age"),
        ("2026-02-30", None, "unknown_posting_age"),
        ("0001-01-01T00:00:00+01:00", None, "unknown_posting_age"),
        (1766404800, None, "unknown_posting_age"),
        (None, None, "unknown_posting_age"),
    ],
    ids=[
        "observed_date_only", "old_date_only", "future_date_only",
        "positive_offset_boundary", "positive_offset_stale", "negative_offset_boundary",
        "negative_offset_future", "utc_z", "naive_datetime", "invalid_offset",
        "invalid_day", "utc_overflow", "numeric_epoch", "missing",
    ],
)
def test_native_and_individual_workday_use_only_original_publication(
    start_date: object, expected: str | None, freshness: str,
) -> None:
    requests: list[tuple[str, str]] = []
    body = {
        "jobPostingInfo": {
            "jobReqId": "R-99",
            "title": "Platform Engineer",
            "externalUrl": POSTING_URL,
            "jobDescription": "<p>Remote platform engineering role.</p>",
            "location": "Remote, United States",
            "country": {"descriptor": "United States of America"},
            "remoteType": "Remote",
            "startDate": start_date,
            # Even intentionally fresh-looking non-publication fields must
            # not turn an old, unknown or future original date into freshness.
            "posted": True,
            "postedOn": "Posted Today",
            "updatedAt": NOW.isoformat(),
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url)))
        if request.method == "POST" and str(request.url) == CXS + "/jobs":
            return httpx.Response(200, json={
                "total": 1, "facets": [],
                "jobPostings": [{"externalPath": PATH, "postedOn": "Posted Today"}],
            })
        if request.method == "GET" and str(request.url) == CXS + PATH:
            return httpx.Response(200, json=body)
        raise AssertionError("unexpected provider request in offline fixture")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collected = WorkdayCollector(client, delay=0).collect(TARGET)
    assert collected.status is CollectionStatus.SUCCESS
    assert len(collected.jobs) == 1
    assert requests == [("POST", CXS + "/jobs"), ("GET", CXS + PATH)]
    native_job = collected.jobs[0]

    lead = extract_headcountlabs_lead(
        {
            "job_id": "fixture-workday",
            "employer_name": {"state": "known", "value": "Acme"},
            "title": {"state": "known", "value": "Platform Engineer"},
            "work_arrangement": {"state": "known", "value": "remote"},
            "locations": [{"state": "known", "value": {"country": "US"}}],
            "currentness": "current",
            "stale": False,
            "postings": [{
                "source": "workday",
                "source_posting_id": "R-99",
                "posting_status": "listed",
                "posting_url": {"state": "known", "value": POSTING_URL},
                "application_url": {"state": "known", "value": POSTING_URL},
                "source_posted_at": NOW.isoformat(),
                "first_seen_at": NOW.isoformat(),
                "last_completed_fetch_at": NOW.isoformat(),
                "latest_application_check": {"result": "available", "checked_at": NOW.isoformat()},
            }],
        },
        region="us",
        allowed_countries={"US"},
    )
    requests.clear()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        verified = verify_single_posting(lead, client=client, now=NOW)
    assert requests == [("GET", CXS + PATH)]
    assert verified.verification_status == "verified"
    assert verified.employer_requests == 1
    assert verified.freshness_status == freshness
    assert verified.job is not None
    assert verified.job.raw_metadata["headcountlabs_discovery"]["authoritative_publication_proof"] is False

    for job in (native_job, verified.job):
        assert job.source_job_id == "R-99"
        assert job.source_board_id == CONFIG.board_id
        assert job.updated_at is None
        assert job.raw_metadata["start_date"] == start_date
        assert job.raw_metadata["posted_on"] == "Posted Today"
        assert str(job.canonical_url) == POSTING_URL
        if expected is None:
            assert job.posted_at is None
        else:
            assert job.posted_at is not None
            assert job.posted_at.tzinfo is UTC
            assert job.posted_at.isoformat() == expected


@pytest.mark.parametrize(("overrides", "status"), [
    ({"posted": False}, "closed_at_employer"),
    ({"posted": 1}, "malformed_response"),
    ({"posted": "false"}, "malformed_response"),
    ({"posted": None}, "malformed_response"),
    ({"externalUrl": POSTING_URL + "#"}, "malformed_response"),
    ({"externalUrl": POSTING_URL + "///"}, "malformed_response"),
    ({"externalUrl": POSTING_URL.replace("Remote", "Re\tmote")}, "malformed_response"),
    ({}, "verified"),
])
def test_closed_or_unproven_workday_status_on_both_routes(overrides, status):
    info = {
        "jobReqId": "R-99", "title": "Platform Engineer", "externalUrl": POSTING_URL,
        "startDate": "2026-12-22", "postedOn": "Posted Today", **overrides,
    }
    if "externalUrl" in overrides:
        info["posted"] = True
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={"jobPostingInfo": info})

    exact = ExactPostingRequest(
        {"source": "workday", "coordinates": CONFIG.model_dump()}, "Acme", "R-99", PATH,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        board = WorkdayCollector(client, delay=0).hydrate_paths(TARGET, [PATH])
        indexed = observe_exact_core_posting(
            exact, origin=DiscoveryOrigin("headcountlabs", "fixture", {}), client=client, now=NOW,
        )
    assert calls == [("GET", CXS + PATH)] * 2
    assert indexed.status == status
    if status == "verified":
        assert board.status is CollectionStatus.SUCCESS
        assert board.jobs[0].posted_at is None and indexed.job.posted_at is None
        assert indexed.freshness_status == "unknown_posting_age"
    else:
        assert board.status is CollectionStatus.PARTIAL and board.jobs == []
        assert indexed.job is None
