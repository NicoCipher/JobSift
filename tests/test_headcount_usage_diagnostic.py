"""Exclusive, enum-only usage diagnostic proof; all actual sockets forbidden."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from textwrap import dedent

import httpx
import pytest
from test_headcount_usage_authority import SENT, analytics, headers

from job_scout import headcount_usage_fields, headcountlabs
from validation import headcount_usage_diagnostic as diagnostic

KEY = "jc_live_private_fixture"
MARKER = "PRIVATE_BODY_OR_HEADER_NOT_FOR_OUTPUT"
RECEIVED = SENT + timedelta(seconds=2)


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def deny(*_a, **_k):
        raise AssertionError("no sockets permitted")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)


def response(body=None, hdr=None, status=200):
    content = json.dumps(analytics() if body is None else body).encode()
    supplied = headers() if hdr is None else hdr
    supplied = list(supplied.items()) if isinstance(supplied, dict) else list(supplied)
    return httpx.Response(status, headers=[("Content-Type", "application/json"), *supplied], stream=httpx.ByteStream(content))


def run(handler, *, clock=None, monotonic=lambda: 0):
    calls = []

    def observed(request):
        calls.append(request)
        return handler(request)

    ticks = iter([SENT, RECEIVED])
    result = diagnostic.diagnose(KEY, transport=httpx.MockTransport(observed), clock=clock or (lambda: next(ticks)), monotonic=monotonic)
    return result, calls


def test_exact_one_get_and_category_only_success():
    data = analytics()
    data["private"] = MARKER
    hdr = headers()
    hdr["X-Request-ID"] = MARKER
    result, calls = run(lambda _: response(data, hdr))
    assert len(calls) == 1
    req = calls[0]
    assert req.method == "GET" and req.url == httpx.URL(diagnostic.URL, params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-26T00:00:00Z"})
    assert req.headers["Authorization"] == f"Bearer {KEY}"
    assert req.headers["Accept-Encoding"] == "identity" and req.headers["Cache-Control"] == "no-cache, no-store"
    assert result == {"result": "verified_response_shape", "request": "attempted", "transport": "verified",
                      "daily_quota": "verified", "monthly_quota": "verified", "analytics_period": "verified",
                      "control_charge": "explicit_zero"}
    out = json.dumps(result)
    assert MARKER not in out and KEY not in out and "100000" not in out and "2026" not in out


def test_documented_zero_missing_charge_and_positive_overrun():
    result, calls = run(lambda _: response(hdr=headers(charged=None)))
    assert len(calls) == 1 and result["control_charge"] == "documented_zero" and result["result"] == "verified_response_shape"
    result, calls = run(lambda _: response(hdr=headers(charged=1)))
    assert len(calls) == 1 and result["control_charge"] == "observed_overrun" and result["result"] == "held"
    hdr = headers()
    hdr.pop("X-Data-Requests-Used")
    result, calls = run(lambda _: response(hdr=hdr))
    assert len(calls) == 1 and result["daily_quota"] == "missing" and result["control_charge"] == "held"


@pytest.mark.parametrize("kind", ["bad_day", "duplicate", "missing_reset", "invalid_reset", "bad_analytics", "pending", "bad_charge", "bad_age", "bad_date"])
def test_missing_or_contradictory_evidence_never_retries(kind):
    hdr, body = headers(), analytics()
    if kind == "bad_day":
        hdr["X-Data-Requests-Window"] = "minute"
    elif kind == "duplicate":
        hdr = list(hdr.items()) + [("X-Data-Requests-Used", "10")]
    elif kind == "missing_reset":
        hdr.pop("X-Data-Records-Reset")
    elif kind == "invalid_reset":
        hdr["X-Data-Records-Reset"] = "1798761600"
    elif kind == "bad_analytics":
        body["data"][0]["charged_requests"] = 900
    elif kind == "pending":
        body["data"][0]["pending_requests"] = 1
    elif kind == "bad_charge":
        hdr["X-Data-Records-Charged"] = "0,0"
    elif kind == "bad_age":
        hdr["Age"] = "1"
    else:
        hdr["Date"] = "Thu, 24 Dec 2026 23:59:59 GMT"
    result, calls = run(lambda _: response(body, hdr))
    assert len(calls) == 1 and result["result"] == "held"


def test_redirect_error_oversize_encoding_and_clock_crossing_hold():
    cases = [
        lambda _: httpx.Response(302, headers={"Location": "https://different.example/private"}),
        lambda _: response(status=429, body={"error": MARKER}),
        lambda _: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(headcount_usage_fields.ANALYTICS_BODY_CAP + 1)}, stream=httpx.ByteStream(b"x")),
        lambda _: httpx.Response(200, headers={"Content-Type": "application/json"}, stream=httpx.ByteStream(b"x" * (headcount_usage_fields.ANALYTICS_BODY_CAP + 1))),
        lambda _: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"bad")),
    ]
    for case in cases:
        result, calls = run(case)
        assert len(calls) == 1 and result["result"] == "held" and MARKER not in json.dumps(result)
    ticks = iter([SENT, SENT + timedelta(days=1)])
    result, calls = run(lambda _: response(), clock=lambda: next(ticks))
    assert len(calls) == 1 and result["transport"] == "held"


def test_uncertain_transport_and_deadline_no_retry_redacted():
    def failed(request):
        raise httpx.ReadTimeout(MARKER + KEY, request=request)

    result, calls = run(failed)
    assert len(calls) == 1 and result["request"] == "attempted" and result["transport"] == "held"
    assert KEY not in json.dumps(result) and MARKER not in json.dumps(result)
    ticks = iter([0, 0, 11])
    result, calls = run(lambda _: response(), monotonic=lambda: next(ticks))
    assert len(calls) == 1 and result["transport"] == "held"


def test_no_hosted_scope_no_transport_and_no_key_leak(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: pytest.fail("real HTTP forbidden"))
    assert diagnostic.diagnose(KEY)["request"] == "not_attempted"
    assert diagnostic.diagnose("${SECRET}")["request"] == "not_attempted"
    assert diagnostic.diagnose("YOUR_API_KEY")["request"] == "not_attempted"
    assert diagnostic.diagnose(KEY, transport=object())["request"] == "not_attempted"
    # In CLI, no input flags/values, unexpected exception cannot escape.
    monkeypatch.setattr(sys, "argv", ["diagnostic"])
    monkeypatch.setattr(diagnostic, "_hosted_scope", lambda: True)
    monkeypatch.setattr(diagnostic, "diagnose", lambda *_: (_ for _ in ()).throw(RuntimeError(KEY+MARKER)))
    assert diagnostic.main() == 2
    out = capsys.readouterr()
    assert not out.err and KEY not in out.out and MARKER not in out.out
    assert json.loads(out.out)["result"] == "held"


def test_pure_fields_canonical_caps_and_window_match_existing_runtime():
    assert headcount_usage_fields.DAILY_REQUEST_CAP == headcountlabs.DAILY_REQUEST_CAP
    assert headcount_usage_fields.FREE_TIER_RECORD_ALLOWANCE == headcountlabs.FREE_TIER_RECORD_ALLOWANCE
    for now in (SENT, datetime(2026, 12, 31, 23, 59, tzinfo=UTC), datetime(2027, 1, 1, 0, 0, tzinfo=UTC), datetime(2028, 2, 29, 12, 0, tzinfo=UTC)):
        assert headcount_usage_fields.usage_window(now) == headcountlabs._utc_usage_window(now)


WORKFLOW = Path(".github/workflows/review-source-search.yml")


def test_workflow_usage_only_excludes_all_existing_external_steps_and_no_scope_change():
    text = WORKFLOW.read_text()
    assert "headcountlabs_usage_diagnostic:" in text and "default: false" in text.split("headcountlabs_usage_diagnostic:", 1)[1].split("headcountlabs_check:", 1)[0]
    assert text.count("inputs.headcountlabs_usage_diagnostic != true") == 5
    review, journal_jobs = text.split("\n  first_journal_preflight:", 1)
    assert "contents: read" in review and "actions: read" not in review and "schedule:" not in text
    assert "inputs.headcount_journal_first != true" in review
    preflight, protected = journal_jobs.split("\n  first_journal_source:", 1)
    assert "inputs.headcount_journal_first == true" in preflight and "secrets." not in preflight
    assert "needs.first_journal_preflight.result == 'success'" in protected
    assert "environment: jobsift-index-journal-genesis-dec27" in protected
    assert "contents: read" in protected and "actions: read" in protected
    assert "actions: write" not in protected and "contents: write" not in protected
    assert "NEON" not in protected and "GOOGLE_SERVICE" not in protected
    assert protected.index("Verify exact approved run pin before loading secrets") < protected.index("secrets.")
    first = text.split("- name: Validate exclusive usage diagnostic", 1)[1].split("- name: Inspect Headcount usage response categories", 1)[0]
    assert "secrets." not in first
    step = text.split("- name: Inspect Headcount usage response categories", 1)[1].split("- name: Check Headcount Labs job-level", 1)[0]
    assert "inputs.headcountlabs_usage_diagnostic == true" in step and "secrets.HEADCOUNTLABS_API_KEY" in step
    assert "timeout --signal=TERM 20s python -m validation.headcount_usage_diagnostic" in step
    assert "NEON" not in step and "GOOGLE_SERVICE" not in step and "upload" not in step.lower()


@pytest.mark.parametrize("conflict", [{}, {"KNOWN_BOARD_REVIEW": "true"}, {"BOARD_URLS": "private"}, {"HEADCOUNT_CHECK": "true"},
    {"EUROPE_REHEARSAL": "DE"}, {"FORM_CHECK": "true"}, {"INDEX_CHECK": "true"}, {"SCOPES": "private"},
    {"KREATIVE_FOUR": "true"}, {"KREATIVE_IDENTITY": "true"}, {"GITHUB_REF": "refs/heads/other"}, {"GITHUB_RUN_ATTEMPT": "2"},
    {"GITHUB_EVENT_NAME": "schedule"}])
def test_workflow_exclusive_input_guard_no_network(conflict):
    text = WORKFLOW.read_text()
    step = text.split("- name: Validate exclusive usage diagnostic", 1)[1].split("- name: Inspect Headcount usage response categories", 1)[0]
    script = dedent(step.split("run: |", 1)[1])
    env = {**os.environ, "KNOWN_BOARD_REVIEW": "false", "BOARD_URLS": "", "HEADCOUNT_CHECK": "false", "EUROPE_REHEARSAL": "",
           "FORM_CHECK": "false", "INDEX_CHECK": "false", "SCOPES": "", "KREATIVE_FOUR": "false", "KREATIVE_IDENTITY": "false",
           "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": "workflow_dispatch", **conflict}
    result = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, check=False)
    assert result.returncode == (2 if conflict else 0)
    assert b"private" not in result.stderr


def test_wrong_or_ambiguous_media_never_verified():
    body = json.dumps(analytics()).encode()
    for media in (None, "text/plain", "text/html", "application/json, application/json"):
        hdr = headers()
        if media is not None:
            hdr["Content-Type"] = media
        result, calls = run(lambda _, hdr=hdr: httpx.Response(200, headers=hdr, stream=httpx.ByteStream(body)))
        assert len(calls) == 1 and result["transport"] == "held"
    hdr = [*headers().items(), ("Content-Type", "application/json"), ("content-type", "application/json")]
    assert run(lambda _: httpx.Response(200, headers=hdr, stream=httpx.ByteStream(body)))[0]["result"] == "held"


def test_positive_control_header_observed_even_if_floor_missing():
    hdr = headers(charged=1)
    hdr.pop("X-Data-Requests-Used")
    result, calls = run(lambda _: response(hdr=hdr))
    assert len(calls) == 1 and result["result"] == "held" and result["control_charge"] == "observed_overrun"


def test_exact_hosted_repository_workflow_binding_and_env_holds(monkeypatch):
    for name in (*diagnostic._PROXIES, *diagnostic._FORBIDDEN_ENV):
        monkeypatch.delenv(name, raising=False)
    env = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
           "GITHUB_RUN_ATTEMPT": "1", "USAGE_DIAGNOSTIC": "true", "GITHUB_REPOSITORY": "NicoCipher/JobSift",
           "GITHUB_REPOSITORY_ID": "1356268330", "GITHUB_REPOSITORY_OWNER": "NicoCipher", "GITHUB_WORKFLOW": "Review source search",
           "GITHUB_WORKFLOW_REF": "NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main",
           "GITHUB_SHA": "a"*40, "GITHUB_WORKFLOW_SHA": "a"*40}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert diagnostic._hosted_scope()
    for key, value in env.items():
        monkeypatch.setenv(key, "wrong")
        assert not diagnostic._hosted_scope()
        monkeypatch.setenv(key, value)
    for name in (*diagnostic._PROXIES, *diagnostic._FORBIDDEN_ENV):
        monkeypatch.setenv(name, "private")
        assert not diagnostic._hosted_scope()
        monkeypatch.delenv(name)


def test_stream_body_limit_stops_before_reading_rest():
    chunks = []

    class Streaming(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(20):
                chunks.append(True)
                yield b"x" * 8192

    result, calls = run(lambda _: httpx.Response(200, headers={"Content-Type": "application/json"}, stream=Streaming()))
    assert len(calls) == 1 and result["result"] == "held" and len(chunks) == 17
