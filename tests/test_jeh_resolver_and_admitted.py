"""Tests for JEH MCP get_job contract validator and admitted-core fixture route (JOB-5)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from test_free_job_indexes import _us_brief
from test_shared_quota_v2_fixture import NOW

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.free_job_indexes import JEH_BASE, FreeIndexLead
from job_scout.headcountlabs_verify import DirectVerificationRunState
from job_scout.jeh_admitted_fixture import collect_admitted_jeh_fixture_page
from job_scout.jeh_resolver import (
    JEH_MCP_ENDPOINT,
    JEH_MCP_OUTPUT_SCHEMA_PROVED,
    JEH_MCP_PROTOCOL_VERSION,
    JEH_MCP_SERVER_NAME,
    JEH_MCP_SERVER_VERSION,
    JEH_MCP_TOOL_NAME,
    build_jeh_get_job_rpc,
    build_jeh_initialize_rpc,
    build_jeh_tools_list_rpc,
    build_resolved_jeh_lead,
    extract_jeh_apply_url_from_mcp_result,
    jeh_job_slug,
    validate_jeh_job_ref,
    verify_jeh_mcp_handshake,
)
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.source_discovery import candidate_from_url
from job_scout.sourcing_plan import evaluate_recent_inventory
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore

US_URL = "https://job-boards.greenhouse.io/jeh-fixture/jobs/501"
ASHBY_URL = "https://jobs.ashbyhq.com/jeh-ashby/11111111-2222-3333-4444-555555555555"


def _init_response(req_id: int = 1, *, version: str = JEH_MCP_SERVER_VERSION, proto: str = JEH_MCP_PROTOCOL_VERSION) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "protocolVersion": proto,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": JEH_MCP_SERVER_NAME, "title": "Jobs Every Hour", "version": version},
        },
    }


def _tools_response(req_id: int = 2) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "tools": [
                {
                    "name": JEH_MCP_TOOL_NAME,
                    "inputSchema": {
                        "type": "object",
                        "properties": {"job": {"type": "string"}},
                        "required": ["job"],
                    },
                }
            ]
        },
    }


def _contract():
    contract = verify_jeh_mcp_handshake(
        _init_response(1), _tools_response(2), init_request_id=1, tools_request_id=2
    )
    assert contract is not None
    return contract


def _lead(record_id: str, *, company: str = "JEH Fixture", title: str = "Software Engineer") -> FreeIndexLead:
    return FreeIndexLead(
        origin_source="jobseveryhour",
        record_id=record_id,
        region="us",
        employer=company,
        title=title,
        location="Remote, United States",
        remote_hint=True,
        official_url=None,
        intermediary_url=f"{JEH_BASE}/job/{record_id}/",
        ats_candidate=None,
        provider_posting_id=None,
        external_path=None,
        attribution_text="Source: Jobs Every Hour",
        attribution_url=f"{JEH_BASE}/job/{record_id}/",
        status="needs_employer_url_resolution",
        discovery_evidence={"index_source": "jobseveryhour", "authoritative_publication_date": False},
    )


def _store_and_admit(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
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


def _make_mcp_transport(
    payload_by_slug: dict[str, dict],
    *,
    calls_log: list[tuple[str, str]],
    session_id: str | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls_log.append((request.method, str(request.url)))
        assert str(request.url) == JEH_MCP_ENDPOINT
        if request.method == "DELETE":
            assert session_id is not None
            assert request.headers.get("mcp-session-id") == session_id
            return httpx.Response(204)
        assert request.method == "POST"
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        headers = {"Mcp-Session-Id": session_id} if session_id else {}
        if method == "initialize":
            return httpx.Response(200, json=_init_response(req_id), headers=headers)
        if method == "notifications/initialized":
            return httpx.Response(202, headers=headers)
        if method == "tools/list":
            return httpx.Response(200, json=_tools_response(req_id), headers=headers)
        if method == "tools/call":
            job_arg = body["params"]["arguments"]["job"]
            slug = jeh_job_slug(job_arg)
            assert slug is not None
            structured = payload_by_slug[slug]
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": structured}},
                headers=headers,
            )
        return httpx.Response(400, json={"error": "unexpected_method"})

    return httpx.MockTransport(handler)


def _pin_clock(monkeypatch: pytest.MonkeyPatch, target_now):
    from datetime import datetime as _dt

    from job_scout.storage import daily_batches

    class _Clock(_dt):
        @classmethod
        def now(cls, tz=None):
            return target_now.replace(tzinfo=None) if tz is None else target_now.astimezone(tz)

    monkeypatch.setattr(daily_batches, "datetime", _Clock)


def test_jeh_mcp_rpc_builder_handshake_and_strict_extractor() -> None:
    assert JEH_MCP_OUTPUT_SCHEMA_PROVED is False
    assert validate_jeh_job_ref("abc-123") == "abc-123"
    assert validate_jeh_job_ref(f"{JEH_BASE}/job/abc-123/") == f"{JEH_BASE}/job/abc-123/"
    assert jeh_job_slug(f"{JEH_BASE}/job/abc-123/") == "abc-123"
    assert validate_jeh_job_ref("https://evil.example/job/abc-123/") is None
    assert validate_jeh_job_ref(f"{JEH_BASE}/job/abc-123/?x=1") is None
    assert validate_jeh_job_ref(f"{JEH_BASE}:8443/job/abc-123/") is None
    assert validate_jeh_job_ref("../etc/passwd") is None

    assert build_jeh_initialize_rpc(request_id=1)["method"] == "initialize"
    assert build_jeh_tools_list_rpc(request_id=2)["method"] == "tools/list"
    rpc = build_jeh_get_job_rpc("abc-123", request_id=7)
    assert rpc == {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": JEH_MCP_TOOL_NAME, "arguments": {"job": "abc-123"}},
    }
    with pytest.raises(ValueError):
        build_jeh_get_job_rpc("https://evil.example/job/abc/")

    # Handshake rejects wrong version, wrong protocol, wrong ID, bool ID.
    assert verify_jeh_mcp_handshake(_init_response(1, version="9.9.9"), _tools_response(2), init_request_id=1, tools_request_id=2) is None
    assert verify_jeh_mcp_handshake(_init_response(1, proto="2024-11-05"), _tools_response(2), init_request_id=1, tools_request_id=2) is None
    assert verify_jeh_mcp_handshake(_init_response(1), _tools_response(99), init_request_id=1, tools_request_id=2) is None
    assert verify_jeh_mcp_handshake(_init_response(True), _tools_response(2), init_request_id=1, tools_request_id=2) is None  # type: ignore[arg-type]

    contract = _contract()
    assert contract.output_schema_proved is False
    lead = _lead("abc-123")
    good_rpc = {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {
            "structuredContent": {
                "id": "abc-123",
                "url": f"{JEH_BASE}/job/abc-123/",
                "company": "JEH Fixture",
                "title": "Software Engineer",
                "apply_url": US_URL,
            }
        },
    }

    # Unproved output is HELD by default even when envelope, contract, and echo match.
    held = extract_jeh_apply_url_from_mcp_result(
        "abc-123", good_rpc, expected_request_id=7, contract=contract, expected_lead=lead
    )
    assert held.status == "unproved_output_schema"
    assert held.employer_url is None
    assert held.rpc_identity_verified is True
    assert held.contract_verified is True
    assert held.listing_echo_verified is True
    assert held.output_schema_proved is False

    # Explicit offline fixture opt-in allows candidate extraction while keeping output_schema_proved=False.
    ok = extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        good_rpc,
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    )
    assert ok.status == "resolved_candidate"
    assert ok.employer_url == US_URL
    assert ok.echoed_slug == "abc-123"
    assert ok.output_schema_proved is False

    # build_resolved_jeh_lead holds unproved output by default and rejects forged bindings.
    assert build_resolved_jeh_lead(lead, ok).status == "needs_employer_url_resolution"
    assert build_resolved_jeh_lead(lead, ok).official_url is None
    wrong_lead = _lead("other-999")
    mismatched_lead = build_resolved_jeh_lead(wrong_lead, ok, allow_unproved_fixture=True)
    assert mismatched_lead.status == "needs_employer_url_resolution"
    assert mismatched_lead.official_url is None
    assert mismatched_lead.discovery_evidence["resolver_status"] == "listing_mismatch"

    # Rejects bad JSON-RPC version, mismatched ID, bool ID, forged contract.
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", {**good_rpc, "jsonrpc": "1.0"}, expected_request_id=7, contract=contract, expected_lead=lead, allow_unproved_fixture=True
    ).status == "resolver_error"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", {**good_rpc, "id": 8}, expected_request_id=7, contract=contract, expected_lead=lead, allow_unproved_fixture=True
    ).status == "resolver_error"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", {**good_rpc, "id": True}, expected_request_id=1, contract=contract, expected_lead=lead, allow_unproved_fixture=True
    ).status == "resolver_error"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123", good_rpc, expected_request_id=7, contract=replace(contract, output_schema_proved=True), expected_lead=lead, allow_unproved_fixture=True
    ).status == "resolver_error"

    # Rejects missing echo, conflicting echo, wrong company/title, and wrong lead binding.
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"apply_url": US_URL}}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "listing_mismatch"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"id": "abc-123", "url": f"{JEH_BASE}/job/other-999/", "apply_url": US_URL}}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "listing_mismatch"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"id": "abc-123", "company": "Wrong Co", "apply_url": US_URL}}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "listing_mismatch"
    assert extract_jeh_apply_url_from_mcp_result(
        "other-999",
        good_rpc,
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "listing_mismatch"

    # Rejects intermediary, conflicting URLs, non-HTTPS, missing structuredContent, and tool errors.
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"id": "abc-123", "apply_url": f"{JEH_BASE}/job/abc-123/"}}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "intermediary_only"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"id": "abc-123", "apply_url": US_URL, "source_url": ASHBY_URL}}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "ambiguous_employer_url"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"id": "abc-123", "apply_url": "http://example.com/job/1"}}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "invalid_employer_url"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"content": [{"type": "text", "text": f"Apply at {US_URL}"}]}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "unproved_output_schema"
    assert extract_jeh_apply_url_from_mcp_result(
        "abc-123",
        {"jsonrpc": "2.0", "id": 7, "result": {"isError": True, "structuredContent": {"id": "abc-123", "apply_url": US_URL}}},
        expected_request_id=7,
        contract=contract,
        expected_lead=lead,
        allow_unproved_fixture=True,
    ).status == "resolver_error"


def test_jeh_wrong_listing_employer_url_never_verifies_or_promotes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a valid employer URL returned for the wrong JEH listing must never verify or promote."""
    _pin_clock(monkeypatch, NOW)
    repo, store, approved = _store_and_admit(tmp_path)
    brief = _us_brief()
    feed_url = f"{JEH_BASE}/api/v1/remote.json"
    employer_calls: list[str] = []
    mcp_calls: list[tuple[str, str]] = []

    def feed_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": "jeh-wrong-id",
                        "title": "Software Engineer",
                        "company": "JEH Fixture",
                        "location": "Remote, United States",
                        "remote": True,
                        "posted_at": NOW.isoformat(),
                        "url": f"{JEH_BASE}/job/jeh-wrong-id/",
                    },
                    {
                        "id": "jeh-wrong-url",
                        "title": "Software Engineer",
                        "company": "JEH Fixture",
                        "location": "Remote, United States",
                        "remote": True,
                        "posted_at": NOW.isoformat(),
                        "url": f"{JEH_BASE}/job/jeh-wrong-url/",
                    },
                    {
                        "id": "jeh-no-echo",
                        "title": "Software Engineer",
                        "company": "JEH Fixture",
                        "location": "Remote, United States",
                        "remote": True,
                        "posted_at": NOW.isoformat(),
                        "url": f"{JEH_BASE}/job/jeh-no-echo/",
                    },
                ]
            },
        )

    def employer_handler(request: httpx.Request) -> httpx.Response:
        employer_calls.append(request.url.path)
        return httpx.Response(200, json={"id": 501, "title": "Software Engineer"})

    mcp_transport = _make_mcp_transport(
        {
            "jeh-wrong-id": {"id": "jeh-other-listing", "apply_url": US_URL},
            "jeh-wrong-url": {"url": f"{JEH_BASE}/job/jeh-other-listing/", "apply_url": US_URL},
            "jeh-no-echo": {"apply_url": US_URL},
        },
        calls_log=mcp_calls,
    )

    with (
        httpx.Client(transport=httpx.MockTransport(feed_handler), trust_env=False) as i_client,
        httpx.Client(transport=mcp_transport, trust_env=False) as m_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        result = collect_admitted_jeh_fixture_page(
            repository=repo,
            store=store,
            brief=brief,
            now=NOW,
            index_client=i_client,
            mcp_client=m_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=10,
            remaining_requests=5,
            max_resolutions=3,
            max_mcp_requests=6,
            allow_unproved_fixture_output=True,
            enabled=True,
        )

    assert result["mcp_handshake_verified"] is True
    assert result["mcp_requests_sent"] == 6  # 3 handshake + 3 get_job
    assert result["resolutions_attempted"] == 3
    assert result["resolutions_succeeded"] == 0
    assert result["resolution_statuses"] == {"listing_mismatch": 3}
    assert result["verified_jobs"] == 0
    assert result["persisted_jobs"] == 0
    assert result["employer_requests_sent"] == 0
    assert employer_calls == []
    with repo.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_jeh_rejects_resolver_fn_and_holds_unproved_output_with_cleanup(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_clock(monkeypatch, NOW)
    repo, store, approved = _store_and_admit(tmp_path)
    brief = _us_brief()
    feed_url = f"{JEH_BASE}/api/v1/remote.json"
    employer_calls: list[str] = []
    mcp_calls: list[tuple[str, str]] = []

    with pytest.raises(TypeError):
        collect_admitted_jeh_fixture_page(  # type: ignore[call-arg]
            repository=repo,
            store=store,
            brief=brief,
            now=NOW,
            index_client=None,
            employer_client=None,
            feed_url=feed_url,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=5,
            remaining_requests=5,
            resolver_fn=lambda _ref: {},
            enabled=True,
        )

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
                    }
                ]
            },
        )

    def employer_handler(request: httpx.Request) -> httpx.Response:
        employer_calls.append(request.url.path)
        return httpx.Response(200)

    mcp_transport = _make_mcp_transport(
        {
            "jeh-ok": {
                "id": "jeh-ok",
                "url": f"{JEH_BASE}/job/jeh-ok/",
                "company": "JEH Fixture",
                "title": "Software Engineer",
                "apply_url": US_URL,
            }
        },
        calls_log=mcp_calls,
        session_id="sid-fixture-1",
    )

    with (
        httpx.Client(transport=httpx.MockTransport(feed_handler), trust_env=False) as i_client,
        httpx.Client(transport=mcp_transport, trust_env=False) as m_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        result = collect_admitted_jeh_fixture_page(
            repository=repo,
            store=store,
            brief=brief,
            now=NOW,
            index_client=i_client,
            mcp_client=m_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=5,
            remaining_requests=5,
            max_resolutions=1,
            max_mcp_requests=5,  # 3 handshake + 1 get_job + 1 DELETE cleanup
            enabled=True,  # allow_unproved_fixture_output defaults to False
        )

    assert result["mcp_handshake_verified"] is True
    assert result["mcp_requests_sent"] == 5
    assert result["mcp_cleanup_requests_sent"] == 1
    assert [m for m, _ in mcp_calls] == ["POST", "POST", "POST", "POST", "DELETE"]
    assert result["resolution_statuses"] == {"unproved_output_schema": 1}
    assert result["verified_jobs"] == 0
    assert result["persisted_jobs"] == 0
    assert result["employer_requests_sent"] == 0
    assert employer_calls == []


def test_jeh_admitted_route_holds_without_resolver_and_routes_with_cap_and_fence(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_clock(monkeypatch, NOW)
    repo, store, approved = _store_and_admit(tmp_path)
    brief = _us_brief()
    feed_url = f"{JEH_BASE}/api/v1/remote.json"
    employer_calls: list[str] = []
    mcp_calls: list[tuple[str, str]] = []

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

    # 1. Without MCP client: 0 MCP calls, 0 employer GETs, 0 persisted jobs.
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
    assert no_res["mcp_requests_sent"] == 0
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

    # 3. After 61 minutes with bounded MCP mock transport (cap 2 calls, 5 MCP requests total):
    # jeh-ok passes, jeh-ashby deferred, jeh-capped untouched.
    later = NOW + timedelta(minutes=61)
    mcp_transport = _make_mcp_transport(
        {
            "jeh-ok": {
                "id": "jeh-ok",
                "url": f"{JEH_BASE}/job/jeh-ok/",
                "company": "JEH Fixture",
                "title": "Software Engineer",
                "apply_url": US_URL,
            },
            "jeh-ashby": {
                "id": "jeh-ashby",
                "url": f"{JEH_BASE}/job/jeh-ashby/",
                "company": "Ashby Co",
                "title": "Backend Engineer",
                "apply_url": ASHBY_URL,
            },
            "jeh-capped": {
                "id": "jeh-capped",
                "url": f"{JEH_BASE}/job/jeh-capped/",
                "company": "Cap Co",
                "title": "Full Stack Engineer",
                "apply_url": US_URL.replace("501", "502"),
            },
        },
        calls_log=mcp_calls,
    )
    with (
        httpx.Client(transport=httpx.MockTransport(feed_handler), trust_env=False) as i_client,
        httpx.Client(transport=mcp_transport, trust_env=False) as m_client,
        httpx.Client(transport=httpx.MockTransport(employer_handler), trust_env=False) as e_client,
    ):
        routed = collect_admitted_jeh_fixture_page(
            repository=repo,
            store=store,
            brief=brief,
            now=later,
            index_client=i_client,
            mcp_client=m_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=10,
            remaining_requests=5,
            max_resolutions=2,
            max_mcp_requests=5,
            allow_unproved_fixture_output=True,
            enabled=True,
        )
    assert routed["status"] == "fixture_routed"
    assert routed["mcp_handshake_verified"] is True
    assert routed["mcp_requests_sent"] == 5  # 3 handshake + 2 get_job
    assert routed["mcp_cleanup_requests_sent"] == 0
    assert routed["resolutions_attempted"] == 2
    assert routed["persisted_jobs"] == 1
    assert employer_calls == ["/v1/boards/jeh-fixture/jobs/501"]

    # Confirm attribution & verification provenance preserved separately.
    with repo.connect() as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM jobs").fetchone()["payload_json"])
    meta = payload["raw_metadata"]["free_index_discovery"]
    assert meta["index_source"] == "jobseveryhour"
    assert meta["attribution"] == "Source: Jobs Every Hour"
    assert meta["attribution_url"] == f"{JEH_BASE}/job/jeh-ok/"
    assert meta["authoritative_publication_date"] is False
    assert meta["resolver_rpc_identity_verified"] is True
    assert meta["resolver_contract_verified"] is True
    assert meta["resolver_listing_echo_verified"] is True
    assert meta["resolver_echoed_slug"] == "jeh-ok"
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


@pytest.mark.parametrize("cleanup_status", [500, 429, 403])
def test_jeh_holds_candidate_on_cleanup_failure_and_session_id_change(
    tmp_path, monkeypatch: pytest.MonkeyPatch, cleanup_status: int
) -> None:
    """Regressions: failed DELETE cleanup or mid-session Mcp-Session-Id change must hold all candidates."""
    _pin_clock(monkeypatch, NOW)
    brief = _us_brief()
    feed_url = f"{JEH_BASE}/api/v1/remote.json"
    feed_body = {
        "jobs": [
            {
                "id": "jeh-ok",
                "title": "Software Engineer",
                "company": "JEH Fixture",
                "location": "Remote, United States",
                "remote": True,
                "posted_at": NOW.isoformat(),
                "url": f"{JEH_BASE}/job/jeh-ok/",
            }
        ]
    }
    good_structured = {
        "id": "jeh-ok",
        "url": f"{JEH_BASE}/job/jeh-ok/",
        "company": "JEH Fixture",
        "title": "Software Engineer",
        "apply_url": US_URL,
    }

    # Case A: failed or throttled cleanup holds candidates and prevents writes.
    repo_a, store_a, approved_a = _store_and_admit(tmp_path / "cleanup-fail")
    employer_a: list[str] = []
    mcp_a: list[tuple[str, str]] = []

    def cleanup_fail_handler(request: httpx.Request) -> httpx.Response:
        mcp_a.append((request.method, str(request.url)))
        if request.method == "DELETE":
            headers = {"Retry-After": "7200"} if cleanup_status in {429, 403} else {}
            return httpx.Response(cleanup_status, headers=headers)
        body = json.loads(request.content.decode("utf-8"))
        method, req_id = body.get("method"), body.get("id")
        headers = {"Mcp-Session-Id": "sid-open"}
        if method == "initialize":
            return httpx.Response(200, json=_init_response(req_id), headers=headers)
        if method == "notifications/initialized":
            return httpx.Response(202, headers=headers)
        if method == "tools/list":
            return httpx.Response(200, json=_tools_response(req_id), headers=headers)
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": good_structured}},
            headers=headers,
        )

    with (
        httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=feed_body)), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(cleanup_fail_handler), trust_env=False) as m_client,
        httpx.Client(transport=httpx.MockTransport(lambda r: (employer_a.append(r.url.path) or httpx.Response(200))), trust_env=False) as e_client,
    ):
        res_a = collect_admitted_jeh_fixture_page(
            repository=repo_a,
            store=store_a,
            brief=brief,
            now=NOW,
            index_client=i_client,
            mcp_client=m_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved_a,
            direct_verification_state=DirectVerificationRunState(),
            max_records=5,
            remaining_requests=5,
            max_resolutions=1,
            max_mcp_requests=5,
            allow_unproved_fixture_output=True,
            enabled=True,
        )
    assert res_a["status"] == "mcp_held"
    assert res_a["mcp_cleanup_failed"] is True
    assert res_a["mcp_cleanup_error"] == (
        "cleanup_http_500" if cleanup_status == 500 else "cleanup_rate_limited"
    )
    assert res_a["mcp_cleanup_requests_sent"] == 1
    assert len(mcp_a) == 5
    if cleanup_status in {429, 403}:
        from job_scout.free_job_indexes import fetch_jobseveryhour
        from job_scout.jeh_mcp_transport import run_jeh_mcp_session

        cursor = store_a.get_cursor(discovery_source="free-index:jobseveryhour", query_id="__cooldown__")
        assert cursor is not None
        assert json.loads(cursor["crawl_id"])["seconds"] == 7200
        later = NOW + timedelta(minutes=61)
        with httpx.Client(
            transport=httpx.MockTransport(lambda _r: pytest.fail("cooldown request")), trust_env=False
        ) as client:
            blocked = run_jeh_mcp_session(
                [_lead("jeh-ok")], client=client, max_resolutions=1, max_mcp_requests=5,
                store=store_a, now=later,
            )
            assert blocked.status == "authority_held"
            assert blocked.requests_sent == 0
            fetched = fetch_jobseveryhour(
                client, store=store_a, now=later, enabled=True,
                feeds=(("us", feed_url),), max_requests=1, max_records=5,
            )
            assert fetched.requests_made == 0
    assert res_a["resolutions_succeeded"] == 0
    assert res_a["verified_jobs"] == 0
    assert res_a["persisted_jobs"] == 0
    assert res_a["employer_requests_sent"] == 0
    assert employer_a == []
    with repo_a.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    # Case B: stateful Mcp-Session-Id changes from sid-1 -> sid-2 on tools/call -> hold & DELETE only sid-1.
    repo_b, store_b, approved_b = _store_and_admit(tmp_path / "sid-change-stateful")
    employer_b: list[str] = []
    deleted_sids: list[str | None] = []

    def sid_change_stateful(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            deleted_sids.append(request.headers.get("mcp-session-id"))
            return httpx.Response(204)
        body = json.loads(request.content.decode("utf-8"))
        method, req_id = body.get("method"), body.get("id")
        if method == "initialize":
            return httpx.Response(200, json=_init_response(req_id), headers={"Mcp-Session-Id": "sid-1"})
        if method == "notifications/initialized":
            return httpx.Response(202, headers={"Mcp-Session-Id": "sid-1"})
        if method == "tools/list":
            return httpx.Response(200, json=_tools_response(req_id), headers={"Mcp-Session-Id": "sid-1"})
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": good_structured}},
            headers={"Mcp-Session-Id": "sid-2"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=feed_body)), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(sid_change_stateful), trust_env=False) as m_client,
        httpx.Client(transport=httpx.MockTransport(lambda r: (employer_b.append(r.url.path) or httpx.Response(200))), trust_env=False) as e_client,
    ):
        res_b = collect_admitted_jeh_fixture_page(
            repository=repo_b,
            store=store_b,
            brief=brief,
            now=NOW,
            index_client=i_client,
            mcp_client=m_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved_b,
            direct_verification_state=DirectVerificationRunState(),
            max_records=5,
            remaining_requests=5,
            max_resolutions=1,
            max_mcp_requests=5,
            allow_unproved_fixture_output=True,
            enabled=True,
        )
    assert res_b["status"] == "mcp_held"
    assert res_b["mcp_session_id_changed"] is True
    assert deleted_sids == ["sid-1"]
    assert res_b["resolutions_succeeded"] == 0
    assert res_b["verified_jobs"] == 0
    assert res_b["persisted_jobs"] == 0
    assert res_b["employer_requests_sent"] == 0
    assert employer_b == []

    # Case C: stateless initialize (no Mcp-Session-Id) suddenly emits Mcp-Session-Id on tools/call -> hold.
    repo_c, store_c, approved_c = _store_and_admit(tmp_path / "sid-change-stateless")
    employer_c: list[str] = []

    def sid_change_stateless(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method, req_id = body.get("method"), body.get("id")
        if method == "initialize":
            return httpx.Response(200, json=_init_response(req_id))
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json=_tools_response(req_id))
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": req_id, "result": {"structuredContent": good_structured}},
            headers={"Mcp-Session-Id": "sid-surprise"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=feed_body)), trust_env=False) as i_client,
        httpx.Client(transport=httpx.MockTransport(sid_change_stateless), trust_env=False) as m_client,
        httpx.Client(transport=httpx.MockTransport(lambda r: (employer_c.append(r.url.path) or httpx.Response(200))), trust_env=False) as e_client,
    ):
        res_c = collect_admitted_jeh_fixture_page(
            repository=repo_c,
            store=store_c,
            brief=brief,
            now=NOW,
            index_client=i_client,
            mcp_client=m_client,
            employer_client=e_client,
            feed_url=feed_url,
            approved_companies=approved_c,
            direct_verification_state=DirectVerificationRunState(),
            max_records=5,
            remaining_requests=5,
            max_resolutions=1,
            max_mcp_requests=5,
            allow_unproved_fixture_output=True,
            enabled=True,
        )
    assert res_c["status"] == "mcp_held"
    assert res_c["mcp_session_id_changed"] is True
    assert res_c["resolutions_succeeded"] == 0
    assert res_c["persisted_jobs"] == 0
    assert employer_c == []


def test_jeh_direct_call_and_replay_bypasses_fail_closed(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct-call, forged-authority, env-flag, non-fixture transport, and replay bypasses fail closed."""
    import job_scout.jeh_mcp_transport as transport_mod
    from job_scout.jeh_mcp_transport import (
        _execute_mcp_session_requests,
        execute_jeh_mcp_with_shared_admission,
        run_jeh_mcp_session,
    )
    from job_scout.storage.shared_index_quota import SharedIndexQuota

    repo, store, approved = _store_and_admit(tmp_path)
    lead = _lead("jeh-ok")
    brief = _us_brief()

    # 1. Public live-mode bypasses and caller-supplied authorization types are removed.
    for removed in (
        "resolve_jeh_leads_live",
        "route_jeh_live_through_shared_pipeline",
        "JehLiveMcpAuthorization",
        "JEH_LIVE_MCP_ENV_FLAG",
        "_reserve_live_mcp_run",
    ):
        assert not hasattr(transport_mod, removed), f"{removed} must not exist"

    # 2. Setting env flags alone never authorizes real MCP requests.
    monkeypatch.setenv("JOBSIFT_JEH_LIVE_MCP_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_FREE_INDEXES_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_FREE_INDEX_JEH_ENABLED", "true")

    class _FakeSharedAdmission:
        source = "jobseveryhour"
        authorized = True
        remaining_requests = 40

    quota = SharedIndexQuota(store, clock=lambda: NOW)
    for forged in (None, {}, {"source": "jobseveryhour"}, _FakeSharedAdmission(), quota):
        out_leads, out = execute_jeh_mcp_with_shared_admission([lead], shared_admission=forged)
        assert out.status == "shared_admission_unavailable"
        assert out.requests_sent == 0
        assert out.handshake_verified is False
        assert out_leads == [lead]

    # 3. Direct mode="live" calls fail closed on both public and private executors.
    mcp_calls: list[tuple[str, str]] = []
    mock_transport = _make_mcp_transport(
        {
            "jeh-ok": {
                "id": "jeh-ok",
                "url": f"{JEH_BASE}/job/jeh-ok/",
                "company": "JEH Fixture",
                "title": "Software Engineer",
                "apply_url": US_URL,
            }
        },
        calls_log=mcp_calls,
    )
    with httpx.Client(transport=mock_transport, trust_env=False) as m_client:
        with pytest.raises(ValueError, match="forbidden"):
            run_jeh_mcp_session(
                [lead],
                client=m_client,
                mode="live",
                max_resolutions=1,
                max_mcp_requests=5,
            )
        with pytest.raises(ValueError, match="trusted shared admission"):
            _execute_mcp_session_requests(
                [lead],
                client=m_client,
                mode="live",
                max_resolutions=1,
                max_mcp_requests=5,
                allow_unproved_fixture=False,
                shared_admission=_FakeSharedAdmission(),
            )
    assert mcp_calls == []

    # 4. Real non-MockTransport httpx.Client fails closed with 0 requests in both fixture entry points.
    with (
        httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200)), trust_env=False) as i_client,
        httpx.Client(transport=httpx.HTTPTransport(retries=0), trust_env=False, follow_redirects=False) as live_client,
        httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200)), trust_env=False) as e_client,
    ):
        sess_out = run_jeh_mcp_session(
            [lead],
            client=live_client,
            mode="fixture",
            max_resolutions=1,
            max_mcp_requests=5,
        )
        assert sess_out.status == "authority_held"
        assert sess_out.requests_sent == 0

        page_out = collect_admitted_jeh_fixture_page(
            repository=repo,
            store=store,
            brief=brief,
            now=NOW,
            index_client=i_client,
            mcp_client=live_client,
            employer_client=e_client,
            feed_url=f"{JEH_BASE}/api/v1/remote.json",
            approved_companies=approved,
            direct_verification_state=DirectVerificationRunState(),
            max_records=5,
            remaining_requests=5,
            max_resolutions=1,
            max_mcp_requests=5,
            enabled=True,
        )
        assert page_out["status"] == "authority_held"
        assert page_out["index_requests"] == 0
        assert page_out["mcp_requests_sent"] == 0
        assert page_out["employer_requests_sent"] == 0

    # 5. Replay bypass inside one fixture session: duplicate record_id / canonical slug runs get_job only once.
    dup_calls: list[tuple[str, str]] = []
    dup_transport = _make_mcp_transport(
        {
            "jeh-ok": {
                "id": "jeh-ok",
                "url": f"{JEH_BASE}/job/jeh-ok/",
                "company": "JEH Fixture",
                "title": "Software Engineer",
                "apply_url": US_URL,
            }
        },
        calls_log=dup_calls,
    )
    with httpx.Client(transport=dup_transport, trust_env=False) as m_client:
        dup_out = run_jeh_mcp_session(
            [lead, lead],
            client=m_client,
            mode="fixture",
            max_resolutions=5,
            max_mcp_requests=10,
            allow_unproved_fixture=True,
        )
    assert dup_out.status == "ok"
    assert dup_out.resolutions_attempted == 1
    assert dup_out.requests_sent == 4  # 3 handshake + 1 get_job (no replay)

    # 6. HTTP 429 during session persists cooldown and holds all candidates.
    def rl_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method, req_id = body.get("method"), body.get("id")
        if method == "initialize":
            return httpx.Response(200, json=_init_response(req_id))
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json=_tools_response(req_id))
        return httpx.Response(429, headers={"Retry-After": "180"})

    with httpx.Client(transport=httpx.MockTransport(rl_handler), trust_env=False) as m_client:
        rl_out = run_jeh_mcp_session(
            [lead],
            client=m_client,
            mode="fixture",
            max_resolutions=1,
            max_mcp_requests=5,
            allow_unproved_fixture=True,
            store=store,
            now=NOW,
        )
    assert rl_out.status == "rate_limited"
    assert rl_out.rate_limited is True
    assert rl_out.resolutions["jeh-ok"].employer_url is None
    cooldown_row = store.get_cursor(discovery_source="free-index:jobseveryhour", query_id="__cooldown__")
    assert cooldown_row is not None


def test_jeh_direct_fixture_rejects_nonlocal_store_and_invalid_bounds(tmp_path, monkeypatch) -> None:
    from job_scout import jeh_mcp_transport as transport
    from job_scout.storage.shared_index_quota import MAX_RUN_REQUESTS
    from job_scout.storage.sqlite import SQLiteRepository

    _, local, _ = _store_and_admit(tmp_path)
    remote_repo = object.__new__(SQLiteRepository)
    remote_repo.remote_url = "fixture-remote-sentinel"
    remote = object.__new__(SourceDiscoveryStore)
    remote.repository = remote_repo
    monkeypatch.setattr(transport, "_record_fixture_cooldown", lambda *_a, **_kw: pytest.fail("unexpected write"))
    monkeypatch.setattr(transport, "_fixture_cooldown_active", lambda *_a, **_kw: pytest.fail("unexpected read"))
    for invalid in (
        {"store": remote, "now": NOW},
        {"store": local, "now": None},
        {"store": None, "now": NOW},
        {"store": local, "now": NOW.replace(tzinfo=None)},
        {"max_resolutions": True},
        {"max_resolutions": MAX_RUN_REQUESTS + 1},
        {"max_mcp_requests": True},
        {"max_mcp_requests": MAX_RUN_REQUESTS + 1},
        {"allow_unproved_fixture": 1},
    ):
        args = {"max_resolutions": 1, "max_mcp_requests": 5, **invalid}
        with httpx.Client(
            transport=httpx.MockTransport(lambda _r: pytest.fail("unexpected request")), trust_env=False
        ) as client:
            result = transport.run_jeh_mcp_session([_lead("jeh-ok")], client=client, **args)
        assert result.status == "authority_held"
        assert result.requests_sent == 0


def test_jeh_cleanup_cooldown_never_shortens_existing_fence(tmp_path) -> None:
    from job_scout.free_job_indexes import _set_cooldown
    from job_scout.jeh_mcp_transport import _record_fixture_cooldown

    _, store, _ = _store_and_admit(tmp_path)
    _set_cooldown(store, "jobseveryhour", now=NOW, seconds=10800, reason="fixture")
    _record_fixture_cooldown(store, NOW, httpx.Response(429, headers={"Retry-After": "60"}))
    cursor = store.get_cursor(discovery_source="free-index:jobseveryhour", query_id="__cooldown__")
    assert cursor is not None
    assert json.loads(cursor["crawl_id"])["seconds"] == 10800


def test_jeh_direct_fixture_holds_duplicate_cooldown_timestamp(tmp_path) -> None:
    from job_scout.free_job_indexes import _set_cooldown
    from job_scout.jeh_mcp_transport import run_jeh_mcp_session

    repo, store, _ = _store_and_admit(tmp_path)
    _set_cooldown(store, "jobseveryhour", now=NOW, seconds=10800, reason="fixture")
    future = (NOW + timedelta(hours=3)).isoformat()
    past = (NOW - timedelta(hours=1)).isoformat()
    with repo.connect() as conn:
        conn.execute(
            "UPDATE source_discovery_cursors SET crawl_id=? WHERE discovery_source=? AND query_id=?",
            (f'{{"until":"{future}","until":"{past}"}}', "free-index:jobseveryhour", "__cooldown__"),
        )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: pytest.fail("unexpected request")), trust_env=False
    ) as client:
        result = run_jeh_mcp_session(
            [_lead("jeh-ok")], client=client, max_resolutions=1, max_mcp_requests=5,
            store=store, now=NOW,
        )
    assert result.status == "authority_held"
    assert result.requests_sent == 0
