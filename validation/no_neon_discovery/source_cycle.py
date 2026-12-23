"""Shared sandbox sourcing cycle. Existing collectors are the only request senders."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from job_scout.greenhouse_request import GreenhouseAttemptDenied
from validation.no_neon_discovery.board_history import STATUSES, VerifiedJobEvidence
from validation.no_neon_discovery.board_plan import PROVIDERS, plan_with_request_budget


@dataclass(frozen=True)
class BoardRead:
    requests: int
    status: str
    retry_not_before: datetime | None = None
    verified: tuple[VerifiedJobEvidence, ...] = ()


@dataclass(frozen=True)
class DiscoveryRead:
    requests: int
    status: str
    board_identities: tuple[str, ...] = ()


def run_source_cycle(
    history, *, run, now, discover, sources, readers, per_board_request_cost,
    provider_caps, total_requests, discovery_requests, on_verified=None,
):
    """Stage independently verified catalog identities, read due boards, save evidence.

    `discover` returns reviewed identities from the supplied route catalog.
    `readers` are already request-metered. Their upstream verifier alone may supply
    verified job evidence; review rows and unknown dates are never promoted here.
    """
    if now.utcoffset() is None or set(readers) != set(provider_caps):
        raise ValueError("invalid cycle provider configuration")
    if any(
        key.casefold() != key or source not in PROVIDERS or not key.startswith(source + ":")
        for key, source in sources.items()
    ):
        raise ValueError("invalid reviewed source catalog")
    policy = {
        "provider_caps": provider_caps, "request_cost": per_board_request_cost,
        "total_requests": total_requests, "discovery_requests": discovery_requests,
    }
    prior = history.evidence(now)
    if any(sources.get(board.identity) != board.source for board in prior):
        raise ValueError("existing board is missing a reviewed route")
    plan_with_request_budget(prior, now, **policy)  # validate before any external call
    history.claim_cycle(run)
    discovered = discover(discovery_requests) if discovery_requests else DiscoveryRead(0, "skipped")
    if (
        not isinstance(discovered, DiscoveryRead) or type(discovered.requests) is not int
        or not 0 <= discovered.requests <= discovery_requests
        or discovered.status not in {"success", "partial", "failed", "skipped"}
        or (discovered.status != "success" and discovered.board_identities)
        or len(discovered.board_identities) > 50
        or len(set(discovered.board_identities)) != len(discovered.board_identities)
        or any(key not in sources or sources[key] not in readers for key in discovered.board_identities)
    ):
        raise ValueError("discovery returned unreviewed or over-budget evidence")
    for identity in discovered.board_identities:
        history.stage_board(sources[identity], identity, first_due=now)
    plan = plan_with_request_budget(history.evidence(now), now, **policy)
    results = []
    for board in plan.boards:
        ceiling = per_board_request_cost[board.source]
        try:
            result = readers[board.source](board.identity, ceiling)
        except GreenhouseAttemptDenied as hold:
            # Do not write a failed/empty provider observation, change board
            # eligibility, or retry a locally blocked/possibly burned claim.
            results.append({
                "board": board.identity, "status": "local_authorization_hold",
                "hold_phase": hold.phase.value, "requests": 0, "verified_observed": 0,
            })
            continue
        if (
            not isinstance(result, BoardRead) or type(result.requests) is not int
            or not 1 <= result.requests <= ceiling or result.status not in STATUSES
            or (result.status != "success" and result.verified)
        ):
            raise ValueError("collector returned invalid or over-budget evidence")
        due = now + timedelta(hours=6 if result.status != "success" else 1)
        if result.retry_not_before is not None:
            if result.retry_not_before.utcoffset() is None:
                raise ValueError("collector cooldown requires an explicit timezone")
            due = max(due, result.retry_not_before)
        history.record_check(
            board.identity, run, observed=now, next_due=due,
            requests=result.requests, status=result.status, verified=result.verified,
        )
        if on_verified is not None:
            for evidence in result.verified:
                on_verified(board.identity, evidence.identity)
        results.append({
            "board": board.identity, "status": result.status, "requests": result.requests,
            "verified_observed": len(result.verified),
        })
    return {
        "mode": "isolated_ranked_source_cycle", "discovery_status": discovered.status,
        "discovery_requests": discovered.requests, "boards": results,
        "requests": discovered.requests + sum(row["requests"] for row in results),
        "links_published": 0, "production_admission": False,
    }
