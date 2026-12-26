"""Tests and synthetic scale benchmark for Tier-1 free job-index adapters (JOB-5)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import (
    DeliveryPolicy,
    PostingFreshnessRule,
    RemoteStatus,
    RuleIntent,
    SearchBrief,
    TargetMarketRule,
    UnknownEligibilityPolicy,
    WorkModeRule,
)
from job_scout.europe_brief_policy import EUROPE_CLIENT_ID
from job_scout.free_job_indexes import (
    FREE_INDEX_SPECS,
    JEH_BASE,
    YUBHUB_API_BASE,
    deduplicate_leads,
    fetch_jobseveryhour,
    fetch_pegel,
    fetch_yubhub,
    is_index_enabled,
    normalize_jeh_row,
    normalize_pegel_row,
    normalize_yubhub_row,
    run_free_index_pipeline,
    sanitize_error_token,
)
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore

NOW = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)
FRESH_ISO = (NOW - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
STALE_ISO = (NOW - timedelta(hours=120)).isoformat().replace("+00:00", "Z")
FUTURE_ISO = (NOW + timedelta(hours=6)).isoformat().replace("+00:00", "Z")


@pytest.fixture(autouse=True)
def _fixture_delivery_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the fixture's evaluation time at the actual delivery freshness gate."""
    from job_scout.storage import daily_batches

    class FixtureDeliveryTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", FixtureDeliveryTime)


def _us_brief() -> SearchBrief:
    return SearchBrief(
        client_id="us_test_client",
        brief_version="operator-style-sourcing-brief-v1",
        target_roles=("Backend Engineer", "Software Engineer", "Full Stack Engineer"),
        preferred_terms=("engineering",),
        target_market=TargetMarketRule(
            intent=RuleIntent.MUST,
            countries=("United States",),
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        work_mode=WorkModeRule(
            intent=RuleIntent.MUST,
            modes={RemoteStatus.REMOTE},
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        management_roles=RuleIntent.AVOID,
        posting_freshness=PostingFreshnessRule(
            max_age_hours=72,
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        delivery_policy=DeliveryPolicy(max_jobs_per_employer_per_batch=2),
    )


def _eu_brief() -> SearchBrief:
    return SearchBrief(
        client_id=EUROPE_CLIENT_ID,
        brief_version="operator-style-sourcing-brief-v1",
        target_roles=("Backend Engineer", "Software Engineer", "Full Stack Engineer"),
        preferred_terms=("engineering",),
        target_market=TargetMarketRule(
            intent=RuleIntent.MUST,
            countries=("Germany", "Poland", "Estonia", "France", "Netherlands"),
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        work_mode=WorkModeRule(
            intent=RuleIntent.MUST,
            modes={RemoteStatus.REMOTE},
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        management_roles=RuleIntent.AVOID,
        posting_freshness=PostingFreshnessRule(
            max_age_hours=72,
            unknown_policy=UnknownEligibilityPolicy.REJECT,
        ),
        delivery_policy=DeliveryPolicy(max_jobs_per_employer_per_batch=2),
    )


def _gh_detail(job_id: int, title: str, location: str, updated_at: str | None, *, board: str = "acme", first_published: str | None = None, content: str = "Remote engineering role") -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": job_id,
        "title": title,
        "location": {"name": location},
        "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/{job_id}",
        "content": content,
    }
    if updated_at is not None:
        payload["updated_at"] = updated_at
    if first_published is not None:
        payload["first_published"] = first_published
    return payload


def _store(tmp_path: Path) -> SourceDiscoveryStore:
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = create_repository(tmp_path / "discovery.db")
    return SourceDiscoveryStore(repo)


def test_all_free_indexes_default_off_and_terms_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JOBSIFT_FREE_INDEXES_ENABLED", raising=False)
    for source, spec in FREE_INDEX_SPECS.items():
        monkeypatch.delenv(spec.env_flag, raising=False)
        assert spec.default_enabled is False
        assert spec.commercial_permitted is True
        assert spec.stores_descriptions is False
        assert spec.attribution_text
        assert spec.attribution_url.startswith("https://")
        assert is_index_enabled(source) is False

    # Requiring BOTH global and per-source flags prevents accidental activation.
    monkeypatch.setenv("JOBSIFT_FREE_INDEXES_ENABLED", "true")
    assert is_index_enabled("yubhub") is False
    monkeypatch.setenv("JOBSIFT_FREE_INDEX_YUBHUB_ENABLED", "true")
    assert is_index_enabled("yubhub") is True
    assert is_index_enabled("pegel") is False
    assert is_index_enabled("jobseveryhour") is False
    assert is_index_enabled("unknown_source", explicit=True) is False


def test_yubhub_429_cooldown_persists_across_runs_and_ignores_index_date(tmp_path: Path) -> None:
    store = _store(tmp_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(429, headers={"Retry-After": "1800"}, json={"error": "rate_limited"})

    client = httpx.Client(trust_env=False, transport=httpx.MockTransport(handler))
    first = fetch_yubhub(client, store=store, now=NOW, enabled=True)
    assert first.cooldown_applied is True
    assert first.requests_made == 1
    assert first.error == "rate_limited_429"

    # Second run 5 minutes later stays blocked by persisted cooldown (zero HTTP calls).
    second = fetch_yubhub(client, store=store, now=NOW + timedelta(minutes=5), enabled=True)
    assert second.skipped_reason == "cooldown_active"
    assert second.requests_made == 0
    assert len(calls) == 1

    # No-Retry-After 429 falls back to documented 10-minute default cooldown.
    store2 = _store(tmp_path / "b")
    no_header_client = httpx.Client(trust_env=False, transport=httpx.MockTransport(lambda _r: httpx.Response(429)))
    third = fetch_yubhub(no_header_client, store=store2, now=NOW, enabled=True)
    assert third.cooldown_applied is True
    fourth = fetch_yubhub(no_header_client, store=store2, now=NOW + timedelta(minutes=9), enabled=True)
    assert fourth.skipped_reason == "cooldown_active"
    client.close()
    no_header_client.close()

    # Non-authoritative enriched_at is never flagged as authoritative employer proof.
    lead = normalize_yubhub_row(
        {
            "id": "job_1",
            "title": "Senior Backend Engineer",
            "company": "Acme",
            "location": "Remote, United States",
            "work_arrangement": "remote",
            "source_url": "https://job-boards.greenhouse.io/acme/jobs/12345",
            "enriched_at": int(NOW.timestamp() * 1000),
        },
        region="us",
        feed_url=f"{YUBHUB_API_BASE}/search",
    )
    assert lead.status == "ready_for_verification"
    assert lead.attribution_text == "Data by YubHub"
    assert lead.discovery_evidence["authoritative_publication_date"] is False


def test_jeh_hourly_feed_fence_and_intermediary_url_hold(tmp_path: Path) -> None:
    store = _store(tmp_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"ETag": '"jeh-v1"'},
            json={
                "jobs": [
                    {
                        "id": "abc123",
                        "title": "Senior Software Engineer",
                        "company": "Acme",
                        "location": "Remote, United States",
                        "remote": True,
                        "posted": "2026-12-25",
                        "posted_at": FRESH_ISO,
                        "url": "https://jobseveryhour.com/job/abc123/",
                    }
                ]
            },
        )

    client = httpx.Client(trust_env=False, transport=httpx.MockTransport(handler))
    feed = (("us", f"{JEH_BASE}/api/v1/remote.json"),)
    first = fetch_jobseveryhour(client, store=store, now=NOW, feeds=feed, enabled=True)
    assert first.requests_made == 1
    assert len(first.leads) == 1
    # Without an employer URL resolver, intermediary URLs MUST stay held.
    assert first.leads[0].status == "needs_employer_url_resolution"
    assert first.leads[0].official_url is None
    assert first.leads[0].attribution_url == "https://jobseveryhour.com/job/abc123/"

    # Re-running 30 minutes later must NOT refetch (<= 1 req/hour/feed).
    second = fetch_jobseveryhour(client, store=store, now=NOW + timedelta(minutes=30), feeds=feed, enabled=True)
    assert second.requests_made == 0
    assert second.skipped_reason == "feed_interval_active"
    assert len(calls) == 1

    # Re-running 61 minutes later may fetch again with If-None-Match ETag.
    seen_etags: list[str | None] = []

    def handler_304(request: httpx.Request) -> httpx.Response:
        seen_etags.append(request.headers.get("If-None-Match"))
        return httpx.Response(304)

    client_304 = httpx.Client(trust_env=False, transport=httpx.MockTransport(handler_304))
    third = fetch_jobseveryhour(client_304, store=store, now=NOW + timedelta(minutes=61), feeds=feed, enabled=True)
    assert third.requests_made == 1
    assert third.not_modified_hits == 1
    assert seen_etags == ['"jeh-v1"']
    client.close()
    client_304.close()

    # No documented resolver response; even a guessed fixture map is rejected.
    with pytest.raises(ValueError, match="JEH employer resolution contract unavailable"):
        normalize_jeh_row({"id": "abc123"}, region="us", feed_url=feed[0][1],
                          employer_url_resolver={"abc123": "https://job-boards.greenhouse.io/acme/jobs/777"})


def test_pegel_skips_unpublished_404_markets_and_rejects_expired(tmp_path: Path) -> None:
    store = _store(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        market = request.url.params.get("market")
        if market in {"hamburg", "munich", "paris"}:
            return httpx.Response(404, json={"error": {"status": 404, "message": "not public"}})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "pg-1",
                        "title": "Senior Backend Engineer",
                        "company": {"slug": "acme", "name": "Acme"},
                        "location": "Remote, Germany",
                        "remoteModeTier": "remote-only",
                        "status": "active",
                        "postedAt": FRESH_ISO,
                        "atsUrl": "https://job-boards.greenhouse.io/acme/jobs/9001",
                        "pegelUrl": "https://pegel.berlin/jobs/acme-pg-1",
                    },
                    {
                        "id": "pg-2",
                        "title": "Backend Engineer",
                        "company": {"slug": "acme", "name": "Acme"},
                        "location": "Remote, Germany",
                        "remoteModeTier": "remote-only",
                        "status": "expired",
                        "atsUrl": "https://job-boards.greenhouse.io/acme/jobs/9002",
                        "pegelUrl": "https://pegel.berlin/jobs/acme-pg-2",
                    },
                ],
                "pagination": {"page": 1, "pageSize": 100, "totalCount": 2, "totalPages": 1},
                "publicationEligibilityVersion": 1,
            },
        )

    client = httpx.Client(trust_env=False, transport=httpx.MockTransport(handler))
    outcome = fetch_pegel(client, store=store, now=NOW, enabled=True)
    client.close()
    assert outcome.error is None
    assert outcome.status_counts["market_not_public"] == 3
    assert len(outcome.leads) == 2
    by_id = {lead.record_id: lead for lead in outcome.leads}
    assert by_id["pg-1"].status == "ready_for_verification"
    assert by_id["pg-1"].attribution_url == "https://pegel.berlin/jobs/acme-pg-1"
    assert by_id["pg-2"].status == "expired"

    # Normalized Pegel row rejects Rippling/BambooHR explicitly.
    excluded = normalize_pegel_row(
        {
            "id": "pg-3",
            "title": "Software Engineer",
            "company": {"name": "Foo"},
            "remoteModeTier": "remote-only",
            "status": "active",
            "atsUrl": "https://ats.rippling.com/foo/jobs/123",
            "pegelUrl": "https://pegel.berlin/jobs/foo-pg-3",
        }, publication_eligibility_version=1,
    )
    assert excluded.status == "unmapped_url"


def test_fault_isolation_dedupe_privacy_and_disposable_delivery_batch(tmp_path: Path) -> None:
    store = _store(tmp_path)
    employer_calls: list[str] = []

    def index_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "yubhub" in url:
            if request.url.path == "/search" and request.url.params.get("country") == "US":
                return httpx.Response(
                    200,
                    json={
                        "data": {"jobs": [
                            {
                                "id": "yh-us-fresh",
                                "title": "Senior Backend Engineer",
                                "company": "Acme",
                                "location": "Remote, United States",
                                "work_arrangement": "remote",
                                "source_url": "https://job-boards.greenhouse.io/acme/jobs/101",
                                "enriched_at": int(NOW.timestamp() * 1000),
                            },
                            {
                                "id": "yh-us-stale",
                                "title": "Senior Software Engineer",
                                "company": "Acme",
                                "location": "Remote, United States",
                                "work_arrangement": "remote",
                                "source_url": "https://job-boards.greenhouse.io/acme/jobs/102",
                                "enriched_at": int(NOW.timestamp() * 1000),  # Lies fresh!
                            },
                            {
                                "id": "yh-us-closed",
                                "title": "Full Stack Engineer",
                                "company": "Acme",
                                "location": "Remote, United States",
                                "work_arrangement": "remote",
                                "source_url": "https://job-boards.greenhouse.io/acme/jobs/103",
                            },
                            {
                                "id": "yh-us-ashby",
                                "title": "Software Engineer",
                                "company": "Beta",
                                "location": "Remote, United States",
                                "work_arrangement": "remote",
                                "source_url": "https://jobs.ashbyhq.com/beta/11111111-2222-3333-4444-555555555555",
                            },
                            {
                                "id": "yh-us-nonats",
                                "title": "Software Engineer",
                                "company": "Gamma",
                                "location": "Remote, United States",
                                "work_arrangement": "remote",
                                "source_url": "https://gamma.example/careers/99",
                            },
                        ]}
                    },
                )
            return httpx.Response(200, json={"data": {"jobs": []}})
        if "pegel.berlin" in url:
            if request.url.params.get("market") != "berlin":
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    "publicationEligibilityVersion": 1,
                    "pagination": {"page": 1, "pageSize": 100, "totalCount": 2, "totalPages": 1},
                    "data": [
                        {
                            "id": "pg-eu-fresh",
                            "title": "Senior Backend Engineer",
                            "company": {"slug": "euro", "name": "EuroCorp"},
                            "location": "Remote, Germany",
                            "remoteModeTier": "remote-only",
                            "status": "active",
                            "postedAt": FRESH_ISO,
                            "atsUrl": "https://job-boards.greenhouse.io/euro/jobs/201",
                            "pegelUrl": "https://pegel.berlin/jobs/euro-201",
                        },
                        {
                            "id": "pg-dup-of-yh",
                            "title": "Senior Backend Engineer",
                            "company": {"slug": "acme", "name": "Acme"},
                            "location": "Remote, United States",
                            "remoteModeTier": "remote-only",
                            "status": "active",
                            "atsUrl": "https://job-boards.greenhouse.io/acme/jobs/101",
                            "pegelUrl": "https://pegel.berlin/jobs/acme-101",
                        },
                    ]
                },
            )
        if "jobseveryhour.com" in url:
            # Simulate a completely broken source — must not block YubHub or Pegel!
            return httpx.Response(500, text="upstream down")
        return httpx.Response(404)

    def employer_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        employer_calls.append(url)
        if url.endswith("/acme/jobs/101"):
            return httpx.Response(200, json=_gh_detail(101, "Senior Backend Engineer", "Remote, United States", FRESH_ISO, first_published=FRESH_ISO))
        if url.endswith("/acme/jobs/102"):
            return httpx.Response(200, json=_gh_detail(102, "Senior Software Engineer", "Remote, United States", FRESH_ISO, first_published=STALE_ISO))
        if url.endswith("/acme/jobs/103"):
            return httpx.Response(404)
        if url.endswith("/euro/jobs/201"):
            return httpx.Response(200, json=_gh_detail(201, "Senior Backend Engineer", "Remote, Germany", FRESH_ISO, board="euro", first_published=FRESH_ISO))
        return httpx.Response(404)

    report = run_free_index_pipeline(
        index_client=httpx.Client(trust_env=False, transport=httpx.MockTransport(index_handler)),
        employer_client=httpx.Client(trust_env=False, transport=httpx.MockTransport(employer_handler)),
        store=store,
        now=NOW,
        us_brief=_us_brief(),
        europe_brief=_eu_brief(),
        enabled_sources={"yubhub": True, "pegel": True, "jobseveryhour": True},
    )

    assert report.duplicates_suppressed == 0  # retain distinct region qualification
    assert report.fixture_strong_match == 2
    assert len([u for u in employer_calls if u.endswith("/acme/jobs/101")]) == 1
    assert report.rejection_counts["stale_over_72h"] == 1
    assert report.rejection_counts["closed_at_employer"] == 1
    assert report.rejection_counts["deferred_unsupported_provider"] == 1
    assert report.rejection_counts["unmapped_url"] == 1
    # Attribution present for both contributing sources.
    attr_sources = {a["source"] for a in report.attributions}
    assert attr_sources == {"yubhub", "pegel"}

    # Privacy check: public_summary() must contain ZERO raw URLs or posting IDs.
    summary_json = json.dumps(report.public_summary())
    assert "greenhouse.io" not in summary_json
    assert "gamma.example" not in summary_json
    assert "/jobs/101" not in summary_json
    assert "/jobs/201" not in summary_json
    assert "11111111-2222-3333-4444-555555555555" not in summary_json
    assert sanitize_error_token("err https://secret.example/foo?tok=1") == "redacted_error"

    # End-to-end disposable delivery batch check (US verified job lands once; replay adds 0).
    from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
    from job_scout.sourcing_plan import evaluate_recent_inventory

    us_jobs = [o.job for o in report.verification_outcomes if o.verification_status == "fixture_strong_match" and o.region == "us" and o.job is not None]
    assert len(us_jobs) == 1
    repo = store.repository
    repo.upsert_jobs(us_jobs)
    brief = _us_brief()
    _, ids = evaluate_recent_inventory(repository=repo, brief=brief, retention_hours=72, evaluated_at=NOW)
    assert len(ids) == 1
    dest = str(tmp_path / "disposable.csv")
    batch_store = DailyBatchStore(repo)
    batch1 = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=brief.client_id,
            destination=dest,
            idempotency_key="free-idx-batch-1",
            requested_quota=10,
            include_needs_review=False,
            max_jobs_per_employer_per_batch=2,
            max_posting_age_hours=72,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=NOW,
            evidence_scope_id="free-idx-batch-1",
            evaluation_id="free-idx-batch-1",
            candidate_job_ids=ids,
            evidence_sha256=batch_store.evidence_digest(brief.client_id, ids),
        ),
    )
    assert len(batch1.items) == 1
    finalize_daily_batch(repository=repo, batch_id=batch1.batch_id)
    batch2 = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=brief.client_id,
            destination=dest,
            idempotency_key="free-idx-batch-2",
            requested_quota=10,
            include_needs_review=False,
            max_jobs_per_employer_per_batch=2,
            max_posting_age_hours=72,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=NOW,
            evidence_scope_id="free-idx-batch-2",
            evaluation_id="free-idx-batch-2",
            candidate_job_ids=ids,
            evidence_sha256=batch_store.evidence_digest(brief.client_id, ids),
        ),
    )
    assert not batch2.items


def test_scale_synthetic_yield_per_request_benchmark(tmp_path: Path) -> None:
    """Scale synthetic test: 1,200 indexed postings across 3 Tier-1 sources (US + Europe).

    Runs 20 bounded production-shaped slots (<= 60 records, <= 40 requests each) and reports
    unique eligible yield per request, dedupe suppression, bytes/request, and rejection mix.
    """
    us_brief = _us_brief()
    eu_brief = _eu_brief()

    # Build deterministic synthetic catalog of 1,200 rows:
    # - YubHub: 600 rows (US engineering/remote + EU remote) across 6 facet pages of 100
    # - Pegel: 400 rows (EU berlin/germany) across 4 pages of 100
    # - Jobs Every Hour: 200 rows across 7 feeds of <=30; intermediary held
    employer_payloads: dict[str, tuple[int, dict[str, Any] | None]] = {}
    yh_pages: list[list[dict[str, Any]]] = [[] for _ in range(6)]
    pg_pages: list[list[dict[str, Any]]] = [[] for _ in range(4)]
    jeh_pages: list[list[dict[str, Any]]] = [[] for _ in range(7)]
    jeh_resolved: dict[str, str] = {}

    def register_gh(board: str, pid: int, title: str, loc: str, published: str | None, *, closed: bool = False) -> str:
        url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        api_url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{pid}"
        if closed:
            employer_payloads[api_url] = (404, None)
        else:
            employer_payloads[api_url] = (200, _gh_detail(pid, title, loc, FRESH_ISO, board=board, first_published=published))
        return url

    # 1. YubHub 600 synthetic rows
    for i in range(600):
        page_idx = i // 100
        pid = 10_000 + i
        board = f"yhco{i % 40}"
        is_eu = i >= 360
        loc = "Remote, Germany" if is_eu else "Remote, United States"
        mod = i % 20
        if mod < 5:
            # 25% fresh eligible US/EU software engineer
            title = "Senior Backend Engineer"
            url = register_gh(board, pid, title, loc, FRESH_ISO)
        elif mod < 8:
            # 15% stale >72h (index lies fresh)
            title = "Software Engineer"
            url = register_gh(board, pid, title, loc, STALE_ISO)
        elif mod < 10:
            # 10% closed 404
            title = "Full Stack Engineer"
            url = register_gh(board, pid, title, loc, FRESH_ISO, closed=True)
        elif mod < 12:
            # 10% unknown age
            title = "Backend Engineer"
            url = register_gh(board, pid, title, loc, None)
        elif mod < 14:
            # 10% manager role (rejected by AVOID management)
            title = "Software Engineering Manager"
            url = register_gh(board, pid, title, loc, FRESH_ISO)
        elif mod < 16:
            # 10% duplicate of an earlier fresh job
            title = "Senior Backend Engineer"
            orig_i = (i // 20) * 20
            url = f"https://job-boards.greenhouse.io/yhco{orig_i % 40}/jobs/{10_000 + orig_i}"
        elif mod < 18:
            # 10% unsupported ATS (Ashby deferred)
            title = "Software Engineer"
            url = f"https://jobs.ashbyhq.com/ashco{i}/00000000-0000-4000-8000-{i:012d}"
        else:
            # 10% non-software title filtered before ATS call
            title = "Enterprise Account Executive"
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        yh_pages[page_idx].append(
            {
                "id": f"yh-{i}",
                "title": title,
                "company": board,
                "location": loc,
                "work_arrangement": "remote",
                "source_url": url,
                "enriched_at": int(NOW.timestamp() * 1000),
            }
        )

    # 2. Pegel 400 synthetic rows (20% overlap with YubHub EU fresh jobs!)
    for i in range(400):
        page_idx = i // 100
        pid = 20_000 + i
        board = f"pgco{i % 25}"
        mod = i % 20
        if mod < 4:
            # Overlap with YubHub EU job
            ref = 360 + ((i % 10) * 20)
            url = f"https://job-boards.greenhouse.io/yhco{ref % 40}/jobs/{10_000 + ref}"
            title = "Senior Backend Engineer"
            loc = "Remote, Germany"
        elif mod < 9:
            # Fresh unique EU software role
            title = "Backend Engineer"
            loc = "Remote, Poland" if mod % 2 == 0 else "Remote, Germany"
            url = register_gh(board, pid, title, loc, FRESH_ISO)
        elif mod < 12:
            # On-site / hybrid filtered
            title = "Backend Engineer"
            loc = "Berlin, Germany"
            url = register_gh(board, pid, title, loc, FRESH_ISO)
        elif mod < 15:
            # Stale >72h
            title = "Software Engineer"
            loc = "Remote, Germany"
            url = register_gh(board, pid, title, loc, STALE_ISO)
        elif mod < 17:
            # Expired status from Pegel
            title = "Software Engineer"
            loc = "Remote, Germany"
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        else:
            # Non-software role
            title = "Product Designer"
            loc = "Remote, Germany"
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        pg_pages[page_idx].append(
            {
                "id": f"pg-{i}",
                "title": title,
                "company": {"slug": board, "name": board},
                "location": loc,
                "remoteModeTier": "onsite" if (9 <= mod < 12) else "remote-only",
                "status": "expired" if (15 <= mod < 17) else "active",
                "postedAt": FRESH_ISO,
                "atsUrl": url,
                "pegelUrl": f"https://pegel.berlin/jobs/{board}-{i}",
            }
        )

    # 3. JEH 200 synthetic rows, all intermediary held
    for i in range(200):
        page_idx = i // 30
        jid = f"jeh-{i}"
        pid = 30_000 + i
        board = f"jehco{i % 20}"
        title = "Full Stack Engineer" if i % 5 != 4 else "Marketing Specialist"
        loc = "Remote, United States"
        if i % 2 == 0 and title != "Marketing Specialist":
            jeh_resolved[jid] = register_gh(board, pid, title, loc, FRESH_ISO if i % 4 == 0 else STALE_ISO)
        jeh_pages[page_idx].append(
            {
                "id": jid,
                "title": title,
                "company": board,
                "location": loc,
                "remote": True,
                "posted_at": FRESH_ISO,
                "url": f"https://jobseveryhour.com/job/{jid}/",
            }
        )

    # Replay across bounded per-slot budgets using the exact shared helpers.
    all_seen: set[str] = set()
    total_raw = 0
    total_unique = 0
    total_dupes = 0
    total_prior_dupes = 0
    total_idx_reqs = 0
    total_emp_reqs = 0
    total_idx_bytes = 0
    total_emp_bytes = 0
    total_verified = 0
    per_source_stats: dict[str, dict[str, int]] = {
        "yubhub": {"raw": 0, "idx_reqs": 0, "emp_reqs": 0, "fixture_strong_match": 0},
        "pegel": {"raw": 0, "idx_reqs": 0, "emp_reqs": 0, "fixture_strong_match": 0},
        "jobseveryhour": {"raw": 0, "idx_reqs": 0, "emp_reqs": 0, "fixture_strong_match": 0},
    }

    def run_slot(idx_handler: Any, emp_handler: Any, enabled: dict[str, bool], store: SourceDiscoveryStore) -> None:
        nonlocal total_raw, total_unique, total_dupes, total_prior_dupes
        nonlocal total_idx_reqs, total_emp_reqs, total_idx_bytes, total_emp_bytes, total_verified
        report = run_free_index_pipeline(
            index_client=httpx.Client(trust_env=False, transport=httpx.MockTransport(idx_handler)),
            employer_client=httpx.Client(trust_env=False, transport=httpx.MockTransport(emp_handler)),
            store=store,
            now=NOW,
            us_brief=us_brief,
            europe_brief=eu_brief,
            enabled_sources=enabled,
            prior_seen_keys=set(all_seen),
            max_index_requests=40,
            max_index_records=100,
            max_employer_requests=100,
        )
        total_raw += report.total_raw_rows
        total_unique += report.unique_leads
        total_dupes += report.duplicates_suppressed
        total_prior_dupes += report.prior_seen_suppressed
        total_idx_reqs += report.index_requests
        total_emp_reqs += report.employer_requests
        total_idx_bytes += report.index_bytes
        total_emp_bytes += report.employer_bytes
        total_verified += report.fixture_strong_match
        for src, data in report.by_source.items():
            if data["enabled"]:
                per_source_stats[src]["raw"] += data["raw_rows"]
                per_source_stats[src]["idx_reqs"] += data["index_requests"]
                per_source_stats[src]["emp_reqs"] += data["employer_requests"]
                per_source_stats[src]["fixture_strong_match"] += data["fixture_strong_match"]
        for outcome in report.source_outcomes:
            for lead in outcome.leads:
                all_seen.add(lead.canonical_dedupe_key())

    def emp_handler(request: httpx.Request) -> httpx.Response:
        status, body = employer_payloads.get(str(request.url), (404, None))
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status)

    # 6 YubHub slots, 4 Pegel slots, 7 JEH slots (one feed per slot = 1,200 total rows!)
    for idx, page in enumerate(yh_pages):
        region = "europe" if idx >= 4 else "us"
        s = _store(tmp_path / f"yh_{idx}")
        yh_outcome = fetch_yubhub(
            httpx.Client(trust_env=False, transport=httpx.MockTransport(lambda _r, p=page: httpx.Response(200, json={"data": {"jobs": p}}))),
            store=s,
            now=NOW,
            max_requests=1,
            max_records=100,
            facets=((region, "category", f"eng-{idx}"),),
            searches=(),
            enabled=True,
        )
        uniq, cross_d, prior_d = deduplicate_leads(yh_outcome.leads, prior_seen_keys=set(all_seen))
        from job_scout.free_job_indexes import verify_free_index_leads

        ver = verify_free_index_leads(
            uniq,
            client=httpx.Client(trust_env=False, transport=httpx.MockTransport(emp_handler)),
            now=NOW,
            us_brief=us_brief,
            europe_brief=eu_brief,
            max_employer_requests=100,
        )
        total_raw += yh_outcome.raw_rows
        total_unique += len(uniq)
        total_dupes += cross_d
        total_prior_dupes += prior_d
        total_idx_reqs += yh_outcome.requests_made
        total_idx_bytes += yh_outcome.bytes_transferred
        total_emp_reqs += sum(v.employer_requests for v in ver)
        total_emp_bytes += sum(v.bytes_transferred for v in ver)
        v_ok = sum(1 for v in ver if v.verification_status == "fixture_strong_match")
        total_verified += v_ok
        per_source_stats["yubhub"]["raw"] += yh_outcome.raw_rows
        per_source_stats["yubhub"]["idx_reqs"] += yh_outcome.requests_made
        per_source_stats["yubhub"]["emp_reqs"] += sum(v.employer_requests for v in ver)
        per_source_stats["yubhub"]["fixture_strong_match"] += v_ok
        for lead in yh_outcome.leads:
            all_seen.add(lead.canonical_dedupe_key())

    for idx, page in enumerate(pg_pages):
        s = _store(tmp_path / f"pg_{idx}")
        pg_outcome = fetch_pegel(
            httpx.Client(trust_env=False, transport=httpx.MockTransport(lambda _r, p=page: httpx.Response(200, json={"data": p, "publicationEligibilityVersion": 1,
                              "pagination": {"page":1,"pageSize":100,"totalCount":len(p),"totalPages":1}}))),
            store=s,
            now=NOW,
            max_requests=1,
            max_records=100,
            markets=("berlin",),
            enabled=True,
        )
        uniq, cross_d, prior_d = deduplicate_leads(pg_outcome.leads, prior_seen_keys=set(all_seen))
        from job_scout.free_job_indexes import verify_free_index_leads

        ver = verify_free_index_leads(
            uniq,
            client=httpx.Client(trust_env=False, transport=httpx.MockTransport(emp_handler)),
            now=NOW,
            us_brief=us_brief,
            europe_brief=eu_brief,
            max_employer_requests=100,
        )
        total_raw += pg_outcome.raw_rows
        total_unique += len(uniq)
        total_dupes += cross_d
        total_prior_dupes += prior_d
        total_idx_reqs += pg_outcome.requests_made
        total_idx_bytes += pg_outcome.bytes_transferred
        total_emp_reqs += sum(v.employer_requests for v in ver)
        total_emp_bytes += sum(v.bytes_transferred for v in ver)
        v_ok = sum(1 for v in ver if v.verification_status == "fixture_strong_match")
        total_verified += v_ok
        per_source_stats["pegel"]["raw"] += pg_outcome.raw_rows
        per_source_stats["pegel"]["idx_reqs"] += pg_outcome.requests_made
        per_source_stats["pegel"]["emp_reqs"] += sum(v.employer_requests for v in ver)
        per_source_stats["pegel"]["fixture_strong_match"] += v_ok
        for lead in pg_outcome.leads:
            all_seen.add(lead.canonical_dedupe_key())

    for idx, page in enumerate(jeh_pages):
        s = _store(tmp_path / f"jeh_{idx}")
        jeh_outcome = fetch_jobseveryhour(
            httpx.Client(trust_env=False, transport=httpx.MockTransport(lambda _r, p=page: httpx.Response(200, json={"jobs": p}))),
            store=s,
            now=NOW,
            max_requests=1,
            max_records=100,
            feeds=(("us", f"{JEH_BASE}/api/v1/skills/bench-{idx}.json"),),
            enabled=True,
        )
        uniq, cross_d, prior_d = deduplicate_leads(jeh_outcome.leads, prior_seen_keys=set(all_seen))
        from job_scout.free_job_indexes import verify_free_index_leads

        ver = verify_free_index_leads(
            uniq,
            client=httpx.Client(trust_env=False, transport=httpx.MockTransport(emp_handler)),
            now=NOW,
            us_brief=us_brief,
            europe_brief=eu_brief,
            max_employer_requests=100,
        )
        total_raw += jeh_outcome.raw_rows
        total_unique += len(uniq)
        total_dupes += cross_d
        total_prior_dupes += prior_d
        total_idx_reqs += jeh_outcome.requests_made
        total_idx_bytes += jeh_outcome.bytes_transferred
        total_emp_reqs += sum(v.employer_requests for v in ver)
        total_emp_bytes += sum(v.bytes_transferred for v in ver)
        v_ok = sum(1 for v in ver if v.verification_status == "fixture_strong_match")
        total_verified += v_ok
        per_source_stats["jobseveryhour"]["raw"] += jeh_outcome.raw_rows
        per_source_stats["jobseveryhour"]["idx_reqs"] += jeh_outcome.requests_made
        per_source_stats["jobseveryhour"]["emp_reqs"] += sum(v.employer_requests for v in ver)
        per_source_stats["jobseveryhour"]["fixture_strong_match"] += v_ok
        for lead in jeh_outcome.leads:
            all_seen.add(lead.canonical_dedupe_key())

    total_reqs = total_idx_reqs + total_emp_reqs
    yield_per_req = total_verified / total_reqs
    yield_per_idx_req = total_verified / total_idx_reqs
    assert total_raw == 1200
    assert total_idx_reqs == 17
    assert total_verified > 200
    assert (total_dupes + total_prior_dupes) >= 100
    assert yield_per_req > 0.3
    assert yield_per_idx_req > 10.0
    print(
        "\nSYNTHETIC_BENCHMARK "
        + json.dumps(
            {
                "total_raw_rows": total_raw,
                "unique_leads": total_unique,
                "cross_dupes": total_dupes,
                "prior_dupes": total_prior_dupes,
                "index_requests": total_idx_reqs,
                "employer_requests": total_emp_reqs,
                "total_requests": total_reqs,
                "index_bytes": total_idx_bytes,
                "employer_bytes": total_emp_bytes,
                "fixture_strong_match": total_verified,
                "fixture_strong_match_yield_per_request": round(yield_per_req, 4),
                "fixture_strong_match_yield_per_index_request": round(yield_per_idx_req, 4),
                "per_source": {
                    k: {
                        **v,
                        "yield_per_total_req": round(v["fixture_strong_match"] / max(1, v["idx_reqs"] + v["emp_reqs"]), 4),
                        "yield_per_index_req": round(v["fixture_strong_match"] / max(1, v["idx_reqs"]), 4),
                    }
                    for k, v in per_source_stats.items()
                },
            },
            sort_keys=True,
        )
    )
    # Silence unused import warning for re if needed
    assert re.match(r"^\d{4}-", FRESH_ISO)


def test_live_transport_and_nonliteral_flags_never_authorize(tmp_path, monkeypatch):
    from job_scout.free_job_indexes import verify_free_index_leads

    monkeypatch.setenv("JOBSIFT_FREE_INDEXES_ENABLED", "true")
    for spec in FREE_INDEX_SPECS.values():
        monkeypatch.setenv(spec.env_flag, "true")
    assert not is_index_enabled("yubhub", explicit="false")
    assert not is_index_enabled("yubhub", explicit=1)
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected transport call")
    with httpx.Client(trust_env=False) as real:
        monkeypatch.setattr(real, "get", forbidden)
        for fetch in (fetch_yubhub, fetch_jobseveryhour, fetch_pegel):
            result = fetch(real, store=_store(tmp_path), now=NOW, enabled=True)
            assert result.requests_made == 0
            assert result.skipped_reason == "shared_authority_unavailable"
        with pytest.raises(ValueError, match="shared employer authority"):
            verify_free_index_leads([], client=real, now=NOW)
        with (httpx.Client(trust_env=False, transport=httpx.MockTransport(forbidden)) as mock,
              pytest.raises(ValueError, match="shared index and employer authority")):
            run_free_index_pipeline(index_client=mock, employer_client=real, now=NOW,
                                    enabled_sources={"yubhub": True})
    with httpx.Client(trust_env=False, transport=httpx.MockTransport(forbidden),
                      mounts={"https://api.yubhub.co": httpx.HTTPTransport()}) as mixed:
        result = fetch_yubhub(mixed, enabled=True, now=NOW)
        assert result.requests_made == 0


def test_jeh_failed_or_concurrent_reservation_holds_before_send(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store = _store(tmp_path)
    feed = (("us", f"{JEH_BASE}/api/v1/remote.json"),)
    started, finish = Event(), Event()
    calls = []
    def handler(request):
        calls.append(request.method)
        started.set()
        assert finish.wait(5)
        return httpx.Response(500)
    with httpx.Client(trust_env=False, transport=httpx.MockTransport(handler)) as mock:
        denied = fetch_jobseveryhour(mock, now=NOW, enabled=True, feeds=feed)
        assert denied.requests_made == 0 and denied.skipped_reason == "feed_reservation_unavailable"
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(fetch_jobseveryhour, mock, store=store, now=NOW, enabled=True, feeds=feed)
            assert started.wait(5)
            try:
                second = fetch_jobseveryhour(mock, store=store, now=NOW, enabled=True, feeds=feed)
                assert second.requests_made == 0 and second.skipped_reason == "feed_interval_active"
            finally:
                finish.set()
            assert first.result().requests_made == 1
        denied_after_failure = fetch_jobseveryhour(mock, store=store, now=NOW+timedelta(minutes=59),
                                                   enabled=True, feeds=feed)
        assert denied_after_failure.requests_made == 0
        assert calls == ["GET"]
        # Corrupt fixture clock is held, not interpreted as an absent cursor.
        with store.repository.connect() as connection:
            connection.execute("UPDATE source_discovery_cursors SET crawl_id='malformed'")
        failed = fetch_jobseveryhour(mock, store=store, now=NOW+timedelta(hours=2),
                                    enabled=True, feeds=feed)
        assert failed.requests_made == 0 and failed.error == "feed_reservation_unavailable"


def test_raw_rows_include_unprocessed_and_malformed_and_region_origins_are_distinct(tmp_path):
    from dataclasses import replace

    from job_scout.free_job_indexes import verify_free_index_leads

    row = {"id":"same-id", "title":"Software Engineer", "company":"Fixture",
           "location":"Remote, United States",
           "source_url":"https://job-boards.greenhouse.io/fixture/jobs/123"}
    calls = []
    def index_handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={"data":{"jobs":[None, row, row, row, row]}})
    with httpx.Client(trust_env=False, transport=httpx.MockTransport(index_handler)) as mock:
        fetched = fetch_yubhub(mock, enabled=True, now=NOW, max_records=2)
        assert fetched.raw_rows == 5 and len(fetched.leads) == 1
        assert calls == ["GET"]
        report = run_free_index_pipeline(index_client=mock, employer_client=mock,
            now=NOW, enabled_sources={"yubhub":True,"pegel":True,"jobseveryhour":True},
            max_index_records=2, max_employer_requests=0)
        assert report.index_requests == 1 and report.total_raw_rows == 5
    a = fetched.leads[0]
    b = replace(a, region="europe", origin_source="pegel")
    c = replace(a, ats_candidate=None, official_url=None)
    d = replace(c, origin_source="jobseveryhour")
    unique, dupe, prior = deduplicate_leads([a,b,c,d])
    assert len(unique) == 4 and dupe == prior == 0
    employer_calls = []
    def employer(request):
        employer_calls.append(request.method)
        return httpx.Response(200,json=_gh_detail(123,"Software Engineer","Remote, United States",
                              FRESH_ISO, board="fixture",first_published=FRESH_ISO))
    with httpx.Client(trust_env=False, transport=httpx.MockTransport(employer)) as mock:
        results = verify_free_index_leads([a,b], client=mock, now=NOW,
                     us_brief=_us_brief().model_copy(update={"preferred_terms":()}),
                     europe_brief=_eu_brief(), max_employer_requests=1)
        assert len(employer_calls) == 1
        assert results[0].verification_status == "brief_possible_match"
        assert results[1].verification_status == "brief_reject"
        assert results[1].origin_source == "pegel" and results[1].employer_requests == 0


def test_mock_client_hooks_auth_and_arbitrary_resolvers_held_before_execution(tmp_path):
    from job_scout.free_job_indexes import verify_free_index_leads

    calls = []
    def forbidden(*args, **kwargs):
        calls.append("unexpected")
        pytest.fail("callback invoked")
    class UnexpectedAuth(httpx.Auth):
        def auth_flow(self, request):
            forbidden()
            yield request

    store = _store(tmp_path)
    for kwargs in ({"trust_env": True}, {"trust_env": False, "auth": UnexpectedAuth()},
                   {"trust_env": False, "event_hooks": {"request": [forbidden]}},
                   {"trust_env": False, "event_hooks": {"response": [forbidden]}},
                   {"trust_env": False, "cookies": {"fixture":"unexpected"}},
                   {"trust_env": False, "headers": {"aUtHoRiZaTiOn":"synthetic"}},
                   {"trust_env": False, "headers": {"CoOkIe":"synthetic"}},
                   {"trust_env": False, "headers": {"Proxy-Authorization":"synthetic"}},
                   {"trust_env": False, "headers": {"X-API-Key":"synthetic"}},
                   {"trust_env": False, "headers": {"User-Agent":"synthetic"}},
                   {"trust_env": False, "params": {"token":"synthetic"}}):
        with httpx.Client(transport=httpx.MockTransport(forbidden), **kwargs) as mock:
            assert fetch_yubhub(mock, now=NOW, store=store, enabled=True).requests_made == 0
            with pytest.raises(ValueError, match="shared employer authority"):
                verify_free_index_leads([], client=mock, now=NOW)
    with httpx.Client(transport=httpx.MockTransport(forbidden), trust_env=False) as mock:
        assert fetch_jobseveryhour(mock, now=NOW, store=store, enabled=True,
                                  employer_url_resolver=forbidden).requests_made == 0
        assert fetch_pegel(mock, now=NOW, store=store, enabled=True,
                           candidate_extractor=forbidden).requests_made == 0
        with pytest.raises(ValueError, match="fixture callbacks"):
            run_free_index_pipeline(index_client=mock, employer_client=mock,
                                    now=NOW, candidate_extractor=forbidden)
        with pytest.raises(ValueError, match="JEH employer resolution contract unavailable"):
            normalize_jeh_row({"id":"fixture"}, region="us", feed_url=JEH_BASE,
                              employer_url_resolver=forbidden)
        with pytest.raises(ValueError, match="fixture extractor"):
            normalize_yubhub_row({"id":"fixture","source_url":"https://job-boards.greenhouse.io/mock/jobs/1"},
                                region="us",feed_url=YUBHUB_API_BASE+"/search",candidate_extractor=forbidden)
    assert not calls



def test_conflicting_employer_labels_hold_without_cross_region_authority_guess():
    from dataclasses import replace

    from job_scout.free_job_indexes import verify_free_index_leads

    a = normalize_yubhub_row({"id":"a", "title":"Software Engineer", "company":"First",
                             "location":"Remote, United States",
                             "source_url":"https://job-boards.greenhouse.io/fixture/jobs/321"},
                            region="us",feed_url=YUBHUB_API_BASE+"/search")
    b = replace(a, region="europe", origin_source="pegel", employer="Conflicting")
    c = replace(b, region="us")
    unique, _, _ = deduplicate_leads([a,b,c])
    assert len(unique) == 2
    assert {lead.status for lead in unique} == {"deferred_conflicting_employer_hint"}
    def forbidden(*args):
        pytest.fail("ambiguous employer hint reached mock employer transport")
    with httpx.Client(transport=httpx.MockTransport(forbidden), trust_env=False) as mock:
        outcomes = verify_free_index_leads([a,b], client=mock, now=NOW,
                                           us_brief=_us_brief(), europe_brief=_eu_brief())
    assert {item.verification_status for item in outcomes} == {"deferred_conflicting_employer_hint"}
    assert sum(item.employer_requests for item in outcomes) == 0


def test_partial_contract_yubhub_typed_rest_only_no_alternate_link_fields():
    # This is a partial fictional fixture, not a copy of the complete JobSummary schema.
    row = {"id":"synthetic", "title":"Software Engineer", "company":"Fixture",
           "work_arrangement":"remote", "source_url":"https://job-boards.greenhouse.io/fixture/jobs/1",
           "enriched_at":int(NOW.timestamp()*1000)}
    calls = []
    def handler(request):
        calls.append((request.url.host, request.url.path))
        return httpx.Response(200, json={"data":{"jobs":[row]}})
    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as mock:
        result = fetch_yubhub(mock, enabled=True, now=NOW, facets=(("us","skill","python"),), searches=())
    assert calls == [("api.yubhub.co","/stats/by-facet/skill/python")]
    assert result.leads[0].status == "ready_for_verification"
    assert result.leads[0].discovery_evidence["authoritative_publication_date"] is False
    assert normalize_yubhub_row(row,region="us",feed_url="https://feeds.yubhub.co/facet/skill/python.json").status == "deferred_unproven_source_surface"
    for alternative in ("url","apply_url"):
        other = {**row, alternative:row["source_url"], "source_url":None}
        held = normalize_yubhub_row(other,region="us",feed_url=YUBHUB_API_BASE+"/search")
        assert held.status != "ready_for_verification" and held.official_url is None
    with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(200,json={"jobs":[row]})),
                      trust_env=False) as mock:
        held = fetch_yubhub(mock, enabled=True, now=NOW, max_requests=1)
    assert not held.leads and held.error == "malformed_payload"


def test_partial_contract_pegel_version_exact_remote_and_credit():
    row = {"id":"partial-fixture", "title":"Software Engineer", "company":{"name":"Example"},
           "status":"active", "remoteModeTier":"remote-only", "postedAt":None,
           "atsUrl":"https://job-boards.greenhouse.io/example/jobs/1",
           "pegelUrl":"https://pegel.berlin/jobs/fictional"}
    for version in (None, True, "1", 2):
        assert normalize_pegel_row(row, publication_eligibility_version=version).status == "deferred_unproven_publication_contract"
    assert normalize_pegel_row(row, publication_eligibility_version=1).status == "ready_for_verification"
    for remote in (None,"remote","berlin-or-remote","hybrid","remote_or_hybrid"):
        assert normalize_pegel_row({**row,"remoteModeTier":remote},publication_eligibility_version=1).status != "ready_for_verification"
    for credit in (None,"https://other.example/jobs/fictional","https://pegel.berlin/jobs/fictional?tracking=1"):
        assert normalize_pegel_row({**row,"pegelUrl":credit},publication_eligibility_version=1).status == "deferred_missing_exact_source_attribution"
    seen=[]
    def handler(request):
        seen.append(request.url.params["role"])
        return httpx.Response(200,json={"data":[row], "pagination":{"page":1,"pageSize":25,"totalCount":1,"totalPages":1}})
    with httpx.Client(transport=httpx.MockTransport(handler),trust_env=False) as mock:
        held=fetch_pegel(mock, enabled=True, now=NOW, markets=("berlin",))
    assert seen == ["software-engineering"] and held.raw_rows == 1
    assert not held.leads and held.error == "unproven_publication_contract"


@pytest.mark.parametrize("raw_cap,request_cap,expected_calls", [(3,3,3),(2,3,1),(10,1,1)])
def test_malformed_url_row_charges_actual_requests_and_raw_cap(raw_cap,request_cap,expected_calls):
    bad = {"id":"bad","title":"Software Engineer","company":"Mock","work_arrangement":"remote",
           "source_url":"https://[malformed"}
    good = {**bad,"id":"good","source_url":"https://job-boards.greenhouse.io/fixture/jobs/1"}
    other = {"id":"other","title":"Software Engineer","company":{"name":"Mock"},
             "status":"active","remoteModeTier":"remote-only",
             "atsUrl":"https://job-boards.greenhouse.io/fixture/jobs/2",
             "pegelUrl":"https://pegel.berlin/jobs/fictional"}
    calls=[]
    def handler(request):
        calls.append((request.url.host, request.url.path))
        if request.url.host == "api.yubhub.co":
            rows = [bad,good] if request.url.params.get("country") == "US" else []
            return httpx.Response(200,json={"data":{"jobs":rows}})
        assert request.url.host == "pegel.berlin"
        assert request.url.params["pageSize"] == "1"
        return httpx.Response(200,json={"data":[other],"publicationEligibilityVersion":1,
            "pagination":{"page":1,"pageSize":1,"totalCount":1,"totalPages":1}})
    def no_employer(request):
        pytest.fail("fixture employer cap zero")
    with (httpx.Client(transport=httpx.MockTransport(handler),trust_env=False) as index,
          httpx.Client(transport=httpx.MockTransport(no_employer),trust_env=False) as employer):
        report=run_free_index_pipeline(index_client=index,employer_client=employer,now=NOW,
             enabled_sources={"yubhub":True,"pegel":True,"jobseveryhour":False},
             max_index_requests=request_cap,max_index_records=raw_cap,max_employer_requests=0)
    assert len(calls) == report.index_requests == expected_calls
    assert report.total_raw_rows == (3 if expected_calls == 3 else 2)
    assert report.by_source["yubhub"]["raw_rows"] == 2
    assert report.by_source["yubhub"]["index_requests"] == (2 if expected_calls == 3 else 1)
    assert report.rejection_counts["unmapped_url"] == 1
    assert report.rejection_counts["deferred_budget_exhausted"] == (2 if expected_calls == 3 else 1)
    assert report.employer_requests == 0
    assert report.by_source["pegel"]["index_requests"] == (1 if expected_calls == 3 else 0)



def test_row_normalization_error_is_local_and_charged(monkeypatch):
    import job_scout.free_job_indexes as adapters

    original = adapters.normalize_yubhub_row
    def normalize(row, **kwargs):
        if row.get("id") == "bad":
            raise ValueError("synthetic private canary")
        return original(row, **kwargs)
    monkeypatch.setattr(adapters, "normalize_yubhub_row", normalize)
    good = {"id":"good","title":"Software Engineer","company":"Mock",
            "source_url":"https://job-boards.greenhouse.io/fixture/jobs/1"}
    with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(200,json={
            "data":{"jobs":[{**good,"id":"bad"},good]}})),trust_env=False) as mock:
        result=fetch_yubhub(mock,now=NOW,enabled=True,max_records=2,max_requests=1)
    assert result.raw_rows==2 and result.requests_made==1
    assert result.status_counts["malformed_row"]==1
    assert len(result.leads)==1 and result.leads[0].record_id=="good"
    assert result.error is None
