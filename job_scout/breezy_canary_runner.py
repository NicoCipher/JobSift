"""Exercise the bounded Breezy lane from a pre-reserved board, without publishing."""

from collections.abc import Callable
from datetime import UTC, datetime

from job_scout.ats_canary import persist_optional_canary
from job_scout.canary_slot import CanarySlot
from job_scout.domain.models import CollectionStatus
from job_scout.production_registry import (
    BREEZY_ALLOWED_BOARDS,
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
    sha256_json,
)
from job_scout.shard_collection import collect_shard

_LABELS = {
    "bitdeer": "Bitdeer",
    "nationsbenefits": "NationsBenefits",
    "next-generation-inc": "Next Generation",
    "uvation": "Uvation",
}


def collect_reserved_breezy(
    *,
    cohort: int,
    slot: CanarySlot,
    board_policy_blob_sha: str,
    collector,
    open_repository: Callable,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    """Caller reserves the slot before HTTP; a partial result cannot open storage."""
    if (
        type(cohort) is not int
        or cohort < 0
        or slot.provider != "breezy"
        or slot.board not in BREEZY_ALLOWED_BOARDS
    ):
        raise ValueError("Breezy must use one reserved approved board")
    if len(board_policy_blob_sha) != 40 or any(
        c not in "0123456789abcdef" for c in board_policy_blob_sha
    ):
        raise ValueError("A pinned board-policy Git blob is required")
    if set(_LABELS) != BREEZY_ALLOWED_BOARDS:
        raise RuntimeError("Breezy scope differs from reviewed board allowlist")
    source, board = slot.provider, slot.board
    target = ProductionTarget(
        target_identity=f"{source}:{board}",
        source=source,
        coordinates={"board": board},
        company_hint=_LABELS[board],
    )
    started = clock()
    try:
        observed = collector.collect(target.source_target())
    finally:
        collector.close()
    completed = clock()
    if observed.source != source or observed.target != target.source_target():
        raise ValueError("Breezy observation provenance mismatch")
    result = {
        "source": source,
        "board": board,
        "cohort": cohort,
        "status": observed.status.value,
        "persisted": False,
        "inventory_run_id": None,
        "raw_postings": observed.raw_postings_received,
        "known_publication": sum(job.posted_at is not None for job in observed.jobs),
    }
    if observed.status is not CollectionStatus.SUCCESS:
        return result
    digest = sha256_json(
        {
            "board": board,
            "observed_at": completed.isoformat(),
            "response": observed.model_dump(mode="json"),
        }
    )
    registry = ProductionSourceRegistry(
        registry_id=f"{source}-canary-{cohort}-{digest[:16]}",
        target_universe_git_blob_sha=board_policy_blob_sha,
        health_manifest_sha256=digest,
        health_evidence_updated_at=completed.isoformat(),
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

    class Captured:
        client = None

        def collect(self, expected):
            if expected != observed.target:
                raise ValueError("Breezy target changed before fan-in")
            return observed

    times = iter((started, started, completed, completed))
    artifact = collect_shard(
        registry=registry,
        manifest=manifest,
        shard_id=manifest.shards[0].shard_id,
        collector_factory=lambda _source: Captured(),
        now=lambda: next(times),
    )
    report = persist_optional_canary(
        repository=open_repository(),
        registry=registry,
        manifest=manifest,
        artifact=artifact,
        source=source,
    )
    if report is not None and report.status == "success":
        return {**result, "persisted": True, "inventory_run_id": report.run_id}
    return result
