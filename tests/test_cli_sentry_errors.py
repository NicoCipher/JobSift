"""Actual Python module boundaries with synthetic faults, never live work/HTTP."""

import hashlib
import json
import runpy
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("sentry_sdk")
from sentry_sdk.transport import Transport

from job_scout.service import sentry_errors

DSN = "https://" + "a" * 32 + "@o123.ingest.de.sentry.io/456"
MODULES = (
    "inventory_refresh",
    "source_discovery",
    "live_runner",
    "profile_delivery_runner",
)


class MemoryTransport(Transport):
    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)


def _enable(monkeypatch):
    monkeypatch.setenv("JOBSIFT_SENTRY_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_SENTRY_DSN", DSN)
    monkeypatch.setenv(
        "JOBSIFT_SENTRY_APPROVED_DSN_SHA256", hashlib.sha256(DSN.encode()).hexdigest()
    )
    monkeypatch.setattr(sentry_errors, "_NEXT_ATTEMPT", 0.0)


def _fault_at_real_main(module, error):
    # Inject at entry of the actual checked-in module main before its first
    # operation. No collection/DB/Sheets, and its real __main__ guard runs.
    filename = str(Path(sentry_errors.__file__).resolve().parent.parent / (module + ".py"))
    previous = sys.gettrace()

    def trace(frame, event, _arg):
        if (
            event == "call"
            and frame.f_code.co_name == "main"
            and frame.f_code.co_filename == filename
        ):
            raise error
        return trace

    try:
        sys.settrace(trace)
        runpy.run_module("job_scout." + module, run_name="__main__")
    finally:
        sys.settrace(previous)


@pytest.mark.parametrize("module", MODULES)
def test_real_module_entrypoint_reports_one_fixed_category_then_same_error(monkeypatch, module):
    _enable(monkeypatch)
    memory = MemoryTransport()
    original = sentry_errors._make_client
    monkeypatch.setattr(sentry_errors, "_make_client", lambda dsn: original(dsn, transport=memory))
    error = AssertionError("PRIVATE-EXCEPTION https://fixture.invalid/job?private=SECRET")
    with pytest.raises(AssertionError) as caught:
        _fault_at_real_main(module, error)
    assert caught.value is error
    assert len(memory.envelopes) == 1
    data = memory.envelopes[0].get_event()
    assert set(data) == {"event_id", "level", "platform", "exception"}
    value = data["exception"]["values"][0]
    assert value["value"] == sentry_errors._CLI_CATEGORIES[module]
    assert value["mechanism"] == {"type": "generic", "handled": False}
    frames = value["stacktrace"]["frames"]
    assert frames and all(frame["filename"] == "job_scout/" + module + ".py" for frame in frames)
    assert "PRIVATE-" not in json.dumps(data) and "fixture.invalid" not in json.dumps(data)


@pytest.mark.parametrize("module", MODULES)
@pytest.mark.parametrize(
    "error",
    [
        SystemExit(2),
        KeyboardInterrupt(),
        ValueError("bad config"),
        RuntimeError("manual failure"),
        OSError("database"),
        TypeError("bad parser"),
    ],
)
def test_actual_module_expected_failure_is_never_reported(monkeypatch, module, error):
    _enable(monkeypatch)
    monkeypatch.setattr(sentry_errors, "_make_client", lambda *_: pytest.fail("unexpected event"))
    with pytest.raises(type(error)) as caught:
        _fault_at_real_main(module, error)
    assert caught.value is error


@pytest.mark.parametrize("module", ("inventory_refresh", "source_discovery"))
def test_actual_help_exit_is_unchanged(monkeypatch, module, capsys):
    _enable(monkeypatch)
    monkeypatch.setattr(sentry_errors, "_make_client", lambda *_: pytest.fail("help emitted event"))
    monkeypatch.setattr(sys, "argv", [module, "--help"])
    with pytest.raises(SystemExit) as caught:
        runpy.run_module("job_scout." + module, run_name="__main__")
    assert caught.value.code == 0 and "usage:" in capsys.readouterr().out


def test_disabled_cli_does_not_construct_sdk(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("JOBSIFT_SENTRY_ENABLED", "false")
    monkeypatch.setattr(
        sentry_errors, "_make_client", lambda *_: pytest.fail("disabled emitted event")
    )
    error = NameError("PRIVATE-ERROR")
    with pytest.raises(NameError) as caught:
        _fault_at_real_main("source_discovery", error)
    assert caught.value is error


@pytest.mark.parametrize("slow", [False, True])
def test_actual_cli_one_slot_transport_completes_fast_or_bounded_join(monkeypatch, slow):
    import urllib3

    _enable(monkeypatch)
    entered = threading.Event()
    completed = threading.Event()
    release = threading.Event()
    calls = []

    class Response:
        status = 429

        def __init__(self):
            self.headers = {}

        def close(self):
            pass

    class FakePool:
        def __init__(self, **_kwargs):
            pass

        def request(self, *_args, **kwargs):
            calls.append(kwargs)
            entered.set()
            if slow:
                assert release.wait(10)
            return Response()

        def clear(self):
            completed.set()

    monkeypatch.setattr(urllib3, "PoolManager", FakePool)
    error = AssertionError("PRIVATE-FAILURE")
    # Preload the module dependencies/SDK to measure the exceptional join, not
    # cold import cost. No actual entrypoint is called by ordinary import.
    import job_scout.source_discovery  # noqa: F401

    try:
        started = time.monotonic()
        with pytest.raises(AssertionError) as caught:
            _fault_at_real_main("source_discovery", error)
        duration = time.monotonic() - started
        assert caught.value is error and entered.wait(2)
        # The slow join never waits for the fake 10-second operation.
        assert duration < 3.0 and len(calls) == 1
        assert calls[0]["retries"] is False and calls[0]["redirect"] is False
        assert b"PRIVATE-" not in calls[0]["body"]
        if slow:
            assert sentry_errors._SEND_SLOT.locked() and not completed.is_set()
            second = NameError("PRIVATE-SECOND")
            with pytest.raises(NameError) as repeated:
                _fault_at_real_main("source_discovery", second)
            assert repeated.value is second and len(calls) == 1
        else:
            assert completed.is_set() and not sentry_errors._SEND_SLOT.locked()
    finally:
        release.set()
        for worker in threading.enumerate():
            if worker.name == "jobsift-sentry-one-shot":
                worker.join(2)
    assert completed.is_set() and len(calls) == 1
    assert sentry_errors._NEXT_ATTEMPT == float("inf")
    assert not sentry_errors._SEND_SLOT.locked()


@pytest.mark.parametrize("slow", [False, True])
def test_process_exit_preserves_original_failure_fast_send_or_slow_deadline(monkeypatch, slow):
    import os
    import subprocess

    _enable(monkeypatch)
    # Real independent interpreter; failure is injected at the actual checked-in
    # main boundary before any source/DB action. Only the synthetic fake send's
    # completion marker is printed. No real Sentry/provider requests.
    script = """
import runpy, sys, time
from pathlib import Path
from job_scout.service import sentry_errors
from sentry_sdk import Client

def fake_send(dsn, payload):
    assert b'SYNTHETIC-ORIGINAL' not in payload
    print('synthetic-send-start', flush=True)
    if sys.argv[1] == 'slow':
        time.sleep(10)
    print('synthetic-send-complete', flush=True)

sentry_errors._send_once = fake_send
path = str(Path(sentry_errors.__file__).resolve().parent.parent / 'source_discovery.py')
def trace(frame, event, arg):
    if event == 'call' and frame.f_code.co_name == 'main' and frame.f_code.co_filename == path:
        raise AssertionError('SYNTHETIC-ORIGINAL')
    return trace
sys.settrace(trace)
runpy.run_module('job_scout.source_discovery', run_name='__main__')
"""
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", script, "slow" if slow else "fast"],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    assert time.monotonic() - started < 8
    assert result.returncode == 1 and "AssertionError: SYNTHETIC-ORIGINAL" in result.stderr
    assert result.stdout.splitlines() == (
        ["synthetic-send-start"] if slow else ["synthetic-send-start", "synthetic-send-complete"]
    )
