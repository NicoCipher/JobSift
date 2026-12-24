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
def test_automatic_source_discovery_persists_direct_job_into_shared_inventory(tmp_path, monkeypatch, new_board_admitted):
    from job_scout.source_discovery import run_once
    from job_scout.sourcing_plan import evaluate_recent_inventory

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
    finalize_daily_batch(repository=repository, batch_id=batch.batch_id)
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
        assert verify_single_posting(lead, client=client, now=NOW).verification_status == "malformed_response"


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
