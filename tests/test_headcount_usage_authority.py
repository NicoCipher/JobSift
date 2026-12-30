"""Strict isolated response evidence through actual guarded HCL discovery."""
from __future__ import annotations

import hashlib
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from job_scout.headcount_usage_authority import (
    ProtectedAccountAttestation,
    ResponseObservation,
    validate_headcount_usage,
)
from job_scout.headcountlabs import HeadcountLabsDiscovery, _utc_usage_window
from job_scout.shared_index_session import (
    SharedIndexSession,
    TrustedRunEvidence,
    scheduled_scope_id,
)
from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import Reservation, RunScope, SharedIndexQuota
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE, SourceDiscoveryStore

SENT = datetime(2026, 12, 25, 0, 48, tzinfo=UTC)
RECEIVED = SENT + timedelta(seconds=2)
KEY = "jc_live_synthetic_only"
SCOPE = RunScope(scheduled_scope_id(SENT.replace(minute=43)), 1, 40)
EVIDENCE = TrustedRunEvidence(SCOPE, SENT.replace(minute=43), hashlib.sha256(KEY.encode()).hexdigest(), None, True)
ACCOUNT = ProtectedAccountAttestation(EVIDENCE, SENT - timedelta(minutes=1), SHARED_INDEX_QUOTA_SOURCE, True, True, True)


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def deny(*_a, **_k):
        raise AssertionError("isolated authority fixture forbids sockets")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)


def headers(*, used=100, requests=10, charged=0):
    result = {
        "X-Data-Requests-Window": "day", "X-Data-Requests-Used": str(requests),
        "X-Data-Requests-Limit": "1000", "X-Data-Requests-Remaining": str(1000 - requests),
        "X-Data-Records-Used": str(used), "X-Data-Records-Limit": "100000",
        "X-Data-Records-Remaining": str(100000 - used), "X-Data-Records-Reset": "2027-01-01T00:00:00Z",
    }
    if charged is not None:
        result["X-Data-Records-Charged"] = str(charged)
    return result


def analytics(records=100):
    return {
        "query_timestamp": (SENT + timedelta(seconds=1)).isoformat(),
        "time_basis": {"requestMetrics": "admitted_at_utc_day", "returnedRecordMetrics": "finalized_at_utc_day",
                       "pendingAndRejections": "included_on_admission_day"},
        "group_by": None,
        "data": [{"day": "2026-12-25", "group": "all", "request_events": 9, "charged_requests": 9,
                  "pending_requests": 0, "rate_limited_requests": 0, "usage_limited_requests": 0,
                  "http_status_2xx": 9, "http_status_3xx": 0, "http_status_4xx": 0, "http_status_5xx": 0,
                  "returned_records": records, "job_records_returned": records, "company_records_returned": 0}],
    }


def make(*, path="/v1/usage/analytics", body=None, hdr=None, params=None, key=KEY, permit=None, status=200):
    if body is None:
        body = analytics()
    if params is None:
        start, end = _utc_usage_window(SENT)
        params = {"from": start, "to": end} if path == "/v1/usage/analytics" else {"limit": "1"} if path == "/v1/jobs" else {}
    if permit is None:
        permit = Reservation(SCOPE, 0 if path == "/v1/usage/analytics" else 1, "headcountlabs",
                             int(path == "/v1/jobs"), str(uuid4()), path == "/v1/usage/analytics")
    req = httpx.Request("GET", f"https://api.headcountlabs.com{path}", params=params, headers={"Authorization": f"Bearer {key}"})
    response = httpx.Response(status, request=req, headers=headers() if hdr is None else hdr, json=body)
    observation = ResponseObservation(permit, req, response, SENT, RECEIVED, True)
    return response, permit, observation


def validate(parts, account=ACCOUNT):
    response, permit, observation = parts
    return validate_headcount_usage(response, permit, account=account, observation=observation)


def test_analytics_daily_header_not_request_report_and_finalized_month_floor():
    proof = validate(make(body=analytics(102), hdr=headers(used=100, requests=11, charged=None)))
    assert proof and proof.floor.records == 102 and proof.floor.requests == 11 and proof.actual_records == 0
    proof = validate(make(body=analytics(97), hdr=headers(used=103, requests=12)))
    assert proof and (proof.floor.records, proof.floor.requests) == (103, 12)


@pytest.mark.parametrize("key,value", [
    ("X-Data-Requests-Window", "minute"), ("X-Data-Requests-Limit", "999"),
    ("X-Data-Requests-Used", "11"), ("X-Data-Requests-Remaining", "989"),
    ("X-Data-Records-Limit", "90000"), ("X-Data-Records-Used", "0100"),
    ("X-Data-Records-Remaining", "99901"), ("X-Data-Records-Reset", "1798761600"),
    ("X-Data-Records-Reset", "2027-01-01T00:00:00"), ("X-Data-Records-Reset", "2027-01-02T00:00:00Z"),
    ("X-Data-Records-Charged", "0,0"), ("X-Data-Records-Charged", "-1"),
    ("X-Data-Requests-Used", "10,10"), ("X-Data-Records-Remaining", "99900 "),
])
def test_invalid_quota_field_holds(key, value):
    hdr = headers()
    hdr[key] = value
    assert validate(make(hdr=hdr)) is None


@pytest.mark.parametrize("key", [
    "X-Data-Requests-Window", "X-Data-Requests-Used", "X-Data-Requests-Limit", "X-Data-Requests-Remaining",
    "X-Data-Records-Used", "X-Data-Records-Limit", "X-Data-Records-Remaining", "X-Data-Records-Reset",
])
def test_missing_or_duplicate_required_header_holds(key):
    hdr = headers()
    duplicate = list(hdr.items()) + [(key.lower(), hdr[key])]
    assert validate(make(hdr=duplicate)) is None
    hdr.pop(key)
    assert validate(make(hdr=hdr)) is None


@pytest.mark.parametrize("mutation", ["grouped", "missing_group", "duplicate_day", "old_day", "future_day", "bool_counter",
                                      "record_sum", "request_sum", "time_basis", "timestamp_previous", "timestamp_future", "pending"])
def test_analytics_invalid_proof_holds(mutation):
    body = analytics()
    row = body["data"][0]
    if mutation == "grouped":
        body["group_by"] = "key"
    elif mutation == "missing_group":
        del body["group_by"]
    elif mutation == "duplicate_day":
        body["data"].append(row.copy())
    elif mutation == "old_day":
        row["day"] = "2026-11-30"
    elif mutation == "future_day":
        row["day"] = "2026-12-26"
    elif mutation == "bool_counter":
        row["returned_records"] = True
    elif mutation == "record_sum":
        row["company_records_returned"] = 1
    elif mutation == "request_sum":
        row["http_status_4xx"] = 1
    elif mutation == "pending":
        row["pending_requests"] = 1
    elif mutation == "time_basis":
        body["time_basis"]["returnedRecordMetrics"] = "admitted_at_utc_day"
    elif mutation == "timestamp_previous":
        body["query_timestamp"] = "2026-12-24T23:59:59Z"
    else:
        body["query_timestamp"] = "2026-12-25T00:48:03Z"
    assert validate(make(body=body)) is None


def test_exact_unfiltered_analytics_and_no_substitute_account_authority():
    start, end = _utc_usage_window(SENT)
    for params in ({"from": start, "to": end, "api_key_id": "other"}, [("from", start), ("from", start), ("to", end)],
                   {"from": start, "to": "2026-12-25T00:00:00Z"}):
        assert validate(make(params=params)) is None
    for field in ("account_wide_free_cap_verified", "prior_and_pending_charges_reconciled", "restore_and_other_sources_reconciled"):
        assert validate(make(), account=replace(ACCOUNT, **{field: False})) is None
    assert validate(make(), account=replace(ACCOUNT, namespace="another-key-namespace")) is None
    assert validate(make(key="jc_live_other")) is None
    response, permit, observation = make()
    assert response.request.headers.get_list("Authorization")
    for altered in (replace(observation, received_at=RECEIVED+timedelta(days=1)), replace(observation, direct_authenticated_no_retry=False),
                    replace(observation, permit=replace(permit, token=str(uuid4())))):
        assert validate((response, permit, altered)) is None


def test_count_and_list_charge_proof_strict_and_overrun_visible():
    result = validate(make(path="/v1/jobs/count", body={"count": 100}, hdr=headers(charged=None)))
    assert result and result.actual_records == 0
    result = validate(make(path="/v1/jobs/count", body={"count": 1}, hdr=headers(charged=1)))
    assert result and result.actual_records == 1  # existing session treats this as terminal overrun
    result = validate(make(path="/v1/jobs", body={"data": [{"job_id": "1"}, {"job_id": "2"}]}, hdr=headers(charged=1)))
    assert result and result.actual_records == 2
    assert validate(make(path="/v1/jobs", body={"data": []}, hdr=headers(charged=None))) is None
    assert validate(make(path="/v1/jobs", body={"data": [{}]}, params={"limit": "2"}, hdr=headers(charged=1))) is None
    assert validate(make(path="/v1/jobs", body={"data": [{}]}, hdr=headers(used=0, charged=1))) is None


@pytest.mark.parametrize("mode", ["success", "bad_floor", "control_overrun"])
def test_real_guard_session_with_mock_transport_uses_validator(tmp_path, mode):
    store = SourceDiscoveryStore(create_repository(tmp_path / "usage.sqlite"))
    guard = SharedIndexQuota(store, clock=lambda: RECEIVED)
    calls = []

    def handler(request):
        path = request.url.path
        calls.append(path)
        assert guard.diagnostics()["pending_attempts"] == 1
        used = 100 + int(path == "/v1/jobs" or mode == "control_overrun")
        charged = int(path == "/v1/jobs" or mode == "control_overrun")
        hdr = headers(used=used, requests=10 + len(calls), charged=charged)
        if mode == "bad_floor":
            hdr.pop("X-Data-Requests-Used")
        body = analytics() if path == "/v1/usage/analytics" else {"count": 1} if path == "/v1/jobs/count" else {"data": [{}]}
        return httpx.Response(200, headers=hdr, json=body)

    def authenticate(response, permit):
        observation = ResponseObservation(permit, response.request, response, SENT, RECEIVED, True)
        return validate_headcount_usage(response, permit, account=ACCOUNT, observation=observation)

    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        session = SharedIndexSession(guard, EVIDENCE, authenticate_response=authenticate)
        result = HeadcountLabsDiscovery(client, store, api_key=KEY, enabled=True, max_records_per_run=1,
                                        max_requests_per_run=40, allow_unconfigured_europe=False, delay_seconds=0,
                                        shared_index_session=session).discover(base_target_identities=set(), observed_at=SENT)
    state = guard.diagnostics()
    if mode == "success":
        assert calls == ["/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"]
        assert result["records_consumed"] == 1 and state["hcl_confirmed"] == 1 and state["pending_attempts"] == 0
    else:
        assert calls == ["/v1/usage/analytics"] and result["reason"] == "shared_quota_held"
        assert state["halted"] == (mode == "control_overrun")
        assert state["hcl_confirmed"] == int(mode == "control_overrun")
        assert state["pending_attempts"] == int(mode == "bad_floor")


@pytest.mark.parametrize("value", ["Thu, 24 Dec 2026 23:59:59 GMT", "Fri, 25 Dec 2026 00:48:03 GMT", "invalid"])
def test_optional_server_date_contradiction_holds(value):
    hdr = headers()
    hdr["Date"] = value
    assert validate(make(hdr=hdr)) is None


def test_valid_server_date_and_bounded_body():
    hdr = headers()
    hdr["Date"] = "Fri, 25 Dec 2026 00:48:01 GMT"
    assert validate(make(hdr=hdr)) is not None
    body = analytics()
    body["padding"] = "x" * (128 * 1024)
    assert validate(make(body=body)) is None
    assert validate(make(path="/v1/jobs/count", body={"count": 0, "padding": "x"*4096})) is None


@pytest.mark.parametrize("age", ["1", "0,0", "-1", "00", "invalid"])
def test_stale_or_malformed_age_holds(age):
    hdr = headers()
    hdr["Age"] = age
    assert validate(make(hdr=hdr)) is None


def test_duplicate_json_body_and_duplicate_age_holds():
    response, permit, observation = make(path="/v1/jobs/count", body={"count": 0})
    duplicate = httpx.Response(200, headers=headers(), request=response.request, content=b'{"count":0,"count":1}')
    assert validate((duplicate, permit, replace(observation, response=duplicate))) is None
    hdr = list(headers().items()) + [("Age", "0"), ("age", "0")]
    assert validate(make(hdr=hdr)) is None


def test_analytics_today_charged_requests_cannot_exceed_header_floor():
    body = analytics()
    body["data"][0].update(request_events=900, charged_requests=900, http_status_2xx=900)
    assert validate(make(body=body, hdr=headers(requests=10))) is None
    # Earlier-day charged totals are not a current-day request floor.
    body["data"][0]["day"] = "2026-12-24"
    assert validate(make(body=body, hdr=headers(requests=10))).floor.requests == 10
