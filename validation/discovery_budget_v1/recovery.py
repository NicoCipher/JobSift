"""Offline split between still-fresh protection and strictly overdue recovery."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from validation.discovery_budget_v1.replay import (
    ADMISSION_MAX_AGE,
    MAX_LOGICAL_CHECKS,
    ActiveBoard,
    FutureOpportunity,
    ShadowPlan,
    UncheckedBoard,
    _aware,
    plan_discovery_budget,
)

# A deliberately small shadow allowance, at most 15 of the existing 300.
FIRST_PROBE_CAP = 15


@dataclass(frozen=True)
class ExpiredBoard:
    identity: str
    last_active_checked_at: datetime


@dataclass(frozen=True)
class RecoverySplit:
    plan: ShadowPlan
    already_spent_now: int | None
    recover_now: tuple[str, ...] = ()
    recovery_waiting: int | None = None

    @property
    def total_logical_checks_now(self) -> int | None:
        if self.already_spent_now is None:
            return None
        return (
            self.already_spent_now + self.plan.logical_checks_now + len(self.recover_now)
        )


def plan_recovery_split(
    *,
    now: datetime,
    active: tuple[ActiveBoard, ...],
    expired: tuple[ExpiredBoard, ...] | None,
    unchecked: tuple[UncheckedBoard, ...],
    future_slots: tuple[FutureOpportunity, ...] | None,
    completion_slack: timedelta | None = None,
    current_already_spent: int | None = None,
    snapshot_quality: Literal["complete", "fallback", "unknown"] = "unknown",
    recovery_quality: Literal["complete", "fallback", "unknown"] = "unknown",
    timeline_proven: bool = False,
    capacity: int = MAX_LOGICAL_CHECKS,
    enabled: bool = False,
) -> RecoverySplit:
    """Reorder only positively identified overdue work after protecting fresh evidence.

    The complete fresh overlay is protected without relying on an assumed yield
    score. Expired identities require their own positive prior-active evidence.
    This one-cycle model must not be used as a live slot permit.
    """
    if type(capacity) is not int or not 1 <= capacity <= MAX_LOGICAL_CHECKS:
        raise ValueError("capacity must be between one and 300 logical checks")
    if current_already_spent is not None and (
        type(current_already_spent) is not int
        or not 0 <= current_already_spent <= capacity
    ):
        raise ValueError("already-spent logical checks must be within current capacity")
    spent = current_already_spent
    if enabled is not True:
        return RecoverySplit(ShadowPlan("disabled", "offline opt-in required", capacity), spent)

    def unproven(reason: str) -> RecoverySplit:
        return RecoverySplit(ShadowPlan("unproven", reason, capacity), spent)

    if spent is None:
        return unproven("current slot consumption is not proved")
    if snapshot_quality != "complete" or recovery_quality != "complete" or expired is None:
        return unproven("complete, separate protected and recovery evidence required")
    if not _aware(now):
        return unproven("timezone-aware planning time required")
    now = now.astimezone(UTC)
    identities = [board.identity for board in (*active, *expired, *unchecked)]
    if any(not isinstance(key, str) or not key.strip() or key != key.strip() for key in identities):
        return unproven("invalid board identity")
    if len(identities) != len({key.casefold() for key in identities}):
        return unproven("overlapping or ambiguous board identities")
    if any(not _aware(board.checked_at) or board.expires_at < now for board in active):
        return unproven("protected evidence is unknown or already expired")
    if any(
        not _aware(board.last_active_checked_at)
        or board.last_active_checked_at.astimezone(UTC) + ADMISSION_MAX_AGE >= now
        for board in expired
    ):
        return unproven("recovery requires strictly expired prior-active evidence")

    # Count every protected renewal first, including those requiring a later
    # opportunity. Only a feasible complete schedule can move the bounded
    # first-probe lane ahead of known overdue recovery.
    plan = plan_discovery_budget(
        now=now,
        active=active,
        unchecked=unchecked,
        future_slots=future_slots,
        completion_slack=completion_slack,
        snapshot_quality=snapshot_quality,
        timeline_proven=timeline_proven,
        capacity=capacity,
        current_already_spent=spent,
        first_probe_ceiling=min(FIRST_PROBE_CAP, capacity // 20),
        enabled=True,
    )
    if plan.status != "feasible":
        return RecoverySplit(plan, spent, recovery_waiting=len(expired))

    free = capacity - spent - plan.logical_checks_now
    recovery = sorted(
        expired, key=lambda board: (board.last_active_checked_at.astimezone(UTC), board.identity)
    )
    selected = tuple(board.identity for board in recovery[:free])
    return RecoverySplit(plan, spent, selected, len(expired) - len(selected))
