"""Disposable cutover proof contract; no production caller or persistence."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from job_scout.domain.models import CollectionStatus
from job_scout.production_registry import (
    CollectionShardManifest,
    ProductionSourceRegistry,
    sha256_json,
)
from job_scout.shard_collection import (
    ShardCollectionArtifact,
    validate_complete_artifact_set,
)
from job_scout.shard_fanin import FanInReport
from job_scout.storage.inventory_runs import InventoryRunRecord


@dataclass(frozen=True)
class CutoverRequest:
    request_id: str
    client_id: str
    destination_id: str
    cutover_id: str
    cohort: int
    cutoff: datetime
    expires_at: datetime
    registry_sha256: str
    manifest_sha256: str
    approved_targets: tuple[str, ...]
    retention_hours: int | None = None
    invalidated_identities: tuple[tuple[str, str, str], ...] = ()

    def digest(self) -> str:
        return sha256_json({
            "version": "cutover-request-v1",
            "request_id": self.request_id,
            "client_id": self.client_id,
            "destination_id": self.destination_id,
            "cutover_id": self.cutover_id,
            "cohort": self.cohort,
            "cutoff": self.cutoff.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "registry_sha256": self.registry_sha256,
            "manifest_sha256": self.manifest_sha256,
            "approved_targets": sorted(self.approved_targets),
            "retention_hours": self.retention_hours,
            "invalidated_identities": sorted(self.invalidated_identities),
        })


@dataclass(frozen=True)
class ApprovedReference:
    """Independently pinned by the fixture, never inferred from database rows."""

    reference_id: str
    request_sha256: str
    report_sha256: str

    def digest(self) -> str:
        return sha256_json({
            "version": "cutover-reference-v1",
            "reference_id": self.reference_id,
            "request_sha256": self.request_sha256,
            "report_sha256": self.report_sha256,
        })


@dataclass(frozen=True)
class Consumed:
    """Previously bound/ineligible IDs, including attempts; fixture state only."""

    request_ids: frozenset[str] = frozenset()
    reference_ids: frozenset[str] = frozenset()
    run_ids: frozenset[str] = frozenset()
    artifact_sets: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TargetObservation:
    target: str
    source: str
    started_at: datetime
    completed_at: datetime
    status: str
    normalized_jobs: int


@dataclass(frozen=True)
class CommittedSnapshot:
    run: InventoryRunRecord
    observations: tuple[TargetObservation, ...]
    memberships: tuple[tuple[str, str], ...]


def report_digest(report: FanInReport) -> str:
    return sha256_json(report.model_dump(mode="json"))


def _aware(values: Iterable[datetime | None]) -> bool:
    return all(value is not None and value.utcoffset() is not None for value in values)


def candidate_receipt(
    *,
    request: CutoverRequest,
    reference: ApprovedReference | None,
    approved_reference_sha256: str | None,
    registry: ProductionSourceRegistry,
    manifest: CollectionShardManifest,
    artifacts: tuple[ShardCollectionArtifact, ...],
    report: FanInReport | None,
    committed: CommittedSnapshot | None,
    consumed: Consumed | None,
    now: datetime,
    target: str,
    job_id: str,
) -> str:
    """Return the bound rehearsal receipt or raise; missing authority never passes."""
    if (
        reference is None or not approved_reference_sha256 or report is None
        or committed is None or consumed is None
        or not all((request.request_id, request.client_id, request.destination_id,
                    request.cutover_id, reference.reference_id, target, job_id))
        or type(request.cohort) is not int or request.cohort < 0
        or reference.digest() != approved_reference_sha256
        or reference.request_sha256 != request.digest()
        or reference.report_sha256 != report_digest(report)
    ):
        raise ValueError("missing or mismatched independent request/reference")

    if (
        report.replayed or request.request_id in consumed.request_ids
        or reference.reference_id in consumed.reference_ids
        or report.run_id in consumed.run_ids
        or report.artifact_set_sha256 in consumed.artifact_sets
    ):
        raise ValueError("previous attempt or replay")

    run = committed.run
    if (
        report.status != "success" or report.hpe_deferred or run.status != "success"
        or report.metrics.targets_partial or report.metrics.targets_failed
    ):
        raise ValueError("only complete committed success qualifies")
    if (
        not _aware((request.cutoff, request.expires_at, now, report.collection_started_at,
                    report.collection_completed_at, report.persisted_at,
                    run.started_at, run.completed_at))
        or not request.cutoff < report.collection_started_at <= report.collection_completed_at
        <= report.persisted_at <= now <= request.expires_at
    ):
        raise ValueError("collection not proved started inside the post-cutover window")
    if (
        run.run_id != report.run_id or run.plan_id != report.inventory_plan_id
        or run.started_at != report.collection_started_at or run.completed_at != report.persisted_at
    ):
        raise ValueError("committed run does not match fan-in")

    registry_sha = sha256_json(registry.model_dump(mode="json"))
    scope = registry.registry_id.rsplit("-", 2)
    approved = set(request.approved_targets)
    if (
        len(scope) != 3 or not scope[0].endswith("-refresh") or scope[1] != str(request.cohort)
        or not scope[2] or not approved or len(approved) != len(request.approved_targets)
        or {row.target_identity for row in registry.targets} != approved or target not in approved
        or registry.registry_id != report.registry_id or registry.registry_id != run.plan_id
        or registry_sha != report.registry_sha256 or registry_sha != request.registry_sha256
        or manifest.manifest_sha256 != report.shard_manifest_sha256
        or manifest.manifest_sha256 != request.manifest_sha256
    ):
        raise ValueError("authorized cohort, target, registry, or manifest mismatch")

    if not artifacts:
        raise ValueError("native shard artifacts missing")
    manifest = CollectionShardManifest.model_validate(manifest.model_dump(mode="json"))
    checked = [
        ShardCollectionArtifact.model_validate(artifact.model_dump(mode="json"))
        for artifact in artifacts
    ]
    validate_complete_artifact_set(registry=registry, manifest=manifest, artifacts=checked)
    artifact_sha = sha256_json([
        {"shard_id": artifact.shard_id, "artifact_sha256": artifact.artifact_sha256}
        for artifact in sorted(checked, key=lambda artifact: artifact.shard_id)
    ])
    if (
        artifact_sha != report.artifact_set_sha256
        or not all(_aware((artifact.started_at, artifact.completed_at)) for artifact in checked)
        or min(artifact.started_at for artifact in checked) != report.collection_started_at
        or max(artifact.completed_at for artifact in checked) != report.collection_completed_at
        or report.metrics.targets_attempted != len(approved)
        or report.metrics.targets_succeeded != len(approved)
    ):
        raise ValueError("fan-in artifact set or time mismatch")

    if (
        request.retention_hours is not None
        and (type(request.retention_hours) is not int or request.retention_hours < 1)
    ):
        raise ValueError("invalid approved retention policy")
    invalidations = sorted(set(request.invalidated_identities))
    if len(invalidations) != len(request.invalidated_identities) or any(
        len(identity) != 3 or not all(identity) for identity in invalidations
    ):
        raise ValueError("invalid approved invalidation snapshot")
    retention = "none" if request.retention_hours is None else str(request.retention_hours)
    invalidation_sha = sha256_json(invalidations) if invalidations else "none"
    native_id = str(uuid5(
        NAMESPACE_URL,
        f"inventory-fanin:{registry.registry_id}:{manifest.manifest_sha256}:{artifact_sha}:"
        f"retention-hours={retention}:invalidations={invalidation_sha}",
    ))
    if native_id != run.run_id:
        raise ValueError("run does not have the native artifact/policy identity")

    routes = {route.target_identity: route.source_target() for route in registry.targets}
    expected_observations = set()
    artifact_memberships = set()
    for artifact in checked:
        for observation in artifact.targets:
            if (
                observation.status is not CollectionStatus.SUCCESS
                or not _aware((observation.started_at, observation.completed_at))
                or not artifact.started_at <= observation.started_at <= observation.completed_at
                <= artifact.completed_at
            ):
                raise ValueError("target was partial, failed, or outside the authoritative time window")
            route = routes.get(observation.target_identity)
            if route is None or any(
                job.source != observation.source or job.source_board_id != route.board_id
                for job in observation.jobs
            ):
                raise ValueError("artifact candidate is outside its source route")
            expected_observations.add(TargetObservation(
                observation.target_identity, observation.source, observation.started_at,
                observation.completed_at, observation.status.value, len(observation.jobs),
            ))
            artifact_memberships.update((observation.target_identity, job.id) for job in observation.jobs)

    members = set(committed.memberships)
    if (
        {row.target for row in expected_observations} != approved
        or len(expected_observations) != len(approved)
        or len(committed.observations) != len(expected_observations)
        or set(committed.observations) != expected_observations
        or len(members) != len(committed.memberships)
        or len(members) != run.membership_count
        or len(members) != report.metrics.inventory_memberships
        or not members <= artifact_memberships
        or (target, job_id) not in members
        or sum(job == job_id for _, job in members) != 1
    ):
        raise ValueError("missing, inconsistent, or ambiguous committed candidate provenance")

    return sha256_json({
        "version": "cutover-candidate-receipt-v1",
        "request_sha256": reference.request_sha256,
        "reference_sha256": approved_reference_sha256,
        "run_id": run.run_id,
        "target": target,
        "job_id": job_id,
    })
