"""One optional in-process boundary for checked-in Greenhouse API requests."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from hmac import compare_digest
from threading import Lock
from urllib.parse import unquote, urlsplit

import httpx

_GLOBAL_API = "boards-api.greenhouse.io"
_API = frozenset({_GLOBAL_API, "boards-api.eu.greenhouse.io"})
_HOSTED = frozenset({
    "boards.greenhouse.io", "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io",
})
_TOKEN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}"
_API_PATH = re.compile(rf"/v1/boards/({_TOKEN})/jobs(?:/[0-9]+)?/?")
_HOSTED_PATH = re.compile(rf"/({_TOKEN})(?:/jobs/[0-9]+)?/?")
_SHA = re.compile(r"[0-9a-f]{64}")


class LocalHoldPhase(StrEnum):
    BEFORE_EGRESS = "before_egress"
    CLAIM_BURNED_OR_UNKNOWN = "claim_burned_or_unknown"


class GreenhouseAttemptDenied(PermissionError):
    """A local authorization hold, not a provider error or health observation."""

    def __init__(
        self, message: str, *, phase: LocalHoldPhase = LocalHoldPhase.BEFORE_EGRESS,
    ):
        super().__init__(message)
        self.phase = phase


def _burned(message: str) -> GreenhouseAttemptDenied:
    return GreenhouseAttemptDenied(message, phase=LocalHoldPhase.CLAIM_BURNED_OR_UNKNOWN)


@dataclass(frozen=True, repr=False)
class Scope:
    board: str
    manifest_sha256: str
    slot_id: str
    generation: str
    original_expiry: datetime
    slot_starts: datetime
    slot_ends: datetime
    permit_sha256: str


@dataclass(frozen=True, repr=False)
class Permit:
    board: str
    manifest_sha256: str
    slot_id: str
    generation: str
    token: bytes


@dataclass(frozen=True, repr=False)
class CommittedClaim:
    scope: Scope
    receipt: str


@dataclass(repr=False)
class _Gate:
    scopes: dict[str, Scope]
    clock: Callable[[], datetime]
    # A trusted adapter must COMMIT consumption (even for unknown outcomes)
    # before returning a receipt. Nothing in this module implements the adapter.
    claim: Callable[[Scope, Permit], CommittedClaim | None]
    transport: httpx.BaseTransport
    lease_until: datetime | None
    attempted: set[str] = field(default_factory=set)


_INSTALLED: _Gate | None = None
_STATE_LOCK = Lock()
_PERMIT: ContextVar[Permit | None] = ContextVar("greenhouse_attempt_permit", default=None)


def _utc(instant: datetime) -> datetime:
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise GreenhouseAttemptDenied("attempt clock is unavailable")
    return instant.astimezone(UTC)


def _scope_index(scopes: Iterable[Scope]) -> dict[str, Scope]:
    indexed = {}
    for scope in scopes:
        key = scope.board.casefold()
        start, end, expiry = map(_utc, (scope.slot_starts, scope.slot_ends, scope.original_expiry))
        if (
            not re.fullmatch(_TOKEN, scope.board)
            or not _SHA.fullmatch(scope.manifest_sha256)
            or not _SHA.fullmatch(scope.permit_sha256)
            or not scope.slot_id or not scope.generation
            or key in indexed
            or not start < min(end, expiry)
        ):
            raise ValueError("invalid or ambiguous Greenhouse attempt scope")
        indexed[key] = replace(scope, slot_starts=start, slot_ends=end, original_expiry=expiry)
    if not indexed:
        raise ValueError("a configured scope must explicitly name protected boards")
    return indexed


@contextmanager
def scoped_attempt_gate(
    scopes: Iterable[Scope],
    *,
    clock: Callable[[], datetime],
    claim: Callable[[Scope, Permit], CommittedClaim | None],
    single_hop_transport: httpx.BaseTransport,
    lease_until: datetime | None = None,
) -> Iterator[None]:
    """Tests/dormant adapter interface. No process installs this from live settings."""
    global _INSTALLED
    gate = _Gate(
        _scope_index(scopes), clock, claim, single_hop_transport,
        _utc(lease_until) if lease_until is not None else None,
    )
    with _STATE_LOCK:
        if _INSTALLED is not None:
            raise RuntimeError("a process Greenhouse gate is already configured")
        _INSTALLED = gate
    try:
        yield
    finally:
        with _STATE_LOCK:
            _INSTALLED = None


@contextmanager
def greenhouse_attempt_permit(permit: Permit) -> Iterator[None]:
    """Bind only the one intended call, never an ordinary discovery loop."""
    marker = _PERMIT.set(permit)
    try:
        yield
    finally:
        _PERMIT.reset(marker)


def _parse_route(url: str):
    try:
        return urlsplit(url)
    except ValueError:
        raise GreenhouseAttemptDenied("unrecognized Greenhouse request route") from None


def _board(url: str) -> str:
    parsed = _parse_route(url)
    pattern = _API_PATH if parsed.netloc in _API else _HOSTED_PATH if parsed.netloc in _HOSTED else None
    # Inspect percent-encoded spelling so an alias can't reach ordinary egress.
    # Unrecognized/ambiguous input to this Greenhouse-only boundary fails closed.
    path = unquote(parsed.path)
    match = pattern.fullmatch(path) if pattern else None
    if parsed.scheme != "https" or parsed.fragment or match is None:
        raise GreenhouseAttemptDenied("unrecognized Greenhouse request route")
    return match[1].casefold()


def _now(gate: _Gate) -> datetime:
    try:
        return _utc(gate.clock())
    except Exception:  # noqa: BLE001 - an untrusted clock never permits egress.
        raise GreenhouseAttemptDenied("attempt clock is unavailable") from None

def _within_window(scope: Scope, gate: _Gate) -> bool:
    now = _now(gate)
    return (
        scope.slot_starts <= now < min(scope.slot_ends, scope.original_expiry)
        and (gate.lease_until is None or now < gate.lease_until)
    )


def greenhouse_request(
    method: str,
    url: str,
    kwargs: dict,
    send_ordinary: Callable[[], httpx.Response],
    *,
    greenhouse_only: bool = False,
) -> httpx.Response:
    """Preserve ordinary traffic while off or inside a configured startup lease."""
    with _STATE_LOCK:
        gate = _INSTALLED
    if gate is None:
        return send_ordinary()

    # Generic admission/health request helpers also inspect the URL; callers
    # cannot opt a known Greenhouse URL out by omitting a provider flag.
    parsed = _parse_route(url)
    host = unquote(parsed.hostname or "").casefold().rstrip(".")
    if not greenhouse_only and host not in _API | _HOSTED:
        return send_ordinary()
    key = _board(url)
    scope = gate.scopes.get(key)
    if scope is None:
        # An expired roster cannot tell us if a previously ordinary board is
        # now protected. Check before invoking the caller's Greenhouse sender.
        if gate.lease_until is not None:
            with _STATE_LOCK:
                installed = _INSTALLED is gate
            if not installed or _now(gate) >= gate.lease_until:
                raise GreenhouseAttemptDenied("Greenhouse startup lease is no longer current")
        return send_ordinary()

    expected_url = f"https://{_GLOBAL_API}/v1/boards/{scope.board}/jobs"
    permit = _PERMIT.get()
    if (
        method != "GET" or url != expected_url
        or kwargs != {"params": {"content": "false"}}
        or type(permit) is not Permit or type(permit.token) is not bytes or not permit.token
        or (permit.board, permit.manifest_sha256, permit.slot_id, permit.generation)
        != (scope.board, scope.manifest_sha256, scope.slot_id, scope.generation)
        or not compare_digest(hashlib.sha256(permit.token).hexdigest(), scope.permit_sha256)
        or not _within_window(scope, gate)
    ):
        raise GreenhouseAttemptDenied("no exact current Greenhouse health permit")

    with _STATE_LOCK:
        if _INSTALLED is not gate:
            raise GreenhouseAttemptDenied("the Greenhouse scope is no longer installed")
        if key in gate.attempted:
            raise _burned("the Greenhouse permit was already used or burned")
        # Burn the attempt even if the adapter's reply is lost. This is defense
        # in depth; the separate durable commit is the cross-process authority.
        gate.attempted.add(key)

    try:
        committed = gate.claim(scope, permit)
    except Exception:  # noqa: BLE001 - the attempt is burned; hide adapter internals.
        raise _burned("Greenhouse permit consumption is unknown") from None
    if committed is None:
        raise GreenhouseAttemptDenied("no committed Greenhouse attempt claim")
    if type(committed) is not CommittedClaim or committed.scope != scope or not committed.receipt:
        raise _burned("Greenhouse claim receipt could not be verified")

    # After claim, even a local deadline failure spends the capability. Do not
    # report a provider attempt/observation or retry an uncertain transport.
    try:
        request = httpx.Request(method, url, **kwargs)
        with _STATE_LOCK:
            installed = _INSTALLED is gate
        within_window = installed and _within_window(scope, gate)
    except Exception:  # noqa: BLE001 - a committed attempt remains burned on a failed local check.
        raise _burned("committed Greenhouse request could not be prepared") from None
    if not within_window:
        raise _burned("the committed Greenhouse attempt is too late or no longer scoped")

    try:
        response = gate.transport.handle_request(request)
        response.request = request
        try:
            response.read()
        finally:
            response.close()
    except Exception:  # noqa: BLE001 - post-claim transport outcome is unsafe to retry or expose.
        raise _burned("committed Greenhouse transport outcome is unknown") from None
    if response.status_code == 429 or response.status_code >= 500:
        # The old retry loop would hit the single-use gate again; stop here
        # without provider-health observation or a second send.
        raise _burned("committed Greenhouse attempt cannot be retried")
    return response
