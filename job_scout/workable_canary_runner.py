"""One bounded Workable observation; never invokes the Sheet publisher."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx

from job_scout.ats_canary import persist_workable_canary
from job_scout.canary_slot import CanarySlot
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
from job_scout.storage.factory import create_repository

_COMPANIES = {
    "flosum": "Flosum",
    "lawnstarter": "LawnStarter",
    "methods": "Methods",
    "moneyfarm": "Moneyfarm",
}


def collect_workable_canary(
    *,
    logical_cohort: int,
    board_policy_blob_sha: str,
    collector,
    open_repository: Callable,
    reserved_slot: CanarySlot | None = None,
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
    if reserved_slot is not None:
        if (
            not isinstance(reserved_slot, CanarySlot)
            or reserved_slot.provider != "workable"
            or reserved_slot.board not in _COMPANIES
        ):
            raise ValueError("Invalid reserved Workable board")
        board = reserved_slot.board
    else:
        # Native single-provider behavior stays unchanged until the shared
        # durable coordinator is independently verified and enabled.
        ordered = sorted(_COMPANIES)
        board = ordered[logical_cohort % len(ordered)]
    source = "workable"
    observed_started = clock()
    target = ProductionTarget(
        target_identity=f"{source}:{board}",
        source=source,
        coordinates={"board": board},
        company_hint=_COMPANIES[board],
    )
    try:
        observed = collector.collect(target.source_target())
    finally:
        collector.close()
    observed_completed = clock()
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
    if observed.status is not CollectionStatus.SUCCESS:
        return metrics
    evidence = {
        "board": board,
        "response": observed.model_dump(mode="json"),
        "observed_at": observed_completed.isoformat(),
    }
    digest = sha256_json(evidence)
    registry = ProductionSourceRegistry(
        registry_id=f"workable-canary-{logical_cohort}-{digest[:16]}",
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
    }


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
            collector=WorkableCollector(client, detail_budget=8),
            open_repository=lambda: create_repository(args.database),
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
