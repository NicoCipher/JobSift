"""Isolated injected HCL caller seam; no production authority constructor.

A future trusted adapter must reconcile same-account charges/backup state and
bind immutable original scheduled-run evidence, transport and response floors.
No environment value or local clock creates that authority by itself.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from threading import Lock
from uuid import UUID

import httpx

from job_scout.storage.shared_index_quota import (
    ProviderFloor,
    Reservation,
    RunScope,
    SharedIndexQuota,
    _scope_day,
    _utc,
)


@dataclass(frozen=True)
class TrustedRunEvidence:
    """Injected trusted proof, not parsed from CLI/env/provider payloads.

    The supplying trusted adapter must have verified original event/first
    attempt, main branch, exact account identity, and no missing local charges
    or restored stale namespace. No such live adapter is supplied here.
    """

    scope: RunScope
    original_slot: datetime
    account_key_sha256: str = field(repr=False)
    reconciled_floor: ProviderFloor | None
    # Explicitly attested external provider hard cap and prior local state
    # reconciliation, not inferred from empty state or key. Mock proof only.
    allow_unknown_bootstrap: bool = False


@dataclass(frozen=True)
class VerifiedUsageResponse:
    """Trusted response proof for exact GET, current UTC day/month and account."""

    floor: ProviderFloor
    actual_records: int


def scheduled_scope_id(slot: datetime) -> str:
    slot = _utc(slot)
    identity = UUID(bytes=hashlib.sha256(f"jobsift-scheduled-publication-v1:{slot.isoformat()}".encode()).digest()[:16], version=4)
    return f"{slot.date().isoformat()}:{identity}"


class SharedIndexSession:
    def __init__(
        self, guard: SharedIndexQuota, evidence: TrustedRunEvidence,
        *, authenticate_response: Callable[[httpx.Response, Reservation], VerifiedUsageResponse | None],
    ):
        if not isinstance(evidence, TrustedRunEvidence) or not re.fullmatch(r"[0-9a-f]{64}", evidence.account_key_sha256):
            raise ValueError("shared index trusted authority missing")
        slot = _utc(evidence.original_slot)
        if (evidence.scope.run_id != scheduled_scope_id(slot) or slot.date().isoformat() != _scope_day(evidence.scope)
                or slot.hour not in {0, 8, 16} or slot.minute != 43 or slot.second or slot.microsecond):
            raise ValueError("shared index original slot invalid")
        if (type(evidence.allow_unknown_bootstrap) is not bool
                or (evidence.reconciled_floor is None and not evidence.allow_unknown_bootstrap)):
            raise ValueError("shared index bootstrap authority missing")
        self.guard = guard
        self.evidence = evidence
        self.authenticate_response = authenticate_response
        self.floor = evidence.reconciled_floor
        self.ordinal = 0
        self._held = False
        self._inflight: tuple[Reservation, httpx.URL] | None = None
        self._observation_lock = Lock()
        self.last_confirmed_charge: int | None = None

    def validates(self, key: str, store, records: int, requests: int, client: httpx.Client) -> bool:
        return (
            # This proof is intentionally incapable of production transport.
            # A future reviewed adapter must explicitly prove no hidden retry.
            type(client) is httpx.Client and type(client._transport) is httpx.MockTransport
            and not client.trust_env and client.auth is None
            and not any(client.event_hooks.values()) and not any(client._mounts.values())
            and self.guard.store is store and isinstance(key, str)
            and hashlib.sha256(key.encode()).hexdigest() == self.evidence.account_key_sha256
            and records == self.evidence.scope.record_cap and requests == self.evidence.scope.request_cap
        )

    def _within_slot(self) -> bool:
        now = _utc(self.guard.clock())
        slot = _utc(self.evidence.original_slot)
        return slot <= now < slot + timedelta(minutes=30) and now.date() == slot.date()

    def reserve(self, path: str, params: dict | None) -> Reservation | None:
        if self._held or not self._within_slot():
            return None
        bootstrap = path == "/v1/usage/analytics" and self.ordinal == 0
        if path in {"/v1/usage/analytics", "/v1/jobs/count"}:
            maximum = 0
        elif path == "/v1/jobs" and isinstance(params, dict) and type(params.get("limit")) is int and params["limit"] > 0:
            maximum = params["limit"]
        else:
            return None
        if self.ordinal == 0 and not bootstrap:
            return None
        # An exception from commit, including uncertain acknowledgement, is
        # never retried by this session. The durable receipt may already exist.
        self._held = True
        self.last_confirmed_charge = None
        permit = self.guard.reserve(
            self.evidence.scope, ordinal=self.ordinal, source="headcountlabs",
            max_records=maximum, floor=self.floor, bootstrap=bootstrap, require_bootstrapped=True,
            allow_unknown_bootstrap=bootstrap and self.floor is None and self.evidence.allow_unknown_bootstrap,
        )
        if permit is None or not self._within_slot():
            return None
        self.ordinal += 1
        self._inflight = (permit, httpx.URL(f"https://api.headcountlabs.com{path}", params=params))
        return permit

    def hold_unknown(self, permit: Reservation) -> None:
        """Consume an unusable reply opportunity without releasing its pending debit."""
        with self._observation_lock:
            if self._inflight is not None and self._inflight[0] == permit:
                self._inflight = None

    def settle(self, permit: Reservation, response: httpx.Response, path: str) -> bool:
        with self._observation_lock:
            if self._inflight is None:
                return False
            expected_permit, expected_url = self._inflight
            # The first observation owns this reservation, even on mismatch or
            # unknown accounting. A later replacement cannot release the debit.
            self._inflight = None
        try:
            if (type(response) is not httpx.Response or type(permit) is not Reservation
                    or response.status_code != 200 or response.history):
                return False
            authorization = response.request.headers.get("Authorization", "")
            if (not authorization.startswith("Bearer ") or hashlib.sha256(authorization[7:].encode()).hexdigest()
                    != self.evidence.account_key_sha256):
                return False
            if (permit != expected_permit or response.request.method != "GET"
                    or response.request.url != expected_url or path != expected_url.path):
                return False
            body = response.json()
            if not isinstance(body, dict):
                return False
            if path == "/v1/jobs/count":
                if type(body.get("count")) is not int or body["count"] < 0:
                    return False
            elif path == "/v1/usage/analytics":
                if not isinstance(body.get("data"), list) or any(
                    not isinstance(row, dict) or type(row.get("returned_records")) is not int
                    or row["returned_records"] < 0 for row in body["data"]
                ):
                    return False
            elif path != "/v1/jobs" or not isinstance(body.get("data"), list):
                return False
            proof = self.authenticate_response(response, permit)
            if not isinstance(proof, VerifiedUsageResponse) or type(proof.actual_records) is not int or proof.actual_records < 0:
                return False
            if not isinstance(proof.floor, ProviderFloor):
                return False
            if path == "/v1/usage/analytics" and proof.floor.records < sum(row["returned_records"] for row in body["data"]):
                return False
            actual = proof.actual_records
            charged = response.headers.get("X-Data-Records-Charged")
            if charged is not None:
                if not re.fullmatch(r"[0-9]{1,10}", charged):
                    return False
                actual = max(actual, int(charged))
            if path == "/v1/jobs":
                actual = max(actual, len(body["data"]))
            elif actual != 0:
                # A reported debit on a zero-record endpoint breaches the
                # provider contract. Record the overrun; the ledger halts.
                self.guard.settle(permit, actual_records=actual, floor=proof.floor)
                self.last_confirmed_charge = actual
                return False
            settled = self.guard.settle(permit, actual_records=actual, floor=proof.floor)
            # Even a confirmed provider overrun must remain visible to caller
            # accounting. Unknown/ambiguous settlement never frees capacity.
            self.last_confirmed_charge = actual
            if not settled:
                return False
            self.floor = proof.floor
            self._held = False
            return True
        except (TypeError, ValueError, RuntimeError):
            return False
