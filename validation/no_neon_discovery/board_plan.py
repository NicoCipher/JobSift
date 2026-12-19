"""Pure planning for an isolated, rate-aware discovery and board-review cycle."""

from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

PROVIDERS = frozenset({
    "greenhouse", "ashby", "lever", "smartrecruiters", "workable",
    "personio", "teamtailor", "recruitee", "pinpoint", "breezy",
})


@dataclass(frozen=True)
class BoardEvidence:
    identity: str
    source: str
    next_check: datetime
    is_unseen: bool
    verified_recent_unique: int
    recent_requests: int


def plan_boards(rows, now, *, capacity, exploration_slots=1):
    """Select bounded board checks; input must come from reviewed evidence."""
    if (not 0 <= exploration_slots <= capacity <= 50
            or now.utcoffset() is None):
        raise ValueError("invalid board plan bounds")
    seen, eligible = set(), []
    for row in rows:
        key = row.identity.casefold()
        if (
            row.next_check.utcoffset() is None or key in seen
            or not key.startswith(row.source + ":")
            or not 0 <= row.recent_requests
            or not 0 <= row.verified_recent_unique
            or (row.verified_recent_unique and not row.recent_requests)
            or (row.is_unseen and (row.recent_requests or row.verified_recent_unique))
        ):
            raise ValueError("invalid or duplicate board evidence")
        seen.add(key)
        if row.source in PROVIDERS and row.next_check <= now:
            eligible.append(row)
    unseen = sorted(
        (r for r in eligible if r.is_unseen), key=lambda r: (r.next_check, r.identity)
    )
    known = sorted(
        (r for r in eligible if not r.is_unseen),
        key=lambda r: (
            -Fraction(r.verified_recent_unique, max(r.recent_requests, 1)),
            r.next_check, r.identity,
        ),
    )
    explore = unseen[:exploration_slots]
    return tuple(known[:capacity - len(explore)] + explore)


def plan_by_provider(rows, now, *, provider_caps, global_cap):
    """Protect each provider's budget so one large source cannot take every slot."""
    if (
        type(global_cap) is not int or not 0 <= global_cap <= 50
        or not set(provider_caps) <= PROVIDERS
        or any(type(cap) is not int or cap < 0 for cap in provider_caps.values())
        or sum(provider_caps.values()) > global_cap
    ):
        raise ValueError("invalid provider budgets")
    grouped = {source: [] for source in provider_caps}
    for row in rows:
        if row.source in grouped:
            grouped[row.source].append(row)
    return {
        source: plan_boards(
            grouped[source], now, capacity=cap, exploration_slots=min(1, cap // 2),
        )
        for source, cap in sorted(provider_caps.items())
    }
