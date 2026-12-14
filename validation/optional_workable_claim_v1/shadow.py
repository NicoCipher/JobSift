"""A narrow reserved Workable rehearsal, with no runtime or network client."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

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
    """Run only the exact Workable board after a durably returned claim."""
    claim = claim_once()
    if claim is None:
        return "held", None
    if (
        not isinstance(claim.token, UUID)
        or claim.board not in WORKABLE_ALLOWED_BOARDS
        or claim.reserved_at.utcoffset() is None
        or len(board_policy_blob_sha) != 40
        or any(c not in "0123456789abcdef" for c in board_policy_blob_sha)
    ):
        raise ValueError("invalid Workable fixture claim")

    started_at = now()
    if started_at.utcoffset() is None or started_at < claim.reserved_at:
        raise ValueError("optional observation must start after its claim")
    target = ProductionTarget(
        target_identity=f"workable:{claim.board}",
        source="workable",
        coordinates={"board": claim.board},
        company_hint=claim.board,
    )
    collector = collector_factory()
    try:
        if (
            not isinstance(collector, WorkableCollector)
            or type(collector.detail_budget) is not int or not 0 <= collector.detail_budget <= 8
        ):
            raise ValueError("use the unchanged native Workable detail budget")
        observed = collector.collect(target.source_target())
    finally:
        collector.close()
    finished_at = now()
    if observed.source != "workable" or observed.target != target.source_target():
        raise ValueError("optional collection changed its authorized route")
    if finished_at.utcoffset() is None or finished_at < started_at:
        raise ValueError("invalid optional collection time")
    if observed.status is not CollectionStatus.SUCCESS:
        return "incomplete", None

    digest = sha256_json(observed.model_dump(mode="json"))
    registry = ProductionSourceRegistry(
        registry_id=attempt_plan(cohort, claim),
        target_universe_git_blob_sha=board_policy_blob_sha,
        health_manifest_sha256=digest,
        health_evidence_updated_at=finished_at.isoformat(),
        target_counts_by_source={"workable": 1},
        targets=[target],
    )
    manifest = build_shard_manifest(registry, shard_counts_by_source={"workable": 1})

    class Captured:
        client = None

        def collect(self, expected_target):
            if expected_target != observed.target:
                raise ValueError("optional route changed before fan-in")
            return observed

    stamps = iter((started_at, started_at, finished_at, finished_at))
    artifact = collect_shard(
        registry=registry, manifest=manifest, shard_id=manifest.shards[0].shard_id,
        collector_factory=lambda _: Captured(), now=lambda: next(stamps),
    )
    report = persist_workable_canary(
        repository=open_repository(), registry=registry, manifest=manifest, artifact=artifact,
    )
    if report is None or report.status != "success" or report.replayed or report.hpe_deferred:
        return "unconfirmed", None
    # No re-reservation or second provider call even if the response is lost.
    return ("complete" if complete(claim.token, report.run_id) else "unconfirmed", report.run_id)
