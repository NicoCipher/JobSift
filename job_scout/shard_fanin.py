"""Authoritative fan-in persistence for validated shard collection artifacts."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from job_scout.collectors.workday import HPE_BOARD_ID
from job_scout.domain.models import CollectionStatus, Job
from job_scout.incremental_funnel import (
    IncrementalCheckpointStore,
    IncrementalFunnel,
    PostingSnapshot,
    digest_content,
    greenhouse_index_revision,
    strong_board_etag,
)
from job_scout.production_registry import (
    CollectionShardManifest,
    ProductionSourceRegistry,
    sha256_json,
)
from job_scout.shard_collection import (
    ShardCollectionArtifact,
    ShardLocalStatus,
    validate_complete_artifact_set,
)
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.refresh_schedule import ScheduledCommit
from job_scout.storage.sqlite import SQLiteRepository

StorageIdentity = tuple[str, str, str]


def utc_now() -> datetime:
    return datetime.now(UTC)


def _percentile(values: list[int], fraction: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight)


def _job_payload(job: Job) -> dict[str, object]:
    payload = job.model_dump(mode="json")
    payload["eligible_countries"] = sorted(job.eligible_countries)
    return payload


def _fresh_24h(job: Job, evaluated_at: datetime) -> bool:
    if job.posted_at is None:
        return False
    posted_at = job.posted_at.replace(tzinfo=job.posted_at.tzinfo or UTC).astimezone(UTC)
    evaluated_at = evaluated_at.replace(tzinfo=evaluated_at.tzinfo or UTC).astimezone(UTC)
    age_seconds = (evaluated_at - posted_at).total_seconds()
    return -300 <= age_seconds <= 24 * 3600


def _target_observation_rows(
    artifacts: list[ShardCollectionArtifact],
) -> list[tuple[str, str, str, datetime, datetime, int, int, int, int, int]]:
    rows = []
    for artifact in artifacts:
        for target in artifact.targets:
            # A local hold is authoritative coverage *missing*, not a provider
            # observation. Do not let it enter rank/health/coverage history.
            if target.authorization_held:
                continue
            rows.append(
                (
                    target.target_identity,
                    target.source,
                    target.status.value,
                    target.started_at,
                    target.completed_at,
                    target.runtime_ms,
                    target.raw_postings_received,
                    len(target.jobs),
                    sum(job.posted_at is not None for job in target.jobs),
                    sum(_fresh_24h(job, artifact.completed_at) for job in target.jobs),
                )
            )
    return rows


class FanInMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targets_attempted: int = Field(ge=0)
    targets_succeeded: int = Field(ge=0)
    targets_partial: int = Field(ge=0)
    targets_failed: int = Field(ge=0)
    raw_postings_received: int = Field(ge=0)
    normalized_job_records: int = Field(ge=0)
    unique_normalized_jobs: int = Field(ge=0)
    duplicate_job_records_suppressed: int = Field(ge=0)
    postings_with_trustworthy_timestamps: int = Field(ge=0)
    postings_at_most_24h_old_at_collection: int = Field(ge=0)
    inventory_memberships: int = Field(ge=0)
    target_runtime_p50_ms: int = Field(ge=0)
    target_runtime_p95_ms: int = Field(ge=0)


class FanInReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fan_in_version: Literal["artifact-fan-in-v1"] = "artifact-fan-in-v1"
    run_id: str
    inventory_plan_id: str
    registry_id: str
    registry_sha256: str
    shard_manifest_sha256: str
    artifact_set_sha256: str
    collection_started_at: datetime
    collection_completed_at: datetime
    persisted_at: datetime
    status: Literal["success", "partial", "failure"]
    replayed: bool
    hpe_deferred: bool = False
    metrics: FanInMetrics
    local_authorization_holds: int = Field(default=0, ge=0)
    retained_membership_gaps: int = Field(default=0, ge=0)
    atomically_completed_cohort: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_local_holds(self) -> FanInReport:
        if self.local_authorization_holds and (self.status == "success" or self.hpe_deferred):
            raise ValueError("local authorization holds cannot release inventory")
        if self.atomically_completed_cohort is not None and (
            self.replayed or self.local_authorization_holds or self.retained_membership_gaps
            or self.status != "success" and not (self.status == "partial" and self.hpe_deferred)
        ):
            raise ValueError("atomic scheduled completion conflicts with fan-in status")
        return self

    @model_serializer(mode="wrap")
    def omit_inactive_hold_field(self, handler):
        payload = handler(self)
        if not self.local_authorization_holds:
            payload.pop("local_authorization_holds", None)
        if not self.retained_membership_gaps:
            payload.pop("retained_membership_gaps", None)
        if self.atomically_completed_cohort is None:
            payload.pop("atomically_completed_cohort", None)
        return payload


def _ordered_artifacts(
    manifest: CollectionShardManifest,
    artifacts: list[ShardCollectionArtifact],
) -> list[ShardCollectionArtifact]:
    by_id = {artifact.shard_id: artifact for artifact in artifacts}
    return [by_id[shard.shard_id] for shard in manifest.shards]


def _artifact_set_sha(artifacts: list[ShardCollectionArtifact]) -> str:
    return sha256_json(
        [
            {
                "shard_id": artifact.shard_id,
                "artifact_sha256": artifact.artifact_sha256,
            }
            for artifact in sorted(artifacts, key=lambda value: value.shard_id)
        ]
    )


def inventory_fan_in_run_id(
    *, registry_id: str, manifest_sha256: str, artifact_set_sha256: str,
    payload_retention_hours: int | None,
    invalidated_identities: list[StorageIdentity], hpe_deferred: bool = False,
) -> str:
    """Exact durable receipt identity shared by fan-in and its evidence readers."""
    retention_identity = (
        "none" if payload_retention_hours is None else str(payload_retention_hours)
    )
    explicit_invalidations = sorted(set(invalidated_identities))
    invalidation_identity = (
        "none" if not explicit_invalidations
        else sha256_json([list(identity) for identity in explicit_invalidations])
    )
    return str(uuid5(
        NAMESPACE_URL,
        "inventory-fanin:"
        f"{registry_id}:{manifest_sha256}:{artifact_set_sha256}:"
        f"retention-hours={retention_identity}:invalidations={invalidation_identity}"
        + (":hpe-deferred-v1" if hpe_deferred else ""),
    ))


def _prepare_jobs(
    *,
    registry: ProductionSourceRegistry,
    artifacts: list[ShardCollectionArtifact],
) -> tuple[
    dict[StorageIdentity, Job],
    list[tuple[str, StorageIdentity]],
    int,
]:
    targets = {target.target_identity: target for target in registry.targets}
    jobs_by_identity: dict[StorageIdentity, Job] = {}
    hashes_by_identity: dict[StorageIdentity, str] = {}
    job_ids: dict[str, StorageIdentity] = {}
    memberships: list[tuple[str, StorageIdentity]] = []
    records = 0

    for artifact in artifacts:
        for target_result in artifact.targets:
            production_target = targets[target_result.target_identity]
            expected = production_target.source_target()
            for job in target_result.jobs:
                records += 1
                if job.source != target_result.source or job.source_board_id != expected.board_id:
                    raise ValueError(
                        f"job provenance does not match target: {target_result.target_identity}"
                    )
                # company_hint is discovery/display metadata, not provider identity.
                # Providers may return a legal/hiring-organization name that differs
                # from the configured hint. Provenance is bound by source + board
                # + provider job identity and the validated shard target membership.
                identity = (job.source, job.source_board_id, job.source_job_id)
                payload_hash = sha256_json(_job_payload(job))
                previous_hash = hashes_by_identity.get(identity)
                if previous_hash is not None and previous_hash != payload_hash:
                    raise ValueError("conflicting duplicate normalized job identity")
                previous_identity = job_ids.get(job.id)
                if previous_identity is not None and previous_identity != identity:
                    raise ValueError("normalized job id collides across provider identities")
                hashes_by_identity[identity] = payload_hash
                job_ids[job.id] = identity
                jobs_by_identity.setdefault(identity, job.model_copy(deep=True))
                memberships.append((target_result.target_identity, identity))

    return jobs_by_identity, memberships, records


def _metrics(
    *,
    artifacts: list[ShardCollectionArtifact],
    normalized_job_records: int,
    unique_normalized_jobs: int,
    inventory_memberships: int,
) -> FanInMetrics:
    targets = [
        target for artifact in artifacts for target in artifact.targets if not target.authorization_held
    ]
    succeeded = sum(target.status is CollectionStatus.SUCCESS for target in targets)
    partial = sum(target.status is CollectionStatus.PARTIAL for target in targets)
    failed = len(targets) - succeeded - partial
    runtimes = [target.runtime_ms for target in targets]
    return FanInMetrics(
        targets_attempted=len(targets),
        targets_succeeded=succeeded,
        targets_partial=partial,
        targets_failed=failed,
        raw_postings_received=sum(artifact.metrics.raw_postings_received for artifact in artifacts),
        normalized_job_records=normalized_job_records,
        unique_normalized_jobs=unique_normalized_jobs,
        duplicate_job_records_suppressed=normalized_job_records - unique_normalized_jobs,
        postings_with_trustworthy_timestamps=sum(
            artifact.metrics.postings_with_trustworthy_timestamps for artifact in artifacts
        ),
        postings_at_most_24h_old_at_collection=sum(
            artifact.metrics.postings_at_most_24h_old_at_collection for artifact in artifacts
        ),
        inventory_memberships=inventory_memberships,
        target_runtime_p50_ms=_percentile(runtimes, 0.50),
        target_runtime_p95_ms=_percentile(runtimes, 0.95),
    )


def _status(
    metrics: FanInMetrics, *, authorization_held: bool = False,
) -> Literal["success", "partial", "failure"]:
    if not authorization_held and metrics.targets_failed == 0 and metrics.targets_partial == 0:
        return "success"
    if metrics.targets_succeeded or metrics.targets_partial:
        return "partial"
    return "failure"



def _validate_invalidation_coverage(
    *,
    registry: ProductionSourceRegistry,
    artifacts: list[ShardCollectionArtifact],
    invalidated_identities: list[StorageIdentity],
) -> None:
    if not invalidated_identities:
        return

    targets = {target.target_identity: target for target in registry.targets}
    statuses_by_board: dict[tuple[str, str], list[CollectionStatus | ShardLocalStatus]] = {}
    for artifact in artifacts:
        for target_result in artifact.targets:
            production_target = targets[target_result.target_identity]
            board_id = production_target.source_target().board_id
            statuses_by_board.setdefault(
                (target_result.source, board_id), []
            ).append(target_result.status)

    unsafe_boards = sorted(
        {
            (source, board_id)
            for source, board_id, _source_job_id in invalidated_identities
            if not statuses_by_board.get((source, board_id))
            or any(
                status is not CollectionStatus.SUCCESS
                for status in statuses_by_board[(source, board_id)]
            )
        }
    )
    if unsafe_boards:
        labels = ", ".join(f"{source}:{board_id}" for source, board_id in unsafe_boards)
        raise ValueError(
            "fan-in invalidation requires successful authoritative target collection: "
            f"{labels}"
        )


def _observe_committed_artifacts(
    *, checkpoint_path: Path, registry: ProductionSourceRegistry,
    artifacts: list[ShardCollectionArtifact],
    admitted_jobs: dict[StorageIdentity, Job],
    retention_cutoff: datetime | None,
) -> tuple[IncrementalCheckpointStore, list[tuple[StorageIdentity, datetime]], list[tuple[str, str, str, str, datetime]]]:
    """Prepare a local checkpoint delta; the caller saves only after committed fan-in.

    Normalized lists can be filtered or paginated. Only proven full-board
    coverage may imply closure. Successful but filtered results improve the
    positive observation memory without invalidating unseen postings.
    """
    store = IncrementalCheckpointStore.load(checkpoint_path)
    funnel = IncrementalFunnel(store)
    expected = {t.target_identity: t.source_target() for t in registry.targets}
    closed = []
    retained_memberships = []
    # More than one route to the same board is not proof of complete coverage.
    board_counts: dict[tuple[str, str], int] = {}
    for artifact in artifacts:
        for target in artifact.targets:
            key = (target.source, expected[target.target_identity].board_id)
            board_counts[key] = board_counts.get(key, 0) + 1
    for artifact in artifacts:
        for target in artifact.targets:
            if target.status is not CollectionStatus.SUCCESS:
                continue
            board = expected[target.target_identity].board_id
            previous = store.get(target.source, board)
            unchanged_etag = target.telemetry.get("board_not_modified_etag")
            if previous and previous.last_checked_at and datetime.fromisoformat(previous.last_checked_at) >= target.completed_at:
                if target.retained_revisions or unchanged_etag:
                    raise ValueError("retained postings require their original committed checkpoint")
                continue
            if unchanged_etag:
                if (
                    previous is None or previous.etag != unchanged_etag
                    or not previous.index_sha256 or not previous.last_full_payload_at
                    or not target.started_at - timedelta(hours=24) <= datetime.fromisoformat(previous.last_full_payload_at) <= target.started_at
                ):
                    raise ValueError("conditional response did not match an unexpired committed full board")
                delta = funnel.apply_board_observation(
                    target.source, board, snapshots=[], complete=True, http_status=304,
                    observed_at=target.completed_at,
                )
                for pid in delta.unchanged_ids:
                    record = previous.postings[pid]
                    if retention_cutoff is None or not record.pub or datetime.fromisoformat(record.pub) >= retention_cutoff:
                        retained_memberships.append((target.target_identity, target.source, board, pid, target.started_at))
                continue
            retained = []
            for pid, token in target.retained_revisions.items():
                record = previous.postings.get(pid) if previous is not None else None
                if record is None or record.status != "active" or record.rev != token:
                    raise ValueError("retained posting revision did not match the committed checkpoint")
                retained.append(PostingSnapshot(pid, record.pub, record.sig, provider_revision=token))
                # Match the existing 72-hour publication gate; legacy
                # offsetless checkpoint dates cannot prove eligibility.
                publication = datetime.fromisoformat(record.pub) if record.pub else None
                if publication is not None and publication.utcoffset() is not None and publication >= max(
                    target.completed_at - timedelta(hours=72),
                    retention_cutoff or datetime.min.replace(tzinfo=UTC),
                ):
                    retained_memberships.append((target.target_identity, target.source, board, pid, target.started_at))
            jobs = {
                job.source_job_id: admitted_jobs[(target.source, board, job.source_job_id)]
                for job in target.jobs
                if (target.source, board, job.source_job_id) in admitted_jobs
            }
            # Workday index-first and SmartRecruiters prefiltered details may
            # report only a slice; their existing invalidation path remains in charge.
            complete = (
                target.source in {"greenhouse", "ashby", "lever"}
                and board_counts[(target.source, board)] == 1
                and (
                    target.source != "greenhouse"
                    or "http_requests" not in target.telemetry  # compatibility with older artifacts
                    or target.telemetry.get("full_board_payload") == 1
                    or target.telemetry.get("lightweight_index") == 1
                )
                and not target.errors
                and len(jobs) == len(target.jobs)
                and len(jobs) + len(retained) == target.raw_postings_received
            )
            snapshots = retained
            for job in jobs.values():
                data = _job_payload(job)
                for volatile in ("discovered_at", "last_seen_at", "id"):
                    data.pop(volatile, None)
                snapshots.append(PostingSnapshot(
                    posting_id=job.source_job_id,
                    publication_token=job.posted_at.isoformat() if job.posted_at else None,
                    content_sha256=digest_content(sha256_json(data)),
                    provider_revision=greenhouse_index_revision(
                        job.updated_at, job.title, job.location_text,
                        str(job.raw_metadata.get("absolute_url") or job.canonical_url),
                    ) if job.source == "greenhouse" else None,
                ))
            delta = funnel.apply_board_observation(
                target.source, board, snapshots=snapshots, complete=complete,
                observed_at=target.completed_at, persist_partial=True,
                full_payload=(
                    complete and not target.telemetry.get("lightweight_index")
                    or target.source == "greenhouse" and target.telemetry.get("full_board_payload") == 1
                ),
            )
            if (
                target.source == "greenhouse"
                and target.telemetry.get("lightweight_pub_miss") == 1
                and target.telemetry.get("full_board_payload") == 1
                and (current := store.get(target.source, board)) is not None
            ):
                store.put(replace(current, last_lightweight_pub_miss_at=target.completed_at.isoformat()))
            if (
                target.source == "greenhouse" and complete
                and target.telemetry.get("lightweight_detail_shape_miss") == 1
                and target.telemetry.get("full_board_payload") == 1
                and not target.telemetry.get("lightweight_index")
                and not target.telemetry.get("lightweight_detail_shape_backoff")
                and (current := store.get(target.source, board)) is not None
            ):
                # This records the one observed miss only after the existing
                # authoritative fallback. The checkpoint is saved after fan-in.
                store.put(replace(current, last_lightweight_detail_shape_miss_at=target.completed_at.isoformat()))
            if target.source in {"ashby", "lever"}:
                # Never carry a previous representation's validator forward
                # after a changed, partial or paginated response.
                current = store.get(target.source, board)
                if current is not None:
                    etag = strong_board_etag(target.telemetry.get("full_board_etag")) if complete else None
                    store.put(replace(current, etag=etag, last_modified=None))
            closed.extend(((target.source, board, pid), target.started_at) for pid in delta.closed_ids)
    # Check size/serializability before the transaction, not after.
    store.export_bytes()
    return store, sorted(set(closed)), retained_memberships


def persist_shard_artifacts(
    *,
    repository: SQLiteRepository,
    registry: ProductionSourceRegistry,
    manifest: CollectionShardManifest,
    artifacts: list[ShardCollectionArtifact],
    payload_retention_hours: int | None = None,
    invalidated_identities: list[StorageIdentity] | None = None,
    now: Callable[[], datetime] = utc_now,
    allow_hpe_deferral: bool = False,
    checkpoint_path: Path | None = None,
    scheduled_cohort: int | None = None,
) -> FanInReport:
    """Validate the complete artifact set before making any inventory-run mutation."""
    if not artifacts:
        raise ValueError("fan-in requires at least one shard artifact")

    # Re-parse every artifact immediately before persistence so in-memory mutation
    # after initial loading cannot bypass the artifact SHA validator.
    verified_artifacts = [
        ShardCollectionArtifact.model_validate(artifact.model_dump(mode="json"))
        for artifact in artifacts
    ]
    validate_complete_artifact_set(
        registry=registry,
        manifest=manifest,
        artifacts=verified_artifacts,
    )

    ordered = _ordered_artifacts(manifest, verified_artifacts)
    invalidation_values = sorted(set(invalidated_identities or []))
    for source, board_id, source_job_id in invalidation_values:
        if not source or not board_id or not source_job_id:
            raise ValueError("fan-in invalidation identity contains a blank value")
    jobs_by_identity, membership_keys, normalized_records = _prepare_jobs(
        registry=registry,
        artifacts=ordered,
    )
    observed_job_count = len(jobs_by_identity)
    targets = {target.target_identity: target.source_target() for target in registry.targets}
    failed = [t for a in ordered for t in a.targets if t.status is not CollectionStatus.SUCCESS]
    hpe_failures = [
        t for t in failed if t.source == "workday"
        and targets[t.target_identity].board_id == HPE_BOARD_ID
    ]
    hpe_deferred = allow_hpe_deferral and bool(hpe_failures)
    if hpe_deferred:
        if len(failed) != len(hpe_failures) or any(
            t.status not in {CollectionStatus.PARTIAL, CollectionStatus.RATE_LIMITED}
            for t in hpe_failures
        ) or len(failed) == sum(len(a.targets) for a in ordered):
            raise ValueError("HPE deferral requires successful coverage of every other target")
        # Validate all payloads above, including those we will withhold. On an
        # incomplete HPE board neither positive mutations nor closures are safe.
        hpe_board = ("workday", HPE_BOARD_ID)
        invalidation_values = [
            identity for identity in invalidation_values if identity[:2] != hpe_board
        ]
        jobs_by_identity = {
            identity: job for identity, job in jobs_by_identity.items()
            if identity[:2] != hpe_board
        }
        membership_keys = [
            membership for membership in membership_keys if membership[1] in jobs_by_identity
        ]
    _validate_invalidation_coverage(registry=registry, artifacts=ordered, invalidated_identities=invalidation_values)
    explicit_invalidations = list(invalidation_values)
    checkpoint = None
    extra_invalidations = []
    reused_memberships = []
    if checkpoint_path is None and any(t.retained_revisions or t.telemetry.get("board_not_modified_etag") for a in ordered for t in a.targets):
        raise ValueError("retained postings require the matching employer checkpoint")
    distinct_memberships = list(dict.fromkeys(membership_keys))
    retained_identities = set(jobs_by_identity)
    stale_jobs: list[Job] = []
    retention_evaluated_at: datetime | None = None
    if payload_retention_hours is not None:
        if payload_retention_hours < 1:
            raise ValueError("payload_retention_hours must be at least 1")
        retention_evaluated_at = now()
        retention_evaluated_at = retention_evaluated_at.replace(
            tzinfo=retention_evaluated_at.tzinfo or UTC
        ).astimezone(UTC)
        cutoff = retention_evaluated_at - timedelta(hours=payload_retention_hours)
        stale_identities = {
            identity
            for identity, job in jobs_by_identity.items()
            if job.posted_at is not None
            and job.posted_at.replace(tzinfo=job.posted_at.tzinfo or UTC).astimezone(UTC)
            < cutoff
        }
        stale_jobs = [jobs_by_identity[identity] for identity in stale_identities]
        retained_identities -= stale_identities

    retained_memberships = [
        membership
        for membership in distinct_memberships
        if membership[1] in retained_identities
    ]
    metrics = _metrics(
        artifacts=ordered,
        normalized_job_records=normalized_records,
        unique_normalized_jobs=observed_job_count,
        inventory_memberships=len(retained_memberships),
    )
    local_holds = sum(target.authorization_held for a in ordered for target in a.targets)
    status = _status(metrics, authorization_held=bool(local_holds))
    scheduled_commit = (ScheduledCommit(scheduled_cohort, registry.registry_id, hpe_deferred, local_holds)
                        if scheduled_cohort is not None else None)
    artifact_set_sha = _artifact_set_sha(ordered)
    run_id = inventory_fan_in_run_id(
        registry_id=registry.registry_id, manifest_sha256=manifest.manifest_sha256,
        artifact_set_sha256=artifact_set_sha, payload_retention_hours=payload_retention_hours,
        invalidated_identities=explicit_invalidations, hpe_deferred=hpe_deferred,
    )
    registry_sha = sha256_json(registry.model_dump(mode="json"))
    collection_started_at = min(artifact.started_at for artifact in ordered)
    collection_completed_at = max(artifact.completed_at for artifact in ordered)

    inventory = InventoryRunStore(repository)
    has_reuse = any(t.retained_revisions or t.telemetry.get("board_not_modified_etag") for a in ordered for t in a.targets)
    existing = inventory.get(run_id) if has_reuse else None
    if existing is None or existing.status == "running":
        if checkpoint_path is not None:
            checkpoint, extra_invalidations, reused_memberships = _observe_committed_artifacts(
                checkpoint_path=checkpoint_path, registry=registry, artifacts=ordered,
                admitted_jobs=jobs_by_identity,
                retention_cutoff=retention_evaluated_at - timedelta(hours=payload_retention_hours)
                if retention_evaluated_at is not None and payload_retention_hours is not None else None,
            )
        _validate_invalidation_coverage(
            registry=registry,
            artifacts=ordered,
            invalidated_identities=[identity for identity, _ in extra_invalidations],
        )
    created = inventory.create_if_absent(
        run_id=run_id,
        plan_id=registry.registry_id,
        started_at=collection_started_at,
    )
    existing = inventory.get(run_id)
    if existing is None:
        raise RuntimeError("inventory run receipt disappeared")

    if not created and existing.status != "running":
        if existing.completed_at is None:
            raise ValueError("completed inventory run is missing completion time")
        replay_metrics = metrics.model_copy(
            update={"inventory_memberships": inventory.membership_count(run_id)}
        )
        return FanInReport(
            run_id=run_id,
            inventory_plan_id=registry.registry_id,
            registry_id=registry.registry_id,
            registry_sha256=registry_sha,
            shard_manifest_sha256=manifest.manifest_sha256,
            artifact_set_sha256=artifact_set_sha,
            collection_started_at=collection_started_at,
            collection_completed_at=collection_completed_at,
            persisted_at=existing.completed_at,
            status=existing.status,
            replayed=True,
            hpe_deferred=hpe_deferred,
            metrics=replay_metrics,
            local_authorization_holds=local_holds,
        )

    jobs = [
        jobs_by_identity[identity]
        for identity in sorted(retained_identities)
    ]
    membership_jobs = [
        (target_identity, jobs_by_identity[identity])
        for target_identity, identity in retained_memberships
    ]
    persisted_at = now()
    competing_cutoffs = {}
    if os.environ.get("JOBSIFT_HEADCOUNTLABS_ENABLED") == "true":
        for artifact in ordered:
            for target in artifact.targets:
                if target.source not in {"greenhouse", "smartrecruiters", "workday", "lever"}:
                    continue
                board = (target.source, targets[target.target_identity].board_id)
                cutoff = target.started_at
                competing_cutoffs[board] = min(competing_cutoffs.get(board, cutoff), cutoff)
    retained_gaps: set[tuple[str, str]] = set()
    held_checkpoint = inventory.persist_jobs_and_finish(
        run_id=run_id,
        jobs=jobs,
        memberships=membership_jobs,
        stale_jobs=stale_jobs,
        invalidated_identities=invalidation_values,
        checkpoint_invalidations=extra_invalidations,
        **({"competing_board_cutoffs": competing_cutoffs} if competing_cutoffs else {}),
        **({"retained_memberships": reused_memberships, "retained_gaps": retained_gaps} if reused_memberships else {}),
        target_observations=_target_observation_rows(ordered),
        pruned_at=retention_evaluated_at,
        status=status,
        completed_at=persisted_at,
        **({"scheduled_commit": scheduled_commit} if scheduled_commit is not None else {}),
    )
    if reused_memberships:
        metrics = metrics.model_copy(update={"inventory_memberships": inventory.membership_count(run_id)})
    if retained_gaps and status == "success":
        status = "partial"
    if checkpoint is not None and checkpoint_path is not None:
        for source, board_id in retained_gaps:
            board = checkpoint.get(source, board_id)
            if board is not None:
                checkpoint.put(replace(board, etag=None, last_full_payload_at=None))
        # A newer competing observation means the checkpoint closure is not
        # final. Keep it active so the next complete read can settle it.
        for source, board_id, source_job_id in held_checkpoint:
            board = checkpoint.get(source, board_id)
            if board is not None and source_job_id in board.postings:
                postings = dict(board.postings)
                postings[source_job_id] = replace(postings[source_job_id], status="active")
                checkpoint.put(replace(board, postings=postings))
        checkpoint.save_atomic(checkpoint_path)

    return FanInReport(
        run_id=run_id,
        inventory_plan_id=registry.registry_id,
        registry_id=registry.registry_id,
        registry_sha256=registry_sha,
        shard_manifest_sha256=manifest.manifest_sha256,
        artifact_set_sha256=artifact_set_sha,
        collection_started_at=collection_started_at,
        collection_completed_at=collection_completed_at,
        persisted_at=persisted_at,
        status=status,
        replayed=False,
        hpe_deferred=hpe_deferred,
        metrics=metrics,
        local_authorization_holds=local_holds,
        retained_membership_gaps=len(retained_gaps),
        atomically_completed_cohort=(scheduled_cohort if scheduled_commit is not None
                                     and scheduled_commit.marked_completed else None),
    )
