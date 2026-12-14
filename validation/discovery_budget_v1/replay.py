"""Offline, opt-in counterfactual for fixed-budget discovery health checks.

No workflow, network, persistence, admission, or delivery caller uses this.
A reserved renewal is a planned check, not evidence of provider success.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Literal

MAX_LOGICAL_CHECKS = 300
ADMISSION_MAX_AGE = timedelta(hours=48)
RECHECK_AGE = timedelta(hours=24)
EXPIRY_GUARD = timedelta(hours=6)


@dataclass(frozen=True)
class ActiveBoard:
    identity: str
    checked_at: datetime

    @property
    def due_at(self) -> datetime:
        return self.checked_at.astimezone(UTC) + RECHECK_AGE

    @property
    def expires_at(self) -> datetime:
        return self.checked_at.astimezone(UTC) + ADMISSION_MAX_AGE


@dataclass(frozen=True)
class UncheckedBoard:
    identity: str
    discovered_at: datetime


@dataclass(frozen=True)
class FutureOpportunity:
    starts_at: datetime
    unused_checks: int


@dataclass(frozen=True)
class ShadowPlan:
    status: Literal["disabled", "unproven", "infeasible", "feasible"]
    reason: str
    logical_capacity_per_slot: int
    urgent_existing: int | None = None
    renew_now: tuple[str, ...] = ()
    probe_now: tuple[str, ...] = ()
    future_renewals: tuple[tuple[datetime, tuple[str, ...]], ...] = ()
    unprotected: tuple[str, ...] = ()

    @property
    def logical_checks_now(self) -> int:
        return len(self.renew_now) + len(self.probe_now)


def _aware(value: datetime) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _allocate(
    boards: tuple[ActiveBoard, ...],
    slots: tuple[datetime, ...],
    *,
    available_checks: tuple[int, ...],
    completion_slack: timedelta,
) -> tuple[tuple[tuple[str, ...], ...], tuple[str, ...]]:
    """EDF is feasible for unit checks with release times and strict deadlines."""
    ordered = sorted((b.due_at, b.expires_at, b.identity) for b in boards)
    waiting: list[tuple[datetime, str]] = []
    missed: list[str] = []
    reservations: list[tuple[str, ...]] = []
    pos = 0
    for slot, available in zip(slots, available_checks, strict=True):
        complete_by = slot + completion_slack
        chosen: list[str] = []
        while pos < len(ordered) and ordered[pos][0] <= slot:
            _, expiry, identity = ordered[pos]
            pos += 1
            # Preserve the live urgent guard even if an unusual short gap in
            # the fixture provides another chance before actual expiry.
            if len(slots) > 1 and expiry <= slots[0] + EXPIRY_GUARD:
                expiry = min(expiry, slots[1] + completion_slack)
            heapq.heappush(waiting, (expiry, identity))
        # Every admitted check, including the last one and permitted retries,
        # needs the whole attested window to finish strictly before expiry.
        while waiting and waiting[0][0] <= complete_by:
            missed.append(heapq.heappop(waiting)[1])
        while waiting and len(chosen) < available:
            chosen.append(heapq.heappop(waiting)[1])
        reservations.append(tuple(chosen))
    missed.extend(identity for _, identity in waiting)
    missed.extend(identity for _, _, identity in ordered[pos:])
    return tuple(reservations), tuple(sorted(missed))


def plan_discovery_budget(
    *,
    now: datetime,
    active: tuple[ActiveBoard, ...],
    unchecked: tuple[UncheckedBoard, ...],
    # Evidence from an explicit offline fixture, NOT inferred from cron.
    future_slots: tuple[FutureOpportunity, ...] | None,
    completion_slack: timedelta | None = None,
    snapshot_quality: Literal["complete", "fallback", "unknown"] = "unknown",
    timeline_proven: bool = False,
    capacity: int = MAX_LOGICAL_CHECKS,
    current_already_spent: int | None = None,
    first_probe_ceiling: int | None = None,
    enabled: bool = False,
) -> ShadowPlan:
    """Reserve known existing freshness before proposing first-probe slots.

    Scope is one renewal cycle of this complete active snapshot only. Future
    windows, their effective unused checks, and a bound for the entire serial
    slot including retries must be supplied and attested by the replay; they
    are not promises. Unrelated reservations must already be accounted for.
    No first probe adds a board to the overlay or reserves its future renewal.
    Already-spent current capacity cannot be borrowed for another decision.
    """
    if not isinstance(capacity, int) or isinstance(capacity, bool) or not (
        1 <= capacity <= MAX_LOGICAL_CHECKS
    ):
        raise ValueError("capacity must be between one and 300 logical checks")
    if first_probe_ceiling is not None and (
        type(first_probe_ceiling) is not int or not 0 <= first_probe_ceiling <= capacity
    ):
        raise ValueError("first-probe ceiling must be within current capacity")
    if enabled is not True:
        return ShadowPlan("disabled", "offline opt-in required", capacity)
    if snapshot_quality != "complete":
        return ShadowPlan("unproven", "complete active snapshot required", capacity)
    if type(current_already_spent) is not int or not 0 <= current_already_spent <= capacity:
        return ShadowPlan("unproven", "current unused budget must be attested", capacity)
    if type(future_slots) is not tuple or timeline_proven is not True:
        return ShadowPlan("unproven", "proved opportunity timeline and budget required", capacity)
    if type(completion_slack) is not timedelta or not timedelta(0) < completion_slack < ADMISSION_MAX_AGE:
        return ShadowPlan("unproven", "positive attested completion and retry slack required", capacity)
    if not _aware(now) or any(
        type(slot) is not FutureOpportunity or not _aware(slot.starts_at)
        for slot in future_slots
    ):
        return ShadowPlan("unproven", "timezone-aware opportunity evidence required", capacity)
    if any(
        type(slot.unused_checks) is not int or not 1 <= slot.unused_checks <= capacity
        for slot in future_slots
    ):
        return ShadowPlan("unproven", "positive attested unused budget required per future slot", capacity)
    try:
        now = now.astimezone(UTC)
        future_starts = tuple(slot.starts_at.astimezone(UTC) for slot in future_slots)
        slots = (now, *future_starts)
        window_ends = tuple(start + completion_slack for start in slots)
        horizon = now + ADMISSION_MAX_AGE
    except (OverflowError, ValueError):
        return ShadowPlan("unproven", "opportunity timestamp out of range", capacity)
    if any(right <= left for left, right in pairwise(slots)) or any(
        start < previous_end for previous_end, start in zip(window_ends[:-1], future_starts, strict=True)
    ) or any(start >= horizon for start in future_starts):
        return ShadowPlan("unproven", "overlapping, nonmonotonic or out-of-horizon opportunity", capacity)
    future_budgets = tuple(slot.unused_checks for slot in future_slots)
    current_unused = capacity - current_already_spent
    identities = [b.identity for b in (*active, *unchecked)]
    if any(not isinstance(key, str) or not key.strip() or key != key.strip() for key in identities):
        return ShadowPlan("unproven", "invalid board identity", capacity)
    if len(identities) != len(set(identities)):
        return ShadowPlan("unproven", "overlapping or repeated board identity", capacity)
    evidence_times = [b.checked_at for b in active] + [b.discovered_at for b in unchecked]
    if any(not _aware(at) or at.astimezone(UTC) > now for at in evidence_times):
        return ShadowPlan("unproven", "invalid board evidence time", capacity)

    urgent = sum(board.expires_at <= now + EXPIRY_GUARD for board in active)
    baseline, missing = _allocate(
        active, slots, available_checks=(current_unused, *future_budgets), completion_slack=completion_slack
    )
    if missing:
        return ShadowPlan(
            "infeasible",
            "existing renewals are not feasible in supplied planning windows even with no first probes",
            capacity,
            urgent,
            renew_now=baseline[0],
            future_renewals=tuple(zip(future_starts, baseline[1:], strict=True)),
            unprotected=missing,
        )

    # Feasibility is monotone: increasing today’s first-probe reservation
    # cannot create extra renewal capacity on any of the supplied windows.
    limit = capacity // 2
    if first_probe_ceiling is not None:
        limit = min(limit, first_probe_ceiling)
    low, high = 0, min(len(unchecked), limit, current_unused)
    chosen = baseline
    while low < high:
        trial = (low + high + 1) // 2
        assigned, missed = _allocate(
            active,
            slots,
            available_checks=(current_unused - trial, *future_budgets),
            completion_slack=completion_slack,
        )
        if missed:
            high = trial - 1
        else:
            low, chosen = trial, assigned

    candidates = sorted(unchecked, key=lambda b: (b.discovered_at.astimezone(UTC), b.identity))
    return ShadowPlan(
        "feasible",
        "existing renewals modeled before first probes; no admission decision",
        capacity,
        urgent,
        renew_now=chosen[0],
        probe_now=tuple(board.identity for board in candidates[:low]),
        future_renewals=tuple(zip(future_starts, chosen[1:], strict=True)),
    )
