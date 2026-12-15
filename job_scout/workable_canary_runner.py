"""One bounded Workable observation; never invokes the Sheet publisher."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID

import httpx

from job_scout.ats_canary import persist_workable_canary
from job_scout.collectors.workable import WorkableCollector
from job_scout.domain.models import CollectionStatus
from job_scout.production_registry import (
    WORKABLE_ALLOWED_BOARDS,
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
    sha256_json,
)
from job_scout.shard_collection import collect_shard
from job_scout.shard_fanin import FanInReport
from job_scout.storage.factory import create_repository

_NATIVE_DETAIL_BUDGET = 8
_COMPANIES = {
    "flosum": "Flosum",
    "lawnstarter": "LawnStarter",
    "methods": "Methods",
    "moneyfarm": "Moneyfarm",
}


@dataclass(frozen=True)
class CommittedWorkableClaim:
    """Exact selection returned by a trusted claimant after committing ownership.

    This value is a boundary contract, not an issuer or a credential. No
    operational claimant is configured by this module.
    """

    logical_cohort: int
    board: str
    token: UUID
    reserved_at: datetime
    board_policy_blob_sha: str

    def __post_init__(self) -> None:
        if (
            type(self.logical_cohort) is not int or self.logical_cohort < 0
            or not isinstance(self.board, str) or self.board not in WORKABLE_ALLOWED_BOARDS
            or not isinstance(self.token, UUID)
            or not isinstance(self.reserved_at, datetime)
            or self.reserved_at.utcoffset() is None
            or not isinstance(self.board_policy_blob_sha, str)
            or len(self.board_policy_blob_sha) != 40
            or any(c not in "0123456789abcdef" for c in self.board_policy_blob_sha)
        ):
            raise ValueError("Invalid committed Workable claim")

    @property
    def plan_id(self) -> str:
        return f"workable-reserved-{self.logical_cohort}-{self.token}"


class WorkableClaimant(Protocol):
    """Return ownership only after commit, never reissue after an attempt.

    Confirmation independently verifies a committed run for the exact claim.
    """

    def claim_once(self) -> CommittedWorkableClaim | None: ...

    def confirm(self, claim: CommittedWorkableClaim, inventory_run_id: str) -> bool: ...


def collect_reserved_workable_canary(
    *,
    claimant: WorkableClaimant,
    collector_factory: Callable[[], WorkableCollector],
    open_repository: Callable | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    review_only: bool = False,
) -> dict:
    """Collect only the board in an injected committed claim; never use rotation.

    An absent claim holds before creating a client or opening storage. Errors,
    partial collection and uncertain replies never select another board or use
    the standalone path. Confirmation is delegated to the same trusted claimant.
    Review-only keeps no job payload and cannot confirm inventory completion.
    The CLI has no route to this entrypoint.
    """
    if type(review_only) is not bool or (open_repository is None) != review_only:
        raise ValueError("Choose either review-only collection or an inventory repository")
    claim = claimant.claim_once()
    if claim is None:
        return {"status": "skipped_no_committed_claim", "completed": False}
    if type(claim) is not CommittedWorkableClaim:
        raise TypeError("An exact committed Workable claim is required")

    started_at = clock()
    if started_at.utcoffset() is None or started_at < claim.reserved_at:
        raise ValueError("Reserved Workable observation cannot start before its claim")

    collector = collector_factory()
    metrics, committed = _collect_exact_workable_board(
        logical_cohort=claim.logical_cohort,
        board=claim.board,
        board_policy_blob_sha=claim.board_policy_blob_sha,
        collector=collector,
        open_repository=open_repository,
        clock=clock,
        claim=claim,
        started_at=started_at,
    )
    if review_only:
        return {**metrics, "cohort": claim.logical_cohort, "review_only": True, "completed": False}
    completed = (
        committed is not None
        and committed.status == "success"
        and not committed.replayed
        and not committed.hpe_deferred
        and claimant.confirm(claim, committed.run_id) is True
    )
    return {**metrics, "cohort": claim.logical_cohort, "completed": completed}


def collect_workable_canary(
    *,
    logical_cohort: int,
    board_policy_blob_sha: str,
    collector,
    open_repository: Callable,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    """Use actual current provider evidence, not the frozen base registry.

    The supplied repository factory is not opened for an incomplete response.
    No authority over a primary provider or existing canary closures is granted.
    Ordinary inventory fan-in and the existing publisher remain unchanged.
    """
    if type(logical_cohort) is not int or logical_cohort < 0:
        raise ValueError("Invalid Workable canary cohort")
    if len(board_policy_blob_sha) != 40 or not all(
        c in "0123456789abcdef" for c in board_policy_blob_sha
    ):
        raise ValueError("A pinned board-policy Git blob is required")
    if set(_COMPANIES) != WORKABLE_ALLOWED_BOARDS:
        raise RuntimeError("Workable canary scope differs from reviewed board allowlist")
    ordered = sorted(_COMPANIES)
    board = ordered[logical_cohort % len(ordered)]
    metrics, _ = _collect_exact_workable_board(
        logical_cohort=logical_cohort, board=board, board_policy_blob_sha=board_policy_blob_sha,
        collector=collector, open_repository=open_repository, clock=clock,
    )
    return metrics


def _collect_exact_workable_board(
    *,
    logical_cohort: int,
    board: str,
    board_policy_blob_sha: str,
    collector,
    open_repository: Callable | None,
    clock: Callable[[], datetime],
    claim: CommittedWorkableClaim | None = None,
    started_at: datetime | None = None,
) -> tuple[dict, FanInReport | None]:
    source = "workable"
    observed_started = clock() if started_at is None else started_at
    target = ProductionTarget(
        target_identity=f"{source}:{board}",
        source=source,
        coordinates={"board": board},
        company_hint=_COMPANIES[board],
    )
    try:
        if claim is not None and (
            type(collector) is not WorkableCollector
            or type(collector.detail_budget) is not int
            or not 0 <= collector.detail_budget <= _NATIVE_DETAIL_BUDGET
        ):
            raise ValueError("use the unchanged native Workable detail budget")
        observed = collector.collect(target.source_target())
    finally:
        collector.close()
    observed_completed = clock()
    if claim is not None and (
        observed_completed.utcoffset() is None or observed_completed < observed_started
    ):
        raise ValueError("Invalid reserved Workable observation time")
    if observed.source != source or observed.target != target.source_target():
        raise ValueError("Workable canary result provenance mismatch")
    metrics = {
        "source": source,
        "board": board,
        "status": observed.status.value,
        "raw_postings": observed.raw_postings_received,
        "known_publication": sum(job.posted_at is not None for job in observed.jobs),
        "persisted": False,
        "detail_budget_exhausted": bool(getattr(collector, "detail_budget_exhausted", False)),
    }
    if open_repository is None or observed.status is not CollectionStatus.SUCCESS:
        return metrics, None
    evidence = {
        "board": board,
        "response": observed.model_dump(mode="json"),
        "observed_at": observed_completed.isoformat(),
    }
    digest = sha256_json(evidence)
    registry = ProductionSourceRegistry(
        registry_id=(
            claim.plan_id if claim is not None else f"workable-canary-{logical_cohort}-{digest[:16]}"
        ),
        target_universe_git_blob_sha=board_policy_blob_sha,
        health_manifest_sha256=digest,
        health_evidence_updated_at=observed_completed.isoformat(),
        target_counts_by_source={source: 1},
        targets=[
            target.model_copy(
                update={
                    "health_current_postings": len(observed.jobs),
                    "health_inventory_exact": True,
                }
            )
        ],
    )
    manifest = build_shard_manifest(registry, shard_counts_by_source={source: 1})

    class CapturedObservation:
        client = None

        def collect(self, expected_target):
            if expected_target != observed.target:
                raise ValueError("Workable canary target changed between collection and fan-in")
            return observed

    times = iter((observed_started, observed_started, observed_completed, observed_completed))
    artifact = collect_shard(
        registry=registry,
        manifest=manifest,
        shard_id=manifest.shards[0].shard_id,
        collector_factory=lambda _source: CapturedObservation(),
        now=lambda: next(times),
    )
    result = persist_workable_canary(
        repository=open_repository(),
        registry=registry,
        manifest=manifest,
        artifact=artifact,
    )
    return {
        **metrics,
        "persisted": result is not None,
        "inventory_run_id": result.run_id if result else None,
    }, result


def core_cohort_completed(receipt: object, cohort: int) -> bool:
    return (
        isinstance(receipt, dict)
        and type(receipt.get("cohort")) is int
        and receipt["cohort"] == cohort
        and receipt.get("marked_completed") is True
        and receipt.get("fan_in_status") == "success"
        and receipt.get("hpe_deferred") is False
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cohort", type=int, required=True)
    parser.add_argument("--board-policy-blob-sha", required=True)
    parser.add_argument("--primary-completion", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args()
    receipt = json.loads(args.primary_completion.read_text(encoding="utf-8"))
    if not core_cohort_completed(receipt, args.cohort):
        print(json.dumps({"status": "skipped_primary_not_completed"}))
        return
    with httpx.Client(
        timeout=httpx.Timeout(5, connect=3),
        follow_redirects=False,
        headers={"User-Agent": "JobSift source verification (public read only)"},
    ) as client:
        result = collect_workable_canary(
            logical_cohort=args.cohort,
            board_policy_blob_sha=args.board_policy_blob_sha,
            collector=WorkableCollector(client, detail_budget=_NATIVE_DETAIL_BUDGET),
            open_repository=lambda: create_repository(args.database),
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
