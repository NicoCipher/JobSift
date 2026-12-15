"""Disposable bridge from the fixture ledger to the dormant Workable entrypoint."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from job_scout.workable_canary_runner import (
    CommittedWorkableClaim,
    collect_reserved_workable_canary,
)


@dataclass(frozen=True)
class Claim:
    token: UUID
    board: str
    reserved_at: datetime


def attempt_plan(cohort: int, claim: Claim) -> str:
    return f"workable-reserved-{cohort}-{claim.token}"


def run_workable_shadow(
    *,
    cohort: int,
    claim_once: Callable[[], Claim | None],
    collector_factory: Callable,
    open_repository: Callable,
    complete: Callable[[UUID, str], bool],
    now: Callable[[], datetime],
    board_policy_blob_sha: str,
) -> tuple[str, str | None]:
    """Use the existing fixture ledger without implementing a second collector."""

    class FixtureClaimant:
        def claim_once(self):
            claim = claim_once()
            if claim is None:
                return None
            return CommittedWorkableClaim(
                cohort, claim.board, claim.token, claim.reserved_at, board_policy_blob_sha,
            )

        def confirm(self, claim, inventory_run_id):
            return complete(claim.token, inventory_run_id)

    outcome = collect_reserved_workable_canary(
        claimant=FixtureClaimant(), collector_factory=collector_factory,
        open_repository=open_repository, clock=now,
    )
    if outcome["status"] == "skipped_no_committed_claim":
        return "held", None
    if outcome["status"] != "success":
        return "incomplete", None
    return "complete" if outcome["completed"] else "unconfirmed", outcome.get("inventory_run_id")
