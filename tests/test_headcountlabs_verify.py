"""Tests for Headcount Labs job-level preservation, single-posting ATS verification, and Review routing."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from job_scout.dedupe.resolver import select_preferred_url
from job_scout.headcountlabs import (
    HEADCOUNTLABS_ATTRIBUTION,
    HeadcountLabsDiscovery,
    extract_headcountlabs_lead,
    load_us_brief,
)
from job_scout.headcountlabs_verify import (
    run_live_job_level_check,
    verify_and_route_leads,
    verify_single_posting,
)
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore
from scripts.source_discovery_run_summary import discovery_summary

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
US_BRIEF = load_us_brief()
assert US_BRIEF is not None


@pytest.fixture(autouse=True)
def _fixture_delivery_clock(monkeypatch):
    """Use the fixture's evaluation time at the actual delivery freshness gate."""
    from job_scout.storage import daily_batches

    class FixtureDeliveryTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", FixtureDeliveryTime)


@pytest.fixture
def _assert_internal_delivery_receipt(monkeypatch):
    from job_scout.orchestration import daily_batch

    # run_live_job_level_check imports this finalizer inside its repeat
    # control. Verify the real local CSV receipt before that control replays.
    original_finalize = daily_batch.finalize_daily_batch

    def checked_finalize(**kwargs):
        result = original_finalize(**kwargs)
        assert result.status == "delivered", result.error
        assert result.delivered_at is not None
        return result

    monkeypatch.setattr(daily_batch, "finalize_daily_batch", checked_finalize)


def _hcl_record(
    job_id: str,
    url: str,
    source: str,
    *,
    employer: str = "Acme Corp",
    title: str = "Senior Software Engineer",
    country: str = "US",
    source_posting_id: str | None = None,
    source_posted_at: str | None = "2026-12-23T01:00:00Z",
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "employer_name": {"state": "known", "value": employer},
        "title": {"state": "known", "value": title},
        "work_arrangement": {"state": "known", "value": "remote"},
        "locations": [{"state": "known", "value": {"country": country}}],
        "currentness": "current",
        "stale": False,
        "postings": [
            {
                "source": source,
                "source_posting_id": source_posting_id,
                "posting_status": "listed",
                "posting_url": {"state": "known", "value": url},
                "application_url": {"state": "known", "value": url},
                "source_posted_at": source_posted_at,
                "first_seen_at": "2026-12-23T02:00:00Z",
                "last_completed_fetch_at": "2026-12-23T03:00:00Z",
                "latest_application_check": {"result": "available", "checked_at": "2026-12-23T03:00:00Z"},
            }
        ],
    }


def test_extract_preserves_posting_ids_paths_and_non_authoritative_evidence() -> None:
    gh = extract_headcountlabs_lead(
        _hcl_record("j-gh", "https://job-boards.greenhouse.io/acme/jobs/5248485007", "greenhouse"),
        region="us",
        allowed_countries={"US"},
        brief=US_BRIEF,
    )
    assert gh.provider_posting_id == "5248485007"
    assert gh.source_url_field == "application_url"
    assert gh.source_posting_evidence["headcountlabs_job_id"] == "j-gh"
    assert gh.source_posting_evidence["authoritative_publication_proof"] is False
    assert gh.source_posting_evidence["attribution"] == HEADCOUNTLABS_ATTRIBUTION

    sr = extract_headcountlabs_lead(
        _hcl_record("j-sr", "https://jobs.smartrecruiters.com/AcmeCo/744000151578534-software-engineer", "smartrecruiters"),
        region="us",
        allowed_countries={"US"},
        brief=US_BRIEF,
    )
    assert sr.provider_posting_id == "744000151578534"

    wd = extract_headcountlabs_lead(
        _hcl_record(
            "j-wd",
            "https://thermofisher.wd5.myworkdayjobs.com/ThermoFisherCareers/job/Remote-USA/Backend-Engineer_R-0136/apply",
            "workday",
        ),
        region="us",
        allowed_countries={"US"},
        brief=US_BRIEF,
    )
    assert wd.external_path == "/job/Remote-USA/Backend-Engineer_R-0136"
    assert wd.provider_posting_id == "R-0136"

    wk = extract_headcountlabs_lead(
        _hcl_record("j-wk", "https://apply.workable.com/acme/j/ABC123/", "workable"),
        region="us",
        allowed_countries={"US"},
        brief=US_BRIEF,
    )
    assert wk.ats_candidate is not None and wk.ats_candidate["source"] == "workable"
    assert wk.provider_posting_id == "ABC123"



@pytest.mark.parametrize(("overrides", "expected_url"), [
    ({"applyUrl": "https://jobs.smartrecruiters.com/AcmeCo/744000152-other/apply"}, None),
    ({"applyUrl": "https://jobs.smartrecruiters.com/Other/744000151-backend-engineer/apply"}, None),
    ({"applyUrl": "https://example.org/AcmeCo/744000151-backend-engineer/apply"}, None),
    ({"postingUrl": "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer/other"}, None),
    ({"company": {"identifier": "Other", "name": "Other"}}, None),
    ({"id": "744000152"}, None),
    ({"applyUrl": "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer?oga=true"},
     "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer?oga=true"),
    ({"applyUrl": "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer/apply"},
     "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer/apply"),
    ({}, "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer"),
])
def test_smartrecruiters_direct_verification_binds_the_exported_link(overrides, expected_url):
    canonical = "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer"
    response = {
        "id": "744000151", "name": "Backend Engineer", "active": True,
        "releasedDate": (NOW - timedelta(hours=8)).isoformat(), "postingUrl": canonical,
        "company": {"identifier": "AcmeCo", "name": "AcmeCo"},
        "location": {"country": "us", "remote": True, "city": "Remote"},
    } | overrides
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json=response)

    lead = extract_headcountlabs_lead(
        _hcl_record("sr-direct", canonical, "smartrecruiters"),
        region="us", allowed_countries={"US"},
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = verify_single_posting(lead, client=client, now=NOW)
    assert calls == [("GET", "https://api.smartrecruiters.com/v1/companies/acmeco/postings/744000151")]
    if expected_url is None:
        assert result.verification_status == "malformed_response"
        assert result.job is None
    else:
        assert result.verification_status == "verified"
        assert result.job is not None
        assert select_preferred_url(result.job) == expected_url



@pytest.mark.parametrize(("returned_url", "valid"), [
    ("https://job-boards.greenhouse.io/acme/jobs/101", True),
    ("https://boards.greenhouse.io/acme/jobs/101?gh_jid=101", True),
    ("https://boards.eu.greenhouse.io/acme/jobs/101", True),
    ("https://job-boards.eu.greenhouse.io/acme/jobs/101", True),
    ("https://careers.example/jobs/open?gh_jid=101", True),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=101", True),
    ("https://job-boards.greenhouse.io/acme/jobs/102", False),
    ("https://boards.eu.greenhouse.io/other/jobs/101", False),
    ("https://job-boards.eu.greenhouse.io/acme/jobs/101?gh_jid=102", False),
    ("https://boards.greenhouse.io/acme/jobs/101?gh_jid=101&gh_jid=102", False),
    ("https://boards.greenhouse.io/embed/job_app?for=other&token=101", False),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=102", False),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=101&token=101", False),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&for=other&token=101", False),
    ("https://job-boards.greenhouse.io/acme", False),
    ("https://job-boards.greenhouse.io/acme?gh_jid=101", False),
    ("https://careers.example/jobs?gh_jid=102", False),
    ("https://careers.example/jobs?gh_jid=101&gh_jid=101", False),
    ("https://careers.example/jobs", False),
    ("https://careers.example/jobs?gh_jid=101", True),
    ("https://careers.example/jobs/engineering/software-developer", True),
    ("https://boards.greenhouse.io/101", True),
    ("https://boards.greenhouse.io/102", False),

])
def test_greenhouse_direct_verification_rejects_explicit_hosted_conflicts(returned_url, valid):
    canonical = "https://job-boards.greenhouse.io/acme/jobs/101"
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={
            "id": 101, "title": "Senior Software Engineer", "absolute_url": returned_url,
            "location": {"name": "Remote, United States"}, "content": "Remote US software role.",
            "first_published": (NOW - timedelta(hours=8)).isoformat(),
        })

    lead = extract_headcountlabs_lead(
        _hcl_record("gh-direct", canonical, "greenhouse"), region="us", allowed_countries={"US"},
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = verify_single_posting(lead, client=client, now=NOW)
    assert calls == [("GET", "https://boards-api.greenhouse.io/v1/boards/acme/jobs/101")]
    if valid:
        assert result.verification_status == "verified"
        assert result.job is not None
        assert select_preferred_url(result.job) == returned_url
    else:
        assert result.verification_status == "malformed_response"
        assert result.job is None


def test_single_posting_verification_hits_only_detail_endpoints_and_defers_board_only() -> None:
    requested_urls: list[str] = []
    fresh_iso = (NOW - timedelta(hours=8)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        url = str(request.url)
        if url == "https://boards-api.greenhouse.io/v1/boards/acme/jobs/101":
            return httpx.Response(
                200,
                json={
                    "id": 101,
                    "title": "Senior Software Engineer",
                    "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/101",
                    "location": {"name": "Remote, United States"},
                    "content": "<p>Fully remote software engineering role in US.</p>",
                    "first_published": fresh_iso,
                },
            )
        if url == "https://api.smartrecruiters.com/v1/companies/acmeco/postings/744000151":
            return httpx.Response(
                200,
                json={
                    "id": "744000151",
                    "name": "Backend Engineer",
                    "active": True,
                    "releasedDate": fresh_iso,
                    "postingUrl": "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer",
                    "company": {"identifier": "AcmeCo", "name": "AcmeCo"},
                    "location": {"country": "us", "remote": True, "city": "Remote"},
                },
            )
        if url == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/Remote-US/Platform-Engineer_R-99":
            return httpx.Response(
                200,
                json={
                    "jobPostingInfo": {
                        "jobReqId": "R-99",
                        "title": "Platform Engineer",
                        "externalUrl": "https://acme.wd5.myworkdayjobs.com/Careers/job/Remote-US/Platform-Engineer_R-99",
                        "location": "Remote, United States",
                        "remoteType": "Remote",
                        "startDate": "2026-12-22",
                        "jobDescription": "<p>Remote platform engineering role.</p>",
                    }
                },
            )
        if url == "https://apply.workable.com/api/v2/accounts/acme/jobs/WK123ABC":
            return httpx.Response(
                200,
                json={
                    "shortcode": "WK123ABC",
                    "title": "Software Engineer",
                    "state": "published",
                    "isInternal": False,
                    "workplace": "remote",
                    "remote": True,
                    "description": "Remote role.",
                    "published": fresh_iso,
                    "locations": [{"country": "United States", "countryCode": "US", "hidden": False}],
                },
            )
        if url == "https://api.lever.co/v0/postings/acme/22222222-2222-2222-2222-222222222222?mode=json":
            link = "https://jobs.lever.co/acme/22222222-2222-2222-2222-222222222222"
            return httpx.Response(200, json={
                "id": "22222222-2222-2222-2222-222222222222", "text": "Software Engineer",
                "hostedUrl": link, "applyUrl": link + "/apply", "descriptionPlain": "Remote US.",
                "workplaceType": "remote", "country": "US", "categories": {"location": "Remote, US"},
                # A missing date must fail the freshness gate even when this is live.
            })
        return httpx.Response(500, json={"error": f"unexpected request {url}"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gh_res = verify_single_posting(
            extract_headcountlabs_lead(
                _hcl_record("1", "https://job-boards.greenhouse.io/acme/jobs/101", "greenhouse"),
                region="us",
                allowed_countries={"US"},
            ),
            client=client,
            now=NOW,
        )
        sr_res = verify_single_posting(
            extract_headcountlabs_lead(
                _hcl_record("2", "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer", "smartrecruiters"),
                region="us",
                allowed_countries={"US"},
            ),
            client=client,
            now=NOW,
        )
        wd_res = verify_single_posting(
            extract_headcountlabs_lead(
                _hcl_record("3", "https://acme.wd5.myworkdayjobs.com/Careers/job/Remote-US/Platform-Engineer_R-99", "workday"),
                region="us",
                allowed_countries={"US"},
            ),
            client=client,
            now=NOW,
        )
        wk_res = verify_single_posting(
            extract_headcountlabs_lead(
                _hcl_record("4", "https://apply.workable.com/acme/j/WK123ABC/", "workable"),
                region="us",
                allowed_countries={"US"},
            ),
            client=client,
            now=NOW,
        )
        ashby_res = verify_single_posting(
            extract_headcountlabs_lead(
                _hcl_record("5", "https://jobs.ashbyhq.com/acme/11111111-1111-1111-1111-111111111111", "ashby"),
                region="us",
                allowed_countries={"US"},
            ),
            client=client,
            now=NOW,
        )
        lever_res = verify_single_posting(
            extract_headcountlabs_lead(
                _hcl_record("6", "https://jobs.lever.co/acme/22222222-2222-2222-2222-222222222222", "lever"),
                region="us",
                allowed_countries={"US"},
            ),
            client=client,
            now=NOW,
        )

    assert len(requested_urls) == 5  # exactly 1 GET per verifiable provider; 0 board refreshes!
    assert gh_res.verification_status == "verified" and gh_res.freshness_status == "fresh_72h"
    assert gh_res.job is not None and gh_res.job.raw_metadata["headcountlabs_discovery"]["authoritative_publication_proof"] is False
    assert sr_res.verification_status == "verified" and sr_res.freshness_status == "fresh_72h"
    assert wd_res.verification_status == "verified"
    # Workable single-posting cannot corroborate list-row original date, so fails closed as unknown_posting_age.
    assert wk_res.verification_status == "verified" and wk_res.freshness_status == "unknown_posting_age"
    assert wk_res.job is not None and wk_res.job.apply_url is None
    assert wk_res.job.raw_metadata["accepting_application_verified"] is False
    assert ashby_res.verification_status == "deferred_no_single_posting_api" and ashby_res.employer_requests == 0
    assert lever_res.verification_status == "verified" and lever_res.employer_requests == 1
    assert lever_res.freshness_status == "unknown_posting_age"


def test_disposable_review_routing_with_repeat_closed_stale_unknown_and_region_controls(tmp_path: Path) -> None:
    repo = create_repository(tmp_path / "review.sqlite3")
    fresh_iso = (NOW - timedelta(hours=12)).isoformat()
    stale_iso = (NOW - timedelta(hours=96)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/1"):
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "title": "Senior Software Engineer",
                    "absolute_url": "https://job-boards.greenhouse.io/goodco/jobs/1",
                    "location": {"name": "Remote, United States"},
                    "content": "<p>Remote software engineer role in US.</p>",
                    "first_published": fresh_iso,
                },
            )
        if path.endswith("/2"):
            return httpx.Response(404)
        if path.endswith("/3"):
            return httpx.Response(
                200,
                json={
                    "id": 3,
                    "title": "Senior Software Engineer",
                    "absolute_url": "https://job-boards.greenhouse.io/staleco/jobs/3",
                    "location": {"name": "Remote, United States"},
                    "content": "<p>Remote software engineer role.</p>",
                    "first_published": stale_iso,
                },
            )
        if path.endswith("/4"):
            return httpx.Response(
                200,
                json={
                    "id": 4,
                    "title": "Senior Software Engineer",
                    "absolute_url": "https://job-boards.greenhouse.io/ukco/jobs/4",
                    "location": {"name": "Remote, United Kingdom"},
                    "content": "<p>Remote software engineer role in UK.</p>",
                    "first_published": fresh_iso,
                },
            )
        if path.endswith("/5"):
            return httpx.Response(
                200,
                json={
                    "id": 5,
                    "title": "Senior Software Engineer",
                    "absolute_url": "https://job-boards.greenhouse.io/nodate/jobs/5",
                    "location": {"name": "Remote, United States"},
                    "content": "<p>Remote software engineer role without date.</p>",
                    "first_published": None,
                },
            )
        return httpx.Response(404)

    leads = [
        extract_headcountlabs_lead(_hcl_record("l1", "https://job-boards.greenhouse.io/goodco/jobs/1", "greenhouse"), region="us", allowed_countries={"US"}),
        extract_headcountlabs_lead(_hcl_record("l2", "https://job-boards.greenhouse.io/closed/jobs/2", "greenhouse"), region="us", allowed_countries={"US"}),
        extract_headcountlabs_lead(_hcl_record("l3", "https://job-boards.greenhouse.io/staleco/jobs/3", "greenhouse"), region="us", allowed_countries={"US"}),
        extract_headcountlabs_lead(_hcl_record("l4", "https://job-boards.greenhouse.io/ukco/jobs/4", "greenhouse"), region="us", allowed_countries={"US"}),
        extract_headcountlabs_lead(_hcl_record("l5", "https://job-boards.greenhouse.io/nodate/jobs/5", "greenhouse"), region="us", allowed_countries={"US"}),
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = verify_and_route_leads(
            leads,
            repository=repo,
            brief=US_BRIEF,
            now=NOW,
            client=client,
            destination=tmp_path / "batch1.csv",
            idempotency_key="run-1",
        )
        assert first["employer_requests_sent"] == 5
        assert first["selected_for_review"] == 1
        assert first["dispositions"]["selected_for_review"] == 1
        assert first["dispositions"]["rejected_closed"] == 1
        assert first["dispositions"]["rejected_stale"] == 1
        assert first["dispositions"]["rejected_brief"] == 1
        assert first["dispositions"]["rejected_unknown_age"] == 1

        with repo.connect() as conn:
            batch_id = conn.execute("SELECT batch_id FROM daily_batches LIMIT 1").fetchone()["batch_id"]
        delivered = finalize_daily_batch(repository=repo, batch_id=batch_id)
        assert delivered.status == "delivered", delivered.error
        assert delivered.delivered_at is not None
        assert delivered.selected_count == 1

        replay = verify_and_route_leads(
            leads[:1],
            repository=repo,
            brief=US_BRIEF,
            now=NOW,
            client=client,
            destination=tmp_path / "batch1.csv",
            idempotency_key="run-2",
        )
        assert replay["selected_for_review"] == 0


def test_live_check_cli_flow_and_secondary_board_fallback_summary(tmp_path: Path, _assert_internal_delivery_receipt) -> None:
    fresh_iso = (NOW - timedelta(hours=6)).isoformat()

    def hcl_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(
                200,
                json={
                    "query_timestamp": NOW.isoformat(),
                    "time_basis": {"requestMetrics": "admitted_at_utc_day", "returnedRecordMetrics": "finalized_at_utc_day", "pendingAndRejections": "included_on_admission_day"},
                    "group_by": None,
                    "data": [],
                },
            )
        if request.url.path == "/v1/jobs/count":
            # Provider explicitly prohibits source+title_advanced counts.
            assert "source" not in request.url.params
            assert len(request.url.params["title_advanced"]) <= 200
            cnt = 1 if request.url.params.get("country") == "US" else 0
            return httpx.Response(200, json={"count": cnt})
        if request.url.path == "/v1/jobs":
            return httpx.Response(
                200,
                json={"data": [_hcl_record("live-1", "https://job-boards.greenhouse.io/liveco/jobs/777", "greenhouse")]},
                headers={"X-Data-Records-Charged": "1", "X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "99999"},
            )
        return httpx.Response(404)

    def ats_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://boards-api.greenhouse.io/v1/boards/liveco/jobs/777":
            return httpx.Response(
                200,
                json={
                    "id": 777,
                    "title": "Software Engineer",
                    "absolute_url": "https://job-boards.greenhouse.io/liveco/jobs/777",
                    "location": {"name": "Remote, United States"},
                    "content": "<p>Remote US software engineer role.</p>",
                    "first_published": fresh_iso,
                },
            )
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(hcl_handler)) as hcl_client,
        httpx.Client(transport=httpx.MockTransport(ats_handler)) as ats_client,
    ):
        report = run_live_job_level_check(
            api_key="jc_live_test",
            now=NOW,
            hcl_client=hcl_client,
            ats_client=ats_client,
        )
    assert report["status"] == "success"
    assert report["production_writes"] is False
    assert report["api_records_consumed"] == 1
    assert report["provider_counts_us_remote_software"] == {"all_sources": 1}
    assert report["employer_requests_sent"] == 1
    assert report["eligible_review_count"] == 1
    assert report["repeat_control_selected"] == 0
    assert report["negative_controls"]["selected_for_review"] == 0

    store = SourceDiscoveryStore(create_repository(tmp_path / "sd.sqlite3"))
    with httpx.Client(transport=httpx.MockTransport(hcl_handler)) as hcl_client:
        disc = HeadcountLabsDiscovery(hcl_client, store, api_key="jc_live_test", enabled=True, delay_seconds=0).discover(
            base_target_identities=set(), observed_at=NOW
        )
    assert disc["verified_jobs"] == 0
    assert disc["board_queue_mode"] == "secondary_board_fallback"
    assert disc["single_posting_verifiable"] >= 1

    summary = discovery_summary(
        {
            "discovery_version": "live-source-discovery-v1",
            "discovery": {"status": "success"},
            "health": {"checked": 1, "newly_admitted": 0},
            "headcountlabs": disc,
        }
    )
    assert "secondary fallback, not verified jobs" in summary
    assert "Verified jobs (discovery-only pass): 0" in summary

    wf = Path(".github/workflows/review-source-search.yml").read_text(encoding="utf-8")
    assert "headcountlabs_check:" in wf
    assert "HEADCOUNTLABS_API_KEY: ${{ secrets.HEADCOUNTLABS_API_KEY }}" in wf
    assert "NEON_DATABASE_URL" not in wf
    assert "GOOGLE_SERVICE_ACCOUNT_JSON" not in wf


@pytest.mark.parametrize("new_board_admitted", [False, True])
@pytest.mark.parametrize("nonexact_application", [False, True])
def test_automatic_source_discovery_persists_direct_job_into_shared_inventory(
    tmp_path, monkeypatch, new_board_admitted, nonexact_application,
):
    import socket

    from job_scout.source_discovery import run_once
    from job_scout.sourcing_plan import evaluate_recent_inventory

    def deny(*args, **kwargs):
        raise AssertionError("real network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    calls = []
    fresh = (NOW - timedelta(hours=6)).isoformat()
    approved = "https://job-boards.greenhouse.io/10alabs/jobs/777"
    stale = "https://job-boards.greenhouse.io/10alabs/jobs/778"
    unknown = "https://job-boards.greenhouse.io/unadmitted/jobs/779"
    records = [
        _hcl_record("direct", approved, "greenhouse"),
        _hcl_record("duplicate", approved, "greenhouse"),
        _hcl_record("stale", stale, "greenhouse"),
        _hcl_record("unknown", unknown, "greenhouse"),
    ]

    if nonexact_application:
        # Exact vacancy is in posting_url; the other URL identifies the same
        # board but lacks the numeric Greenhouse posting ID.
        for record in records[:2]:
            record["postings"][0]["application_url"]["value"] = (
                "https://job-boards.greenhouse.io/10alabs/jobs/backend-engineer"
            )

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "api.headcountlabs.com":
            if request.url.path == "/v1/usage/analytics":
                return httpx.Response(200, json={"data": []})
            if request.url.path == "/v1/jobs/count":
                return httpx.Response(200, json={"count": len(records) if request.url.params.get("country") == "US" else 0})
            if request.url.path == "/v1/jobs":
                return httpx.Response(200, json={"data": records, "next_cursor": None})
        if request.url.path in {"/v1/boards/10alabs/jobs/777", "/v1/boards/10alabs/jobs/778"}:
            pid = int(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={
                "id": pid, "title": "Software Engineer",
                "absolute_url": f"https://job-boards.greenhouse.io/10alabs/jobs/{pid}",
                "location": {"name": "Remote, United States"},
                "content": "<p>Remote US software engineer role.</p>",
                "first_published": fresh if pid == 777 else (NOW - timedelta(days=4)).isoformat(),
            })
        # Health probe of unknown board is permitted but cannot yield direct job data.
        if request.url.path == "/v1/boards/unadmitted/jobs":
            assert request.url.params.get("content") == "false"
            return httpx.Response(200, json={"jobs": [{"id": 779}]}) if new_board_admitted else httpx.Response(404)
        if request.url.path == "/v1/boards/unadmitted/jobs/779" and new_board_admitted:
            return httpx.Response(200, json={
                "id": 779, "title": "Software Engineer", "absolute_url": unknown,
                "location": {"name": "Remote, United States"},
                "content": "<p>Remote US software engineer role.</p>", "first_published": fresh,
            })
        raise AssertionError(f"unexpected request: {request.url}")

    original_client = httpx.Client
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "jc_live_test")
    monkeypatch.setattr("job_scout.source_discovery.httpx.Client", lambda **kw: original_client(transport=httpx.MockTransport(handler), **kw))
    db = tmp_path / "normal.sqlite3"
    report = run_once(
        database=db, base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path / "report.json", now=NOW, max_health_checks=40,
        enable_headcountlabs=True,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        headcountlabs_factory=lambda *args, **kwargs: HeadcountLabsDiscovery(*args, delay_seconds=0, **kwargs),
    )
    hcl = report["headcountlabs"]
    assert hcl["persisted_jobs"] == (2 if new_board_admitted else 1)
    assert hcl["employer_requests_sent"] == (3 if new_board_admitted else 2)
    assert len([u for u in calls if "10alabs/jobs/777" in u]) == 1
    assert not any("10alabs/jobs?" in u or u.endswith("/10alabs/jobs") for u in calls)
    repository = create_repository(db)
    _, ids = evaluate_recent_inventory(repository=repository, brief=US_BRIEF, retention_hours=72, evaluated_at=NOW)
    assert len(ids) == (2 if new_board_admitted else 1)
    from job_scout.domain.daily_batch import DailyBatchRequest
    from job_scout.orchestration.daily_batch import prepare_daily_batch
    from job_scout.storage.daily_batches import DailyBatchStore

    dest = str(tmp_path / "shared-delivery.csv")
    def prepare(key):
        store = DailyBatchStore(repository)
        return prepare_daily_batch(repository=repository, request=DailyBatchRequest(
            client_id=US_BRIEF.client_id, destination=dest, idempotency_key=key,
            requested_quota=20, include_needs_review=False,
            max_jobs_per_employer_per_batch=2, max_posting_age_hours=72,
            unknown_posting_age_policy="reject", freshness_evaluated_at=NOW,
            evidence_scope_id=key, evaluation_id=key, candidate_job_ids=ids,
            evidence_sha256=store.evidence_digest(US_BRIEF.client_id, ids),
        ))
    batch = prepare("direct-inventory-batch-1")
    assert len(batch.items) == (2 if new_board_admitted else 1)
    delivered = finalize_daily_batch(repository=repository, batch_id=batch.batch_id)
    assert delivered.status == "delivered", delivered.error
    assert delivered.delivered_at is not None
    assert delivered.selected_count == len(batch.items)
    assert not prepare("direct-inventory-batch-2").items


def test_direct_job_observation_cannot_resurrect_later_closed_job(tmp_path):
    from job_scout.domain.models import JobLifecycle
    from job_scout.headcountlabs_verify import persist_admitted_verified_leads

    lead = extract_headcountlabs_lead(
        _hcl_record("direct", "https://job-boards.greenhouse.io/acme/jobs/123", "greenhouse"),
        region="us", allowed_countries={"US"}, brief=US_BRIEF,
    )
    def handler(request):
        return httpx.Response(200, json={
            "id": 123, "title": "Software Engineer",
            "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/123",
            "location": {"name": "Remote, United States"},
            "content": "<p>Remote US software engineer role.</p>",
            "first_published": (NOW - timedelta(hours=6)).isoformat(),
        })
    repo = create_repository(tmp_path / "race.sqlite3")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def run():
            return persist_admitted_verified_leads(
                [lead], repository=repo, brief=US_BRIEF, now=NOW,
                client=client, approved_companies={"greenhouse:acme": "Acme"},
            )
        assert run()["persisted_jobs"] == 1
        with repo.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            repo._compact_invalidated_identities_in_connection(
                connection, [("greenhouse", "acme", "123")],
                invalidated_at=NOW + timedelta(seconds=1),
            )
        assert run()["persisted_jobs"] == 0
        with repo.connect() as connection:
            row = connection.execute("SELECT lifecycle FROM jobs").fetchone()
        assert row["lifecycle"] == JobLifecycle.CLOSED.value


@pytest.mark.parametrize("host,api", [("jobs.lever.co","api.lever.co"),("jobs.eu.lever.co","api.eu.lever.co")])
def test_lever_exact_detail_requires_employer_timestamp_and_instance(host, api):
    pid = "22222222-2222-2222-2222-222222222222"
    link = f"https://{host}/acme/{pid}"
    lead = extract_headcountlabs_lead(
        _hcl_record("lever-1", link, "lever"), region="us", allowed_countries={"US"},
    )
    body = {"id": pid, "text": "Software Engineer", "hostedUrl": link,
            "applyUrl": link + "/apply", "workplaceType": "remote",
            "country": "US", "categories": {"location": "Remote, US"},
            "createdAt": int((NOW-timedelta(hours=6)).timestamp()*1000)}
    def handler(request):
        assert str(request.url) == f"https://{api}/v0/postings/acme/{pid}?mode=json"
        return httpx.Response(200, json=body)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert verify_single_posting(lead, client=client, now=NOW).freshness_status == "fresh_72h"
        body.pop("createdAt")
        assert verify_single_posting(lead, client=client, now=NOW).freshness_status == "unknown_posting_age"
        body["applyUrl"] = f"https://{host}/unrelated/{pid}/apply"
        held = verify_single_posting(lead, client=client, now=NOW)
        assert held.freshness_status == "unknown_posting_age"
        assert held.job is not None and held.job.apply_url is None and select_preferred_url(held.job) == link


def _workable_headcount_lead(posting="WORKABLE001"):
    return extract_headcountlabs_lead(
        _hcl_record("wk-" + posting, f"https://apply.workable.com/flosum/j/{posting}", "workable"),
        region="us", allowed_countries={"US"},
    )


@pytest.mark.parametrize("url", [
    "https://apply.workable.com/other/j/WORKABLE001",
    "https://apply.workable.com/flosum/j/WORKABLE002",
    "http://apply.workable.com/flosum/j/WORKABLE001",
    "https://apply.workable.com/flosum/j/WORKABLE001/unknown",
    "https://user@apply.workable.com/flosum/j/WORKABLE001",
])
def test_workable_exact_request_requires_bound_direct_route(url):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = verify_single_posting(
            replace(_workable_headcount_lead(), discovered_url=url), client=client, now=NOW,
        )
    assert result.verification_status == "deferred_exact_route_unproven"
    assert result.employer_requests == 0
    assert not calls


def test_workable_exact_json_is_held_and_later_workable_request_defers_on_throttle(tmp_path):
    calls = []

    def handle(request):
        calls.append(str(request.url))
        if request.url.path.endswith("WORKABLE002"):
            return httpx.Response(403, headers={"Retry-After": "900"})
        return httpx.Response(200, json={
            "shortcode": "WORKABLE001", "title": "Senior Software Engineer",
            "state": "published", "isInternal": False, "workplace": "remote", "remote": True,
            "published": NOW.isoformat(), "created_at": NOW.date().isoformat(),
            "locations": [{"countryCode": "US", "country": "United States", "hidden": False}],
        })

    repo = create_repository(tmp_path / "workable-review.sqlite3")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        report = verify_and_route_leads(
            [_workable_headcount_lead(f"WORKABLE00{i}") for i in (1, 2, 3)],
            repository=repo, brief=US_BRIEF, now=NOW, client=client,
            destination=tmp_path / "unused.csv",
        )
    assert calls == [
        f"https://apply.workable.com/api/v2/accounts/flosum/jobs/WORKABLE00{i}" for i in (1, 2)
    ]
    assert report["selected_for_review"] == 0
    held, throttled, deferred = report["jobs"]
    assert held["freshness_status"] == "unknown_posting_age"
    assert held["review_disposition"] == "rejected_unknown_age"
    assert throttled["verification_status"] == "rate_limited"
    assert deferred["verification_status"] == "deferred_provider_throttled"


def test_workable_details_never_fall_back_to_aggregated_title():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
        "shortcode": "WORKABLE001", "state": "published", "isInternal": False,
    }))) as client:
        result = verify_single_posting(_workable_headcount_lead(), client=client, now=NOW)
    assert result.verification_status == "malformed_response"
    assert result.job is None


@pytest.mark.parametrize("outcome", ["stale", "newer_closure", "fresh"])
def test_cached_direct_observation_keeps_original_time_and_freshness(tmp_path, outcome):
    from job_scout.headcountlabs_verify import (
        DirectVerificationRunState,
        persist_admitted_verified_leads,
    )

    link = "https://job-boards.greenhouse.io/acme/jobs/123"
    lead = extract_headcountlabs_lead(
        _hcl_record("shared", link, "greenhouse"),
        region="us", allowed_countries={"US"}, brief=US_BRIEF,
    )
    second_brief = US_BRIEF.model_copy(update={
        "client_id": "europe-fixture",
        "target_market": US_BRIEF.target_market.model_copy(update={"countries": {"Germany"}}),
    })
    published = NOW - timedelta(hours=72) + timedelta(seconds=1)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={
            "id": 123, "title": "Software Engineer", "absolute_url": link,
            "location": {"name": "Remote, Germany"},
            "content": "<p>Build backend software.</p>",
            "first_published": published.isoformat(),
        })

    repo = create_repository(tmp_path / "cached-race.sqlite3")
    state = DirectVerificationRunState()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def run(brief, at):
            return persist_admitted_verified_leads(
                [lead], repository=repo, brief=brief, now=at, client=client,
                approved_companies={"greenhouse:acme": "Acme"},
                direct_verification_state=state,
            )

        assert run(US_BRIEF, NOW)["rejected_brief"] == 1
        if outcome == "newer_closure":
            # Simulate a board observation closing the job after the first
            # direct fetch but before a second brief consumes its cache.
            observed_job = next(iter(state.observations.values())).result.job
            assert observed_job is not None
            with repo.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                repo._upsert_jobs_in_connection(
                    connection, [observed_job.model_copy(update={
                        "discovered_at": NOW, "last_seen_at": NOW,
                    })], NOW.isoformat(),
                )
                repo._compact_invalidated_identities_in_connection(
                    connection, [("greenhouse", "acme", "123")],
                    invalidated_at=NOW + timedelta(milliseconds=250),
                )
        at = NOW + (
            timedelta(seconds=2) if outcome == "stale" else timedelta(milliseconds=500)
        )
        report = run(second_brief, at)
        assert report["employer_requests_sent"] == 0
        assert len(calls) == 1
        with repo.connect() as connection:
            saved = connection.execute("SELECT lifecycle,last_seen_at FROM jobs").fetchone()
        if outcome == "stale":
            assert report["rejected_freshness"] == 1 and saved is None
        elif outcome == "newer_closure":
            assert report["held_newer_observation"] == 1 and saved["lifecycle"] == "closed"
        else:
            assert report["persisted_jobs"] == 1
            assert datetime.fromisoformat(saved["last_seen_at"]) == NOW


_FORM = """<html><body><form action="/AcmeCo/744000151-backend-engineer/apply">
<input name="first_name"><input name="last_name"><input type="email" name="email">
<button type="submit">Submit application</button></form></body></html>"""


@pytest.mark.parametrize(("location", "body", "budget", "enabled", "expected", "expected_calls"), [
    ("/AcmeCo/744000151-backend-engineer/apply", _FORM, 3, True, "visible_application_controls", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", _FORM, 2, True, "budget_held", 2),
    ("/AcmeCo/744000151-backend-engineer/apply", _FORM, 3, False, None, 1),
    ("/Other/744000151-backend-engineer/apply", _FORM, 3, True, "form_redirect_unproven", 2),
    ("/AcmeCo/744000152-backend-engineer/apply", _FORM, 3, True, "form_redirect_unproven", 2),
    ("https://example.org/AcmeCo/744000151-backend-engineer/apply", _FORM, 3, True, "form_redirect_unproven", 2),
    ("https://jobs.smartrecruiters.com.evil/AcmeCo/744000151-backend-engineer/apply", _FORM, 3, True, "form_redirect_unproven", 2),
    ("/AcmeCo/744000151-backend-engineer/apply?redirect=https://evil.test", _FORM, 3, True, "form_redirect_unproven", 2),
    ("/AcmeCo/744000151-backend-engineer%2fapply", _FORM, 3, True, "form_redirect_unproven", 2),
    ("https://name@jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer/apply", _FORM, 3, True, "form_redirect_unproven", 2),
    ("https://jobs.smartrecruiters.com:444/AcmeCo/744000151-backend-engineer/apply", _FORM, 3, True, "form_redirect_unproven", 2),
    ("//jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer/apply", _FORM, 3, True, "visible_application_controls", 3),
    ("/AcmeCo/744000151-backend-engineer?oga=true", _FORM, 3, True, "form_redirect_unproven", 2),
    ("/AcmeCo/744000151-backend-engineer/apply", '<div hidden>' + _FORM + '</div>', 3, True, "form_controls_unproven", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", _FORM.replace('<button type="submit">', '<button disabled type="submit">'), 3, True, "form_controls_unproven", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", _FORM.replace('action="/AcmeCo/', 'action="/Other/'), 3, True, "form_controls_unproven", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", _FORM + '<p>Applications are closed</p>', 3, True, "form_closed_signal", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", _FORM + _FORM, 3, True, "form_controls_unproven", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", None, 3, True, "form_closed_signal", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", 302, 3, True, "form_redirect_unproven", 3),
    ("/AcmeCo/744000151-backend-engineer/apply", 429, 3, True, "form_rate_limited", 3),
])
def test_disposable_application_proof_uses_exact_redirect_with_shared_budget(
    tmp_path, location, body, budget, enabled, expected, expected_calls, _assert_internal_delivery_receipt,
):
    canonical = "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer"
    record = _hcl_record("sr-form", canonical, "smartrecruiters")
    calls = []

    def hcl_handler(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [record]},
                              headers={"X-Data-Records-Charged": "1"})

    def ats_handler(request):
        calls.append(str(request.url))
        assert request.method == "GET"
        assert "authorization" not in request.headers
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={
                "id": "744000151", "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW - timedelta(hours=8)).isoformat(),
                "postingUrl": canonical, "applyUrl": canonical + "?oga=true",
                "company": {"identifier": "AcmeCo", "name": "Acme Corp"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Remote US software engineer"}}},
            })
        if str(request.url) == canonical + "?oga=true":
            return httpx.Response(302, headers={"Location": location})
        assert str(request.url) == canonical + "/apply"
        if body is None:
            return httpx.Response(410)
        if isinstance(body, int):
            return httpx.Response(body, headers={"Location": canonical})
        return httpx.Response(200, text=body, headers={"Content-Type": "text/html"})

    with (
        httpx.Client(transport=httpx.MockTransport(hcl_handler)) as hcl,
        httpx.Client(transport=httpx.MockTransport(ats_handler), follow_redirects=True) as ats,
    ):
        report = run_live_job_level_check(
            api_key="jc_live_test", now=NOW, hcl_client=hcl, ats_client=ats,
            max_employer_requests=budget, check_application_forms=enabled,
            output=tmp_path / "report.json",
        )
    assert report["status"] == "success"
    assert report["production_writes"] is False
    assert report["eligible_review_count"] == 1
    assert report["employer_requests_sent"] == len(calls) == expected_calls
    assert report["repeat_control_selected"] == 0
    if enabled:
        assert list(report["application_proofs"].values()) == [expected]
    else:
        assert "application_proofs" not in report


@pytest.mark.parametrize(("host", "next_route", "expected", "count"), [
    ("jobs.lever.co", None, "visible_application_controls", 1),
    ("jobs.eu.lever.co", None, "visible_application_controls", 1),
    ("jobs.lever.co", "same", "visible_application_controls", 2),
    ("jobs.lever.co", "other", "form_redirect_unproven", 1),
])
def test_disposable_lever_proof_does_not_cross_instances(host, next_route, expected, count):
    from job_scout.application_proof import probe_application
    from job_scout.domain.models import Job

    posting = "aabbccdd-1234-4444-8888-111122223333"
    route = f"https://{host}/acme/{posting}"
    job = Job(
        id="job-probe", source="lever", source_job_id=posting,
        source_board_id=("eu" if ".eu." in host else "global") + ":acme",
        title="Software Engineer", company="Acme", job_url=route,
        canonical_url=route, apply_url=route, content_fingerprint="probe",
    )
    requests = []
    form = ('<form><input type="email"><input type="file" name="resume">'
            '<button type="submit">Submit</button></form>')

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        if str(request.url) == route and next_route:
            target = (route + "/apply" if next_route == "same"
                      else f"https://jobs.eu.lever.co/acme/{posting}/apply")
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(200, text=form, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler), auth=("private", "secret"),
                      cookies={"private": "cookie"}, follow_redirects=True) as client:
        result = probe_application(job, client, remaining_requests=2)
    assert result.status == expected
    assert len(requests) == result.requests == count


def test_disposable_application_probe_dedupes_and_stops_globally_after_429(tmp_path):
    canonical = "https://jobs.smartrecruiters.com/AcmeCo/744000151-backend-engineer"
    posting = "aabbccdd-1234-4444-8888-111122223333"
    other = f"https://jobs.lever.co/elseco/{posting}"
    leads = [
        extract_headcountlabs_lead(_hcl_record(f"sr-{i}", canonical, "smartrecruiters", employer="AcmeCo"),
                                  region="us", allowed_countries={"US"}, brief=US_BRIEF)
        for i in range(2)
    ] + [
        extract_headcountlabs_lead(_hcl_record("lever", other, "lever", employer="ElseCo"),
                                  region="us", allowed_countries={"US"}, brief=US_BRIEF)
    ]
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={
                "id": "744000151", "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW - timedelta(hours=8)).isoformat(),
                "postingUrl": canonical, "applyUrl": canonical + "/apply",
                "company": {"identifier": "AcmeCo", "name": "Acme Corp"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Remote US software engineer"}}},
            })
        if request.url.host == "api.lever.co":
            return httpx.Response(200, json={
                "id": posting, "text": "Software Engineer", "hostedUrl": other,
                "applyUrl": other + "/apply", "descriptionPlain": "Remote US software engineer.",
                "categories": {"location": "Remote, United States"}, "country": "US",
                "workplaceType": "remote", "createdAt": int((NOW - timedelta(hours=6)).timestamp() * 1000),
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        return httpx.Response(429, headers={"Retry-After": "60"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = verify_and_route_leads(
            leads, repository=create_repository(tmp_path / "probe.sqlite3"), brief=US_BRIEF,
            now=NOW, client=client, max_employer_requests=8, check_application_forms=True,
            destination=tmp_path / "review.csv",
        )
    assert report["selected_for_review"] == 2
    assert report["employer_requests_sent"] == len(calls) == 4  # 3 exact detail reads; one form GET
    assert sorted(report["application_proofs"].values()) == [
        "form_rate_limit_held", "form_rate_limited",
    ]


@pytest.mark.parametrize(("cap", "enabled", "expected_details", "expected_forms"), [
    (15, True, 12, 3),
    (15, False, 15, 0),
    (1, True, 1, 0),
    (2, True, 1, 1),
])
def test_disposable_form_audit_reserves_requests_under_detail_saturation(
    tmp_path, cap, enabled, expected_details, expected_forms,
):
    leads = []
    for i in range(16):
        link = f"https://jobs.smartrecruiters.com/Board{i}/{744000151000 + i}-software-engineer"
        record = _hcl_record(f"lead-{i}", link, "smartrecruiters", employer=f"Independent Employer {i}")
        leads.append(extract_headcountlabs_lead(record, region="us", allowed_countries={"US"}, brief=US_BRIEF))

    calls = []

    def handler(request):
        calls.append(str(request.url))
        assert request.method == "GET"
        if request.url.host == "api.smartrecruiters.com":
            # The public detail route carries the exact board and numeric ID.
            board, posting = request.url.path.split("/")[-3::2]
            index = int(board.removeprefix("board"))
            canonical = f"https://jobs.smartrecruiters.com/Board{index}/{posting}-software-engineer"
            return httpx.Response(200, json={
                "id": posting, "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW - timedelta(hours=8)).isoformat(),
                "postingUrl": canonical, "applyUrl": canonical + "/apply",
                "company": {"identifier": f"Board{index}", "name": f"Independent Employer {index}"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": f"Remote US software engineer position {index}."}}},
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        return httpx.Response(
            200, text='<form><input type="email"><input type="file" name="resume">'
            '<button type="submit">Submit</button></form>',
            headers={"Content-Type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = verify_and_route_leads(
            leads, repository=create_repository(tmp_path / "saturated.sqlite3"), brief=US_BRIEF,
            now=NOW, client=client, max_employer_requests=cap, check_application_forms=enabled,
            destination=tmp_path / "review.csv",
        )
    assert report["employer_requests_sent"] == len(calls) == cap
    assert len(set(calls)) == cap  # no hidden retries or duplicate probe
    assert report["verified_at_employer"] == expected_details
    assert report["selected_for_review"] == expected_details
    assert report["deferred_counts"]["deferred_request_budget"] == 16 - expected_details
    if enabled:
        proofs = list(report["application_proofs"].values())
        assert proofs.count("visible_application_controls") == expected_forms
        assert proofs.count("budget_held") == expected_details - expected_forms
    else:
        assert "application_proofs" not in report


@pytest.mark.parametrize("invalid", [[], ["US"], ["EU"], ["UK"], ["DE", "DE"], ["DE", " US"], ["de"], ["Japan"]])
def test_dual_rehearsal_rejects_invalid_scope_before_request(invalid):
    def no_network(_request):
        pytest.fail("invalid scope cannot contact provider")

    with (
        httpx.Client(transport=httpx.MockTransport(no_network)) as client,
        pytest.raises(ValueError, match="explicit European ISO"),
    ):
        run_live_job_level_check(
            api_key="jc_live_test", now=NOW, hcl_client=client, ats_client=client,
            europe_rehearsal_countries=invalid,
        )


@pytest.mark.parametrize("scenario", [
    "both", "bounded", "one_record", "us_throttle", "monthly_floor",
    "provider_429", "provider_401", "provider_invalid", "provider_network",
    "reuse_slack", "partial_redirect", "reuse_throttle",
])
def test_dual_rehearsal_uses_actual_discovery_shared_limits(tmp_path, monkeypatch, scenario):
    from job_scout.headcountlabs import MONTHLY_RECORD_CAP

    # Avoid wall-clock pacing only; real discovery, cap, cursor and Review code run.
    monkeypatch.setattr("job_scout.headcountlabs.time.sleep", lambda _duration: None)
    requested = []
    employer_calls = []

    def hcl_handler(request):
        assert request.method == "GET"
        if request.url.path == "/v1/usage/analytics":
            headers = {"X-Data-Records-Limit": "100000", "X-Data-Records-Remaining": "10000"} if scenario == "monthly_floor" else {}
            return httpx.Response(200, json={"data": []}, headers=headers)
        scope = request.url.params["country"]
        assert scope in {"US", "DE,GB,PL"}
        if request.url.path == "/v1/jobs/count":
            count = 1 if scope != "US" and scenario in {"reuse_slack", "partial_redirect", "reuse_throttle"} else 20
            return httpx.Response(200, json={"count": count})
        assert request.url.path == "/v1/jobs"
        if scope != "US" and scenario.startswith("provider_"):
            if scenario == "provider_network":
                raise httpx.ConnectError("synthetic transport failure", request=request)
            http_status = {"provider_429": 429, "provider_401": 401, "provider_invalid": 400}[scenario]
            return httpx.Response(http_status, json={"error": {"message": "synthetic failure"}})
        limit = int(request.url.params["limit"])
        requested.append((scope, limit))
        assert sum(n for _, n in requested) <= 25
        group = 1 if scope == "US" else 2
        records = []
        for i in range(limit):
            posting = 744000151000 + group * 100 + i
            link = f"https://jobs.smartrecruiters.com/G{group}Board{i}/{posting}-software-engineer"
            records.append(_hcl_record(
                f"lead-{group}-{i}", link, "smartrecruiters", employer=f"Employer {group}-{i}",
                country="US" if group == 1 else "DE",
            ))
        return httpx.Response(200, json={
            "data": records,
            "next_cursor": "remaining-page" if scenario in {"bounded", "one_record"} else None,
        }, headers={"X-Data-Records-Charged": str(limit)})

    def ats_handler(request):
        assert request.method == "GET"
        employer_calls.append(str(request.url))
        assert len(employer_calls) <= 15
        if request.url.host == "api.smartrecruiters.com":
            board, posting = request.url.path.split("/")[-3::2]
            group = int(board[1])
            index = int(board.split("board")[1])
            canonical = f"https://jobs.smartrecruiters.com/G{group}Board{index}/{posting}-software-engineer"
            return httpx.Response(200, json={
                "id": posting, "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW - timedelta(hours=8)).isoformat(),
                "postingUrl": canonical, "applyUrl": canonical + "/apply",
                "company": {"identifier": f"G{group}Board{index}", "name": f"Employer {group}-{index}"},
                "location": {"country": "us" if group == 1 else "de", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": f"Remote software engineer role {group}-{index}"}}},
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        if scenario == "us_throttle" or (
            scenario == "reuse_throttle" and "G2Board" in str(request.url)
        ):
            return httpx.Response(429, headers={"Retry-After": "60"})
        if scenario == "partial_redirect" and "G1Board1" in str(request.url) and request.url.path.endswith("/apply"):
            return httpx.Response(302, headers={"Location": str(request.url).removesuffix("/apply")})
        return httpx.Response(
            200, text='<form><input type="email"><input type="file" name="resume">'
            '<button type="submit">Submit</button></form>', headers={"Content-Type": "text/html"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(hcl_handler)) as hc,
        httpx.Client(transport=httpx.MockTransport(ats_handler)) as ats,
    ):
        report = run_live_job_level_check(
            api_key="jc_live_test", now=NOW, max_records=1 if scenario == "one_record" else 100,
            max_employer_requests=30, hcl_client=hc, ats_client=ats, check_application_forms=True,
            europe_rehearsal_countries=["DE", "PL", "GB"], output=tmp_path / "dual.json",
        )
    assert report["mode"] == "headcountlabs_dual_region_rehearsal"
    assert report["production_writes"] is False
    assert report["record_cap"] == (1 if scenario == "one_record" else 25)
    assert report["employer_request_cap"] == 15
    assert report["europe_rehearsal_countries"] == ["DE", "GB", "PL"]
    assert report["monthly_record_cap"] == MONTHLY_RECORD_CAP
    assert "jobs" not in report and "https://jobs.smartrecruiters.com" not in (tmp_path / "dual.json").read_text()
    assert report["employer_requests_sent"] == len(employer_calls) <= 15
    regions = report["regions"]
    if scenario == "monthly_floor":
        assert not requested and not employer_calls
        assert report["status"] not in {"success", "bounded_complete"}
        return
    if scenario == "one_record":
        assert report["status"] == "bounded_complete"
        assert report["discovery_status"] == "partial"
        assert requested == [("US", 1)]
        assert regions["eu"]["search_stop_reason"] == "run_record_cap"
        assert regions["eu"]["employer_requests_sent"] == 0
        return
    if scenario.startswith("provider_"):
        assert report["status"] not in {"success", "bounded_complete"}
        assert report["discovery_status"] == "partial"
        assert regions["eu"]["search_status"] == "stopped"
        assert regions["eu"]["search_stop_reason"] not in {None, "run_record_cap", "quota_or_run_record_cap"}
        return
    assert {scope for scope, _ in requested} == {"US", "DE,GB,PL"}
    assert report["api_records_consumed"] == sum(n for _, n in requested) <= 25
    assert regions["us"]["indexed_leads"] and regions["eu"]["indexed_leads"]
    if scenario == "reuse_throttle":
        assert report["status"] == "partial"
        assert regions["us"]["employer_requests_sent"] == 8
        assert regions["eu"]["application_proofs"]["form_rate_limited"] == 1
        return
    if scenario in {"reuse_slack", "partial_redirect"}:
        assert report["status"] == "success"
        assert regions["us"]["employer_requests_sent"] > 8
        assert regions["eu"]["employer_requests_sent"] == 2
        assert report["employer_requests_sent"] <= 15
        assert regions["us"]["application_proofs"]["visible_application_controls"] > 2
        if scenario == "partial_redirect":
            redirects = [p for p in regions["us"]["application_proof_postings"]
                         if p["posting_id"] == "744000151101"]
            assert len(redirects) == 1 and redirects[0]["status"] == "budget_held"
            assert sum("G1Board1" in u and "/apply" in u for u in employer_calls) == 1
        return
    if scenario == "us_throttle":
        assert report["status"] == "partial" and report["reason"] == "employer_verification_incomplete"
        assert regions["us"]["application_proofs"]["form_rate_limited"] == 1
        assert regions["eu"]["employer_requests_sent"] == 0
        assert regions["eu"]["verification_stop_reason"] == "prior_region_rate_limit"
        assert regions["eu"]["deferred_counts"]["deferred_prior_region_rate_limit"] > 0
        assert "deferred_request_budget" not in regions["eu"]["deferred_counts"]
        assert "deferred_request_budget" not in regions["eu"]["dispositions"]
    else:
        if scenario == "bounded":
            assert report["status"] == "bounded_complete"
            assert report["discovery_status"] == "partial"
            assert report["api_records_consumed"] == 24
            assert all(regions[r]["search_stop_reason"] == "quota_or_run_record_cap" for r in ("us", "eu"))
        else:
            assert report["status"] == report["discovery_status"] == "success"
        assert report["employer_requests_sent"] == 15
        for region in ("us", "eu"):
            r = regions[region]
            assert r["eligible_review_count"] > 0
            assert r["application_proofs"]["visible_application_controls"] > 0
            assert all(p["source"] == "smartrecruiters" and p["posting_id"].isdigit()
                       for p in r["application_proof_postings"])


@pytest.mark.parametrize(("status", "expected_exit"), [
    ("success", 0), ("bounded_complete", 0), ("partial", 3),
])
def test_dual_rehearsal_manual_summary_omits_private_posting_details(
    tmp_path, monkeypatch, capsys, status, expected_exit,
):
    import json
    import runpy
    import sys

    workflow = Path(".github/workflows/review-source-search.yml").read_text(encoding="utf-8")
    assert 'headcountlabs_europe_rehearsal:' in workflow
    assert 'default: ""' in workflow
    assert 'headcountlabs_form_check:' in workflow
    assert 'args+=(--europe-rehearsal-countries "$EUROPE_REHEARSAL")' in workflow
    assert "NEON_DATABASE_URL" not in workflow and "GOOGLE_SERVICE_ACCOUNT_JSON" not in workflow
    report = tmp_path / "proof.json"
    report.write_text(json.dumps({
        "mode": "headcountlabs_dual_region_rehearsal",
        "status": status, "production_writes": False,
        "regions": {"eu": {
            "eligible_review_count": 1,
            "application_proofs": {"visible_application_controls": 1},
            "unknown_future_field": "PRIVATE-URL-CANARY",
            "application_proof_postings": [{"source": "smartrecruiters", "posting_id": "PRIVATEPOSTINGID",
                                            "status": "visible_application_controls"}],
        }},
        "jobs": [{"official_url": "https://not-printed.example/secret"}],
    }), encoding="utf-8")
    script = workflow.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY"', 1)[1].split("\n", 1)[1].split("\n          PY", 1)[0]
    summary = tmp_path / "summary.py"
    summary.write_text("\n".join(line[10:] for line in script.splitlines()), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["summary", str(report)])
    with pytest.raises(SystemExit) as end:
        runpy.run_path(str(summary))
    assert end.value.code == expected_exit
    output = capsys.readouterr().out
    assert "visible_application_controls" in output
    assert "PRIVATEPOSTINGID" not in output and "PRIVATE-URL-CANARY" not in output
    assert "not-printed.example" not in output


@pytest.mark.parametrize("patch", [
    {"reason": "network_error"},
    {"error": "provider failure"},
    {"monthly_records_remaining_in_cap": 0},
    {"regions": {"us": {"status": "partial", "stopped_reason": "unknown"}, "eu": {"status": "success"}}},
    {"regions": {"us": {"status": "partial", "stopped_reason": "quota_or_run_record_cap",
                        "records_consumed": 12, "countries_queried": ["US"]}}},
    {"regions": {"us": {"status": "success", "countries_queried": ["US"]},
                 "eu": {"status": "skipped", "reason": "run_record_cap"}}},
])
def test_dual_completion_never_promotes_unexplained_partial_or_quota_stop(patch):
    from job_scout.headcountlabs_verify import _dual_discovery_status

    raw = {
        "status": "partial", "monthly_records_remaining_in_cap": 100, "records_consumed": 24,
        "regions": {
            "us": {"status": "partial", "stopped_reason": "quota_or_run_record_cap",
                   "records_consumed": 12, "countries_queried": ["US"]},
            "eu": {"status": "partial", "stopped_reason": "quota_or_run_record_cap",
                   "records_consumed": 12, "countries_queried": ["DE"]},
        },
    }
    assert _dual_discovery_status(raw, 25) == "bounded_complete"
    assert _dual_discovery_status(raw | patch, 25) == "partial"


@pytest.mark.parametrize("scenario,expected_selected", [
    ("wrong_apply", 1), ("wrong_post_apply", 1), ("foreign_instance_apply", 1),
    ("stale", 0), ("unknown", 0), ("closed", 0), ("wrong_hosted", 0), ("foreign_hosted", 0),
    ("wrong_response_id", 0),
])
def test_lever_exact_hosted_fallback_is_shared_native_and_headcount_route(tmp_path, scenario, expected_selected):
    from job_scout.collectors.lever import LeverCollector
    from job_scout.headcountlabs_verify import _source_target
    from job_scout.storage.daily_batches import DailyBatchStore

    pid = "22222222-2222-2222-2222-222222222222"
    other = "33333333-3333-3333-3333-333333333333"
    hosted = f"https://jobs.lever.co/acme/{pid}"
    lead = extract_headcountlabs_lead(
        _hcl_record("lever-exact-fallback", hosted, "lever"), region="us",
        allowed_countries={"US"}, brief=US_BRIEF,
    )
    body = {
        "id": pid, "text": "Senior Software Engineer", "hostedUrl": hosted,
        "applyUrl": f"https://jobs.lever.co/other/{pid}/apply",
        "workplaceType": "remote", "country": "US", "categories": {"location": "Remote, US"},
        "descriptionPlain": "Build software services and develop applications. Fully remote in the United States.",
        "createdAt": int((NOW-timedelta(hours=6)).timestamp()*1000),
    }
    if scenario == "wrong_post_apply":
        body["applyUrl"] = hosted.replace(pid, other) + "/apply"
    elif scenario == "foreign_instance_apply":
        body["applyUrl"] = hosted.replace("jobs.lever.co", "jobs.eu.lever.co") + "/apply"
    elif scenario == "stale":
        body["createdAt"] = int((NOW-timedelta(hours=73)).timestamp()*1000)
    elif scenario == "unknown":
        body.pop("createdAt")
    elif scenario == "wrong_hosted":
        body["hostedUrl"] = hosted.replace(pid, other)
    elif scenario == "foreign_hosted":
        body["hostedUrl"] = hosted.replace("jobs.lever.co", "jobs.eu.lever.co")
    elif scenario == "wrong_response_id":
        body["id"] = other
    calls = []

    def handler(req):
        assert req.method == "GET"
        calls.append(str(req.url))
        if scenario == "closed":
            return httpx.Response(410)
        return httpx.Response(200, json=body)

    repository = create_repository(tmp_path/"lever-fallback.sqlite")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = verify_and_route_leads(
            [lead], repository=repository, brief=US_BRIEF, now=NOW,
            client=client, destination=tmp_path/"only-disposable.csv",
        )
    assert len(calls) == result["employer_requests_sent"] == 1
    assert result["selected_for_review"] == expected_selected
    if expected_selected:
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[body]))) as client:
            native = LeverCollector(client, delay=0).collect(_source_target(lead))
        assert native.jobs[0].apply_url is None and select_preferred_url(native.jobs[0]) == hosted
        with repository.connect() as c:
            batch_id = c.execute("SELECT batch_id FROM daily_batches").fetchone()[0]
        assert DailyBatchStore(repository).export_rows(batch_id)[0]["Job Link"] == hosted


@pytest.mark.parametrize(("provider_country", "expected_decision", "expected_selected"), [
    ("CY", "strong_match", 1), ("CZ", "strong_match", 1),
    ("EE", "strong_match", 1), ("GR", "strong_match", 1),
    ("SE", "strong_match", 1), ("SK", "strong_match", 1),
    ("DE", "reject", 0), ("US", "reject", 0), ("KR", "reject", 0),
    ("EU", "reject", 0), ("ZZ", "reject", 0), ("CY,US", "reject", 0),
])
def test_lever_index_route_respects_explicit_official_market_codes(
    tmp_path, provider_country, expected_decision, expected_selected,
):
    # The index's Cyprus hint is non-authoritative. Only the employer detail
    # may establish market fit. No real employer or application request.
    scope = {"Cyprus", "Czechia", "Estonia", "Greece", "Sweden", "Slovakia"}
    brief = US_BRIEF.model_copy(update={
        "client_id": "europe-country-code-fixture",
        "target_market": US_BRIEF.target_market.model_copy(update={"countries": scope}),
    })
    pid = "22222222-2222-4222-8222-222222222222"
    link = f"https://jobs.eu.lever.co/acme/{pid}"
    lead = extract_headcountlabs_lead(
        _hcl_record("lever-country", link, "lever", country="CY"),
        region="europe", allowed_countries={"CY", "CZ", "EE", "GR", "SE", "SK"},
        brief=brief,
    )
    body = {
        "id": pid, "text": "Software Engineer", "hostedUrl": link,
        "applyUrl": link + "/apply", "workplaceType": "remote",
        "country": provider_country, "categories": {"location": "Remote, Cyprus"},
        "descriptionPlain": "Develop and maintain backend software.",
        "createdAt": int((NOW - timedelta(hours=72)).timestamp() * 1000),
    }
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=body)

    repo = create_repository(tmp_path / "lever-country.sqlite3")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = verify_and_route_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client,
            max_employer_requests=1, destination=tmp_path / "out.csv",
        )
    assert calls == [f"https://api.eu.lever.co/v0/postings/acme/{pid}?mode=json"]
    assert result["employer_requests_sent"] == 1
    assert result["jobs"][0]["freshness_status"] == "fresh_72h"
    assert result["jobs"][0]["match_decision"] == expected_decision
    assert result["selected_for_review"] == expected_selected


def test_core_detail_seam_keeps_headcount_evidence_and_resume_identity():
    from job_scout.exact_core_posting import (
        ExactPostingRequest,
        fetch_exact_core_posting,
        source_target,
    )
    from job_scout.headcountlabs import _lead_resume_key

    link = "https://job-boards.greenhouse.io/acme/jobs/123"
    lead = extract_headcountlabs_lead(
        _hcl_record("shared", link, "greenhouse"),
        region="us", allowed_countries={"US"}, brief=US_BRIEF,
    )
    assert lead.ats_candidate is not None
    request = ExactPostingRequest(
        ats_candidate=lead.ats_candidate, employer_name=lead.employer_name,
        provider_posting_id=lead.provider_posting_id, external_path=lead.external_path,
    )
    published = NOW - timedelta(hours=12)
    calls = []
    resume = _lead_resume_key(lead)

    def handler(http_request):
        calls.append(str(http_request.url))
        return httpx.Response(200, json={
            "id": 123, "title": "Software Engineer", "absolute_url": link,
            "location": {"name": "Remote, United States"},
            "content": "<p>Build backend software.</p>",
            "first_published": published.isoformat(),
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        neutral, status, attempts, error = fetch_exact_core_posting(request, source_target(request), client)
        hcl = verify_single_posting(lead, client=client, now=NOW)

    assert neutral is not None and hcl.job is not None
    assert (status, attempts, error) == ("verified", 1, None)
    assert (hcl.verification_status, hcl.employer_requests, hcl.error) == (status, attempts, error)
    assert calls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"] * 2
    assert hcl.job.posted_at == neutral.posted_at == published
    assert "headcountlabs_discovery" not in neutral.raw_metadata
    assert hcl.job.raw_metadata == {
        **neutral.raw_metadata, "headcountlabs_discovery": lead.source_posting_evidence,
    }
    assert hcl.discovery_evidence == lead.source_posting_evidence
    assert hcl.public_summary()["headcountlabs_job_id"] == "shared"
    assert _lead_resume_key(lead) == resume
    omit = {"discovered_at", "last_seen_at", "raw_metadata"}
    assert hcl.job.model_dump_json(exclude=omit) == neutral.model_dump_json(exclude=omit)


def test_workday_same_advertised_requisition_distinct_paths_are_independent(tmp_path):
    from job_scout.headcountlabs_verify import (
        DirectVerificationRunState,
        persist_admitted_verified_leads,
    )

    first = "/job/Remote-US/Software-Engineer_R-99"
    second = "/job/Remote-US/Backend-Engineer_R-99"
    links = tuple("https://acme.wd5.myworkdayjobs.com/Careers" + path for path in (first, second))
    leads = [
        extract_headcountlabs_lead(
            _hcl_record(f"same-requisition-{i}", link, "workday"),
            region="us", allowed_countries={"US"}, brief=US_BRIEF,
        )
        for i, link in enumerate(links)
    ]
    assert all(item.ats_candidate is not None for item in leads)
    assert {item.provider_posting_id for item in leads} == {"R-99"}
    assert {item.external_path for item in leads} == {first, second}
    identity = leads[0].ats_candidate["target_identity"]
    assert identity == leads[1].ats_candidate["target_identity"]
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(404)

    repo = create_repository(tmp_path / "exact-path.sqlite3")
    run = DirectVerificationRunState()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def observe(batch):
            return persist_admitted_verified_leads(
                batch, repository=repo, brief=US_BRIEF, now=NOW, client=client,
                approved_companies={identity: "Acme"}, direct_verification_state=run,
                track_retry_leads=True,
            )
        result = observe(leads)
        assert result["employer_requests_sent"] == 2
        assert result["verified_jobs"] == result["persisted_jobs"] == 0
        assert result["_retry_lead_keys"] == []
        repeat = observe(leads)
        assert repeat["employer_requests_sent"] == 0
    prefix = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers"
    assert calls == [prefix + first, prefix + second]
    assert {key[2] for key in run.observations} == {first, second}
    with repo.connect() as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


@pytest.mark.parametrize("status", ["success", "partial", "stopped"])
def test_single_region_public_summary_never_emits_candidate_or_provider_detail(tmp_path, monkeypatch, capsys, status):
    import json
    import runpy
    import sys

    workflow = Path(".github/workflows/review-source-search.yml").read_text()
    script = workflow.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY"', 1)[1].split("\n", 1)[1].split("\n          PY", 1)[0]
    summary = tmp_path / "summary.py"
    summary.write_text("\n".join(line[10:] for line in script.splitlines()))
    report = tmp_path / "report.json"
    report.write_text(json.dumps({
        "mode": "headcountlabs_live_job_check", "status": status, "production_writes": False,
        "api_requests_sent": 5, "api_records_consumed": 24, "verified_at_employer": 2,
        "eligible_review_count": 1, "stop_reason": "rate_limited", "stop_http_status": 429,
        "stop_detail": "PRIVATE-RAW-ERROR https://fixture.invalid/secret",
        "jobs": [{"provider_posting_id": "PRIVATE-ID", "employer": "PRIVATE-EMPLOYER", "title": "PRIVATE-TITLE",
                  "official_url": "https://fixture.invalid/post", "error": "PRIVATE-JOB-ERROR"}],
        "deferred_counts": {"deferred_request_budget": 2, "PRIVATE-COUNT-KEY": 1},
        "dispositions": {"selected_for_review": 1},
        "application_proofs": {"PRIVATE-FORM-ID": "visible_application_controls"},
    }))
    monkeypatch.setattr(sys, "argv", ["summary", str(report)])
    if status == "success":
        runpy.run_path(str(summary))
    else:
        with pytest.raises(SystemExit) as end:
            runpy.run_path(str(summary))
        assert end.value.code == 3
    captured = capsys.readouterr()
    assert "PRIVATE-" not in captured.out + captured.err and "fixture.invalid" not in captured.out + captured.err
    assert "Eligible Review rows (disposable SQLite): 1" in captured.out
    assert "rate_limited (HTTP 429)" in captured.out and "'other': 1" in captured.out
    assert "visible_application_controls" in captured.out and "Data discovered via Headcount Labs" in captured.out
    assert '--output "$report" > /dev/null 2>/dev/null' in workflow


@pytest.mark.parametrize("step_start,step_end,environment", [
    ("Check Headcount Labs job-level auth", "Check exact optional employer publication", {"EUROPE_REHEARSAL": "DE,PL", "FORM_CHECK": "true", "PRIVATE_RECIPIENT": ""}),
    ("Check exact optional employer publication", "Search public sources", {"SCOPES": "gem|fixture|US"}),
    ("Check indexed optional employer evidence", "Inspect fixed Breezy", {}),
    ("Search public sources", "Check indexed optional employer evidence", {"KNOWN_BOARD_REVIEW": "true"}),
    ("Search public sources", "Check indexed optional employer evidence", {"BOARD_URLS": "https://fixture.invalid/board"}),
])
def test_public_diagnostic_failed_cli_does_not_echo_raw_stdout_or_stderr(tmp_path, step_start, step_end, environment):
    import os
    import subprocess
    from textwrap import dedent

    workflow = Path(".github/workflows/review-source-search.yml").read_text()
    step = workflow.split("- name: " + step_start, 1)[1].split("- name: " + step_end, 1)[0]
    script = dedent(step.split("run: |", 1)[1]).split('python - "$report"', 1)[0]
    fake = tmp_path / "python"
    fake.write_text('#!/bin/bash\nprintf "PRIVATE-STDOUT"\nprintf "PRIVATE-STDERR https://fixture.invalid/token" >&2\nexit 7\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TMPDIR": str(tmp_path),
           "HEADCOUNT_CHECK": "false", "FORM_CHECK": "false", "EUROPE_REHEARSAL": "", "KNOWN_BOARD_REVIEW": "false",
           "BOARD_URLS": "", "SCOPES": "", "KREATIVE_FOUR": "false", "KREATIVE_IDENTITY": "false", "INDEX_CHECK": "false",
           **environment}
    result = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, check=False)
    assert result.returncode == 7
    assert b"PRIVATE-" not in result.stdout + result.stderr and b"fixture.invalid" not in result.stdout + result.stderr
    assert b"failed before summary" in result.stderr


def test_public_summary_counts_preserve_known_compounds_without_prefix_bypass():
    from validation.public_review_summary import counts
    assert counts({"not_reached": 1, "personio_held": 2, "breezy_retry": 3, "rejected_wrong_region": 4,
                   "deferred_missing_posting_id": 5, "breezy_PRIVATE-POST": 6, "#": 7}) == {
        "breezy_retry": 3, "deferred_missing_posting_id": 5, "not_reached": 1, "other": 13,
        "personio_held": 2, "rejected_wrong_region": 4,
    }


@pytest.mark.parametrize(("application", "posting", "expected_id", "expected_field"), [
    ("/acme/jobs/backend", "/acme/jobs/123", "123", "posting_url"),
    ("/acme/jobs/backend", "/other/jobs/123", None, "application_url"),
    ("/acme/jobs/backend", "/acme/jobs/no-id", None, "application_url"),
    ("/acme/jobs/456", "/acme/jobs/123", "456", "application_url"),
])
def test_greenhouse_sibling_exact_link_never_changes_existing_bound_board_or_id(
    application, posting, expected_id, expected_field,
):
    host = "https://job-boards.greenhouse.io"
    record = _hcl_record("sibling", host + posting, "greenhouse")
    record["postings"][0]["application_url"]["value"] = host + application
    lead = extract_headcountlabs_lead(record, region="us", allowed_countries={"US"}, brief=US_BRIEF)
    assert lead.provider_posting_id == expected_id
    assert lead.source_url_field == expected_field
    assert lead.ats_candidate["target_identity"] == "greenhouse:acme"
    assert lead.source_posting_evidence["authoritative_publication_proof"] is False


@pytest.mark.parametrize("source", ["ashby", "lever"])
@pytest.mark.parametrize("form_attr,button_attr,visible", [
    ('method="post"', '', True),
    ('method="dialog"', '', False),
    ('method="post"', 'formmethod="DIALOG"', False),
    ('method="post"', 'style="opacity:0!important"', False),
    ('method="post"', 'style="content-visibility:hidden"', False),
])
def test_form_requires_visible_submitting_control(source, form_attr, button_attr, visible):
    from job_scout.application_proof import probe_application
    from job_scout.domain.models import Job

    posting = "aabbccdd-1234-4444-8888-111122223333"
    host, board, suffix = (
        ("jobs.ashbyhq.com", "acme", "application") if source == "ashby"
        else ("jobs.lever.co", "global:acme", "apply")
    )
    canonical = f"https://{host}/acme/{posting}"
    job = Job(
        id="example", source=source, source_job_id=posting, source_board_id=board,
        title="Software Engineer", company="Acme", job_url=canonical,
        canonical_url=canonical, apply_url=f"{canonical}/{suffix}", content_fingerprint="fixture",
    )

    def handler(request):
        assert request.method == "GET" and str(request.url) == str(job.apply_url)
        return httpx.Response(200, html=(
            f'<form {form_attr}><input type="email"><input type="file" name="resume">'
            f'<button type="submit" {button_attr}>Submit application</button></form>'
        ))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        proof = probe_application(job, client, remaining_requests=1)
    assert proof.requests == 1
    assert proof.status == ("visible_application_controls" if visible else "form_controls_unproven")


def test_approved_workable_board_is_queued_checked_and_reused(tmp_path):
    from job_scout.source_discovery import SourceAdmissionProbe

    store = SourceDiscoveryStore(create_repository(tmp_path / "workable-discovery.sqlite3"))
    records = [
        _hcl_record("bad-first", "https://apply.workable.com/flosum/j/WORKABLE001", "workable",
                    source_posting_id="WRONGCODE"),
        _hcl_record("yes", "https://apply.workable.com/flosum/j/WORKABLE001", "workable",
                    source_posting_id="WORKABLE001"),
        _hcl_record("outside", "https://apply.workable.com/acme/j/WORKABLE002", "workable",
                    source_posting_id="WORKABLE002"),
        _hcl_record("wrong-id", "https://apply.workable.com/methods/j/WORKABLE003", "workable",
                    source_posting_id="WRONGCODE"),
        _hcl_record("contradictory", "https://apply.workable.com/lawnstarter/j/WORKABLE004", "workable",
                    source_posting_id="WORKABLE004"),
    ]
    records[-1]["postings"][0]["application_url"]["value"] = "https://apply.workable.com/lawnstarter/j/WORKABLE005"
    requests = []

    def handler(request):
        requests.append(str(request.url))
        assert request.url.path == "/api/v1/widget/accounts/flosum"
        return httpx.Response(200, json={"jobs": [{"shortcode": "WORKABLE001", "title": "Software Engineer"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        runner = HeadcountLabsDiscovery(client, store, api_key="jc_live_test", enabled=True)
        common = {"region": "US", "allowed_countries": {"US"}, "brief": US_BRIEF,
                  "base_target_identities": set(), "observed_at": NOW, "query_id": "test", "snapshot_id": "test"}
        assert runner.ingest_records(records, **common)["new_targets"] == 0
        result = runner.ingest_records(records, queue_workable_board_fallback=True, **common)
        assert result["new_targets"] == 1
        target = {"target_identity": "workable:flosum", "source": "workable",
                  "coordinates": {"board": "flosum"}, "company_hint": "Flosum"}
        observed = SourceAdmissionProbe(client, delay_seconds=0, retries=2).probe(target)
        assert observed["classification"] == "active"
        assert observed["request_count"] == 1
        store.record_health(target_identity=target["target_identity"], checked_at=NOW, result=observed)
    assert len(requests) == 1
    admitted = store.admitted_targets(now=NOW)
    assert [a.target_identity for a in admitted] == ["workable:flosum"]
    assert store.admitted_targets(now=NOW + timedelta(hours=49)) == []
