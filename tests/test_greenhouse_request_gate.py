from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx
import pytest

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.domain.models import SourceTarget
from job_scout.greenhouse_request import (
    CommittedClaim,
    GreenhouseAttemptDenied,
    Permit,
    Scope,
    greenhouse_attempt_permit,
    scoped_attempt_gate,
)
from job_scout.source_discovery import SourceAdmissionProbe
from validation.target_universe_health_v1.run import HealthProbe

BOARD = "Synthetic-Protection"
API = "https://boards-api.greenhouse.io/v1/boards"
URL = f"{API}/{BOARD}/jobs"
NOW = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
TOKEN = b"test-only opaque permit"
PIN = "a" * 64


def target():
    return {
        "source": "greenhouse",
        "coordinates": {"board": BOARD},
        "target_identity": f"greenhouse:{BOARD}",
        "historical_occurrence_count": 1,
    }


def scope():
    return Scope(
        BOARD, PIN, "fake-slot", "fake-generation", NOW + timedelta(minutes=1),
        NOW - timedelta(seconds=1), NOW + timedelta(minutes=2), sha256(TOKEN).hexdigest(),
    )


def permit():
    return Permit(BOARD, PIN, "fake-slot", "fake-generation", TOKEN)


def ordinary_client(calls):
    def return_empty(request):
        calls.append(request)
        return httpx.Response(200, json={"jobs": []})

    return httpx.Client(
        transport=httpx.MockTransport(return_empty),
        headers={"User-Agent": "synthetic-fixed-client"},
        trust_env=False,
    )


class Rehearsal:
    def __init__(self, status=200, claim_result="success"):
        self.status = status
        self.claim_result = claim_result
        self.now = NOW
        self.events = []

    def claim(self, expected, supplied):
        assert expected.board == supplied.board == BOARD
        self.events.append("claim")
        if self.claim_result == "absent":
            return None
        if self.claim_result == "error":
            raise RuntimeError("simulated sensitive adapter failure")
        if self.claim_result == "expired_during_claim":
            self.now = expected.original_expiry
        if self.claim_result == "wrong_receipt":
            return CommittedClaim(replace(expected, generation="stale"), "mock")
        return CommittedClaim(expected, "committed-mock-receipt")

    def physical(self, request):
        assert self.events == ["claim"]
        assert str(request.url) == URL + "?content=false"
        self.events.append("mock-egress")
        return httpx.Response(self.status, json={"jobs": [{"id": 1}]})

    def install(self):
        return scoped_attempt_gate(
            [scope()], clock=lambda: self.now, claim=self.claim,
            single_hop_transport=httpx.MockTransport(self.physical),
        )


def test_off_native_alt_and_inventory_requests_preserve_http_bytes():
    captured = []
    with ordinary_client(captured) as client:
        expected = [
            client.build_request("GET", URL, params={"content": "false"}),
            client.build_request("GET", URL, params={"content": "false"}),
            client.build_request("GET", URL, params={"content": "true"}),
            client.build_request("GET", f"{URL}/42"),
        ]
        assert SourceAdmissionProbe(client, delay_seconds=0).probe(target())["classification"] == "valid_empty"
        assert HealthProbe(client, delay=0).probe(target())["classification"] == "valid_empty"
        collector = GreenhouseCollector(client)
        assert collector.collect(SourceTarget(source="greenhouse", board_id=BOARD, company="Synthetic")).jobs == []
        collector._get(f"{URL}/42")
    def wire(req):
        return req.method, req.url.raw_path, req.headers.raw, req.content
    assert [wire(x) for x in captured] == [wire(x) for x in expected]


def test_configured_native_alt_collector_and_direct_helpers_cannot_fall_through():
    captured = []
    harness = Rehearsal()
    with ordinary_client(captured) as client, harness.install():
        native = SourceAdmissionProbe(client, delay_seconds=0)
        alternate = HealthProbe(client, delay=0)
        collector = GreenhouseCollector(client)
        for action in (
            lambda: native.probe(target()),
            lambda: alternate.probe(target()),
            lambda: native._request("GET", URL, params={"content": "false"}),
            lambda: alternate._request("GET", URL, params={"content": "false"}),
            lambda: collector.collect(SourceTarget(source="greenhouse", board_id=BOARD, company="Synthetic")),
            lambda: collector._get(f"{URL}/1"),
        ):
            with pytest.raises(GreenhouseAttemptDenied):
                action()
        # The gate, unlike its per-call permit, applies to other worker threads.
        with (
            greenhouse_attempt_permit(permit()),
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(GreenhouseAttemptDenied),
        ):
            pool.submit(native.probe, target()).result()
        unrelated = "https://boards-api.greenhouse.io/v1/boards/Synthetic-Unrelated/jobs"
        assert native._request("GET", unrelated, params={"content": "false"})[1] == 1
        assert alternate._request("GET", "https://api.ashbyhq.com/posting-api/job-board/Synthetic")[1] == 1
    assert len(captured) == 2 and harness.events == []


@pytest.mark.parametrize("spelling", [
    f"{API}/{BOARD.lower()}/jobs",
    f"{API}/%53ynthetic-Protection/jobs",
    f"{API}/%2553ynthetic-Protection/jobs",
    f"https://boards-api.eu.greenhouse.io/v1/boards/{BOARD}/jobs",
    f"https://boards-api.greenhouse.io:443/v1/boards/{BOARD}/jobs",
    f"https://boards-api.greenhouse.io./v1/boards/{BOARD}/jobs",
    f"https://elsewhere@boards-api.greenhouse.io/v1/boards/{BOARD}/jobs",
    f"https://job-boards.greenhouse.io/{BOARD}/jobs/1",
    f"{URL}/42",
    f"{URL}?content=false",
])
def test_protected_alias_detail_or_ambiguous_route_cannot_use_health_permit(spelling):
    calls = []
    harness = Rehearsal()
    with (
        ordinary_client(calls) as client, harness.install(), greenhouse_attempt_permit(permit()),
        pytest.raises(GreenhouseAttemptDenied),
    ):
        SourceAdmissionProbe(client, delay_seconds=0)._request("GET", spelling, params={"content": "false"})
    assert calls == harness.events == []


@pytest.mark.parametrize("name", ["board", "manifest_sha256", "slot_id", "generation", "token"])
def test_wrong_proof_denies_before_claim_or_http(name):
    calls = []
    harness = Rehearsal()
    wrong = replace(permit(), **{name: b"wrong" if name == "token" else "wrong"})
    with (
        ordinary_client(calls) as client, harness.install(), greenhouse_attempt_permit(wrong),
        pytest.raises(GreenhouseAttemptDenied),
    ):
        SourceAdmissionProbe(client, delay_seconds=0).probe(target())
    assert calls == harness.events == []


@pytest.mark.parametrize("kind", ["absent", "error", "wrong_receipt", "expired_during_claim"])
def test_uncommitted_untrusted_or_late_claim_never_transmits(kind):
    calls = []
    harness = Rehearsal(claim_result=kind)
    with ordinary_client(calls) as client, harness.install(), greenhouse_attempt_permit(permit()):
        native = SourceAdmissionProbe(client, delay_seconds=0)
        with pytest.raises(GreenhouseAttemptDenied) as error:
            native.probe(target())
        assert "sensitive" not in str(error.value)
        with pytest.raises(GreenhouseAttemptDenied):
            native.probe(target())
    assert calls == [] and harness.events == ["claim"]


def test_valid_native_permit_uses_committed_mock_once_no_fallback_on_throttle():
    calls = []
    harness = Rehearsal(status=429)
    with ordinary_client(calls) as client, harness.install(), greenhouse_attempt_permit(permit()):
        native = SourceAdmissionProbe(client, delay_seconds=0)
        with pytest.raises(GreenhouseAttemptDenied):
            native.probe(target())
    assert harness.events == ["claim", "mock-egress"] and calls == []


def test_valid_alternate_permit_can_probe_but_cannot_replay_through_native():
    calls = []
    harness = Rehearsal()
    with ordinary_client(calls) as client, harness.install(), greenhouse_attempt_permit(permit()):
        assert HealthProbe(client, delay=0).probe(target())["classification"] == "active"
        with pytest.raises(GreenhouseAttemptDenied):
            SourceAdmissionProbe(client, delay_seconds=0).probe(target())
    assert harness.events == ["claim", "mock-egress"] and calls == []


def test_exact_original_expiry_denies_before_claim_even_inside_slot():
    calls = []
    harness = Rehearsal()
    harness.now = scope().original_expiry
    with (
        ordinary_client(calls) as client, harness.install(), greenhouse_attempt_permit(permit()),
        pytest.raises(GreenhouseAttemptDenied),
    ):
        SourceAdmissionProbe(client, delay_seconds=0).probe(target())
    assert calls == harness.events == []


def test_inventory_cannot_borrow_valid_health_permit_or_consume_it():
    captured = []
    harness = Rehearsal()
    with ordinary_client(captured) as client, harness.install(), greenhouse_attempt_permit(permit()):
        collector = GreenhouseCollector(client)
        with pytest.raises(GreenhouseAttemptDenied):
            collector.collect(SourceTarget(source="greenhouse", board_id=BOARD, company="Synthetic"))
        with pytest.raises(GreenhouseAttemptDenied):
            collector._get(f"{URL}/17")
        assert harness.events == []
        assert SourceAdmissionProbe(client, delay_seconds=0).probe(target())["classification"] == "active"
    assert captured == [] and harness.events == ["claim", "mock-egress"]


def test_fresh_process_scope_must_still_get_a_durable_claim_and_unconfigure_cleanly():
    calls = []
    harness = Rehearsal()
    with ordinary_client(calls) as client:
        with harness.install(), greenhouse_attempt_permit(permit()):
            assert SourceAdmissionProbe(client, delay_seconds=0).probe(target())["classification"] == "active"
        # A new local gate has no memory. The durable backend, independently of
        # that gate, must refuse to reissue the receipt for the original permit.
        harness.claim_result = "absent"
        with harness.install(), greenhouse_attempt_permit(permit()), pytest.raises(GreenhouseAttemptDenied):
            HealthProbe(client, delay=0).probe(target())
        assert calls == [] and harness.events == ["claim", "mock-egress", "claim"]
        assert SourceAdmissionProbe(client, delay_seconds=0).probe(target())["classification"] == "valid_empty"
        assert len(calls) == 1


def test_committed_transport_error_becomes_burned_local_hold_without_retry(monkeypatch):
    calls = []
    harness = Rehearsal()

    def lost_response(request):
        assert harness.events == ["claim"]
        harness.events.append("mock-egress")
        raise httpx.ConnectError("simulated failure", request=request)

    monkeypatch.setattr(harness, "physical", lost_response)
    with (
        ordinary_client(calls) as client, harness.install(), greenhouse_attempt_permit(permit()),
        pytest.raises(GreenhouseAttemptDenied) as held,
    ):
        SourceAdmissionProbe(client, delay_seconds=0).probe(target())
    assert held.value.phase.value == "claim_burned_or_unknown"
    assert harness.events == ["claim", "mock-egress"] and calls == []
