"""Validate a bounded first-probe lane against explicitly reserved renewal work.

This is not a scheduler, a source for opportunity evidence, or a slot permit.
The normal discovery workflow never supplies this evidence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise

ADMISSION_AGE = timedelta(hours=48)
RENEWAL_AGE = timedelta(hours=24)
EXPIRY_GUARD = timedelta(hours=6)
MAX_LOGICAL_CHECKS = 300
MAX_FIRST_PROBES = 15
_HEALTH_SHA = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class RenewalOpportunity:
    starts_at: datetime
    complete_by: datetime
    unused_checks: int
    # Exact protected renewals reserved in this later opportunity; not a forecast.
    reserved: tuple[str, ...] = ()


@dataclass(frozen=True)
class RenewalBudgetEvidence:
    selected_at: datetime
    current: RenewalOpportunity
    future: tuple[RenewalOpportunity, ...]
    # Owner-attested substitutable recovery work; expiry alone is insufficient.
    deferrable_overdue: tuple[str, ...] = ()


def _utc(value: object) -> datetime | None:
    try:
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(UTC)
    except (OverflowError, TypeError, ValueError):
        pass
    return None


def validated_evidence(
    proof: RenewalBudgetEvidence | None,
    *,
    current: datetime,
    limit: int,
    admission_max_age_hours: int,
    expiry_guard_hours: int,
) -> RenewalBudgetEvidence | None:
    """Normalize all opportunity instants before validating the budget."""
    if proof is None:
        return None
    current_utc = _utc(current)
    if (
        type(proof) is not RenewalBudgetEvidence
        or not 1 <= limit <= MAX_LOGICAL_CHECKS
        or admission_max_age_hours != 48
        or expiry_guard_hours != 6
        or current_utc is None
        or _utc(proof.selected_at) != current_utc
        or type(proof.future) is not tuple
        or type(proof.deferrable_overdue) is not tuple
        or not proof.deferrable_overdue
        or len(proof.deferrable_overdue) > limit
        or any(
            type(identity) is not str or not identity or identity.strip() != identity
            for identity in proof.deferrable_overdue
        )
        or len({key.casefold() for key in proof.deferrable_overdue}) != len(proof.deferrable_overdue)
    ):
        return None
    windows = []
    for slot in (proof.current, *proof.future):
        if (
            type(slot) is not RenewalOpportunity
            or type(slot.unused_checks) is not int
            or not 1 <= slot.unused_checks <= MAX_LOGICAL_CHECKS
            or type(slot.reserved) is not tuple
            or any(type(identity) is not str or not identity for identity in slot.reserved)
            or len(set(slot.reserved)) != len(slot.reserved)
            or len(slot.reserved) > slot.unused_checks
        ):
            return None
        starts_at, complete_by = _utc(slot.starts_at), _utc(slot.complete_by)
        if starts_at is None or complete_by is None or not starts_at < complete_by:
            return None
        windows.append(replace(slot, starts_at=starts_at, complete_by=complete_by))
    # The narrow port cannot consume another owner's remaining portion of a
    # previously started invocation. The full existing capacity must be unused.
    current_slot, *future_slots = windows
    if (
        current_slot.starts_at != current_utc
        or current_slot.unused_checks != limit
        or current_slot.reserved
        or any(right.starts_at < left.complete_by for left, right in pairwise(windows))
    ):
        return None
    try:
        if windows[-1].complete_by >= current_utc + ADMISSION_AGE:
            return None
    except OverflowError:
        return None
    return replace(proof, selected_at=current_utc, current=current_slot, future=tuple(future_slots))


def _timestamps(rows, now: datetime) -> dict[str, datetime] | None:
    checked: dict[str, datetime] = {}
    folded: set[str] = set()
    for row in rows:
        identity = row["target_identity"]
        health_sha = row["latest_health_evidence_sha256"]
        if (
            type(health_sha) is not str
            or not _HEALTH_SHA.fullmatch(health_sha)
            or type(identity) is not str
            or not identity
            or identity.strip() != identity
            or identity.casefold() in folded
        ):
            return None
        try:
            value = _utc(datetime.fromisoformat(row["latest_health_checked_at"]))
            if value is None or value > now:
                return None
            checked[identity] = value
            folded.add(identity.casefold())
        except (OverflowError, TypeError, ValueError):
            return None
    return checked


def verified_first_probe_lane(
    selected,
    unchecked,
    previously_active,
    *,
    proof: RenewalBudgetEvidence,
    limit: int,
    now: datetime,
):
    """Preserve every non-overdue baseline choice; reuse existing queue order.

    An opportunity entails attested finish time *after durable health writes*.
    All currently fresh active proofs must fit in this current selection or in
    explicit future reservations. This does not predict provider success, infer
    a cron opportunity, or build another ranking engine.
    """
    now = _utc(now)
    if now is None:
        return selected
    checked = _timestamps(previously_active, now)
    if checked is None:
        return selected

    try:
        expires = {identity: at + ADMISSION_AGE for identity, at in checked.items()}
        due = {identity: at + RENEWAL_AGE for identity, at in checked.items()}
        urgent_by = now + EXPIRY_GUARD
    except OverflowError:
        return selected

    fresh = {identity for identity, at in expires.items() if at >= now}
    current = {
        row["target_identity"] for row, _ in selected
        if row["target_identity"] in fresh
    }
    if any(not due[key] <= now < proof.current.complete_by < expires[key] for key in current):
        return selected
    if any(expires[key] <= urgent_by for key in fresh - current):
        return selected

    reserved = set(current)
    for window in proof.future:
        for key in window.reserved:
            if (
                key not in fresh
                or key in reserved
                or not due[key] <= window.starts_at < window.complete_by < expires[key]
            ):
                return selected
            reserved.add(key)
    if reserved != fresh:
        return selected

    first_checks = sum(reason == "new_candidate" for _, reason in selected)
    first_allowance = min(MAX_FIRST_PROBES, limit // 20) - first_checks
    if first_allowance <= 0:
        return selected

    selected_ids = {row["target_identity"] for row, _ in selected}
    deferrable = set(proof.deferrable_overdue)
    if not deferrable <= (expires.keys() & selected_ids) - fresh:
        return selected
    protected = []
    keep = []
    overdue = []
    for row, reason in selected:
        identity = row["target_identity"]
        # Only due, formerly admitted, strictly expired, last-active choices
        # from the real existing expiry guard can fund the lane.
        if identity in current:
            protected.append((row, reason))
        elif reason == "expiry_guard" and identity in deferrable:
            overdue.append((row, reason))
        else:
            keep.append((row, reason))
    if not overdue:
        return selected

    known = {key.casefold() for key in checked}
    used = {row["target_identity"].casefold() for row, _ in selected}
    collisions: set[str] = set()
    seen: set[str] = set()
    for row in unchecked:
        folded = row["target_identity"].casefold()
        if folded in seen:
            collisions.add(folded)
        seen.add(folded)
    lane = []
    for row in unchecked:
        folded = row["target_identity"].casefold()
        if folded not in known and folded not in used and folded not in collisions:
            lane.append((row, "budget_first_probe"))
            used.add(folded)
        if len(lane) >= min(first_allowance, len(overdue)):
            break
    if not lane:
        return selected
    # Keep the old overdue order and defer the tail, not the oldest work.
    return protected + keep + lane + overdue[:len(overdue) - len(lane)]
