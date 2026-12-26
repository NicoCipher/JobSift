"""Tests for JEH MCP get_job contract validator and admitted-core fixture route (JOB-5)."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _us_brief
from test_shared_quota_v2_fixture import NOW

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.free_job_indexes import JEH_BASE
from job_scout.headcountlabs_verify import DirectVerificationRunState
from job_scout.jeh_admitted_fixture import collect_admitted_jeh_fixture_page
from job_scout.jeh_resolver import (
    JEH_MCP_OUTPUT_SCHEMA_PROVED,
    JEH_MCP_TOOL_NAME,
    build_jeh_get_job_rpc,
    extract_jeh_apply_url_from_mcp_result,
    validate_jeh_job_ref,
)
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.source_discovery import candidate_from_url
from job_scout.sourcing_plan import evaluate_recent_inventory
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore

US_URL = "https://job-boards.greenhouse.io/jeh-fixture/jobs/501"
ASHBY_URL = "https://jobs.ashbyhq.com/jeh-ashby/11111111-2222-3333-4444-555555555555"


def _store_and_admit(tmp_path):
    repo = create_repository(tmp_path / "jeh.sqlite")
    store = SourceDiscoveryStore(repo)
    candidate = candidate_from_url(US_URL)
    assert candidate is not None
    store.observe_candidate(
        **candidate,
        discovery_source="fixture-reviewed",
        crawl_id="synthetic",
        query_id="fixture",
        captured_at="20261225084300",
        discovered_url=US_URL,
        observed_at=NOW,
    )
    store.record_health(
        target_identity=candidate["target_identity"],
        checked_at=NOW,
        result={
            "classification": "active",
            "request_count": 1,
            "http_status": 200,
            "current_postings": 1,
            "inventory_exact": True,
            "error": None,
        },
    )
    approved = {t.target_identity: t.company_hint for t in store.admitted_targets(now=NOW)}
    return repo, store, approved


def test_jeh_mcp_rpc_builder_and_strict_extractor() -> None:
    assert JEH_MCP_OUTPUT_SCHEMA_PROVED is False
    assert validate_jeh_job_ref("abc-123") == "abc-123"
    assert validate_jeh_job_ref(f"{JEH_BASE}/job/abc-123/") == f"{JEH_BASE}/job/abc-123/"
    assert validate_jeh_job_ref("https://evil.example/job/abc-123/") is None
    assert validate_jeh_job_ref(f"{JEH_BASE}/job/abc-123/?x=1") is None
    assert validate_jeh_job_ref("../etc/passwd") is None

    rpc = build_jeh_get_job_rpc("abc-123", request_id=7)
    assert rpc == {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": JEH_MCP_TOOL_NAME, "arguments": {"job": "abc-123"}},
    }
    with pytest.raises(ValueError):
        build_jeh_get_job_rpc("https://evil.example/job/abc/")

    # Valid unambiguous structured employer URL.
    ok = extract_jeh_apply_url_from_mcp_result(
        "abc-123", {"result": {"structuredContent": {"apply_url": US_URL}}}
    )
    assert ok.status == "resolved_candidate"
    assert ok.employer_url == US_URL
    assert ok.output_schema_proved is False

    # Rejects intermediary, conflicting, non-HTTPS, missing structuredContent, and tool errors.
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", {"result": {"structuredContent": {"apply_url": f"{JEH_BASE}/job/abc-123/"}}}
    ).status == "intermediary_only"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"result": {"structuredContent": {"apply_url": US_URL, "source_url": ASHBY_URL}}},
    ).status == "ambiguous_employer_url"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", {"result": {"structuredContent": {"apply_url": "http://example.com/job/1"}}}
    ).status == "invalid_employer_url"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", {"result": {"content": [{"type": "text", "text": f"Apply at {US_URL}"}]}}
    ).status == "unproved_output_schema"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", {"result": {"isError": True, "structuredContent": {"apply_url": US_URL}}}
    ).status == "resolver_error"


def _pin_clock(monkeypatch: pytest.MonkeyPatch, target_now):
    from datetime import datetime as _dt

    from job_scout.storage import daily_batches

    class _Clock(_dt):
        @classmethod
        def now(cls, tz=None):
            return target_now.replace(tzinfo=None) if tz is None else target_now.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", _Clock)


def test_jeh_admitted_route_holds_without_resolver_and_routes_with_cap_and_fence(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_clock(monkeypatch, NOW)
    repo, store, approved = _store_and_admit(tmp_path)
    brief = _us_brief()
    feed_url = f"{JEH_BASE}/api/v1/remote.json"
    employer_calls: list[str] = []

    def feed_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": "jeh-ok",
                        "title": "Software Engineer",
                        "company": "JEH Fixture",
                        "location": "Remote, United States",
                        "remote": True,
                        "posted_at": NOW.isoformat(),
                        "url": f"{JEH_BASE}/job/jeh-ok/",
                    },
                    {
                        "id": "jeh-ashby",
                        "title": "Backend Engineer",
                        "company": "Ashby Co",
                        "location": "Remote, United States",
                        "remote": True,
                        "posted_at": NOW.isoformat(),
                        "url": f"{JEH_BASE}/job/jeh-ashby/",
                    },
                    {
                        "id": "jeh-capped",
                        "title": "Full Stack Engineer",
                        "company": "Cap Co",
                        "location": "Remote, United States",
                        "remote": True,
                        "posted_at": NOW.isoformat(),
                        "url": f"{JEH_BASE}/job/jeh-capped/",
                    },
                ]
            },
        )

    def employer_handler(request: httpx.Request) -> httpx.Response:
        employer_calls.append(request.url.path)
        if request.url.path.endswith("/jeh-fixture/jobs/501"):
            return httpx.Response(
                200,
                json={
                    "id": 501,
                    "title": "Software Engineer",
                    "location": {"name": "Remote, United States"},
                    "absolute_url": US_URL,
                    "content": "<p>Remote engineering role. Build backend software APIs.</p>",
                    "first_published": (NOW - timedelta(hours=5)).isoformat(),
                },
            )
        return httpx.Response(404)

    # 1. Without resolver: 0 employer GETs, 0 persisted jobs.
    with (
        httpx.Client(transport=httpx.MockTransport(feed_handler), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        no_res = collect_admitted_jeh_fixture_page(
            repository=repo,
            store=store,
            brief=brief,
            now=NOW,
            index_client=i_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=10,
            remaining_requests=5,
            enabled=True,
        )
    assert no_res["status"] == "fixture_routed"
    assert no_res["persisted_jobs"] == 0
    assert no_res["employer_requests_sent"] == 0

    # 2. Immediate replay inside 1 hour is blocked by the persistent JEH feed fence.
    with (
        httpx.Client(transport=httpx.MockTransport(feed_handler), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        fenced = collect_admitted_jeh_fixture_page(
            repository=repo,
            store=store,
            brief=brief,
            now=NOW + timedelta(minutes=30),
            index_client=i_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=10,
            remaining_requests=5,
            enabled=True,
        )
    assert fenced["status"] == "source_held"
    assert fenced["index_requests"] == 0
    assert fenced["skipped_reason"] == "feed_interval_active"

    # 3. After 61 minutes with bounded resolver (cap 2): jeh-ok passes, jeh-ashby deferred, jeh-capped untouched.
    later = NOW + timedelta(minutes=61)
    responses = {
        "jeh-ok": {"result": {"structuredContent": {"apply_url": US_URL}}},
        "jeh-ashby": {"result": {"structuredContent": {"apply_url": ASHBY_URL}}},
        "jeh-capped": {"result": {"structuredContent": {"apply_url": US_URL.replace("501", "502")}}},
    }
    with (
        httpx.Client(transport=httpx.MockTransport(feed_handler), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        routed = collect_admitted_jeh_fixture_page(
            repository=repo,
            store=store,
            brief=brief,
            now=later,
            index_client=i_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=10,
            remaining_requests=5,
            resolver_responses=responses,
            max_resolutions=2,
            enabled=True,
        )
    assert routed["status"] == "fixture_routed"
    assert routed["resolutions_attempted"] == 2
    assert routed["persisted_jobs"] == 1
    assert employer_calls == ["/v1/boards/jeh-fixture/jobs/501"]

    # Confirm attribution & non-authoritative date metadata preserved separately.
    with repo.connect() as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM jobs").fetchone()["payload_json"])
    meta = payload["raw_metadata"]["free_index_discovery"]
    assert meta["index_source"] == "jobseveryhour"
    assert meta["attribution"] == "Source: Jobs Every Hour"
    assert meta["attribution_url"] == f"{JEH_BASE}/job/jeh-ok/"
    assert meta["authoritative_publication_date"] is False
    assert meta["resolver_output_schema_proved"] is False

    # Delivery batch replay produces 1 row first time, 0 on replay.
    _, ids = evaluate_recent_inventory(repository=repo, brief=brief, retention_hours=72, evaluated_at=later)
    assert len(ids) == 1
    dest = str(tmp_path / "jeh-delivery.csv")
    batch_store = DailyBatchStore(repo)
    _pin_clock(monkeypatch, later)
    b1 = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=brief.client_id,
            destination=dest,
            idempotency_key="jeh-b1",
            requested_quota=10,
            include_needs_review=False,
            max_jobs_per_employer_per_batch=2,
            max_posting_age_hours=72,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=later,
            evidence_scope_id="jeh-b1",
            evaluation_id="jeh-b1",
            candidate_job_ids=ids,
            evidence_sha256=batch_store.evidence_digest(brief.client_id, ids),
        ),
    )
    assert len(b1.items) == 1
    finalize_daily_batch(repository=repo, batch_id=b1.batch_id)
    b2 = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=brief.client_id,
            destination=dest,
            idempotency_key="jeh-b2",
            requested_quota=10,
            include_needs_review=False,
            max_jobs_per_employer_per_batch=2,
            max_posting_age_hours=72,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=later,
            evidence_scope_id="jeh-b2",
            evaluation_id="jeh-b2",
            candidate_job_ids=ids,
            evidence_sha256=batch_store.evidence_digest(brief.client_id, ids),
        ),
    )
    assert not b2.items
