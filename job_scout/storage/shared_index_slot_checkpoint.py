"""Offline quota transition for one immutable UTC-hour plan.

Uses only disposable SQLite and the existing quota algebra. Results are
proposals, not egress authority: no request is permitted before an independently
verified, durable checkpoint advance and an exact plan-bound transport.
No runtime, GitHub communication, or provider response authenticator is here.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from job_scout.shared_index_session import scheduled_scope_id
from job_scout.storage.shared_index_counter_snapshot import (
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_quota import (
    MAX_PEGEL_COOLDOWN_SECONDS,
    MAX_RUN_RECORDS,
    MAX_RUN_REQUESTS,
    PEGEL_COOLDOWN_KEY,
    PEGEL_COOLDOWN_SOURCE,
    ProviderFloor,
    QuotaDenial,
    Reservation,
    RunScope,
    SharedIndexQuota,
    _apply_floor,
    _decode,
    _encode,
    _integer,
    _pegel_cooldown_until,
    _scope_day,
    _utc,
    _uuid4,
)
from job_scout.storage.shared_quota_v2_preview import CursorImage
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE, SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


@dataclass(frozen=True)
class PlannedQuotaAttempt:
    source: str
    maximum_records: int


@dataclass(frozen=True)
class SlotQuotaPlan:
    original_hour: datetime
    attempts: tuple[PlannedQuotaAttempt, ...]


@dataclass(frozen=True)
class SlotChargeProposal:
    checkpoint: bytes = field(repr=False)
    reservations: tuple[Reservation, ...] = field(repr=False)
    denial: QuotaDenial | None
    # Even a fully charged proposal cannot authorize a live source request.
    admission_authority: bool = False


def _scope(plan: SlotQuotaPlan, now: datetime, *, allow_yub=False) -> RunScope:
    if type(plan) is not SlotQuotaPlan or type(plan.attempts) is not tuple:
        raise ValueError("immutable quota plan required")
    hour = _utc(plan.original_hour)
    if (hour.minute or hour.second or hour.microsecond or not hour <= now < hour + timedelta(hours=1)
            or not 0 < len(plan.attempts) <= MAX_RUN_REQUESTS):
        raise ValueError("original quota hour or plan expired")
    if any(type(item) is not PlannedQuotaAttempt
           or item.source not in ({"headcountlabs","pegel","yubhub"} if allow_yub else {"headcountlabs", "pegel"})
           or type(item.maximum_records) is not int
           or not 0 < item.maximum_records <= MAX_RUN_RECORDS
           for item in plan.attempts):
        raise ValueError("immutable list request plan required")
    maximum = sum(item.maximum_records for item in plan.attempts)
    if maximum > MAX_RUN_RECORDS:
        raise ValueError("quota plan exceeds run cap")
    return RunScope(scheduled_scope_id(hour), maximum, len(plan.attempts))


def _restore(directory: str, checkpoint: bytes) -> SourceDiscoveryStore:
    rows = decode_counter_checkpoint(checkpoint)
    # SQLiteRepository itself consults Turso configuration. Never construct
    # it in a remotely configured process, even when using a temporary path.
    if os.getenv("TURSO_DATABASE_URL") or os.getenv("TURSO_AUTH_TOKEN"):
        raise ValueError("disposable quota repository requires local-only configuration")
    store = SourceDiscoveryStore(SQLiteRepository(Path(directory) / "quota.db"))
    with store.repository.connect() as conn:
        for row in rows:
            conn.execute(
                "INSERT INTO source_discovery_cursors "
                "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?)",
                (row.discovery_source, row.query_id, row.crawl_id, row.page, row.pages, row.updated_at),
            )
    return store


def _export(store: SourceDiscoveryStore) -> bytes:
    with store.repository.connect() as conn:
        rows = tuple(CursorImage(*tuple(row)) for row in conn.execute(
            "SELECT discovery_source,query_id,crawl_id,page,pages,updated_at "
            "FROM source_discovery_cursors WHERE discovery_source=? "
            "OR (discovery_source IN (?,?) AND query_id=?)",
            (SHARED_INDEX_QUOTA_SOURCE, PEGEL_COOLDOWN_SOURCE, "free-index:yubhub", PEGEL_COOLDOWN_KEY)).fetchall())
    return encode_counter_checkpoint(rows)


def _floor_only(checkpoint: bytes, *, now: datetime, floor: ProviderFloor) -> bytes:
    """Use the original transition to retain a newer verified floor, atomically."""
    with TemporaryDirectory(prefix="jobsift-quota-floor-") as directory:
        store = _restore(directory, checkpoint)
        guard = SharedIndexQuota(store, clock=lambda: now)
        with store.repository.connect() as conn:
            at = guard._begin(conn)
            state = guard._state(conn, at)
            new_day = _apply_floor(state, at, floor)
            guard._save(conn, state, at, new_day=new_day)
        return _export(store)


def propose_slot_charge(checkpoint: bytes, plan: SlotQuotaPlan, *,
                        now: datetime, floor: ProviderFloor) -> SlotChargeProposal:
    """Charge exact preplanned maxima on an isolated predecessor copy.

    No charge is usable until the whole new checkpoint is acknowledged by its
    real authoritative journal. If any step is denied, expose no receipts;
    discard only tentative local reservations (never sent or acknowledged),
    retain previously durable reservations and the latest verified floor.
    """
    now = _utc(now)
    scope = _scope(plan, now)
    with TemporaryDirectory(prefix="jobsift-quota-slot-") as directory:
        store = _restore(directory, checkpoint)
        guard = SharedIndexQuota(store, clock=lambda: now)
        reservations = []
        for ordinal, attempt in enumerate(plan.attempts):
            receipt = guard.reserve(scope, ordinal=ordinal, source=attempt.source,
                                   max_records=attempt.maximum_records,
                                   floor=floor, require_bootstrapped=True)
            if receipt is None:
                return SlotChargeProposal(_floor_only(checkpoint, now=now, floor=floor),
                                          (), guard.last_denial)
            reservations.append(receipt)
        return SlotChargeProposal(_export(store), tuple(reservations), None)


@dataclass(frozen=True)
class SlotSettlementProposal:
    checkpoint: bytes = field(repr=False)
    settled_count: int
    held_count: int
    admission_authority: bool = False


def propose_slot_settlement(checkpoint: bytes,
                            receipts: tuple[tuple[Reservation, int], ...], *,
                            now: datetime, floor: ProviderFloor) -> SlotSettlementProposal:
    """Apply only independently authenticated exact receipts; not their issuer.

    Unknown/unissued calls stay pending. Existing overrun/rollover accounting
    is preserved. If the checkpoint cannot represent resulting late settlement
    safely, fail closed; an external continuity/reconciliation path is needed.
    """
    now = _utc(now)
    if type(receipts) is not tuple or len(receipts) > MAX_RUN_REQUESTS:
        raise ValueError("bounded settlement receipts required")
    identities = set()
    scope = None
    for item in receipts:
        if (type(item) is not tuple or len(item) != 2 or type(item[0]) is not Reservation
                or item[0].bootstrap or not _integer(item[1])):
            raise ValueError("exact authenticated receipt required")
        reservation, _ = item
        _scope_day(reservation.scope)
        if (type(reservation.bootstrap) is not bool or not _uuid4(reservation.token)
                or reservation.source not in {"headcountlabs", "pegel"}
                or not _integer(reservation.ordinal, limit=reservation.scope.request_cap - 1)
                or not _integer(reservation.max_records, limit=reservation.scope.record_cap)
                or not reservation.max_records):
            raise ValueError("invalid settlement receipt")
        if scope is None:
            scope = reservation.scope
        if reservation.scope != scope or reservation.ordinal in identities:
            raise ValueError("duplicate or mixed-slot settlement")
        identities.add(reservation.ordinal)
    with TemporaryDirectory(prefix="jobsift-quota-settle-") as directory:
        guard = SharedIndexQuota(_restore(directory, checkpoint), clock=lambda: now)
        accepted = 0
        for reservation, actual in receipts:
            if guard.settle(reservation, actual_records=actual, floor=floor):
                accepted += 1
        return SlotSettlementProposal(_export(guard.store), accepted, len(receipts) - accepted)


@dataclass(frozen=True)
class SlotPegelCooldownProposal:
    checkpoint: bytes = field(repr=False)
    # A rate-limited response never confirms zero records or grants egress.
    admission_authority: bool = False


def propose_pegel_cooldown(checkpoint: bytes, plan: SlotQuotaPlan, reservation: Reservation, *,
                           now: datetime, retry_after_seconds: int) -> SlotPegelCooldownProposal:
    """Persist one independently authenticated exact 429 while retaining its debit.

    The future protected caller must authenticate the physical response and
    parse Retry-After against the configured provider policy; this transition
    cannot authorize a request or prove that zero records were charged.
    """
    now = _utc(now)
    scope = _scope(plan, now)
    if (plan.attempts != (PlannedQuotaAttempt("headcountlabs", 50), PlannedQuotaAttempt("pegel", 10))
            or type(reservation) is not Reservation or type(reservation.scope) is not RunScope
            or reservation.scope != scope or reservation.ordinal != 1 or reservation.max_records != 10
            or reservation.source != "pegel" or reservation.bootstrap is not False
            or not _uuid4(reservation.token)
            or not _integer(reservation.ordinal, limit=len(plan.attempts) - 1)
            or not _integer(reservation.max_records, limit=scope.record_cap)
            or not reservation.max_records
            or plan.attempts[reservation.ordinal] != PlannedQuotaAttempt("pegel", reservation.max_records)
            or not _integer(retry_after_seconds, limit=MAX_PEGEL_COOLDOWN_SECONDS)
            or retry_after_seconds < 1):
        raise ValueError("exact pending Pegel receipt and bounded cooldown required")
    with TemporaryDirectory(prefix="jobsift-quota-pegel-hold-") as directory:
        store = _restore(directory, checkpoint)
        guard = SharedIndexQuota(store, clock=lambda: now)
        with store.repository.connect() as conn:
            at = guard._begin(conn)
            run = guard._run(conn, "run:" + reservation.scope.run_id, reservation.scope)
            if (run is None or len(run["attempts"]) != 2
                    or run["attempts"][0][1:3] != ["headcountlabs", 50]
                    or run["attempts"][0][4] is not False
                    or not _integer(run["attempts"][0][3], limit=50)
                    or run["attempts"][reservation.ordinal] != [
                        reservation.token, "pegel", reservation.max_records, None, False]):
                raise ValueError("Pegel cooldown receipt mismatch")
            # Existing state validation ensures pending counters are consistent;
            # this transition leaves the entire debit and attempt unchanged.
            state = guard._state(conn, at)
            if _utc(datetime.fromisoformat(state["last_at"])) > at:
                raise ValueError("Pegel cooldown clock regressed")
            until = at + timedelta(seconds=retry_after_seconds)
            existing = conn.execute(
                "SELECT crawl_id,page,pages,updated_at FROM source_discovery_cursors "
                "WHERE discovery_source=? AND query_id=?",
                (PEGEL_COOLDOWN_SOURCE, PEGEL_COOLDOWN_KEY),
            ).fetchone()
            if existing is not None:
                previous, observed = _pegel_cooldown_until(*tuple(existing))
                if observed > at:
                    raise ValueError("Pegel cooldown clock regressed")
                # Exactly one Pegel permit exists in the immutable combined
                # slot. The observed hour durably consumes its 429 hold,
                # even when that hold has since expired within the hour.
                if observed.replace(minute=0, second=0, microsecond=0) == plan.original_hour:
                    raise ValueError("Pegel cooldown receipt already consumed")
                until = max(until, previous)
            payload = _encode({"until": until.isoformat(), "reason": "http_429",
                               "seconds": int((until - at).total_seconds())})
            _pegel_cooldown_until(payload, 0, 1, at.isoformat())
            conn.execute(
                "INSERT INTO source_discovery_cursors "
                "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(discovery_source,query_id) DO UPDATE SET "
                "crawl_id=excluded.crawl_id,updated_at=excluded.updated_at",
                (PEGEL_COOLDOWN_SOURCE, PEGEL_COOLDOWN_KEY, payload, 0, 1, at.isoformat()),
            )
        return SlotPegelCooldownProposal(_export(store))


def _bootstrap_scope(now: datetime) -> RunScope:
    day = now.date().isoformat()
    identity = UUID(bytes=hashlib.sha256(f"jobsift-index-bootstrap-v1:{day}".encode()).digest()[:16], version=4)
    return RunScope(f"{day}:{identity}", 0, 1)


def propose_daily_bootstrap_charge(checkpoint: bytes, *, now: datetime,
                                   floor: ProviderFloor) -> SlotChargeProposal:
    """Propose one exact zero-record daily analytics charge on an existing checkpoint.

    Never initialize from an empty or guessed predecessor. An independently
    authenticated current floor and durable journal acknowledgement are required;
    the returned accounting proposal itself grants no egress authority.
    """
    now = _utc(now)
    with TemporaryDirectory(prefix="jobsift-quota-bootstrap-") as directory:
        guard = SharedIndexQuota(_restore(directory, checkpoint), clock=lambda: now)
        permit = guard.reserve(_bootstrap_scope(now), ordinal=0, source="headcountlabs",
                               max_records=0, floor=floor, bootstrap=True, require_bootstrapped=True)
        if permit is not None and not permit.bootstrap:
            # A ready old marker can otherwise allow another analytics charge.
            # The tentative request was never sent, so keep only the verified floor.
            return SlotChargeProposal(_floor_only(checkpoint, now=now, floor=floor),
                                      (), QuotaDenial.REPLAY_OR_ORDER)
        return SlotChargeProposal(_export(guard.store), (permit,) if permit else (), guard.last_denial)


def propose_continuity_bootstrap_charge(checkpoint: bytes, *, now: datetime,
                                        standing_account_scope_verified: bool) -> SlotChargeProposal:
    """Reserve the single zero-record daily analytics request before its floor exists.

    The trusted hosted issuer independently verifies standing sole-account scope,
    prior history and paid usage disabled. No floor is guessed and no subsequent
    list reservation can be issued while the resulting bootstrap is pending.
    """
    now = _utc(now)
    if standing_account_scope_verified is not True:
        raise ValueError("current-day bootstrap scope unavailable")
    rows = decode_counter_checkpoint(checkpoint)
    state = _decode(next(row.crawl_id for row in rows if row.query_id == "__state__"), 1024)
    marker = next((_decode(row.crawl_id, 1024) for row in rows if row.query_id == "__bootstrap__"), None)
    if state["pegel_requests"] or state["pegel_pending"] or state["pegel_confirmed"]:
        raise ValueError("staged Headcount-only scope unavailable")
    if marker is not None and marker["day"] == now.date().isoformat():
        return SlotChargeProposal(checkpoint, (), QuotaDenial.REPLAY_OR_ORDER if marker["ready"] else QuotaDenial.BOOTSTRAP_HELD)
    with TemporaryDirectory(prefix="jobsift-quota-recurring-bootstrap-") as directory:
        guard = SharedIndexQuota(_restore(directory, checkpoint), clock=lambda: now)
        permit = guard.reserve(_bootstrap_scope(now), ordinal=0, source="headcountlabs", max_records=0,
                               floor=None, bootstrap=True, require_bootstrapped=True, allow_unknown_bootstrap=True)
        if permit is not None and permit.bootstrap is not True:
            raise ValueError("unconfirmed daily bootstrap held")
        return SlotChargeProposal(_export(guard.store), (permit,) if permit else (), guard.last_denial)


def propose_daily_bootstrap_settlement(checkpoint: bytes, reservation: Reservation, *,
                                       actual_records: int, now: datetime,
                                       floor: ProviderFloor) -> SlotSettlementProposal:
    """Settle only the exact current-day bootstrap receipt; uncertain stays held."""
    now = _utc(now)
    if (type(reservation) is not Reservation or reservation.bootstrap is not True
            or reservation.scope != _bootstrap_scope(now) or reservation.ordinal != 0
            or reservation.source != "headcountlabs" or reservation.max_records != 0
            or not _uuid4(reservation.token) or not _integer(actual_records)):
        raise ValueError("exact current-day bootstrap receipt required")
    with TemporaryDirectory(prefix="jobsift-quota-bootstrap-settle-") as directory:
        guard = SharedIndexQuota(_restore(directory, checkpoint), clock=lambda: now)
        accepted = guard.settle(reservation, actual_records=actual_records, floor=floor)
        return SlotSettlementProposal(_export(guard.store), int(accepted), int(not accepted))
