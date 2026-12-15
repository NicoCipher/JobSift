"""Private startup contract rehearsal, not a launcher or configuration source."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx

from job_scout.greenhouse_request import (
    CommittedClaim,
    Permit,
    Scope,
    scoped_attempt_gate,
)

_SHA = re.compile(r"[0-9a-f]{64}")
_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_MAX_STARTUP_LEASE = timedelta(minutes=10)


class StartupHold(RuntimeError):
    """No opted-in process or client may start."""


@dataclass(frozen=True, repr=False)
class ExecutionIdentity:
    runtime_sha256: str
    entrypoint: str


@dataclass(frozen=True, repr=False)
class VerifiedStartupPin:
    """Out-of-band fixture assumption, not emitted by parsing candidate bytes."""

    envelope_sha256: str
    exact_generation: int
    current_protected_roster: frozenset[tuple[str, str]]
    expected_execution: ExecutionIdentity


def _clock(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise StartupHold("startup clock unavailable")
    return value.astimezone(UTC)


def _parse_time(value: str) -> datetime:
    return _clock(datetime.fromisoformat(value))


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise StartupHold("ambiguous startup envelope")
        result[key] = value
    return result


def _is_digest(value) -> bool:
    return type(value) is str and _SHA.fullmatch(value) is not None


def _validate(raw, pin, actual, now):
    if (
        type(raw) is not bytes or not raw or len(raw) > 65536
        or type(pin) is not VerifiedStartupPin
        or not _is_digest(pin.envelope_sha256)
        or sha256(raw).hexdigest() != pin.envelope_sha256
        or type(actual) is not ExecutionIdentity or actual != pin.expected_execution
        or not _is_digest(actual.runtime_sha256)
        or not actual.entrypoint
        or type(pin.exact_generation) is not int or pin.exact_generation < 1
        or not pin.current_protected_roster
    ):
        raise StartupHold("no verified current startup authority")
    payload = json.loads(raw, object_pairs_hook=_unique)
    if (
        set(payload) != {"schema", "generation", "runtime", "entrypoint", "from", "until", "boards"}
        or payload["schema"] != "private-greenhouse-startup-v1"
        or type(payload["generation"]) is not int
        or payload["generation"] != pin.exact_generation
        or payload["runtime"] != actual.runtime_sha256
        or payload["entrypoint"] != actual.entrypoint
        or type(payload["boards"]) is not list
    ):
        raise StartupHold("startup scope, generation or execution identity mismatch")
    starts, expires = _parse_time(payload["from"]), _parse_time(payload["until"])
    if not starts <= now < expires or not expires-starts <= _MAX_STARTUP_LEASE:
        raise StartupHold("startup authority expired or not yet valid")

    scopes, seen, roster, tombstones = [], set(), set(), set()
    for row in payload["boards"]:
        board, state = row["board"], row["state"]
        if not _BOARD.fullmatch(board) or board.casefold() in seen:
            raise StartupHold("ambiguous startup board scope")
        key = board.casefold()
        seen.add(key)
        roster.add((key, state))
        if state == "tombstone":
            if set(row) != {"board", "state"}:
                raise StartupHold("tombstones cannot contain grant fields")
            tombstones.add(key)
            # The common sender sees the protected identity. The adapter below
            # independently rejects this class even if a permit were fabricated.
            scopes.append(Scope(
                board, "a"*64, "deny-only", "deny-only", expires, starts,
                expires, sha256(b"synthetic tombstone never claim").hexdigest(),
            ))
        elif state == "grant":
            if (
                set(row) != {
                    "board", "state", "manifest", "slot", "slot_generation",
                    "original_expiry", "starts", "ends", "permit",
                }
                or not _is_digest(row["manifest"]) or not _is_digest(row["permit"])
                or not isinstance(row["slot"], str) or not row["slot"]
                or not isinstance(row["slot_generation"], str) or not row["slot_generation"]
            ):
                raise StartupHold("invalid startup grant")
            original, slot_start, slot_end = map(
                _parse_time, (row["original_expiry"], row["starts"], row["ends"]),
            )
            if not starts <= slot_start <= now < min(original, slot_end) or slot_end > expires:
                raise StartupHold("startup grants must fit current authority")
            scopes.append(Scope(
                board, row["manifest"], row["slot"], row["slot_generation"],
                original, slot_start, slot_end, row["permit"],
            ))
        else:
            raise StartupHold("unknown startup board disposition")
    if roster != pin.current_protected_roster:
        raise StartupHold("startup protected roster is not independently complete")
    return scopes, frozenset(tombstones), expires


@contextmanager
def require_startup_envelope(
    raw: bytes | None,
    *,
    verified_pin: VerifiedStartupPin | None,
    measured_execution: ExecutionIdentity,
    clock: Callable[[], datetime],
    committed_claim: Callable[[Scope, Permit], CommittedClaim | None],
    transport_factory: Callable[[], httpx.BaseTransport],
) -> Iterator[None]:
    """An opted-in unit has no disabled fallback. Does not launch any unit."""
    try:
        scopes, tombstones, expires = _validate(raw, verified_pin, measured_execution, _clock(clock()))
    except StartupHold:
        raise
    except (TypeError, KeyError, ValueError, OverflowError):
        raise StartupHold("invalid startup envelope or clock") from None

    def claim(scope, permit):
        if scope.board.casefold() in tombstones or _clock(clock()) >= expires:
            return None
        return committed_claim(scope, permit)

    # Keep the common sender closed to both protected and ordinary Greenhouse
    # board requests once this roster expires. A deployed supervisor must still
    # retire/drain old units and prevent unconfigured runtimes from sending.
    transport = transport_factory()
    try:
        with scoped_attempt_gate(
            scopes, clock=clock, claim=claim, single_hop_transport=transport,
            lease_until=expires,
        ):
            yield
    finally:
        transport.close()
