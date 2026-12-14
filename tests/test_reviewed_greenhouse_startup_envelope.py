"""Offline two-process fixture; it does not configure a live or legacy unit."""
import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx

from job_scout import source_discovery
from job_scout.greenhouse_request import (
    CommittedClaim,
    GreenhouseAttemptDenied,
    Permit,
    greenhouse_attempt_permit,
)
from validation.reviewed_greenhouse_startup_v1.envelope import (
    ExecutionIdentity,
    StartupHold,
    VerifiedStartupPin,
    require_startup_envelope,
)

NOW = datetime(2026, 12, 14, 21, tzinfo=UTC)
TOKEN = b"synthetic granted"
TOMBSTONE_TOKEN = b"synthetic tombstone never claim"
MANIFEST = "b" * 64
ROSTER = frozenset({("synthetic-current", "grant"), ("synthetic-retired", "tombstone")})


def stamp(delta):
    return (NOW + timedelta(seconds=delta)).isoformat()


def run_mode(mode):
    expected = ExecutionIdentity(
        sha256(Path(source_discovery.__file__).read_bytes()).hexdigest(),
        "job_scout.source_discovery:SourceAdmissionProbe.probe",
    )
    actual = expected
    envelope = {
        "schema": "private-greenhouse-startup-v1",
        "generation": 7,
        "runtime": expected.runtime_sha256,
        "entrypoint": expected.entrypoint,
        "from": stamp(-30),
        "until": stamp(90),
        "boards": [
            {
                "board": "Synthetic-Current", "state": "grant", "manifest": MANIFEST,
                "permit": sha256(TOKEN).hexdigest(), "slot": "fixture", "slot_generation": "g",
                "starts": stamp(-15), "ends": stamp(60), "original_expiry": stamp(160),
            },
            {"board": "Synthetic-Retired", "state": "tombstone"},
        ],
    }
    trusted_generation = 7
    if mode == "stale":
        envelope["generation"] = 6
    if mode in {"partial", "empty"}:
        del envelope["boards"][1 if mode == "partial" else 0:]
    if mode == "alias":
        envelope["boards"].append({"board": "SYNTHETIC-RETIRED", "state": "tombstone"})
    if mode == "expired":
        envelope["until"] = stamp(0)  # exact expiry boundary
    if mode == "runtime":
        actual = replace(expected, runtime_sha256="8"*64)
    if mode == "entrypoint":
        actual = replace(expected, entrypoint="different")
    raw = json.dumps(envelope, sort_keys=True).encode()
    pin = VerifiedStartupPin(sha256(raw).hexdigest(), trusted_generation, ROSTER, expected)
    if mode == "missing":
        raw = None
    if mode == "no-pin":
        pin = None
    if mode == "digest":
        raw += b" "
    if mode == "ambiguous":
        raw = b'{"generation":7,' + raw[1:]
        pin = replace(pin, envelope_sha256=sha256(raw).hexdigest())
    events = []

    def reply(request):
        board = request.url.path.split("/")[-2]
        events.append("mock:" + board)
        return httpx.Response(200, json={"jobs": [{"id": 1}]})

    def protected_transport():
        events.append("protected factory")
        return httpx.MockTransport(reply)

    def committed_claim(scope, _):
        events.append("claim:" + scope.board)
        return CommittedClaim(scope, "synthetic fixture commit")

    def probe(board):
        events.append("ordinary factory")
        with httpx.Client(transport=httpx.MockTransport(reply), trust_env=False) as mock:
            return source_discovery.SourceAdmissionProbe(mock, delay_seconds=0).probe({
                "source": "greenhouse", "coordinates": {"board": board},
            })

    if mode == "legacy":
        assert probe("Synthetic-Retired")["classification"] == "active"
        return events
    try:
        with require_startup_envelope(
            raw, verified_pin=pin, measured_execution=actual, clock=lambda: NOW,
            committed_claim=committed_claim, transport_factory=protected_transport,
        ):
            events.append("entrypoint")
            assert probe("Unrelated")["classification"] == "active"
            # This deliberately fabricates the deny-only sentinel permit; the
            # adapter still cannot submit it to the authorized claim function.
            tombstone = Permit("Synthetic-Retired", "a"*64, "deny-only", "deny-only", TOMBSTONE_TOKEN)
            with greenhouse_attempt_permit(tombstone):
                try:
                    probe("Synthetic-Retired")
                except GreenhouseAttemptDenied:
                    events.append("held tombstone")
                else:
                    raise AssertionError("tombstoned scope reached mock HTTP")
            grant = Permit("Synthetic-Current", MANIFEST, "fixture", "g", TOKEN)
            with greenhouse_attempt_permit(grant):
                assert probe("Synthetic-Current")["classification"] == "active"
    except StartupHold:
        assert events == []
        events.append("startup held")
    return events


def test_independent_opted_in_processes_and_unretired_legacy():
    variants = ("valid", "stale", "partial", "empty", "missing", "expired", "runtime",
                "entrypoint", "no-pin", "digest", "alias", "ambiguous", "legacy")
    results = {}
    def invoke(mode):
        return [sys.executable, __file__, mode]
    # Concurrent separate interpreters have no inherited in-memory gate.
    concurrent = {
        mode: subprocess.Popen(invoke(mode), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for mode in ("valid", "partial")
    }
    for mode, child in concurrent.items():
        out, err = child.communicate(timeout=15)
        assert child.returncode == 0, err
        results[mode] = json.loads(out)
    for mode in variants:
        if mode not in results:
            child = subprocess.run(invoke(mode), check=True, capture_output=True, text=True, timeout=15)
            results[mode] = json.loads(child.stdout)
    assert results["valid"] == [
        "protected factory", "entrypoint", "ordinary factory", "mock:Unrelated",
        "ordinary factory", "held tombstone", "ordinary factory",
        "claim:Synthetic-Current", "mock:Synthetic-Current",
    ]
    assert results["legacy"] == ["ordinary factory", "mock:Synthetic-Retired"]
    assert all(
        results[mode] == ["startup held"] for mode in variants if mode not in {"legacy", "valid"}
    )


if __name__ == "__main__":
    print(json.dumps(run_mode(sys.argv[1])))
