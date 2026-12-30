"""Pure V3 checkpoint transitions for separately admitted source scopes.

Only a previously authenticated V3 image can use this accounting. The
protected hosted writer still has no V3 operation authority; these functions
perform no source request, migration, GitHub action or database operation
outside a disposable SQLite copy.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory

from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_journal import _sha
from job_scout.storage.shared_index_quota import (
    MAX_RUN_REQUESTS,
    ProviderFloor,
    Reservation,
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
from job_scout.storage.shared_index_slot_checkpoint import (
    SlotChargeProposal,
    SlotQuotaPlan,
    SlotSettlementProposal,
    _bootstrap_scope,
    _export,
    _restore,
    _scope,
)
from job_scout.storage.shared_quota_v2_preview import (
    ProposedSource,
    proposed_counter_prefix,
    validate_proposed_v2_aggregate,
)


class _RestoredV2Quota(SharedIndexQuota):
    """No independent live store; instantiated only on a verified restored image."""

    _sources = frozenset(source.value for source in ProposedSource)
    _prefixes = ("hcl", "pegel", "yub")
    _requires_existing_state = True

    @staticmethod
    def _validate_aggregate(value):
        validate_proposed_v2_aggregate(value)
        return _utc(datetime.fromisoformat(value["last_at"]))

    @staticmethod
    def _counter_prefix(source):
        return proposed_counter_prefix(ProposedSource(source))

    def _source_request_limit(self, source):
        return {"pegel": 60, "yubhub": 30}.get(source)

    def _source_admission_held(self, connection, source, now):
        if source not in {"pegel", "yubhub"}:
            return False
        row = connection.execute(
            "SELECT crawl_id,page,pages,updated_at FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            ("free-index:" + source, "__cooldown__"),
        ).fetchone()
        if row is None:
            return False
        until, observed = _pegel_cooldown_until(*tuple(row))
        if observed > now or (source == "yubhub" and (until - observed).total_seconds() < 600):
            raise ValueError("source cooldown held")
        return now < until


@dataclass(frozen=True, repr=False)
class V3SlotAdmission:
    """Protected host evidence only; this data object alone grants no request."""

    original_hour: datetime
    plan_sha256: str = field(repr=False)
    source_grants: tuple[tuple[ProposedSource, str], ...] = field(repr=False)
    verified_at: datetime
    expires_at: datetime


def _v3_state(checkpoint):
    rows = decode_counter_checkpoint(checkpoint)
    state = _decode(next(row.crawl_id for row in rows if row.query_id == "__state__"), 1024)
    validate_proposed_v2_aggregate(state)
    return state


def v3_plan_digest(plan):
    if type(plan) is not SlotQuotaPlan:
        raise ValueError("V3 exact plan held")
    return hashlib.sha256(
        _encode(
            {
                "original_hour": _utc(plan.original_hour).isoformat(),
                "attempts": [[item.source, item.maximum_records] for item in plan.attempts],
            }
        ).encode()
    ).hexdigest()


def _authorize(plan, admission, now):
    if (
        type(admission) is not V3SlotAdmission
        or type(plan) is not SlotQuotaPlan
        or _utc(admission.original_hour) != _utc(plan.original_hour)
        or not admission.original_hour
        <= _utc(admission.verified_at)
        <= now
        < _utc(admission.expires_at)
        <= admission.original_hour + timedelta(hours=1)
        or not _sha(admission.plan_sha256, 64)
        or admission.plan_sha256 != v3_plan_digest(plan)
        or type(admission.source_grants) is not tuple
        or not admission.source_grants
    ):
        raise ValueError("V3 scope held")
    allowed = set()
    for source, grant in admission.source_grants:
        if type(source) is not ProposedSource or source.value in allowed or not _sha(grant, 64):
            raise ValueError("V3 source scope held")
        allowed.add(source.value)
    attempt_sources = [item.source for item in plan.attempts]
    if allowed != set(attempt_sources) or len(attempt_sources) != len(allowed):
        raise ValueError("V3 requires one exact request per admitted source per slot")


def _floor_only_v3(checkpoint, *, now, floor):
    with TemporaryDirectory(prefix="jobsift-v3-floor-") as directory:
        store = _restore(directory, checkpoint)
        guard = _RestoredV2Quota(store, clock=lambda: now)
        with store.repository.connect() as c:
            at = guard._begin(c)
            state = guard._state(c, at)
            new_day = _apply_floor(
                state, at, floor, validate=guard._validate_aggregate, prefixes=guard._prefixes
            )
            guard._save(c, state, at, new_day=new_day)
        return _export(store)


def propose_v3_slot_charge(checkpoint, plan, *, now, floor, admission):
    now = _utc(now)
    _v3_state(checkpoint)
    _authorize(plan, admission, now)
    scope = _scope(plan, now, allow_yub=True)
    with TemporaryDirectory(prefix="jobsift-v3-charge-") as directory:
        store = _restore(directory, checkpoint)
        guard = _RestoredV2Quota(store, clock=lambda: now)
        reservations = []
        for ordinal, attempt in enumerate(plan.attempts):
            permit = guard.reserve(
                scope,
                ordinal=ordinal,
                source=attempt.source,
                max_records=attempt.maximum_records,
                floor=floor,
                require_bootstrapped=True,
            )
            if permit is None:
                return SlotChargeProposal(
                    _floor_only_v3(checkpoint, now=now, floor=floor), (), guard.last_denial
                )
            reservations.append(permit)
        return SlotChargeProposal(_export(store), tuple(reservations), None)


def propose_v3_slot_settlement(checkpoint, receipts, *, now, floor):
    now = _utc(now)
    _v3_state(checkpoint)
    if type(receipts) is not tuple or len(receipts) > MAX_RUN_REQUESTS:
        raise ValueError("V3 exact settlement held")
    ids = set()
    scope = None
    for item in receipts:
        if (
            type(item) is not tuple
            or len(item) != 2
            or type(item[0]) is not Reservation
            or item[0].bootstrap is not False
            or not _integer(item[1])
        ):
            raise ValueError("V3 exact settlement held")
        reservation, _ = item
        _scope_day(reservation.scope)
        if (
            not _uuid4(reservation.token)
            or reservation.source not in _RestoredV2Quota._sources
            or not _integer(reservation.ordinal, limit=reservation.scope.request_cap - 1)
            or not _integer(reservation.max_records, limit=reservation.scope.record_cap)
            or not reservation.max_records
        ):
            raise ValueError("V3 exact settlement held")
        if scope is None:
            scope = reservation.scope
        if reservation.scope != scope or reservation.ordinal in ids:
            raise ValueError("V3 exact settlement held")
        ids.add(reservation.ordinal)
    with TemporaryDirectory(prefix="jobsift-v3-settle-") as directory:
        guard = _RestoredV2Quota(_restore(directory, checkpoint), clock=lambda: now)
        accepted = 0
        for receipt, actual in receipts:
            if guard.settle(receipt, actual_records=actual, floor=floor):
                accepted += 1
        return SlotSettlementProposal(_export(guard.store), accepted, len(receipts) - accepted)


def propose_v3_bootstrap_charge(
    checkpoint, *, now, floor: ProviderFloor | None, standing_scope_verified: bool
):
    now = _utc(now)
    _v3_state(checkpoint)
    if standing_scope_verified is not True:
        raise ValueError("V3 bootstrap scope held")
    with TemporaryDirectory(prefix="jobsift-v3-bootstrap-") as directory:
        guard = _RestoredV2Quota(_restore(directory, checkpoint), clock=lambda: now)
        permit = guard.reserve(
            _bootstrap_scope(now),
            ordinal=0,
            source="headcountlabs",
            max_records=0,
            floor=floor,
            bootstrap=True,
            require_bootstrapped=True,
            allow_unknown_bootstrap=floor is None,
        )
        if permit is not None and permit.bootstrap is not True:
            raise ValueError("V3 bootstrap scope held")
        return SlotChargeProposal(
            _export(guard.store), (permit,) if permit else (), guard.last_denial
        )


def propose_v3_bootstrap_settlement(checkpoint, reservation, *, actual_records, now, floor):
    now = _utc(now)
    _v3_state(checkpoint)
    if (
        type(reservation) is not Reservation
        or reservation.bootstrap is not True
        or reservation.scope != _bootstrap_scope(now)
        or reservation.ordinal != 0
        or reservation.source != "headcountlabs"
        or reservation.max_records != 0
        or not _uuid4(reservation.token)
        or not _integer(actual_records)
    ):
        raise ValueError("V3 bootstrap settlement held")
    with TemporaryDirectory(prefix="jobsift-v3-bootstrap-settle-") as directory:
        guard = _RestoredV2Quota(_restore(directory, checkpoint), clock=lambda: now)
        accepted = guard.settle(reservation, actual_records=actual_records, floor=floor)
        return SlotSettlementProposal(_export(guard.store), int(accepted), int(not accepted))


@dataclass(frozen=True)
class V3CooldownProposal:
    checkpoint: bytes = field(repr=False)
    admission_authority: bool = False


def propose_v3_source_cooldown(
    checkpoint, plan, reservation, *, now, observed_at, retry_after_seconds, admission
):
    """An exact admitted pending request's independently authenticated 429.

    Preserve its full debit; only the source-wide bounded hold may change.
    """
    now = _utc(now)
    observed_at = _utc(observed_at)
    if not observed_at <= now <= observed_at + timedelta(minutes=1):
        raise ValueError("V3 authenticated cooldown observation expired")
    _v3_state(checkpoint)
    _authorize(plan, admission, observed_at)
    scope = _scope(plan, observed_at, allow_yub=True)
    if (
        type(reservation) is not Reservation
        or reservation.scope != scope
        or reservation.source not in {"pegel", "yubhub"}
        or reservation.bootstrap is not False
        or not _uuid4(reservation.token)
        or not _integer(reservation.ordinal, limit=len(plan.attempts) - 1)
        or not _integer(reservation.max_records, limit=scope.record_cap)
        or not reservation.max_records
        or plan.attempts[reservation.ordinal].source != reservation.source
        or plan.attempts[reservation.ordinal].maximum_records != reservation.max_records
        or not _integer(retry_after_seconds, limit=86_400)
        or retry_after_seconds < (600 if reservation.source == "yubhub" else 1)
    ):
        raise ValueError("V3 exact cooldown held")
    namespace = "free-index:" + reservation.source
    with TemporaryDirectory(prefix="jobsift-v3-cooldown-") as directory:
        store = _restore(directory, checkpoint)
        guard = _RestoredV2Quota(store, clock=lambda: now)
        with store.repository.connect() as c:
            at = guard._begin(c)
            state = guard._state(c, at)
            if _utc(datetime.fromisoformat(state["last_at"])) > observed_at:
                raise ValueError("V3 cooldown clock regressed")
            run = guard._run(c, "run:" + reservation.scope.run_id, reservation.scope)
            if (
                run is None
                or reservation.ordinal >= len(run["attempts"])
                or run["attempts"][reservation.ordinal]
                != [reservation.token, reservation.source, reservation.max_records, None, False]
            ):
                raise ValueError("V3 cooldown receipt mismatch")
            proposed = observed_at + timedelta(seconds=retry_after_seconds)
            old = c.execute(
                "SELECT crawl_id,page,pages,updated_at FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                (namespace, "__cooldown__"),
            ).fetchone()
            if old is not None:
                until, observed = _pegel_cooldown_until(*tuple(old))
                if observed > observed_at:
                    raise ValueError("V3 cooldown clock regressed")
                if observed.replace(minute=0, second=0, microsecond=0) == plan.original_hour:
                    raise ValueError("V3 cooldown receipt already consumed")
                proposed = max(until, proposed)
            c.execute(
                "INSERT INTO source_discovery_cursors (discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(discovery_source,query_id) DO UPDATE SET crawl_id=excluded.crawl_id,updated_at=excluded.updated_at",
                (
                    namespace,
                    "__cooldown__",
                    _encode(
                        {
                            "until": proposed.isoformat(),
                            "reason": "http_429",
                            "seconds": int((proposed - observed_at).total_seconds()),
                        }
                    ),
                    0,
                    1,
                    observed_at.isoformat(),
                ),
            )
        return V3CooldownProposal(_export(store))
