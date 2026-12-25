"""Synthetic actual FastAPI boundary + pinned SDK; memory transport, no HTTP telemetry."""

import hashlib
import json

import pytest

pytest.importorskip("fastapi")
sentry_sdk = pytest.importorskip("sentry_sdk")
from fastapi.testclient import TestClient
from sentry_sdk.transport import Transport
from test_service import BASE, ORIGIN, setup  # noqa: F401

from job_scout.service import sentry_errors
from job_scout.service.app import create_app
from job_scout.service.errors import ServiceError

# Syntactically valid, entirely synthetic public DSN; never used with live transport.
DSN = "https://" + "a" * 32 + "@o123.ingest.de.sentry.io/456"
HASH = hashlib.sha256(DSN.encode()).hexdigest()


class MemoryTransport(Transport):
    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)


def _approved(monkeypatch):
    monkeypatch.setenv("JOBSIFT_SENTRY_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_SENTRY_DSN", DSN)
    monkeypatch.setenv("JOBSIFT_SENTRY_APPROVED_DSN_SHA256", HASH)


def _fail(*_args):
    raise RuntimeError("PRIVATE-EXCEPTION https://fixture.invalid/job?secret=PRIVATE-URL")


@pytest.mark.parametrize(
    "changes",
    [
        {"JOBSIFT_SENTRY_ENABLED": None},
        {"JOBSIFT_SENTRY_ENABLED": "false"},
        {"JOBSIFT_SENTRY_ENABLED": "True"},
        {"JOBSIFT_SENTRY_DSN": None},
        {"JOBSIFT_SENTRY_APPROVED_DSN_SHA256": None},
        {"JOBSIFT_SENTRY_APPROVED_DSN_SHA256": "0" * 64},
        {"JOBSIFT_SENTRY_DSN": "http://" + DSN.removeprefix("https://")},
        {"JOBSIFT_SENTRY_DSN": DSN.replace(".de.sentry.io", ".sentry.io")},
        {"JOBSIFT_SENTRY_DSN": DSN + "?private=canary"},
        {"JOBSIFT_SENTRY_DSN": DSN.replace("@", ":fake-secret@")},
        {"SENTRY_PRINT_ENVELOPES": "true"},
    ],
)
def test_disabled_or_unapproved_never_constructs_sdk(setup, monkeypatch, changes):  # noqa: F811
    _approved(monkeypatch)
    for key, value in changes.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
            if key == "JOBSIFT_SENTRY_DSN":
                # A matching hash cannot authorize an unsafe endpoint.
                monkeypatch.setenv(
                    "JOBSIFT_SENTRY_APPROVED_DSN_SHA256", hashlib.sha256(value.encode()).hexdigest()
                )
    monkeypatch.setenv("SENTRY_DSN", DSN)
    monkeypatch.setattr(
        sentry_errors, "_make_client", lambda *_: pytest.fail("unexpected SDK construction")
    )
    app = create_app(setup[1])
    monkeypatch.setattr(app.state.catalog, "authorize", _fail)
    response = TestClient(app, base_url=ORIGIN).get(BASE)
    assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "PRIVATE-" not in response.text


def test_actual_boundary_captures_one_sanitized_sdk_error_and_preserves_auth(setup, monkeypatch):  # noqa: F811
    _approved(monkeypatch)
    memory = MemoryTransport()
    made = []
    original = sentry_errors._make_client
    global_scope = sentry_sdk.get_global_scope()
    global_client = global_scope.client
    assert not sentry_sdk.get_client().is_active()

    def fake_client(dsn):
        assert dsn == DSN
        client = original(dsn, transport=memory)
        made.append(client)
        assert client.integrations == {} and client.monitor is None
        assert (
            not client.options["default_integrations"]
            and not client.options["auto_enabling_integrations"]
        )
        assert (
            client.options["traces_sample_rate"] == 0
            and client.options["profile_session_sample_rate"] == 0
        )
        assert (
            not client.options["send_client_reports"]
            and not client.options["auto_session_tracking"]
        )
        assert not client.spotlight
        assert not client.options["debug"]
        assert client.options["http_proxy"] == client.options["https_proxy"] == ""
        return client

    monkeypatch.setattr(sentry_errors, "_make_client", fake_client)
    app = create_app(setup[1])
    api = TestClient(app, base_url=ORIGIN)
    assert api.get("/healthz").status_code == 200
    assert api.get(BASE, headers={"Origin": "https://fixture.invalid"}).status_code == 403
    assert api.get("/api/v1/clients/hidden").status_code == 404
    assert not memory.envelopes and not made
    monkeypatch.setattr(app.state.catalog, "authorize", _fail)
    response = api.request(
        "GET",
        BASE + "?secret=PRIVATE-QUERY",
        headers={"X-Private": "PRIVATE-HEADER"},
        json={"PRIVATE-BODY": "PRIVATE-TOKEN"},
    )
    assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"] == response.json()["error"]["request_id"]
    assert app.state.admission.active == 0
    assert len(made) == len(memory.envelopes) == 1
    assert (
        len(memory.envelopes[0].items) == 1
        and memory.envelopes[0].items[0].headers["type"] == "event"
    )
    event = memory.envelopes[0].get_event()
    assert set(event) == {"event_id", "level", "platform", "exception"}
    assert event["level"] == "error" and event["platform"] == "python"
    value = event["exception"]["values"][0]
    assert value["type"] == "JobSiftBackendError" and value["value"] == "unexpected_backend_error"
    assert value["mechanism"] == {"type": "generic", "handled": True}
    frames = value["stacktrace"]["frames"]
    assert frames and any(frame["filename"] == "job_scout/service/app.py" for frame in frames)
    assert all(set(frame) == {"filename", "lineno", "in_app"} for frame in frames)
    combined = json.dumps(event) + response.text
    assert (
        "PRIVATE-" not in combined
        and "fixture.invalid" not in combined
        and "workspace" not in combined
    )
    assert global_scope.client is global_client and not sentry_sdk.get_client().is_active()
    assert made[0].transport is None  # bounded close, not a lingering client


def test_handled_service_error_and_monitor_failure_do_not_change_response(setup, monkeypatch):  # noqa: F811
    _approved(monkeypatch)
    calls = []

    def bad_client(_dsn):
        calls.append(True)
        raise RuntimeError("PRIVATE-MONITOR-FAIL")

    monkeypatch.setattr(sentry_errors, "_make_client", bad_client)
    app = create_app(setup[1])
    api = TestClient(app, base_url=ORIGIN)

    def handled(*_args):
        raise ServiceError("EVIDENCE_UNAVAILABLE")

    monkeypatch.setattr(app.state.catalog, "authorize", handled)
    response = api.get(BASE)
    assert response.status_code == 503 and not calls
    monkeypatch.setattr(app.state.catalog, "authorize", _fail)
    response = api.get(BASE)
    assert response.status_code == 500 and len(calls) == 1
    assert "PRIVATE-" not in response.text and app.state.admission.active == 0


def test_final_projection_drops_unmarked_and_strips_unexpected_enrichment():
    raw = {
        "event_id": "0" * 32,
        "request": {"url": "PRIVATE-REQUEST"},
        "user": {"id": "PRIVATE-ID"},
        "exception": {
            "values": [
                {
                    "value": "PRIVATE-RAW",
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": "job_scout/service/app.py",
                                "lineno": 75,
                                "vars": {"secret": "PRIVATE-LOCAL"},
                            },
                            {
                                "filename": "PRIVATE-PATH",
                                "lineno": 2,
                                "function": "PRIVATE-FUNCTION",
                            },
                        ]
                    },
                }
            ]
        },
    }
    assert sentry_errors._before_send(raw, {}) is None
    projected = sentry_errors._before_send(raw, {"jobsift_boundary": True})
    assert "PRIVATE-" not in json.dumps(projected)
    assert projected["exception"]["values"][0]["stacktrace"]["frames"] == [
        {"filename": "job_scout/service/app.py", "lineno": 75, "in_app": True},
    ]


@pytest.mark.parametrize(
    "name,value",
    [
        ("JOBSIFT_SENTRY_ENABLED", "false"),
        ("JOBSIFT_SENTRY_DSN", "invalid"),
        ("JOBSIFT_SENTRY_APPROVED_DSN_SHA256", "0" * 64),
        ("SENTRY_PRINT_ENVELOPES", "true"),
    ],
)
def test_registration_changed_after_startup_never_creates_sdk(setup, monkeypatch, name, value):  # noqa: F811
    _approved(monkeypatch)
    app = create_app(setup[1])
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        sentry_errors, "_make_client", lambda *_: pytest.fail("stale telemetry authorization")
    )
    monkeypatch.setattr(app.state.catalog, "authorize", _fail)
    result = TestClient(app, base_url=ORIGIN).get(BASE)
    assert result.status_code == 500 and "PRIVATE-" not in result.text


def test_actual_sdk_transport_slow_send_has_one_worker_and_no_backlog(setup, monkeypatch):  # noqa: F811
    import threading
    import time

    import urllib3

    _approved(monkeypatch)
    monkeypatch.setattr(sentry_errors, "_NEXT_ATTEMPT", 0.0)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    pools = []

    class Response:
        status = 200

        def __init__(self):
            self.headers = {}

        def close(self):
            pass

    class FakePool:
        def __init__(self, **kwargs):
            pools.append(kwargs)

        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            entered.set()
            assert release.wait(10)
            return Response()

        def clear(self):
            pass

    monkeypatch.setattr(urllib3, "PoolManager", FakePool)
    app = create_app(setup[1])
    monkeypatch.setattr(app.state.catalog, "authorize", _fail)
    api = TestClient(app, base_url=ORIGIN)
    worker = None
    try:
        start = time.monotonic()
        assert api.get(BASE).status_code == 500
        assert time.monotonic() - start < 1.0
        assert entered.wait(2)
        workers = [t for t in threading.enumerate() if t.name == "jobsift-sentry-one-shot"]
        assert len(workers) == 1
        worker = workers[0]
        assert worker.daemon
        assert not any(t.name == "sentry-sdk.BackgroundWorker" for t in threading.enumerate())
        for _ in range(12):
            result = api.get(BASE + "?private=PRIVATE-QUERY")
            assert result.status_code == 500 and "PRIVATE-" not in result.text
        assert len(calls) == len(pools) == 1 and worker.is_alive()
        assert sentry_errors._SEND_SLOT.locked()
        assert app.state.admission.active == 0
    finally:
        release.set()
        if worker is not None:
            worker.join(2)
    assert not sentry_errors._SEND_SLOT.locked()
    assert calls[0][0:2] == ("POST", "https://o123.ingest.de.sentry.io/api/456/envelope/")
    request = calls[0][2]
    assert request["retries"] is False and request["redirect"] is False
    assert request["preload_content"] is False
    assert request["headers"]["X-Sentry-Auth"].startswith("Sentry sentry_key=")
    assert pools[0]["cert_reqs"] == "CERT_REQUIRED" and pools[0]["retries"] is False
    assert pools[0]["timeout"].total == 1.0
    assert b"PRIVATE-" not in request["body"] and b"workspace" not in request["body"]
    # No backlog/replay after the blocked send finishes; cooldown also bounds bursts.
    assert api.get(BASE).status_code == 500 and len(calls) == 1


@pytest.mark.parametrize("status", [429, 503, None])
def test_actual_sdk_transport_failure_or_throttle_never_retries(setup, monkeypatch, status):  # noqa: F811
    import threading

    import urllib3

    _approved(monkeypatch)
    monkeypatch.setattr(sentry_errors, "_NEXT_ATTEMPT", 0.0)
    calls = []
    done = threading.Event()

    class Response:
        def __init__(self):
            self.headers = {}

        def close(self):
            pass

    class FakePool:
        def __init__(self, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            calls.append(True)
            if status is None:
                raise RuntimeError("PRIVATE-NETWORK-ERROR")
            result = Response()
            result.status = status
            return result

        def clear(self):
            done.set()

    monkeypatch.setattr(urllib3, "PoolManager", FakePool)
    app = create_app(setup[1])
    monkeypatch.setattr(app.state.catalog, "authorize", _fail)
    assert TestClient(app, base_url=ORIGIN).get(BASE).status_code == 500
    assert done.wait(2)
    for worker in threading.enumerate():
        if worker.name == "jobsift-sentry-one-shot":
            worker.join(2)
    assert len(calls) == 1 and not sentry_errors._SEND_SLOT.locked()
    assert (sentry_errors._NEXT_ATTEMPT == float("inf")) == (status == 429)
    assert TestClient(app, base_url=ORIGIN).get(BASE).status_code == 500
    assert len(calls) == 1


def test_worker_rechecks_approval_before_constructing_http_pool(monkeypatch):
    import urllib3

    _approved(monkeypatch)
    monkeypatch.setenv("JOBSIFT_SENTRY_ENABLED", "false")
    monkeypatch.setattr(
        urllib3, "PoolManager", lambda **_kwargs: pytest.fail("stale egress approval")
    )
    sentry_errors._send_once(DSN, b"synthetic")
