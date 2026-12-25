"""Opt-in, isolated error-only Sentry capture at the read-service HTTP boundary.

Never attach requests, scope, provider data or the original exception to the
SDK. The existing service's status, error envelope and admission are unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Explicit EU SaaS ingest only, no alternative hosts, ports, query or credentials
# other than the public project key. Do not consult the global SENTRY_DSN env.
_DSN = re.compile(
    r"https://[0-9a-fA-F]{32}@o[1-9][0-9]{0,19}\.ingest\.de\.sentry\.io/[1-9][0-9]{0,19}", re.ASCII
)
_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_EVENT_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
_FILES = frozenset(
    {"app.py", "auth.py", "catalog.py", "queries.py", "read_store.py", "snapshots.py"}
)
_ROOT = Path(__file__).resolve().parent
_CATEGORY = "unexpected_backend_error"
_CLI_CATEGORIES = {
    "inventory_refresh": "unexpected_inventory_refresh_error",
    "source_discovery": "unexpected_source_discovery_error",
    "live_runner": "unexpected_live_runner_error",
    "profile_delivery_runner": "unexpected_profile_delivery_runner_error",
}
_CATEGORY_FILES = {
    _CATEGORY: frozenset("job_scout/service/" + name for name in _FILES),
    **{
        category: frozenset({"job_scout/" + module + ".py"})
        for module, category in _CLI_CATEGORIES.items()
    },
}
# Conservative known programming-error classes only. Expected domain failures,
# config/parser, DB/HTTP errors, protected admission and manual-export failures
# must not turn into incidents simply because their CLI exits nonzero.
_UNEXPECTED_CLI_TYPES = frozenset({AssertionError, AttributeError, NameError, UnboundLocalError})
_CLI_WAIT_SECONDS = 1.2
# A single process-wide slot; no backlog, and no wait by the HTTP request.
# If DNS or a socket stalls despite timeouts, this slot stays occupied and all
# subsequent events are dropped rather than creating more workers.
_SEND_SLOT = threading.Lock()
_NEXT_ATTEMPT = 0.0
_MIN_INTERVAL_SECONDS = 60.0
_NETWORK_TIMEOUT_SECONDS = 1.0


def _event(error: Exception, category: str = _CATEGORY) -> dict[str, Any]:
    frames = []
    trace = error.__traceback__
    while trace is not None:
        code = trace.tb_frame.f_code
        # Match exact checked-in service paths only, not an arbitrary path or
        # function name. Never inspect frame locals or read source lines.
        for name in _CATEGORY_FILES[category]:
            relative = name.removeprefix("job_scout/")
            if code.co_filename == str(_ROOT.parent / relative):
                frames.append(
                    {
                        "filename": name,
                        "lineno": trace.tb_lineno,
                        "in_app": True,
                    }
                )
                break
        trace = trace.tb_next
    return {
        "level": "error",
        "platform": "python",
        "exception": {
            "values": [
                {
                    "type": "JobSiftBackendError",
                    "value": category,
                    "mechanism": {"type": "generic", "handled": category == _CATEGORY},
                    "stacktrace": {"frames": frames[-12:]},
                }
            ]
        },
    }


def _before_send(event, hint):
    """Final SDK boundary: rebuild from fixed values and bounded safe frames."""
    if hint.get("jobsift_boundary") is not True or not isinstance(event, dict):
        return None
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id):
        return None
    try:
        value = event["exception"]["values"][0]
        # Legacy sanitizer callers missing a category retain server semantics;
        # no arbitrary raw string is ever copied into an event.
        category = value.get("value")
        if category not in _CATEGORY_FILES:
            category = _CATEGORY
        raw = value["stacktrace"]["frames"]
        frames = []
        for frame in raw:
            filename, lineno = frame["filename"], frame["lineno"]
            if (
                filename in _CATEGORY_FILES[category]
                and type(lineno) is int
                and 1 <= lineno <= 100000
            ):
                frames.append({"filename": filename, "lineno": lineno, "in_app": True})
        # No SDK-enriched metadata: no release/environment/hostname, user,
        # breadcrumbs, request, tags, extras, contexts, source or stack locals.
        return {
            "event_id": event_id,
            "level": "error",
            "platform": "python",
            "exception": {
                "values": [
                    {
                        "type": "JobSiftBackendError",
                        "value": category,
                        "mechanism": {"type": "generic", "handled": category == _CATEGORY},
                        "stacktrace": {"frames": frames[-12:]},
                    }
                ]
            },
        }
    except (KeyError, IndexError, TypeError):
        return None


def _drop(*_args):
    return None


def _send_once(dsn: str, payload: bytes) -> None:
    global _NEXT_ATTEMPT
    # Only the isolated worker gets here. Recheck the exact approved target
    # immediately before egress; no ambient proxy, certificate or redirects.
    if BoundaryErrorReporter.from_environment()._dsn != dsn:
        return
    import certifi
    import urllib3
    from sentry_sdk.utils import Dsn

    auth = Dsn(dsn).to_auth("sentry.python/3.1.0")
    pool = urllib3.PoolManager(
        num_pools=1,
        maxsize=1,
        cert_reqs="CERT_REQUIRED",
        ca_certs=certifi.where(),
        timeout=urllib3.Timeout(total=_NETWORK_TIMEOUT_SECONDS),
        retries=False,
    )
    try:
        response = pool.request(
            "POST",
            auth.get_api_url(),
            body=payload,
            headers={
                "Content-Type": "application/x-sentry-envelope",
                "X-Sentry-Auth": auth.to_header(),
            },
            retries=False,
            redirect=False,
            preload_content=False,
        )
        try:
            # Stop sending for this process on a server quota/limit response.
            # Do not retry, read or log response bodies or headers.
            if response.status == 429 or response.headers.get("X-Sentry-Rate-Limits"):
                _NEXT_ATTEMPT = float("inf")
        finally:
            response.close()
    finally:
        pool.clear()


def _send_worker(dsn: str, payload: bytes) -> None:
    try:
        _send_once(dsn, payload)
    except Exception:  # noqa: BLE001,S110 -- no raw telemetry egress errors or retries.
        pass
    finally:
        _SEND_SLOT.release()


def _bounded_transport(dsn: str):
    # Official SDK custom Transport extension. No default HttpTransport or
    # SDK BackgroundWorker; serialize only one clean event before handing it
    # to our single non-queueing process slot.
    from sentry_sdk.envelope import Envelope
    from sentry_sdk.transport import Transport

    class BoundedTransport(Transport):
        # Only the event submitted by this client may be awaited at CLI exit.
        worker: threading.Thread | None = None

        def wait_for_completion(self, timeout: float) -> None:
            if self.worker is not None:
                self.worker.join(timeout=timeout)

        def capture_envelope(self, envelope):
            global _NEXT_ATTEMPT
            if len(envelope.items) != 1 or envelope.items[0].headers.get("type") != "event":
                return
            projected = _before_send(envelope.get_event(), {"jobsift_boundary": True})
            if projected is None:
                return
            if not _SEND_SLOT.acquire(blocking=False):
                return
            started = False
            try:
                now = time.monotonic()
                if now < _NEXT_ATTEMPT:
                    return
                _NEXT_ATTEMPT = now + _MIN_INTERVAL_SECONDS
                clean = Envelope(headers={"event_id": projected["event_id"]})
                clean.add_event(projected)
                payload = clean.serialize()
                worker = threading.Thread(
                    target=_send_worker,
                    args=(dsn, payload),
                    name="jobsift-sentry-one-shot",
                    daemon=True,
                )
                worker.start()
                self.worker = worker
                started = True
            finally:
                if not started:
                    _SEND_SLOT.release()

    return BoundedTransport()


def _make_client(dsn: str, *, transport=None):
    # Optional service-only dependency; never import/init Sentry on disabled
    # service requests or in the sourcing CLI. Sentry v3 API is pinned.
    from sentry_sdk import Client

    return Client(
        dsn=dsn,
        transport=transport if transport is not None else _bounded_transport(dsn),
        default_integrations=False,
        auto_enabling_integrations=False,
        integrations=[],
        traces_sample_rate=0.0,
        profile_session_sample_rate=0.0,
        profile_lifecycle="manual",
        trace_propagation_targets=[],
        functions_to_trace=[],
        auto_session_tracking=False,
        send_client_reports=False,
        enable_backpressure_handling=False,
        spotlight=False,
        debug=False,
        http_proxy="",
        https_proxy="",
        attach_stacktrace=False,
        max_breadcrumbs=0,
        max_request_body_size="never",
        data_collection={
            "user_info": False,
            "http_bodies": [],
            "stack_frame_variables": False,
            "frame_context_lines": 0,
        },
        before_send=_before_send,
        before_send_log=_drop,
        before_send_metric=_drop,
        before_send_check_in=_drop,
        shutdown_timeout=0.2,
    )


@dataclass(frozen=True)
class BoundaryErrorReporter:
    _dsn: str | None = field(default=None, repr=False)

    @classmethod
    def from_environment(cls):
        if os.getenv("JOBSIFT_SENTRY_ENABLED") != "true" or os.getenv(
            "SENTRY_PRINT_ENVELOPES", ""
        ).lower() in {"1", "true", "yes"}:
            return cls()
        dsn = os.getenv("JOBSIFT_SENTRY_DSN", "")
        approval = os.getenv("JOBSIFT_SENTRY_APPROVED_DSN_SHA256", "")
        if (
            not _DSN.fullmatch(dsn)
            or not _SHA256.fullmatch(approval)
            or not hmac.compare_digest(hashlib.sha256(dsn.encode("ascii")).hexdigest(), approval)
        ):
            return cls()
        return cls(dsn)

    def capture(
        self, error: Exception, *, category: str = _CATEGORY, cli_exit: bool = False
    ) -> None:
        if (
            category not in _CATEGORY_FILES
            or (cli_exit != (category != _CATEGORY))
            or self._dsn is None
            or type(self).from_environment()._dsn != self._dsn
            or _SEND_SLOT.locked()
            or time.monotonic() < _NEXT_ATTEMPT
        ):
            return
        # One manual SDK client per unexpected boundary error. No global scope,
        # instrumentation, integrations, listeners or request/session capture.
        # The custom transport returns without waiting for the send; SDK close
        # is a no-op for its transport. Busy/cooldown events are dropped.
        client = None
        try:
            client = _make_client(self._dsn)
            client.capture_event(_event(error, category), hint={"jobsift_boundary": True})
            if cli_exit:
                wait = getattr(client.transport, "wait_for_completion", None)
                if wait is not None:
                    wait(_CLI_WAIT_SECONDS)
        except Exception:  # noqa: BLE001,S110 -- optional telemetry must never change service behavior.
            pass
        finally:
            if client is not None:
                try:
                    client.close(timeout=0.2)
                except Exception:  # noqa: BLE001,S110 -- retain the original service error.
                    pass


def run_cli(operation: str, main: Callable[[], None]) -> None:
    """Exact module-entrypoint boundary, retaining the original exception/exit."""
    try:
        reporter = BoundaryErrorReporter.from_environment()
    except Exception:  # noqa: BLE001 -- optional reporting must not block the CLI.
        reporter = BoundaryErrorReporter()
    try:
        main()
    except Exception as error:
        category = _CLI_CATEGORIES.get(operation)
        if category is not None and type(error) in _UNEXPECTED_CLI_TYPES:
            try:
                reporter.capture(error, category=category, cli_exit=True)
            except Exception:  # noqa: BLE001,S110 -- always preserve the original failure.
                pass
        raise
