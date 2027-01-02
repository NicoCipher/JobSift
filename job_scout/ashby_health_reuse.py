"""Renew due, already-admitted boards from authoritative inventory.

This path consumes evidence from the existing scheduled plan and its committed
fan-in only. It cannot admit a new board or change the collection allowance.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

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
from job_scout.shard_fanin import FanInReport, _artifact_set_sha, inventory_fan_in_run_id
from job_scout.source_discovery import overlay_admitted_targets
from job_scout.storage.source_discovery import (
    MAX_HEALTH_CHECKS,
    CommittedInventoryHealth,
    InventoryHealthRenewal,
    SourceDiscoveryStore,
)


def committed_inventory_renewals(
    *, base: ProductionSourceRegistry, parent: ProductionSourceRegistry,
    selected: ProductionSourceRegistry, manifest: CollectionShardManifest,
    admission: dict, expected_admission_sha256: str,
    artifacts: list[ShardCollectionArtifact], report: FanInReport,
    payload_retention_hours: int | None = None,
    invalidated_identities: list[tuple[str, str, str]] | None = None,
    sources: frozenset[str] = frozenset({"ashby", "smartrecruiters", "greenhouse"}),
) -> list[InventoryHealthRenewal]:
    """Produce bounded renewal witnesses, never from raw archive counts alone."""
    if (
        not isinstance(admission, dict)
        or sha256_json(admission) != expected_admission_sha256
        or report.status not in {"success", "partial"}
        or report.local_authorization_holds or report.hpe_deferred
        or report.registry_id != selected.registry_id
        or report.inventory_plan_id != selected.registry_id
        or report.registry_sha256 != sha256_json(selected.model_dump(mode="json"))
        or report.shard_manifest_sha256 != manifest.manifest_sha256
        or report.artifact_set_sha256 != _artifact_set_sha(artifacts)
        or report.run_id != inventory_fan_in_run_id(
            registry_id=selected.registry_id, manifest_sha256=manifest.manifest_sha256,
            artifact_set_sha256=report.artifact_set_sha256,
            payload_retention_hours=payload_retention_hours,
            invalidated_identities=invalidated_identities or [],
        )
    ):
        raise ValueError("inventory renewal evidence does not match committed plan")
    validate_complete_artifact_set(registry=selected, manifest=manifest, artifacts=artifacts)
    # Reconstruct precisely the existing overlay, including its metadata and
    # digest, from the frozen production registry and actual parent plan.
    base_ids = {t.target_identity for t in base.targets}
    parent_targets = {t.target_identity: t for t in parent.targets}
    dynamic = [t for t in parent.targets if t.target_identity not in base_ids]
    reconstructed, metadata = overlay_admitted_targets(base, dynamic)
    if reconstructed != parent or any(
        parent_targets.get(t.target_identity) != t for t in selected.targets
    ):
        raise ValueError("inventory renewal parent or selected targets do not match")
    if any(admission.get(key) != value for key, value in metadata.items()):
        raise ValueError("inventory renewal admission overlay does not match")
    evidence = admission.get("health_evidence")
    if not isinstance(evidence, list) or sha256_json(evidence) != admission.get("health_evidence_sha256"):
        raise ValueError("inventory renewal admission health digest does not match")
    health = {}
    for item in evidence:
        if not isinstance(item, dict) or set(item) != {
            "target_identity", "health_checked_at", "health_evidence_sha256",
        }:
            raise ValueError("invalid planned health evidence")
        identity = item["target_identity"]
        prior = datetime.fromisoformat(item["health_checked_at"])
        digest = item["health_evidence_sha256"]
        if (
            identity in health or identity not in parent_targets
            or prior.tzinfo is None or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError("invalid or duplicate planned health evidence")
        health[identity] = (prior, digest)
    if any(t.target_identity not in health for t in dynamic):
        raise ValueError("dynamic board missing planned health evidence")

    dynamic_ids = {t.target_identity for t in dynamic}
    # An ambiguous case alias must not prolong a different route.
    alias_counts: dict[str, int] = {}
    for target in parent.targets:
        folded = target.target_identity.casefold()
        alias_counts[folded] = alias_counts.get(folded, 0) + 1
    renewals = []
    markers = {
        "ashby": "ashby_health_full_200",
        "smartrecruiters": "smartrecruiters_health_full_200",
        "greenhouse": "greenhouse_health_light_full_200",
    }
    for artifact in artifacts:
        marker_name = markers.get(artifact.source)
        if artifact.source not in sources or marker_name is None or not any(
            t.telemetry.get(marker_name) == 1 for t in artifact.targets
        ):
            continue
        # Re-validate the shard content hash, including the fresh-response marker.
        # Legacy artifacts without that provider-specific witness cannot renew.
        verified = ShardCollectionArtifact.model_validate(artifact.model_dump(mode="json"))
        for result in verified.targets:
            identity = result.target_identity
            marker = result.telemetry.get(marker_name)
            raw = result.raw_postings_received
            if (
                identity not in dynamic_ids or alias_counts[identity.casefold()] != 1
                or type(marker) is not int or marker != 1
                or result.status is not CollectionStatus.SUCCESS or result.errors
                or result.authorization_held
                or (artifact.source != "greenhouse" and result.retained_revisions)
                or result.telemetry.get("board_not_modified_etag") is not None
                or raw <= 0
                or result.started_at.tzinfo is None or result.completed_at.tzinfo is None
                or not report.collection_started_at <= result.started_at
                <= result.completed_at <= report.collection_completed_at <= report.persisted_at
            ):
                continue
            if artifact.source == "ashby":
                if (
                    not result.jobs or type(result.telemetry.get("received")) is not int
                    or result.telemetry["received"] != raw
                ):
                    continue
                request_count = 1
            elif artifact.source == "smartrecruiters":
                if any(
                    type(result.telemetry.get(field)) is not int
                    or result.telemetry[field] != raw
                    for field in ("provider_reported_total", "raw_received", "indexed")
                ):
                    continue
                request_count = result.telemetry.get("list_requests")
                if type(request_count) is not int or not 1 <= request_count <= 50:
                    continue
            else:
                stale = result.telemetry.get("suppressed_known_stale")
                if (
                    result.jobs or type(stale) is not int or stale < 0
                    or raw != len(result.retained_revisions) + stale
                    or any(
                        type(result.telemetry.get(field)) is not int
                        or result.telemetry[field] != expected
                        for field, expected in (
                            ("raw_received", raw), ("normalized", 0),
                            ("lightweight_index", 1), ("http_requests", 1),
                            ("detail_requests", 0),
                        )
                    )
                ):
                    continue
                request_count = 1
            prior, digest = health[identity]
            if not timedelta(hours=24) <= result.started_at - prior < timedelta(hours=48):
                continue
            target = parent_targets[identity]
            board = target.coordinates["board"]
            job_board = board.casefold() if target.source == "smartrecruiters" else board
            if target.source != artifact.source or any(
                job.source != target.source or job.source_board_id != job_board
                for job in result.jobs
            ) or len(result.jobs) > raw:
                continue
            renewals.append(InventoryHealthRenewal(
                target=target, prior_checked_at=prior, prior_evidence_sha256=digest,
                observed_at=result.started_at, completed_at=result.completed_at,
                current_postings=raw, normalized_jobs=len(result.jobs),
                shard_artifact_sha256=verified.artifact_sha256, request_count=request_count,
            ))
    return sorted(
        renewals, key=lambda w: (w.prior_checked_at, w.target.target_identity),
    )[:MAX_HEALTH_CHECKS]


def reuse_committed_inventory_health(
    repository, *, now: datetime, report: FanInReport, **evidence,
) -> dict[str, int]:
    witnesses = committed_inventory_renewals(report=report, **evidence)
    return SourceDiscoveryStore.renew_committed_inventory_health(
        repository, witnesses=witnesses, now=now,
        receipt=CommittedInventoryHealth(
            run_id=report.run_id, plan_id=report.inventory_plan_id,
            started_at=report.collection_started_at, persisted_at=report.persisted_at,
            status=report.status, artifact_set_sha256=report.artifact_set_sha256,
        ),
    )


def reuse_committed_ashby_health(repository, *, now: datetime, report: FanInReport, **evidence) -> int:
    """Preserve the existing Ashby-only replay/test entry point."""
    return reuse_committed_inventory_health(
        repository, now=now, report=report, sources=frozenset({"ashby"}), **evidence,
    )["ashby"]
