"""Offline review envelope controls. No provider, repository or publisher."""
import hmac
import io
import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from job_scout import workable_canary_runner as runner
from validation.optional_workable_dispatch_v1 import review_envelope as envelope
from validation.optional_workable_dispatch_v1.dispatch import CoreScope, ReservedRoute

NOW = datetime(2026, 12, 14, 19, tzinfo=UTC)
SCOPE = CoreScope(5, "fixture-core", "a" * 64)
BOARD = "methods"
LIST = "/api/v1/widget/accounts/methods"
DETAIL = "/api/v2/accounts/methods/jobs/ABCD1234"


def forbidden(*args, **kwargs):
    pytest.fail("must not touch repository, fan-in or confirmation")


def sign(value):
    return hmac.digest(b"synthetic-only", value, "sha256")


class Reply:
    status = 200
    headers = ()

    def __init__(self, payload, offered=None):
        self.payload = io.BytesIO(payload)
        self.offered = offered
        self.read_bytes = 0
        self.closed = False

    def read(self, cap):
        chunk = (
            self.payload.read(cap) if self.offered is None
            else b" " * min(cap, self.offered - self.read_bytes)
        )
        self.read_bytes += len(chunk)
        return chunk


def run(monkeypatch, opener, *, limits=None, board=BOARD, signature=None):
    for action in ("persist_workable_canary", "create_repository", "collect_shard"):
        monkeypatch.setattr(runner, action, forbidden)
    route = ReservedRoute(
        SCOPE, BOARD, "b" * 40, NOW - timedelta(seconds=1), NOW + timedelta(seconds=50),
        purpose="review_only",
    )
    claims = []

    class Once:
        def claim_once(self):
            claims.append(BOARD)
            assert len(claims) == 1
            return runner.CommittedWorkableClaim(5, BOARD, UUID(int=1), NOW, "b" * 40)

        confirm = forbidden

    result = envelope.collect_review(
        approved_board=board, limits=limits or envelope.ReviewLimits(4096, 2048, 4096),
        expected=SCOPE, route=route, signature=signature if signature is not None else sign(route.signed_bytes()),
        authenticate=lambda body, provided: hmac.compare_digest(sign(body), provided),
        open_claimant=lambda _route: Once(), open_response=opener, now=lambda: NOW,
    )
    return result, claims


def test_signed_review_returns_only_aggregate_counts(monkeypatch):
    location = {"hidden": False, "country": "United States", "countryCode": "US"}
    responses = {
        LIST: Reply(json.dumps({"jobs": [{
            "shortcode": "ABCD1234", "title": "Backend Engineer", "created_at": "2026-12-13",
            "published_on": "2026-12-13", "employment_type": "full-time", "locations": [location],
        }]}).encode()),
        DETAIL: Reply(json.dumps({
            "shortcode": "ABCD1234", "title": "Backend Engineer", "state": "published",
            "isInternal": False, "workplace": "remote", "remote": True,
            "published": "2026-12-13T04:00:00+00:00", "locations": [location],
        }).encode()),
    }
    paths = []

    @contextmanager
    def open_response(request):
        assert request.method == "GET"
        assert request.url.host == "apply.workable.com"
        assert request.headers["accept-encoding"] == "identity"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        paths.append(request.url.path)
        response = responses[request.url.path]
        try:
            yield response
        finally:
            response.closed = True

    result, claims = run(monkeypatch, open_response)
    assert result == {"status": "reviewed", "board": BOARD, "raw_postings": 1, "known_publication": 1}
    assert claims == [BOARD] and paths == [LIST, DETAIL]
    assert all(response.closed for response in responses.values())


@pytest.mark.parametrize("barrier", ["body", "headers", "encoding", "request", "scope", "attestation", "redirect"])
def test_review_holds_or_marks_incomplete_without_retries(monkeypatch, barrier):
    response = Reply(b'{"jobs":[]}', offered=65536 if barrier == "body" else None)
    if barrier == "headers":
        response.headers = ((b"Content-Type", b"Z" * 4096),)
    if barrier == "encoding":
        response.headers = ((b"Content-Encoding", b"gzip"),)
    if barrier == "redirect":
        response.status = 302
        response.headers = ((b"Location", b"https://elsewhere.invalid"),)
    paths = []

    @contextmanager
    def open_response(request):
        paths.append(request.url.path)
        try:
            yield response
        finally:
            response.closed = True

    opts = {}
    if barrier == "request":
        opts["limits"] = envelope.ReviewLimits(1, 2048, 4096)
    if barrier == "scope":
        opts["board"] = "flosum"
    if barrier == "attestation":
        opts["signature"] = b"wrong"
    result, claims = run(monkeypatch, open_response, **opts)
    if barrier in {"scope", "attestation"}:
        assert result == {"status": "held_scope"}
        assert claims == []
    elif barrier == "redirect":
        assert result == {
            "status": "incomplete", "board": BOARD, "raw_postings": None, "known_publication": 0,
        }
    else:
        assert result == {"status": "held_transfer"}
    if barrier in {"request", "scope", "attestation"}:
        assert paths == []
    else:
        assert paths == [LIST] and response.closed
    if barrier == "body":
        assert response.read_bytes == 4097
    if barrier in {"headers", "encoding", "request", "scope", "attestation"}:
        assert response.read_bytes == 0


@pytest.mark.parametrize(("script", "expected"), [
    (("print('{\"status\":\"reviewed\",\"board\":\"methods\","
      "\"raw_postings\":1,\"known_publication\":1}')"), "reviewed"),
    ("print('{\"status\":\"held_scope\",\"status\":\"held_transfer\"}')", "held_receipt"),
    ("print('x'*1000)", "held_receipt"),
    ("import threading;print('!',flush=True);threading.Event().wait()", "held_deadline"),
])
def test_posix_supervisor_bounded_receipt_and_worker(monkeypatch, script, expected):
    pids = []
    original = envelope.subprocess.Popen

    def track(*args, **kwargs):
        proc = original(*args, **kwargs)
        pids.append(proc)
        return proc

    monkeypatch.setattr(envelope.subprocess, "Popen", track)
    result = envelope.supervise_review_worker(
        (sys.executable, "-I", "-S", "-c", script), approved_board=BOARD,
        max_receipt_bytes=128, deadline_seconds=0.5,
    )
    assert result["status"] == expected and len(pids) == 1
    assert pids[0].poll() is not None
    if expected == "held_deadline":
        assert pids[0].returncode == -envelope.signal.SIGKILL
    with pytest.raises(ChildProcessError):
        envelope.os.waitpid(pids[0].pid, envelope.os.WNOHANG)
