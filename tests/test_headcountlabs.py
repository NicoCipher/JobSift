"""Tests for Headcount Labs role-first discovery (free plan, default-off)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from job_scout.headcountlabs import (
    BUDGET_CURSOR_ID,
    HEADCOUNTLABS_ATTRIBUTION,
    HEADCOUNTLABS_DISCOVERY_SOURCE,
    MONTHLY_RECORD_CAP,
    HeadcountLabsDiscovery,
    _utc_usage_window,
    extract_headcountlabs_lead,
    is_enabled,
    resolve_api_key,
    unwrap_field,
)
from job_scout.production_registry import ProductionTarget
from job_scout.search_brief import load_search_brief
from job_scout.source_discovery import candidate_from_url, run_once
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore
from scripts.source_discovery_run_summary import discovery_summary

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
US_BRIEF = load_search_brief("config/search_briefs/taiwo_software_remote_us_v3.json")


def _usage_payload(returned_records: int, day: str = "2026-12-01") -> dict[str, Any]:
    return {
        "query_timestamp": NOW.isoformat(),
        "time_basis": {
            "requestMetrics": "admitted_at_utc_day",
            "returnedRecordMetrics": "finalized_at_utc_day",
            "pendingAndRejections": "included_on_admission_day",
        },
        "group_by": None,
        "data": [
            {
                "day": day,
                "group": "all",
                "request_events": 1,
                "charged_requests": 1,
                "pending_requests": 0,
                "rate_limited_requests": 0,
                "usage_limited_requests": 0,
                "http_status_2xx": 1,
                "http_status_3xx": 0,
                "http_status_4xx": 0,
                "http_status_5xx": 0,
                "error_rate": 0.0,
                "returned_records": returned_records,
                "job_records_returned": returned_records,
                "company_records_returned": 0,
            }
        ],
    }


def _hcl_job(
    job_id: str,
    *,
    employer: str = "Acme Corp",
    title: str = "Senior Software Engineer",
    country: str = "US",
    arrangement: str | None = "remote",
    posting_url: str = "https://jobs.acme.com/123",
    application_url: str = "https://job-boards.greenhouse.io/acme/jobs/123",
    source: str = "greenhouse",
    currentness: str = "current",
    stale: bool = False,
    posting_status: str = "listed",
    source_posted_at: str | None = None,
    application_check: dict[str, Any] | None = None,
    wrapped_location: bool = True,
) -> dict[str, Any]:
    loc_entry = (
        {"state": "known", "value": {"country": country}}
        if wrapped_location
        else {"country": country}
    )
    wa_entry = (
        {"state": "known", "value": arrangement}
        if arrangement is not None
        else {"state": "source_omitted"}
    )
    return {
        "job_id": job_id,
        "employer_name": {"state": "known", "value": employer},
        "title": {"state": "known", "value": title},
        "work_arrangement": wa_entry,
        "locations": [loc_entry],
        "currentness": currentness,
        "stale": stale,
        "postings": [
            {
                "source": source,
                "posting_status": posting_status,
                "posting_url": {"state": "known", "value": posting_url},
                "application_url": {"state": "known", "value": application_url},
                "source_posted_at": source_posted_at,
                "latest_application_check": application_check,
            }
        ],
    }


def _store(tmp_path: Path) -> SourceDiscoveryStore:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return SourceDiscoveryStore(create_repository(tmp_path / "discovery.sqlite3"))


def test_default_off_and_key_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JOBSIFT_HEADCOUNTLABS_ENABLED", raising=False)
    monkeypatch.delenv("HEADCOUNTLABS_API_KEY", raising=False)
    assert is_enabled() is False
    assert is_enabled(None) is False
    assert is_enabled(False) is False
    assert is_enabled(True) is True

    monkeypatch.setenv("JOBSIFT_HEADCOUNTLABS_ENABLED", "true")
    assert is_enabled() is True
    assert is_enabled(False) is False

    assert resolve_api_key("") is None
    assert resolve_api_key("${HEADCOUNTLABS_API_KEY}") is None
    assert resolve_api_key("bad key with spaces") is None
    assert resolve_api_key("jc_live_secret_token") == "jc_live_secret_token"


def test_disabled_or_missing_key_makes_zero_requests(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    store = _store(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        disabled = HeadcountLabsDiscovery(
            client, store, api_key="jc_live_ok", enabled=False, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW)
        assert disabled["status"] == "disabled"
        assert calls == []

        missing = HeadcountLabsDiscovery(
            client, store, api_key="", enabled=True, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW)
        assert missing["status"] == "skipped"
        assert missing["reason"] == "missing_api_key"
        assert calls == []


def test_utc_usage_window_stays_within_31_days() -> None:
    dec31 = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    from_ts, to_ts = _utc_usage_window(dec31)
    assert from_ts == "2026-12-01T00:00:00Z"
    assert to_ts == "2027-01-01T00:00:00Z"
    start = datetime.fromisoformat(from_ts)
    end = datetime.fromisoformat(to_ts)
    assert (end - start) <= timedelta(days=31)


def test_unwrap_field_handles_state_only_and_real_location_shape() -> None:
    assert unwrap_field({"state": "known", "value": "remote"}) == "remote"
    assert unwrap_field({"state": "derived", "value": "remote"}) == "remote"
    assert unwrap_field({"state": "source_omitted"}) is None
    assert unwrap_field({"state": "extraction_failed", "value": "ignored"}) is None

    # Real Phenom posting_url wrapping a canonical Workday application_url.
    lead = extract_headcountlabs_lead(
        _hcl_job(
            "phenom-1",
            source="phenom",
            posting_url="https://jobs.thermofisher.com/global/en/job/R-123",
            application_url="https://thermofisher.wd5.myworkdayjobs.com/ThermoFisherCareers/job/Remote/Backend-Engineer_R-123/apply",
            title="Backend Engineer",
            country="US",
            source_posted_at="2020-01-01T00:00:00Z",  # ignored for publication proof
        ),
        region="us",
        allowed_countries={"US"},
        brief=US_BRIEF,
    )
    assert lead.rejection_reason is None
    assert lead.ats_candidate is not None
    assert lead.ats_candidate["source"] == "workday"
    assert lead.attribution == HEADCOUNTLABS_ATTRIBUTION

    # Rejections for non-qualifying leads.
    assert (
        extract_headcountlabs_lead(
            _hcl_job("r1", arrangement=None),
            region="us",
            allowed_countries={"US"},
        ).rejection_reason
        == "wrong_work_mode"
    )
    assert (
        extract_headcountlabs_lead(
            _hcl_job("r2", country="CA"),
            region="us",
            allowed_countries={"US"},
        ).rejection_reason
        == "wrong_region"
    )
    assert (
        extract_headcountlabs_lead(
            _hcl_job("r3", title="Registered Nurse"),
            region="us",
            allowed_countries={"US"},
        ).rejection_reason
        == "role_miss"
    )
    assert (
        extract_headcountlabs_lead(
            _hcl_job("r4", currentness="not_current"),
            region="us",
            allowed_countries={"US"},
        ).rejection_reason
        == "not_current"
    )
    assert (
        extract_headcountlabs_lead(
            _hcl_job("r5", stale=True),
            region="us",
            allowed_countries={"US"},
        ).rejection_reason
        == "stale_index_record"
    )
    assert (
        extract_headcountlabs_lead(
            _hcl_job("r6", posting_status="no_longer_listed"),
            region="us",
            allowed_countries={"US"},
        ).rejection_reason
        == "posting_not_listed"
    )
    assert (
        extract_headcountlabs_lead(
            _hcl_job(
                "r7",
                source="teamtailor",
                posting_url="https://example.teamtailor.com/jobs/1-se",
                application_url="https://example.teamtailor.com/jobs/1-se",
            ),
            region="us",
            allowed_countries={"US"},
        ).rejection_reason
        == "unsupported_source"
    )


def test_preflight_usage_cap_and_header_buffer_stop_before_overage(tmp_path: Path) -> None:
    store = _store(tmp_path)
    calls: list[str] = []

    def over_cap_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer jc_live_test"
        return httpx.Response(200, json=_usage_payload(MONTHLY_RECORD_CAP))

    with httpx.Client(transport=httpx.MockTransport(over_cap_handler)) as client:
        res = HeadcountLabsDiscovery(
            client, store, api_key="jc_live_test", enabled=True, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW)
    assert res["status"] == "stopped"
    assert res["reason"] == "quota_exhausted"
    assert calls == ["/v1/usage/analytics"]

    # Usage endpoint failure must fail closed without touching /v1/jobs.
    fail_calls: list[str] = []

    def usage_fail(request: httpx.Request) -> httpx.Response:
        fail_calls.append(request.url.path)
        return httpx.Response(503, json={"error": {"code": "service_unavailable"}})

    store2 = _store(tmp_path / "u2")
    with httpx.Client(transport=httpx.MockTransport(usage_fail)) as client:
        res2 = HeadcountLabsDiscovery(
            client, store2, api_key="jc_live_test", enabled=True, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW)
    assert res2["status"] == "stopped"
    assert res2["reason"] == "service_unavailable"
    assert fail_calls == ["/v1/usage/analytics"]

    # Response header remaining <= 10,000 buffer stops subsequent region immediately.
    hdr_calls: list[str] = []

    def header_breach(request: httpx.Request) -> httpx.Response:
        hdr_calls.append(request.url.path)
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json=_usage_payload(89_990))
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        if request.url.path == "/v1/jobs":
            return httpx.Response(
                200,
                json={"data": [_hcl_job("j1")], "next_cursor": None},
                headers={
                    "X-Data-Records-Charged": "1",
                    "X-Data-Records-Limit": "100000",
                    "X-Data-Records-Remaining": "9999",
                },
            )
        return httpx.Response(404)

    store3 = _store(tmp_path / "u3")
    (tmp_path / "u3").mkdir(exist_ok=True)
    with httpx.Client(transport=httpx.MockTransport(header_breach)) as client:
        res3 = HeadcountLabsDiscovery(
            client, store3, api_key="jc_live_test", enabled=True, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW)
    assert res3["status"] == "success"
    assert res3["regions"]["eu"]["status"] == "skipped"
    assert res3["regions"]["eu"]["reason"] == "quota_exhausted"
    budget_row = store3.get_cursor(
        discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id=BUDGET_CURSOR_ID
    )
    assert budget_row is not None and budget_row["page"] >= MONTHLY_RECORD_CAP


def test_rate_limit_429_persists_cooldown_and_402_stops_free_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    calls: list[str] = []

    def handler_429(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json=_usage_payload(10))
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 5})
        return httpx.Response(
            429,
            json={"error": {"code": "rate_limited", "limit_scope": "minute", "message": "slow down", "request_id": "r1"}},
            headers={"Retry-After": "120"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler_429)) as client:
        first = HeadcountLabsDiscovery(
            client, store, api_key="jc_live_test", enabled=True, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW)
    assert first["status"] == "stopped"
    assert first["reason"] == "rate_limited"
    assert first["retry_after_seconds"] == 120
    calls_after_first = len(calls)

    # Next run inside Retry-After window skips all HTTP requests.
    with httpx.Client(transport=httpx.MockTransport(handler_429)) as client:
        second = HeadcountLabsDiscovery(
            client, store, api_key="jc_live_test", enabled=True, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW + timedelta(seconds=30))
    assert second["status"] == "cooldown"
    assert len(calls) == calls_after_first

    # 402 card_required halts immediately on free-tier policy.
    store_402 = _store(tmp_path / "c402")
    (tmp_path / "c402").mkdir(exist_ok=True)

    def handler_402(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json=_usage_payload(10))
        return httpx.Response(402, json={"error": {"code": "card_required"}})

    with httpx.Client(transport=httpx.MockTransport(handler_402)) as client:
        res_402 = HeadcountLabsDiscovery(
            client, store_402, api_key="jc_live_test", enabled=True, delay_seconds=0
        ).discover(base_target_identities=set(), observed_at=NOW)
    assert res_402["status"] == "stopped"
    assert res_402["reason"] == "card_required"


def test_filtered_incremental_pages_resume_without_losing_jobs(tmp_path: Path) -> None:
    store = _store(tmp_path)
    seen = []
    calls = {"phase": 1}

    def handler(request):
        params = dict(request.url.params)
        seen.append((request.url.path, params))
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json=_usage_payload(0))
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 3 if params["country"] == "US" else 0})
        assert request.url.path == "/v1/jobs"
        assert params["country"] == "US"
        assert "title_advanced" in params
        if calls["phase"] == 1:
            assert not params.get("cursor")
            return httpx.Response(200, json={
                "data": [_hcl_job("j1"), _hcl_job("j2", application_url="https://job-boards.greenhouse.io/newco/jobs/2")],
                "next_cursor": "next-page", "has_more": True,
            })
        if calls["phase"] == 2:
            assert params["cursor"] == "next-page"
            assert params["limit"] == "2"
            return httpx.Response(200, json={
                "data": [_hcl_job("j3", application_url="https://job-boards.greenhouse.io/otherco/jobs/3")],
                "next_cursor": None, "has_more": False,
            })
        assert params["updated_since"] == (NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return httpx.Response(200, json={"data": [], "next_cursor": None})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def run(phase, at):
            calls["phase"] = phase
            return HeadcountLabsDiscovery(
                client, store, api_key="jc_live_test", enabled=True,
                delay_seconds=0, max_records_per_run=2,
            ).discover(base_target_identities=set(), observed_at=at)

        first = run(1, NOW)
        assert first["records_consumed"] == 2
        assert first["regions"]["us"]["status"] == "partial"
        second = run(2, NOW + timedelta(minutes=10))
        assert second["records_consumed"] == 1
        assert second["new_targets"] == 1
        assert second["regions"]["us"]["status"] == "success"
        third = run(3, NOW + timedelta(minutes=20))
        assert third["records_consumed"] == 0
        assert not any(path == "/v1/jobs/changes" for path, _ in seen)


def test_filtered_cursor_does_not_advance_on_failed_lead_handler(tmp_path: Path) -> None:
    store = _store(tmp_path)
    def handler(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json=_usage_payload(0))
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        return httpx.Response(200, json={"data": [_hcl_job("j1")], "next_cursor": "next"})

    def fail(*_):
        raise RuntimeError("transaction failed")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        runner = HeadcountLabsDiscovery(
            client, store, api_key="jc_live_test", enabled=True, delay_seconds=0,
            lead_handler=fail,
        )
        with pytest.raises(RuntimeError, match="transaction failed"):
            runner.discover(base_target_identities=set(), observed_at=NOW)
    assert store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us") is None


def test_run_once_keeps_headcountlabs_default_off_and_fault_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JOBSIFT_HEADCOUNTLABS_ENABLED", raising=False)
    reg_path = Path("config/source_registries/production_active_v1.json")
    out_off = tmp_path / "off.json"
    db = tmp_path / "sd.sqlite3"
    payload_off = run_once(
        database=db,
        base_registry_path=reg_path,
        output=out_off,
        skip_discovery=True,
        now=NOW,
    )
    assert "headcountlabs" not in payload_off

    class BrokenHCL:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def discover(self, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("simulated outage")

    out_on = tmp_path / "on.json"
    payload_on = run_once(
        database=db,
        base_registry_path=reg_path,
        output=out_on,
        skip_discovery=False,
        enable_headcountlabs=True,
        discovery_factory=lambda *_a, **_k: type("FakeCC", (), {"discover": lambda self, **_: {"source": "commoncrawl-cdx", "queries_failed": 0}})(),
        headcountlabs_factory=BrokenHCL,
        now=NOW,
    )
    assert payload_on["discovery"]["status"] == "success"
    assert payload_on["headcountlabs"]["status"] == "failed"


def test_run_summary_and_workflow_keep_default_off_and_no_links() -> None:
    report = {
        "discovery_version": "live-source-discovery-v1",
        "discovery": {"status": "success"},
        "health": {"checked": 10, "newly_admitted": 0},
        "headcountlabs": {
            "status": "success",
            "records_consumed": 12,
            "monthly_records_used": 120,
            "monthly_record_cap": MONTHLY_RECORD_CAP,
            "raw_leads": 12,
            "canonical_ats_leads": 3,
            "new_targets": 2,
            "duplicates_suppressed": 1,
        },
    }
    text = discovery_summary(report)
    assert "Headcount Labs discovery: success" in text
    assert "Monthly records used: 120 / 90000" in text
    assert "ODbL 1.0" in text
    assert "https://" not in text

    disabled_report = json.loads(json.dumps(report))
    disabled_report["headcountlabs"] = {"status": "disabled"}
    assert "Headcount Labs discovery" not in discovery_summary(disabled_report)

    workflow = Path(".github/workflows/live-source-discovery.yml").read_text(encoding="utf-8")
    assert "JOBSIFT_HEADCOUNTLABS_ENABLED: ${{ vars.JOBSIFT_HEADCOUNTLABS_ENABLED }}" in workflow
    assert "HEADCOUNTLABS_API_KEY: ${{ secrets.HEADCOUNTLABS_API_KEY }}" in workflow
    assert '    - cron: "43 0,8,16 * * *"\n' in workflow
    assert candidate_from_url("https://job-boards.greenhouse.io/gitlab/jobs/123456") is not None
    assert ProductionTarget(
        target_identity="greenhouse:gitlab",
        source="greenhouse",
        coordinates={"board": "gitlab"},
        company_hint="gitlab",
    )


def test_expired_filtered_cursor_restarts_same_chunk(tmp_path: Path) -> None:
    store = _store(tmp_path)
    phase = 0
    paths = []
    def handler(request):
        params = dict(request.url.params)
        paths.append((request.url.path, params))
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json=_usage_payload(0))
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1 if params["country"] == "US" else 0})
        if phase == 0:
            return httpx.Response(200, json={"data": [_hcl_job("j1")], "next_cursor": "expired"})
        if phase == 1:
            assert params.get("cursor") == "expired"
            return httpx.Response(400, json={"error": {"code": "invalid_request"}})
        assert not params.get("cursor")
        return httpx.Response(200, json={"data": [_hcl_job("j2")], "next_cursor": None})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def run():
            return HeadcountLabsDiscovery(
                client, store, api_key="jc_live_test", enabled=True, delay_seconds=0,
                max_records_per_run=1,
            ).discover(base_target_identities=set(), observed_at=NOW+timedelta(hours=phase))
        assert run()["records_consumed"] == 1
        phase = 1
        assert run()["status"] == "stopped"
        phase = 2
        assert run()["records_consumed"] == 1
    assert paths[-1][1]["posted_since"] == (NOW-timedelta(hours=84)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_title_query_respects_official_api_limit_for_actual_brief_and_fallback():
    from job_scout.headcountlabs import (
        DEFAULT_SOFTWARE_TITLE_QUERY,
        MAX_TITLE_ADVANCED_LENGTH,
        build_title_advanced,
    )

    assert MAX_TITLE_ADVANCED_LENGTH == 200
    assert len(DEFAULT_SOFTWARE_TITLE_QUERY) <= 200
    query = build_title_advanced(US_BRIEF)
    assert len(query) <= 200
    left, right = query.split(" AND ")
    for role in US_BRIEF.target_roles:
        prefix, suffix = role.casefold().rsplit(" ", 1)
        assert f'"{prefix}"' in left and f'"{suffix}"' in right
    long_brief = US_BRIEF.model_copy(update={"target_roles": [f"software title {i} extra words" for i in range(60)]})
    assert len(build_title_advanced(long_brief)) <= 200


def test_invalid_request_details_redact_bearer_key(tmp_path):
    from job_scout.headcountlabs import HeadcountLabsStopError

    key = "jc_live_test_private"
    def handler(request):
        return httpx.Response(400, json={"error": {"code": "invalid_request",
            "message": f"bad title query with Bearer {key}"}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        runner = HeadcountLabsDiscovery(client, _store(tmp_path), api_key=key, enabled=True, delay_seconds=0)
        with pytest.raises(HeadcountLabsStopError) as error:
            runner._request_json("/v1/jobs/count", params={}, now=NOW, expect_records=False, known_used=0)
    assert "bad title query" in str(error.value)
    assert key not in str(error.value)
