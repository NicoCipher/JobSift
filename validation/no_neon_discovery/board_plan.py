"""Pure planning for an isolated, rate-aware discovery and board-review cycle."""

from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction

PROVIDERS = frozenset({
    "greenhouse", "ashby", "lever", "smartrecruiters", "workable",
    "personio", "teamtailor", "recruitee", "pinpoint", "breezy",
})
ALL_PROVIDERS = PROVIDERS | frozenset({"workday", "gem"})


@dataclass(frozen=True)
class BoardEvidence:
    identity: str
    source: str
    next_check: datetime
    is_unseen: bool
    verified_recent_unique: int
    recent_requests: int


def plan_boards(rows, now, *, capacity, exploration_slots=1, allowed_providers=PROVIDERS):
    """Select bounded board checks; input must come from reviewed evidence."""
    if (not 0 <= exploration_slots <= capacity <= 50
            or now.utcoffset() is None
            or not set(allowed_providers) <= ALL_PROVIDERS):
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
        if row.source in allowed_providers and row.next_check <= now:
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
    chosen = known[:capacity - len(explore)] + explore
    # Do not leave funded slots idle when there are fewer established boards.
    chosen.extend(unseen[len(explore):len(explore) + capacity - len(chosen)])
    return tuple(chosen)


def plan_by_provider(rows, now, *, provider_caps, global_cap, allowed_providers=PROVIDERS):
    """Protect each provider's budget so one large source cannot take every slot."""
    if (
        type(global_cap) is not int or not 0 <= global_cap <= 50
        or not set(allowed_providers) <= ALL_PROVIDERS
        or not set(provider_caps) <= set(allowed_providers)
        or any(type(cap) is not int or cap < 0 for cap in provider_caps.values())
        or sum(provider_caps.values()) > global_cap
    ):
        raise ValueError("invalid provider budgets")
    grouped = {source: [] for source in provider_caps}
    for row in rows:
        if row.source in grouped:
            grouped[row.source].append(row)
    if now.utcoffset() is None:
        raise ValueError("board planning requires an explicit timezone")
    # A one-slot provider gets a periodic new-board check rather than starving exploration.
    exploration_day = now.astimezone(UTC).date().toordinal() % 4 == 0
    return {
        source: plan_boards(
            grouped[source], now, capacity=cap,
            exploration_slots=int(cap >= 2 or (cap == 1 and exploration_day)),
            allowed_providers=allowed_providers,
        )
        for source, cap in sorted(provider_caps.items())
    }


@dataclass(frozen=True)
class RequestPlan:
    """Reservations are upper bounds; collectors still enforce the actual HTTP cap."""

    boards: tuple[BoardEvidence, ...]
    board_requests: int
    discovery_requests: int
    available_requests: int


def plan_with_request_budget(
    rows, now, *, provider_caps, request_cost, total_requests, discovery_requests,
    allowed_providers=PROVIDERS,
):
    """Share a hard cap between discovery and collection without extra fetches."""
    if (
        type(total_requests) is not int or type(discovery_requests) is not int
        or not 0 <= discovery_requests <= total_requests <= 1_200
        or set(request_cost) != set(provider_caps)
        or any(type(cost) is not int or not 1 <= cost <= 50 for cost in request_cost.values())
        or any(type(cap) is not int or not 0 <= cap <= 50 for cap in provider_caps.values())
        or sum(provider_caps.values()) > 50
    ):
        raise ValueError("invalid request budget")
    prepared = plan_by_provider(
        rows, now, provider_caps=provider_caps, global_cap=sum(provider_caps.values()),
        allowed_providers=allowed_providers,
    )
    services = sorted(source for source, boards in prepared.items() if boards)
    if services:
        offset = now.astimezone(UTC).date().toordinal() % len(services)
        services = services[offset:] + services[:offset]
    remaining = total_requests - discovery_requests
    selected = []
    if services:
        for index in range(max(len(prepared[source]) for source in services)):
            for source in services:
                cost = request_cost[source]
                if index < len(prepared[source]) and cost <= remaining:
                    selected.append(prepared[source][index])
                    remaining -= cost
    return RequestPlan(
        tuple(selected), total_requests - remaining - discovery_requests,
        discovery_requests, remaining,
    )
