"""No sockets: exercise the real HCL entrypoint with trusted synthetic proof."""
from __future__ import annotations

import hashlib
import json
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from job_scout.headcountlabs import HeadcountLabsDiscovery
from job_scout.scoped_publication_workflow import run as scoped_run
from job_scout.shared_index_session import (
    SharedIndexSession,
    TrustedRunEvidence,
    VerifiedUsageResponse,
    scheduled_scope_id,
)
from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import ProviderFloor, RunScope, SharedIndexQuota
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE, SourceDiscoveryStore

NOW = datetime(2026, 12, 25, 0, 48, tzinfo=UTC)
KEY = "jc_live_synthetic_only"


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("no sockets permitted")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.delenv("JOBSIFT_SHARED_INDEX_GUARD", raising=False)
    store = SourceDiscoveryStore(create_repository(tmp_path / "quota.sqlite"))
    clock = [NOW]
    guard = SharedIndexQuota(store, clock=lambda: clock[0])
    return store, guard, clock


def floor(at=NOW, records=100, requests=10):
    return ProviderFloor(at.date().isoformat(), at.strftime("%Y-%m"), records, requests)


def session(guard, *, proof, at=NOW, slot=None, scope=None, unknown=False):
    evidence = TrustedRunEvidence(
        scope or RunScope(scheduled_scope_id(slot or at.replace(minute=43)), 1, 40),
        slot or at.replace(minute=43), hashlib.sha256(KEY.encode()).hexdigest(), None if unknown else floor(at), unknown,
    )
    return SharedIndexSession(guard, evidence, authenticate_response=proof)


def discovery(store, guard, *, session, handler, now=NOW):
    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        return HeadcountLabsDiscovery(
            client, store, api_key=KEY, enabled=True, delay_seconds=0, max_records_per_run=1,
            max_requests_per_run=40, allow_unconfigured_europe=False, shared_index_session=session,
        ).discover(base_target_identities=set(), observed_at=now)


def test_real_discovery_entrypoint_charges_analytics_count_and_list(fixture):
    store, guard, _ = fixture
    calls = []

    def handler(request):
        calls.append(request.url.path)
        # Assert durable maximum before mock HTTP, not merely after response.
        state = guard.diagnostics()
        assert state["pending_attempts"] == 1
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": [{"returned_records": 100}]})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        assert request.url.path == "/v1/jobs" and request.url.params["limit"] == "1"
        assert state["hcl_pending"] == 1
        return httpx.Response(200, headers={"X-Data-Records-Charged": "1"}, json={"data": [{
            "job_id": "synthetic-one", "title": "Software Engineer", "currentness": "current",
            "stale": False, "work_arrangement": "remote", "locations": [{"country": "US"}],
            "postings": [],
        }]})

    def authenticate(response, permit):
        path = response.request.url.path
        assert (permit.max_records == 1) == (path == "/v1/jobs")
        # Deliberately injected authenticated fixture, not inferred from real headers.
        return VerifiedUsageResponse(floor(records=100 + (path == "/v1/jobs"), requests=10 + len(calls)),
                                     int(path == "/v1/jobs"))

    report = discovery(store, guard, session=session(guard, proof=authenticate, unknown=True), handler=handler)
    assert calls == ["/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"]
    assert report["requests_sent"] == 3 and report["records_consumed"] == 1
    state = guard.diagnostics()
    assert state["hcl_requests"] == 3 and state["hcl_confirmed"] == 1 and state["pending_attempts"] == 0
    assert (state["conservative_records"], state["conservative_requests"]) == (102, 16)


def test_unverified_bootstrap_holds_entire_day_no_second_get(fixture):
    store, guard, clock = fixture
    calls = []

    def handler(request):
        calls.append(request.url.path)
        # Typical currently supported response shape does not itself constitute trusted floor proof.
        return httpx.Response(200, json={"data": [{"returned_records": 100}]})

    report = discovery(store, guard, session=session(guard, proof=lambda *_: None, unknown=True), handler=handler)
    assert report["reason"] == "shared_quota_held"
    clock[0] += timedelta(hours=8)
    report = discovery(store, guard, session=session(guard, proof=lambda *_: None, at=clock[0], unknown=True), handler=handler, now=clock[0])
    assert report["reason"] == "shared_quota_held"
    assert calls == ["/v1/usage/analytics"]
    assert guard.diagnostics()["pending_attempts"] == 1
    clock[0] = NOW + timedelta(days=1)
    assert discovery(store, guard, session=session(guard, proof=lambda *_: None, at=clock[0], unknown=True),
                     handler=handler, now=clock[0])["reason"] == "shared_quota_held"
    assert len(calls) == 2 and guard.diagnostics()["pending_attempts"] == 2


def test_trusted_bootstrap_allows_subsequent_guarded_analytics(fixture):
    store, guard, clock = fixture
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"data": [{"returned_records": 100}]} if request.url.path == "/v1/usage/analytics"
                              else {"count": 0})

    proof = lambda *_: VerifiedUsageResponse(floor(requests=10 + len(calls)), 0)
    discovery(store, guard, session=session(guard, proof=proof), handler=handler)
    clock[0] += timedelta(hours=8)
    discovery(store, guard, session=session(guard, at=clock[0], proof=proof), handler=handler, now=clock[0])
    assert calls == ["/v1/usage/analytics", "/v1/jobs/count"] * 2
    assert guard.diagnostics()["hcl_requests"] == 4


def test_original_slot_expiry_not_reassigned_to_current_clock(fixture):
    store, guard, clock = fixture
    approved = session(guard, proof=lambda *_: None)
    clock[0] += timedelta(hours=8)
    report = discovery(store, guard, session=approved, handler=lambda _: pytest.fail("no GET"), now=clock[0])
    assert report["reason"] == "shared_quota_held"
    assert guard.diagnostics()["pending_attempts"] == 0


def test_guard_on_current_scoped_and_legacy_entrypoints_hold(fixture, monkeypatch):
    store, guard, _ = fixture
    monkeypatch.setenv("JOBSIFT_SHARED_INDEX_GUARD", "true")
    with pytest.raises(ValueError, match="trusted scheduled authority unavailable"):
        scoped_run()
    assert discovery(store, guard, session=None, handler=lambda _: pytest.fail("no GET"))["reason"] == "shared_quota_held"
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("no GET"))) as client:
        runner = HeadcountLabsDiscovery(client, store, api_key=KEY, enabled=True, delay_seconds=0)
        from job_scout.headcountlabs import HeadcountLabsStopError

        with pytest.raises(HeadcountLabsStopError, match="trusted run authority unavailable"):
            runner._preflight_usage(NOW)


def test_bootstrap_unknown_requires_explicit_authority_and_blocks_count(fixture):
    _, guard, _ = fixture
    run = RunScope(scheduled_scope_id(NOW.replace(minute=43)), 1, 40)
    with pytest.raises(ValueError, match="bootstrap authority missing"):
        SharedIndexSession(guard, TrustedRunEvidence(run, NOW.replace(minute=43), hashlib.sha256(KEY.encode()).hexdigest(), None),
                           authenticate_response=lambda *_: None)
    pending = session(guard, proof=lambda *_: None, unknown=True)
    assert pending.reserve("/v1/jobs/count", {}) is None
    receipt = pending.reserve("/v1/usage/analytics", {})
    assert receipt and receipt.bootstrap
    # The bootstrap bit is immutable, including a valid token with wrong bit.
    assert not guard.settle(replace(receipt, bootstrap=False), actual_records=0, floor=floor())
    assert guard.diagnostics()["pending_attempts"] == 1
    assert guard.reserve(run, ordinal=1, source="headcountlabs", max_records=1,
                         floor=floor(), require_bootstrapped=True) is None


def test_same_slot_uuid_cannot_multiply_runs(fixture):
    _, guard, _ = fixture
    with pytest.raises(ValueError, match="original slot invalid"):
        session(guard, proof=lambda *_: None, scope=RunScope(f"{NOW.date()}:{uuid4()}", 1, 40))
    first = session(guard, proof=lambda *_: None, unknown=True)
    receipt = first.reserve("/v1/usage/analytics", {})
    assert receipt and guard.settle(receipt, actual_records=0, floor=floor())
    assert session(guard, proof=lambda *_: None, unknown=True).reserve("/v1/usage/analytics", {}) is None


def test_exact_response_query_and_permit_binding(fixture):
    _, guard, _ = fixture
    opened = session(guard, proof=lambda *_: VerifiedUsageResponse(floor(), 0), unknown=True)
    receipt = opened.reserve("/v1/usage/analytics", {"from": "exact"})
    assert receipt
    raw = {"data": [{"returned_records": 100}]}
    mismatch = httpx.Response(200, json=raw, request=httpx.Request("GET", "https://api.headcountlabs.com/v1/usage/analytics?from=wrong", headers={"Authorization": f"Bearer {KEY}"}))
    exact = httpx.Response(200, json=raw, request=httpx.Request("GET", "https://api.headcountlabs.com/v1/usage/analytics?from=exact", headers={"Authorization": f"Bearer {KEY}"}))
    assert not opened.settle(receipt, mismatch, "/v1/usage/analytics")
    assert not opened.settle(replace(receipt, token=str(uuid4())), exact, "/v1/usage/analytics")
    assert guard.diagnostics()["pending_attempts"] == 1
    # Neither a wrong receipt nor a later matching reply may replace the
    # first unusable observation. Preserve the pending bootstrap.
    assert not opened.settle(receipt, exact, "/v1/usage/analytics")
    assert guard.diagnostics()["pending_attempts"] == 1
    assert opened.reserve("/v1/jobs/count", {}) is None


def test_http_429_preserves_cooldown_and_bootstrap_charge(fixture):
    store, guard, _ = fixture
    report = discovery(store, guard, session=session(guard, proof=lambda *_: None, unknown=True), handler=lambda _: httpx.Response(
        429, json={"error": {"code": "rate_limited", "limit_scope": "day"}}, headers={"Retry-After": "60"},
    ))
    assert report["reason"] == "rate_limited" and report["requests_sent"] == 1
    assert guard.diagnostics()["pending_attempts"] == 1
    assert discovery(store, guard, session=session(guard, proof=lambda *_: None, unknown=True),
                     handler=lambda _: pytest.fail("cooldown no GET"))["status"] == "cooldown"


def test_actual_trusted_overreturn_is_reported_and_halts(fixture):
    store, guard, _ = fixture
    def handler(request):
        path = request.url.path
        return httpx.Response(200, json={"data": [{"returned_records": 100}]} if path == "/v1/usage/analytics"
                              else {"count": 1} if path == "/v1/jobs/count" else {"data": []})

    def proof(response, _):
        return VerifiedUsageResponse(floor(), 2 if response.request.url.path == "/v1/jobs" else 0)

    report = discovery(store, guard, session=session(guard, proof=proof, unknown=True), handler=handler)
    assert report["records_consumed"] == 2 and report["requests_sent"] == 3
    assert guard.diagnostics()["halted"] and guard.diagnostics()["hcl_confirmed"] == 2


def test_non_mock_client_rejected_before_any_reservation(fixture):
    store, guard, _ = fixture
    with httpx.Client(trust_env=False) as client, pytest.raises(ValueError, match="authority missing or mismatched"):
        HeadcountLabsDiscovery(client, store, api_key=KEY, enabled=True, max_records_per_run=1,
                                   shared_index_session=session(guard, proof=lambda *_: None, unknown=True))
    assert guard.diagnostics()["pending_attempts"] == 0


@pytest.mark.parametrize("corrupt", ["missing", "false_ready"])
def test_marker_corruption_never_reopens_current_day(fixture, corrupt):
    store, guard, clock = fixture
    original = session(guard, proof=lambda *_: None, unknown=True)
    assert original.reserve("/v1/usage/analytics", {})
    with store.repository.connect() as c:
        where = " WHERE discovery_source=? AND query_id='__bootstrap__'"
        if corrupt == "missing":
            c.execute("DELETE FROM source_discovery_cursors" + where, (SHARED_INDEX_QUOTA_SOURCE,))
        else:
            row = c.execute("SELECT crawl_id FROM source_discovery_cursors" + where, (SHARED_INDEX_QUOTA_SOURCE,)).fetchone()
            marker = json.loads(row["crawl_id"])
            marker["ready"] = True
            c.execute("UPDATE source_discovery_cursors SET crawl_id=?" + where, (json.dumps(marker), SHARED_INDEX_QUOTA_SOURCE))
    clock[0] += timedelta(hours=8)
    with pytest.raises(ValueError, match="bootstrap (marker missing|owner inconsistent)"):
        session(guard, proof=lambda *_: None, at=clock[0], unknown=True).reserve("/v1/usage/analytics", {})
    assert guard.diagnostics()["pending_attempts"] == 1


def test_zero_record_endpoint_confirmed_overrun_report(fixture):
    store, guard, _ = fixture
    report = discovery(store, guard, session=session(guard, proof=lambda *_: VerifiedUsageResponse(floor(), 1), unknown=True),
                       handler=lambda _: httpx.Response(200, json={"data": [{"returned_records": 100}]}))
    assert report["records_consumed"] == 1 and report["requests_sent"] == 1
    assert guard.diagnostics()["halted"] and guard.diagnostics()["hcl_confirmed"] == 1


@pytest.mark.parametrize("scenario", ["wrong_query", "wrong_receipt", "wrong_status", "unknown_proof"])
def test_first_bad_record_observation_retains_maximum(fixture, scenario):
    _, guard, _ = fixture
    def proof(response, _permit):
        if response.request.url.path == "/v1/usage/analytics":
            return VerifiedUsageResponse(floor(), 0)
        if scenario == "unknown_proof":
            return None
        return VerifiedUsageResponse(floor(), 1)
    opened = session(guard, proof=proof, unknown=True)
    bootstrap = opened.reserve("/v1/usage/analytics", {})
    auth = {"Authorization": f"Bearer {KEY}"}
    initial = httpx.Response(200, json={"data":[{"returned_records":100}]},
        request=httpx.Request("GET", "https://api.headcountlabs.com/v1/usage/analytics", headers=auth))
    assert bootstrap and opened.settle(bootstrap, initial, "/v1/usage/analytics")
    receipt = opened.reserve("/v1/jobs", {"limit":1})
    assert receipt
    exact = httpx.Response(200, json={"data":[{}]}, request=httpx.Request("GET",
        "https://api.headcountlabs.com/v1/jobs?limit=1",headers=auth))
    bad = httpx.Response(429 if scenario == "wrong_status" else 200, json={"data":[{}]},
        request=httpx.Request("GET", "https://api.headcountlabs.com/v1/jobs?limit=" +
            ("2" if scenario == "wrong_query" else "1"), headers=auth))
    assert not opened.settle(replace(receipt,token=str(uuid4())) if scenario == "wrong_receipt" else receipt,
                             bad, "/v1/jobs")
    assert not opened.settle(receipt,exact,"/v1/jobs")
    state=guard.diagnostics()
    assert state["hcl_pending"]==1 and state["hcl_confirmed"]==0 and state["pending_attempts"]==1
    assert opened._inflight is None
    assert opened.reserve("/v1/jobs", {"limit":1}) is None


@pytest.mark.parametrize("scenario", ["lost", "http429", "http403", "json", "shape"])
def test_guarded_discovery_consumes_unknown_record_reply(fixture, scenario):
    store,guard,_=fixture
    def proof(response, _permit):
        return VerifiedUsageResponse(floor(), int(response.request.url.path=="/v1/jobs"))
    opened=session(guard,proof=proof,unknown=True)
    saved=[]
    def handler(request):
        if request.url.path=="/v1/usage/analytics":
            return httpx.Response(200,json={"data":[{"returned_records":100}]})
        if request.url.path=="/v1/jobs/count":
            return httpx.Response(200,json={"count":1})
        assert request.url.path=="/v1/jobs"
        saved.append((opened._inflight[0],request))
        if scenario=="lost":
            raise httpx.ReadTimeout("synthetic",request=request)
        if scenario=="http429":
            return httpx.Response(429,headers={"Retry-After":"60"},json={"error":{"code":"rate_limited"}})
        if scenario=="http403":
            return httpx.Response(403,json={"error":{"code":"insufficient_scope"}})
        if scenario=="json":
            return httpx.Response(200,content=b"not-json")
        return httpx.Response(200,json=[])
    report=discovery(store,guard,session=opened,handler=handler)
    assert len(saved)==1 and report["requests_sent"]==3
    assert opened._inflight is None
    permit,request=saved[0]
    corrected=httpx.Response(200,json={"data":[{}]},request=request)
    assert not opened.settle(permit,corrected,"/v1/jobs")
    state=guard.diagnostics()
    assert state["hcl_pending"]==1 and state["hcl_confirmed"]==0 and state["pending_attempts"]==1


def test_exact_first_observation_settles_once_and_keeps_normal_session_progress(fixture):
    _, guard, _ = fixture
    opened = session(guard,proof=lambda *_: VerifiedUsageResponse(floor(),0),unknown=True)
    permit = opened.reserve("/v1/usage/analytics",{})
    exact = httpx.Response(200,json={"data":[{"returned_records":100}]},request=httpx.Request(
        "GET","https://api.headcountlabs.com/v1/usage/analytics",headers={"Authorization":f"Bearer {KEY}"}))
    assert permit and opened.settle(permit,exact,"/v1/usage/analytics")
    assert not opened.settle(permit,exact,"/v1/usage/analytics")
    assert guard.diagnostics()["pending_attempts"]==0
    assert opened.reserve("/v1/jobs/count",{}) is not None
