"""In-process proof only: no persistence, wiring, authority issuer or network."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock

import httpx

from job_scout.storage.discovery_renewal_budget import (
    RenewalBudgetEvidence,
    validated_evidence,
    verified_first_probe_lane,
)
from validation.reviewed_greenhouse_manifest_v1.manifest import ReviewedManifest


class FenceRejected(ValueError):
    """Generic error; no raw IDs, URLs, or authorization values printed."""


@dataclass(frozen=True, repr=False)
class Claim:
    generation: str
    slot_id: str
    manifest_sha256: str
    identity: str
    original_expiry: datetime
    permit_id: str


@dataclass(frozen=True, repr=False)
class OneSlotPlan:
    claim: Claim
    opportunity: RenewalBudgetEvidence
    total: int
    retained_ids: tuple[str, ...]


def plan_for_escrow(
    *, reviewed: ReviewedManifest, expected_manifest_pin: str,
    supplied_claim: Claim, baseline, unchecked, previous, attestation,
    now: datetime, limit: int,
) -> OneSlotPlan:
    """Test how an approved seed outside the shared table fits actual #169."""
    budget = validated_evidence(
        attestation, current=now, limit=limit, admission_max_age_hours=48, expiry_guard_hours=6,
    )
    if budget is None or reviewed.manifest_sha256 != expected_manifest_pin:
        raise FenceRejected("missing independent ownership or capacity binding")
    if supplied_claim.manifest_sha256 != expected_manifest_pin:
        raise FenceRejected("manifest pin does not bind this claim")
    if len(baseline) != limit:
        raise FenceRejected("fixture requires an existing full ordinary slot")
    matched = [x for x in reviewed.boards if x.identity == supplied_claim.identity]
    if len(matched) != 1 or matched[0].valid_until != supplied_claim.original_expiry:
        raise FenceRejected("claim does not match exact original authority")
    preferred = verified_first_probe_lane(
        baseline, unchecked, previous, proof=budget, limit=limit, now=now,
    )
    promoted = [r["target_identity"] for r, role in preferred if role == "budget_first_probe"]
    kept = tuple(r["target_identity"] for r, role in preferred if role != "budget_first_probe")
    baseline_ids = {r["target_identity"] for r, _ in baseline}
    kept_ids = set(kept)
    if (
        promoted != [supplied_claim.identity]
        or len(kept_ids) != len(kept)
        or len(kept) != len(baseline) - 1
        or not kept_ids <= baseline_ids
        or not baseline_ids - kept_ids <= set(budget.deferrable_overdue)
    ):
        raise FenceRejected("the protected selector did not reserve the exact single cohort check")
    return OneSlotPlan(supplied_claim, budget, limit, kept)


@dataclass(repr=False)
class ProcessFence:
    """One fixture process; can't make a lease durable across runner restarts."""

    plan: OneSlotPlan
    authoritative_claim: Claim
    now: Callable[[], datetime]
    _lock: object = field(default_factory=Lock, init=False)
    _used: bool = field(default=False, init=False)

    def before_request(self, permit: Claim | None, request: httpx.Request) -> None:
        # Run directly at the mock physical request boundary, not on a prior
        # planning read. The one slot is burned before releasing the lock.
        with self._lock:
            clock = self.now()
            if not isinstance(clock, datetime) or clock.utcoffset() is None:
                raise FenceRejected("trusted UTC clock unavailable")
            clock = clock.astimezone(UTC)
            authorized = self.authoritative_claim
            if (
                self._used or type(permit) is not Claim or permit != authorized
                or authorized != self.plan.claim
                or not authorized.generation or not authorized.slot_id or not authorized.permit_id
                or not self.plan.opportunity.current.starts_at <= clock
                < min(self.plan.opportunity.current.complete_by, authorized.original_expiry)
                or self.plan.total != len(self.plan.retained_ids) + 1
            ):
                raise FenceRejected("no matching unspent current-generation authority")
            slug = authorized.identity.removeprefix("greenhouse:")
            expected = httpx.URL(
                f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
                params={"content": "false"},
            )
            if request.method != "GET" or request.url != expected:
                raise FenceRejected("request does not match the authorized exact provider route")
            self._used = True
