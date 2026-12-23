"""Tests for Headcount Labs job-level preservation, single-posting ATS verification, and Review routing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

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
        if url == "https://apply.workable.com/api/v2/accounts/acme/jobs/WK123":
            return httpx.Response(
                200,
                json={
                    "shortcode": "WK123",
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
                _hcl_record("4", "https://apply.workable.com/acme/j/WK123/", "workable"),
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

    assert len(requested_urls) == 4  # exactly 1 GET per verifiable provider; 0 board refreshes!
    assert gh_res.verification_status == "verified" and gh_res.freshness_status == "fresh_72h"
    assert gh_res.job is not None and gh_res.job.raw_metadata["headcountlabs_discovery"]["authoritative_publication_proof"] is False
    assert sr_res.verification_status == "verified" and sr_res.freshness_status == "fresh_72h"
    assert wd_res.verification_status == "verified"
    # Workable single-posting cannot corroborate list-row original date, so fails closed as unknown_posting_age.
    assert wk_res.verification_status == "verified" and wk_res.freshness_status == "unknown_posting_age"
    assert ashby_res.verification_status == "deferred_no_single_posting_api" and ashby_res.employer_requests == 0
    assert lever_res.verification_status == "deferred_no_single_posting_api" and lever_res.employer_requests == 0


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
        finalize_daily_batch(repository=repo, batch_id=batch_id)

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


def test_live_check_cli_flow_and_secondary_board_fallback_summary(tmp_path: Path) -> None:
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
            src = request.url.params.get("source")
            cnt = 1 if src == "greenhouse" or (src is None and request.url.params.get("country") == "US") else 0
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
