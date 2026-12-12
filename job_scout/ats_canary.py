"""Fail-isolated ATS canary persistence, separate from the primary cohort."""

from job_scout.domain.models import CollectionStatus
from job_scout.production_registry import CollectionShardManifest, ProductionSourceRegistry
from job_scout.shard_collection import ShardCollectionArtifact, validate_complete_artifact_set
from job_scout.shard_fanin import FanInReport, persist_shard_artifacts
from job_scout.storage.sqlite import SQLiteRepository


def persist_optional_canary(
    *,
    repository: SQLiteRepository,
    registry: ProductionSourceRegistry,
    manifest: CollectionShardManifest,
    artifact: ShardCollectionArtifact,
    source: str,
    retention_hours: int = 72,
) -> FanInReport | None:
    """Persist a complete optional observation; never change primary fan-in.

    A provider error leaves no job/evidence/closure mutation. A malformed or
    wrong-provenance artifact still fails closed rather than being converted
    into a successful observation. No delivery is triggered here: the single
    existing delivery lane remains responsible for selecting recent inventory.
    """
    if (
        source not in {"workable", "breezy"}
        or registry.target_counts_by_source != {source: 1}
        or manifest.target_counts_by_source != {source: 1}
    ):
        raise ValueError("An ATS canary is limited to one approved board")
    verified = ShardCollectionArtifact.model_validate(artifact.model_dump(mode="json"))
    validate_complete_artifact_set(registry=registry, manifest=manifest, artifacts=[verified])
    if len(verified.targets) != 1 or verified.targets[0].status is not CollectionStatus.SUCCESS:
        return None
    return persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=[verified],
        payload_retention_hours=retention_hours,
    )


def persist_workable_canary(
    *,
    repository: SQLiteRepository,
    registry: ProductionSourceRegistry,
    manifest: CollectionShardManifest,
    artifact: ShardCollectionArtifact,
    retention_hours: int = 72,
) -> FanInReport | None:
    """Keep the existing Workable launch contract unchanged."""
    if registry.target_counts_by_source != {"workable": 1} or manifest.target_counts_by_source != {
        "workable": 1
    }:
        raise ValueError("a Workable canary is limited to one approved board")
    return persist_optional_canary(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifact=artifact,
        source="workable",
        retention_hours=retention_hours,
    )
