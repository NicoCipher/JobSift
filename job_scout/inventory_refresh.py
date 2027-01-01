"""Scheduled rotating refresh of the production-approved shared job inventory."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import pairwise
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from job_scout import repeat_invalid_pilot
from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.collectors.workday import WorkdayCollector
from job_scout.incremental_collection import (
    INCREMENTAL_SOURCES,
    IncrementalTargetState,
    snapshot_incremental_target_state,
)
from job_scout.incremental_funnel import CONDITIONAL_BOARD_SOURCES, IncrementalCheckpointStore
from job_scout.production_registry import (
    PROVIDERS,
    CollectionShardManifest,
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
    load_production_registry,
    sha256_json,
)
from job_scout.shard_collection import (
    ShardCollectionArtifact,
    collect_shard,
    default_collector_factory,
)
from job_scout.shard_fanin import FanInReport, persist_shard_artifacts
from job_scout.source_discovery import overlay_admitted_targets
from job_scout.storage.factory import create_repository, selected_backend
from job_scout.storage.inventory_runs import (
    HPE_TARGET_ID,
    InventoryRunStore,
    bounded_ashby_pilot_hints,
    bounded_ordinary_invalid_hints,
    latest_hpe_observation,
    recently_persistent_invalid_targets,
)
from job_scout.storage.refresh_schedule import (
    InventoryRefreshScheduleStore,
    ScheduleRecoveryBlocked,
)
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.workday_production import (
    IndexFirstWorkdayCollector,
    WorkdayBriefBinding,
    WorkdayRetainedCandidateBinding,
    load_bound_workday_briefs,
    resolve_active_workday_brief_bindings,
    resolve_retained_workday_candidate_bindings,
    verify_active_workday_brief_bindings,
)
from job_scout.yield_scheduling import (
    YIELD_PRIORITY_EXTRA_BUDGET,
    TargetYieldSignal,
    load_target_yield_state,
    yield_priority_targets,
)

# Backward-compatible module attribute for older callers/tests; runtime uses create_repository.
SQLiteRepository = create_repository

DEFAULT_LIMITS = {
    "greenhouse": 40,
    "ashby": 40,
    "workday": 1,
    "lever": 19,
    "smartrecruiters": 7,
    "workable": 1,
}
DEFAULT_SHARDS = {
    "greenhouse": 6,
    "ashby": 6,
    "workday": 1,
    "lever": 4,
    "smartrecruiters": 2,
    "workable": 1,
}
MAX_TARGETS_PER_SHARD = {
    "greenhouse": 20,
    "ashby": 20,
    "workday": 1,
    "lever": 10,
    "smartrecruiters": 10,
    "workable": 1,
}
MAX_REFRESH_SHARDS = 128
DEFAULT_WORKDAY_DETAIL_CONCURRENCY = 4
# GitHub's scheduled triggers have been materially less frequent than the logical
# hourly cadence in production. Keep fast ATS providers on a six-cohort coverage
# horizon so the live registry can still be swept within roughly one day even
# when only a handful of scheduled runs actually start.
FAST_PROVIDER_COVERAGE_COHORTS = 6
FAST_PROVIDER_COVERAGE_OPTIONS = (5, FAST_PROVIDER_COVERAGE_COHORTS)
MAX_REFRESH_TARGETS = 600
WORKDAY_RAMP_LEVELS = (1, 5, 10, 20, 25)


class ProviderCoverageProof(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    registry_targets: int = Field(ge=1)
    targets_per_cohort: int = Field(ge=1)
    selection_period_cohorts: int = Field(ge=1)
    visits_per_target_min: int = Field(ge=1)
    visits_per_target_max: int = Field(ge=1)
    max_revisit_gap_cohorts: int = Field(ge=1)
    worst_case_full_coverage_cohorts: int = Field(ge=1)
    all_targets_reached: bool
    deterministic_wraparound: bool


class CoverageProof(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registry_id: str
    registry_sha256: str
    cohort_sequence_assumption: str = (
        "consecutive cohort indices with unchanged provider limits"
    )
    providers: list[ProviderCoverageProof]
    all_targets_reached: bool


class TargetObservationTelemetry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_identity: str
    source: str
    status: str
    started_at: datetime
    completed_at: datetime
    runtime_ms: int = Field(ge=0)
    raw_postings_received: int = Field(ge=0)
    normalized_jobs: int = Field(ge=0)
    postings_with_trustworthy_timestamps: int = Field(ge=0)
    postings_at_most_24h_old: int = Field(ge=0)
    previous_completed_at: datetime | None = None
    revisit_hours: float | None = Field(default=None, ge=0)


class ProviderObservedCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    approved_registry_targets: int = Field(ge=1)
    targets_per_cohort: int = Field(ge=1)
    current_targets_attempted: int = Field(ge=0)
    current_targets_succeeded: int = Field(ge=0)
    current_targets_partial: int = Field(ge=0)
    current_targets_failed: int = Field(ge=0)
    raw_postings_received: int = Field(ge=0)
    normalized_jobs: int = Field(ge=0)
    postings_with_trustworthy_timestamps: int = Field(ge=0)
    timestamp_known_rate: float | None = Field(default=None, ge=0, le=1)
    postings_at_most_24h_old: int = Field(ge=0)
    approved_targets_observed_ever: int = Field(ge=0)
    approved_targets_never_observed: int = Field(ge=0)
    observed_coverage_rate: float = Field(ge=0, le=1)
    revisit_samples: int = Field(ge=0)
    p95_observed_revisit_hours: float | None = Field(default=None, ge=0)
    max_observed_revisit_hours: float | None = Field(default=None, ge=0)
    max_hours_since_last_observation: float | None = Field(default=None, ge=0)
    target_runtime_p50_ms: int = Field(ge=0)
    target_runtime_p95_ms: int = Field(ge=0)


class ObservedCoverageReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    parent_registry_id: str
    parent_registry_sha256: str
    selected_registry_id: str
    generated_at: datetime
    observation_history_started_at: datetime | None
    revisit_sample_scope: str = "current run compared with each target's prior observation"
    providers: list[ProviderObservedCoverage]
    targets: list[TargetObservationTelemetry]


class RefreshPlan(BaseModel):
    """Production refresh plan with a ceiling independent of benchmark limits."""

    model_config = ConfigDict(extra="forbid")

    parent_registry_id: str
    parent_registry_sha256: str
    refresh_registry_id: str
    refresh_registry_sha256: str
    shard_manifest_sha256: str
    target_limits_by_source: dict[str, int]
    shard_counts_by_source: dict[str, int]
    target_counts_by_source: dict[str, int]
    total_targets: int = Field(ge=1, le=MAX_REFRESH_TARGETS)
    total_shards: int = Field(ge=1, le=MAX_REFRESH_SHARDS)
    selection_strategy: str = "cohort-rotation-v1"
    fairness_floor_by_source: dict[str, int] | None = None
    yield_priority_targets_by_source: dict[str, int] = Field(default_factory=dict)
    yield_signal_sha256: str | None = None
    workday_detail_concurrency: int = Field(ge=1, le=8)
    # None is reserved for pre-index-first/legacy plans that did not freeze a brief snapshot.
    # New production plans always store a list, including [] when no profiles are active.
    workday_briefs: list[WorkdayBriefBinding] | None = None
    # None means the plan predates retained-candidate protection and must use
    # legacy full Workday collection rather than unsafe negative title pruning.
    workday_retained_candidates: list[WorkdayRetainedCandidateBinding] | None = None
    # None preserves legacy full-provider behavior. New production plans freeze
    # provider identity/freshness memory so workers can crawl incrementally
    # without direct production-database access.
    incremental_target_state: list[IncrementalTargetState] | None = None
    manual_greenhouse_boards: list[str] = Field(default_factory=list, max_length=6)
    priority_greenhouse_swaps: dict[str, str] = Field(default_factory=dict, max_length=2)
    priority_greenhouse_tracked: list[str] | None = None
    matrix: dict[str, list[dict[str, str]]]
    ashby_health_admission_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$",
    )

    @model_serializer(mode="wrap")
    def omit_legacy_renewal_binding(self, handler):
        payload = handler(self)
        if self.ashby_health_admission_sha256 is None:
            payload.pop("ashby_health_admission_sha256", None)
        return payload


def default_refresh_limits(
    registry: ProductionSourceRegistry,
    *,
    workday_limit: int | None = None,
    fast_provider_coverage_cohorts: int = FAST_PROVIDER_COVERAGE_COHORTS,
) -> dict[str, int]:
    """Size fast-provider cohorts for broad freshness coverage, not old fixed caps.

    Greenhouse, Ashby, Lever, and SmartRecruiters are cheap enough to sweep much
    more aggressively than Workday. Their per-run limits therefore scale with the
    live approved registry so every target is selected within at most
    the configured number of logical cohorts. Existing historical limits
    remain floors for small registries. The five-cohort option is a bounded
    manual canary; scheduled refresh keeps the six-cohort default.

    Workday stays on the explicit guarded ramp because large Workday boards can
    still dominate runtime even with index-first hydration.
    """

    if (
        type(fast_provider_coverage_cohorts) is not int
        or fast_provider_coverage_cohorts not in FAST_PROVIDER_COVERAGE_OPTIONS
    ):
        raise ValueError("fast provider coverage must be 5 or 6 cohorts")

    limits: dict[str, int] = {}
    for source in PROVIDERS:
        count = registry.target_counts_by_source.get(source)
        if count is None:
            continue
        if source == "workday":
            requested = DEFAULT_LIMITS[source] if workday_limit is None else workday_limit
            if requested not in WORKDAY_RAMP_LEVELS:
                raise ValueError(
                    f"Workday refresh limit must be one of {WORKDAY_RAMP_LEVELS}"
                )
            limits[source] = min(requested, count)
            continue

        coverage_floor = math.ceil(count / fast_provider_coverage_cohorts)
        limits[source] = min(
            count,
            max(DEFAULT_LIMITS[source], coverage_floor),
        )

    if sum(limits.values()) > MAX_REFRESH_TARGETS:
        raise ValueError(
            "freshness coverage cohort exceeds production safety ceiling; "
            "raise capacity deliberately or shorten the admitted registry"
        )
    return limits


def _selection_indices(*, count: int, limit: int, cohort: int) -> tuple[int, ...]:
    start = (cohort * limit) % count
    return tuple((start + offset) % count for offset in range(limit))


def _provider_coverage_proof(
    *, source: str, registry_targets: int, targets_per_cohort: int
) -> ProviderCoverageProof:
    if not 1 <= targets_per_cohort <= registry_targets:
        raise ValueError("coverage limit must be within provider registry size")
    period = registry_targets // math.gcd(registry_targets, targets_per_cohort)
    visits: list[list[int]] = [[] for _ in range(registry_targets)]
    for cohort in range(period):
        for index in _selection_indices(
            count=registry_targets,
            limit=targets_per_cohort,
            cohort=cohort,
        ):
            visits[index].append(cohort)
    all_targets_reached = all(visits)
    if not all_targets_reached:
        raise ValueError(f"refresh rotation starves {source} targets")

    revisit_gaps = []
    for target_visits in visits:
        for current, nxt in pairwise(target_visits):
            revisit_gaps.append(nxt - current)
        revisit_gaps.append(target_visits[0] + period - target_visits[-1])

    worst_coverage = 0
    for start_cohort in range(period):
        seen: set[int] = set()
        for step in range(1, period + 1):
            cohort = (start_cohort + step - 1) % period
            seen.update(
                _selection_indices(
                    count=registry_targets,
                    limit=targets_per_cohort,
                    cohort=cohort,
                )
            )
            if len(seen) == registry_targets:
                worst_coverage = max(worst_coverage, step)
                break
        else:
            raise ValueError(f"refresh rotation cannot cover {source} registry")

    return ProviderCoverageProof(
        source=source,
        registry_targets=registry_targets,
        targets_per_cohort=targets_per_cohort,
        selection_period_cohorts=period,
        visits_per_target_min=min(len(value) for value in visits),
        visits_per_target_max=max(len(value) for value in visits),
        max_revisit_gap_cohorts=max(revisit_gaps),
        worst_case_full_coverage_cohorts=worst_coverage,
        all_targets_reached=True,
        deterministic_wraparound=(
            _selection_indices(
                count=registry_targets,
                limit=targets_per_cohort,
                cohort=0,
            )
            == _selection_indices(
                count=registry_targets,
                limit=targets_per_cohort,
                cohort=period,
            )
        ),
    )


def build_coverage_proof(
    registry: ProductionSourceRegistry,
    *,
    limits: dict[str, int],
) -> CoverageProof:
    providers = tuple(
        source for source in PROVIDERS if source in registry.target_counts_by_source
    )
    if set(limits) != set(providers):
        raise ValueError("coverage limits must contain every approved provider")
    proofs = [
        _provider_coverage_proof(
            source=source,
            registry_targets=registry.target_counts_by_source[source],
            targets_per_cohort=limits[source],
        )
        for source in providers
    ]
    return CoverageProof(
        registry_id=registry.registry_id,
        registry_sha256=sha256_json(registry.model_dump(mode="json")),
        providers=proofs,
        all_targets_reached=all(value.all_targets_reached for value in proofs),
    )


def _percentile_int(values: list[int], fraction: float) -> int:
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


def _percentile_float(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 3)


def build_observed_coverage_report(
    *,
    repository: SQLiteRepository,
    run_id: str,
    parent_registry: ProductionSourceRegistry,
    selected_registry: ProductionSourceRegistry,
    generated_at: datetime,
) -> ObservedCoverageReport:
    # Query only the current run plus one compact row per known target. The full
    # observation ledger remains available for audit, but reporting stays bounded
    # as history grows.
    InventoryRunStore(repository)
    approved_by_source = {
        source: {
            target.target_identity
            for target in parent_registry.targets
            if target.source == source
        }
        for source in parent_registry.target_counts_by_source
    }
    selected_limits = selected_registry.target_counts_by_source
    if not set(selected_limits) <= set(approved_by_source):
        raise ValueError("selected refresh registry contains an unapproved provider")
    parent_targets = {target.target_identity for target in parent_registry.targets}
    if any(
        target.target_identity not in parent_targets
        for target in selected_registry.targets
    ):
        raise ValueError("selected refresh registry contains a target outside parent registry")

    normalized_generated_at = generated_at.replace(
        tzinfo=generated_at.tzinfo or UTC
    ).astimezone(UTC)
    with repository.connect() as connection:
        current_rows = connection.execute(
            "SELECT o.run_id,o.target_identity,o.source,o.started_at,o.completed_at,"
            "o.status,o.runtime_ms,o.raw_postings_received,o.normalized_jobs,"
            "o.postings_with_trustworthy_timestamps,o.postings_at_most_24h_old,"
            "(SELECT MAX(p.completed_at) FROM inventory_target_observations p "
            "WHERE p.target_identity=o.target_identity "
            "AND p.completed_at<o.completed_at) AS previous_completed_at "
            "FROM inventory_target_observations o WHERE o.run_id=? "
            "ORDER BY o.source,o.target_identity",
            (run_id,),
        ).fetchall()
        state_rows = connection.execute(
            "SELECT target_identity,source,first_observed_at,previous_observed_at,"
            "last_observed_at,observation_count,last_run_id "
            "FROM inventory_target_coverage_state "
            "ORDER BY source,target_identity"
        ).fetchall()
        relevant_state_rows = [
            row
            for row in state_rows
            if row["target_identity"] in parent_targets
        ]
        has_future_state = any(
            datetime.fromisoformat(row["last_observed_at"]) > normalized_generated_at
            for row in relevant_state_rows
        )
        if has_future_state:
            # Replay an older run against the observation ledger as it existed at
            # that run's persisted time. The compact state intentionally tracks
            # only the latest observation and can otherwise leak future coverage.
            as_of_rows = connection.execute(
                "SELECT target_identity,source,MIN(completed_at) AS first_observed_at,"
                "MAX(completed_at) AS last_observed_at "
                "FROM inventory_target_observations "
                "WHERE completed_at<=? "
                "GROUP BY target_identity,source "
                "ORDER BY source,target_identity",
                (normalized_generated_at.isoformat(),),
            ).fetchall()
            state_by_target = {
                row["target_identity"]: row
                for row in as_of_rows
                if row["target_identity"] in parent_targets
            }
        else:
            state_by_target = {
                row["target_identity"]: row for row in relevant_state_rows
            }

    first_observed = [
        datetime.fromisoformat(row["first_observed_at"])
        for row in state_by_target.values()
    ]
    history_started_at = min(first_observed) if first_observed else None

    target_reports: list[TargetObservationTelemetry] = []
    for row in current_rows:
        completed_at = datetime.fromisoformat(row["completed_at"])
        previous_completed_at = (
            datetime.fromisoformat(row["previous_completed_at"])
            if row["previous_completed_at"]
            else None
        )
        revisit_hours = (
            round((completed_at - previous_completed_at).total_seconds() / 3600, 3)
            if previous_completed_at is not None
            else None
        )
        target_reports.append(
            TargetObservationTelemetry(
                target_identity=row["target_identity"],
                source=row["source"],
                status=row["status"],
                started_at=datetime.fromisoformat(row["started_at"]),
                completed_at=completed_at,
                runtime_ms=row["runtime_ms"],
                raw_postings_received=row["raw_postings_received"],
                normalized_jobs=row["normalized_jobs"],
                postings_with_trustworthy_timestamps=row[
                    "postings_with_trustworthy_timestamps"
                ],
                postings_at_most_24h_old=row["postings_at_most_24h_old"],
                previous_completed_at=previous_completed_at,
                revisit_hours=revisit_hours,
            )
        )

    providers: list[ProviderObservedCoverage] = []
    for source in sorted(selected_limits):
        approved = approved_by_source[source]
        current = [row for row in target_reports if row.source == source]
        observed = approved.intersection(state_by_target)
        current_revisit_gaps = [
            row.revisit_hours
            for row in current
            if row.revisit_hours is not None
        ]
        last_observed = [
            datetime.fromisoformat(state_by_target[target_identity]["last_observed_at"])
            for target_identity in observed
        ]
        normalized_jobs = sum(row.normalized_jobs for row in current)
        timestamped = sum(
            row.postings_with_trustworthy_timestamps for row in current
        )
        runtimes = [row.runtime_ms for row in current]
        providers.append(
            ProviderObservedCoverage(
                source=source,
                approved_registry_targets=len(approved),
                targets_per_cohort=selected_limits[source],
                current_targets_attempted=len(current),
                current_targets_succeeded=sum(row.status == "success" for row in current),
                current_targets_partial=sum(row.status == "partial" for row in current),
                current_targets_failed=sum(
                    row.status not in {"success", "partial"} for row in current
                ),
                raw_postings_received=sum(
                    row.raw_postings_received for row in current
                ),
                normalized_jobs=normalized_jobs,
                postings_with_trustworthy_timestamps=timestamped,
                timestamp_known_rate=(
                    round(timestamped / normalized_jobs, 6)
                    if normalized_jobs
                    else None
                ),
                postings_at_most_24h_old=sum(
                    row.postings_at_most_24h_old for row in current
                ),
                approved_targets_observed_ever=len(observed),
                approved_targets_never_observed=len(approved) - len(observed),
                observed_coverage_rate=round(len(observed) / len(approved), 6),
                revisit_samples=len(current_revisit_gaps),
                p95_observed_revisit_hours=_percentile_float(
                    current_revisit_gaps, 0.95
                ),
                max_observed_revisit_hours=(
                    round(max(current_revisit_gaps), 3)
                    if current_revisit_gaps
                    else None
                ),
                max_hours_since_last_observation=(
                    round(
                        max(
                            (
                                normalized_generated_at
                                - value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)
                            ).total_seconds()
                            / 3600
                            for value in last_observed
                        ),
                        3,
                    )
                    if last_observed
                    else None
                ),
                target_runtime_p50_ms=_percentile_int(runtimes, 0.50),
                target_runtime_p95_ms=_percentile_int(runtimes, 0.95),
            )
        )

    return ObservedCoverageReport(
        run_id=run_id,
        parent_registry_id=parent_registry.registry_id,
        parent_registry_sha256=sha256_json(parent_registry.model_dump(mode="json")),
        selected_registry_id=selected_registry.registry_id,
        generated_at=normalized_generated_at,
        observation_history_started_at=history_started_at,
        providers=providers,
        targets=target_reports,
    )

def _pinned_static_repeat_invalid_scope(
    pinned: ProductionSourceRegistry,
    effective: ProductionSourceRegistry,
    admitted: list[ProductionTarget],
) -> frozenset[str]:
    """Authorize exact surviving static routes, never overlay or alias matches."""
    pinned_counts = Counter(target.target_identity.casefold() for target in pinned.targets)
    effective_counts = Counter(target.target_identity.casefold() for target in effective.targets)
    # An exact overlay duplicate can be collapsed by overlay_admitted_targets.
    # Keep it out of this trial too: only unambiguous static provenance is in scope.
    overlay_keys = {target.target_identity.casefold() for target in admitted}
    by_exact_identity = {target.target_identity: target for target in effective.targets}
    eligible: set[str] = set()
    for initial in pinned.targets:
        identity = initial.target_identity
        key = identity.casefold()
        if pinned_counts[key] != 1 or effective_counts[key] != 1 or key in overlay_keys:
            continue
        current = by_exact_identity.get(identity)
        if current is not None and (
            current.source == initial.source and current.coordinates == initial.coordinates
        ):
            eligible.add(identity)
    return frozenset(eligible)


def load_target_selection_state(
    repository,
    registry: ProductionSourceRegistry,
    *,
    defer_recent_hpe_failure: bool = False,
    defer_repeated_invalid_targets: bool = False,
    repeat_invalid_static_scope: frozenset[str] | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, str | None]]:
    """Load durable fairness timestamps for the current approved registry.

    A target's due timestamp is its last successful/partial observation when one
    exists, otherwise its first discovery time. Static registry targets that
    predate live discovery have no discovery row and are treated as oldest.
    """

    InventoryRunStore(repository)
    approved = {target.target_identity: target.source for target in registry.targets}
    state = {
        target_identity: {
            "last_observed_at": None,
            "first_discovered_at": None,
        }
        for target_identity in approved
    }
    with repository.connect() as connection:
        # Only exact currently approved identities affect fairness. Join both
        # indexed timestamp tables once per bounded group, rather than sending
        # the ever-growing historical/inactive registry back to the planner.
        identities = tuple(sorted(approved))
        for offset in range(0, len(identities), 500):
            chunk = identities[offset:offset + 500]
            values = ",".join("(CAST(? AS TEXT))" for _ in chunk)
            rows = connection.execute(
                f"WITH approved(target_identity) AS (VALUES {values}) "
                "SELECT a.target_identity,o.last_observed_at,d.first_discovered_at "
                "FROM approved a "
                "LEFT JOIN inventory_target_coverage_state o ON a.target_identity=o.target_identity "
                "LEFT JOIN source_discovery_targets d ON a.target_identity=d.target_identity "
                "WHERE o.target_identity IS NOT NULL OR d.target_identity IS NOT NULL",
                chunk,
            ).fetchall()
            for row in rows:
                state[row["target_identity"]].update(
                    last_observed_at=row["last_observed_at"],
                    first_discovered_at=row["first_discovered_at"],
                )

        if defer_repeated_invalid_targets:
            trial_approved = approved
            if repeat_invalid_static_scope is not None:
                trial_approved = {
                    identity: source for identity, source in approved.items()
                    if identity in repeat_invalid_static_scope
                }
            if trial_approved:
                observed_at = now or datetime.now(UTC)
                for identity, source in recently_persistent_invalid_targets(
                    connection, now=observed_at, approved=trial_approved,
                ).items():
                    if trial_approved.get(identity) == source:
                        state[identity]["repeat_invalid_deferred"] = "yes"

        if defer_recent_hpe_failure and HPE_TARGET_ID in approved:
            observation = latest_hpe_observation(connection)
            if observation is not None and observation["status"] in {"partial", "rate_limited"}:
                completed = datetime.fromisoformat(observation["completed_at"])
                age = (now or datetime.now(UTC)) - completed
                if timedelta(0) <= age < timedelta(hours=1):
                    state[HPE_TARGET_ID]["retry_deferred"] = "yes"

    return state


def ashby_pilot_replacement_routes(registry: ProductionSourceRegistry) -> set[str]:
    """Only exact, unambiguous, health-approved routes in this ordinary registry."""
    counts = Counter(t.target_identity.casefold() for t in registry.targets)
    return {
        t.target_identity for t in registry.targets
        if t.source == "ashby" and t.health_classification == "active"
        and t.coordinates["board"].strip() and counts[t.target_identity.casefold()] == 1
    }


def mark_ashby_pilot_replacement_ineligible(registry, ordinary_subset, selection_state):
    """Keep alias routes in ordinary selection, but do not add them as replacements."""
    original = {t.target_identity for t in ordinary_subset.targets}
    eligible = ashby_pilot_replacement_routes(registry)
    for t in registry.targets:
        identity = t.target_identity
        if t.source == "ashby" and identity not in original and identity not in eligible:
            selection_state[identity]["pilot_replacement_ineligible"] = "yes"


def _selection_due_key(
    target,
    selection_state: dict[str, dict[str, str | None]],
) -> tuple[bool, datetime, str, str]:
    value = selection_state.get(target.target_identity, {})
    raw_due = value.get("last_observed_at") or value.get("first_discovered_at")
    if raw_due:
        due = datetime.fromisoformat(raw_due)
        due = due.replace(tzinfo=due.tzinfo or UTC).astimezone(UTC)
    else:
        due = datetime.min.replace(tzinfo=UTC)
    return (
        value.get("retry_deferred") == "yes" or value.get("repeat_invalid_deferred") == "yes"
        or value.get("pilot_replacement_ineligible") == "yes",
        due,
        hashlib.sha256(target.target_identity.encode()).hexdigest(),
        target.target_identity,
    )


def history_aware_registry(
    registry: ProductionSourceRegistry,
    *,
    cohort: int,
    limits: dict[str, int],
    selection_state: dict[str, dict[str, str | None]],
) -> ProductionSourceRegistry:
    """Select the oldest-due targets without resetting progress on registry growth."""

    if cohort < 0:
        raise ValueError("cohort must be non-negative")
    providers = tuple(
        source for source in PROVIDERS if source in registry.target_counts_by_source
    )
    if set(limits) != set(providers) or any(value < 1 for value in limits.values()):
        raise ValueError("refresh limits must contain positive counts for every provider")
    approved = {target.target_identity for target in registry.targets}
    if not approved.issubset(selection_state):
        raise ValueError("selection state is missing an approved target")

    selected = []
    for source in providers:
        candidates = sorted(
            (target for target in registry.targets if target.source == source),
            key=lambda target: _selection_due_key(target, selection_state),
        )
        limit = limits[source]
        if limit > len(candidates):
            raise ValueError(f"refresh limit exceeds {source} registry size")
        selected.extend(candidates[:limit])

    selected.sort(key=lambda target: target.target_identity)
    parent_sha = sha256_json(registry.model_dump(mode="json"))
    identity = sha256_json(
        {
            "parent_registry_sha256": parent_sha,
            "cohort": cohort,
            "limits": limits,
            "selection_strategy": "oldest-due-v1",
            "targets": [target.target_identity for target in selected],
        }
    )[:16]
    return ProductionSourceRegistry(
        registry_id=f"{registry.registry_id}-refresh-{cohort}-{identity}",
        target_universe_git_blob_sha=registry.target_universe_git_blob_sha,
        health_manifest_sha256=registry.health_manifest_sha256,
        health_evidence_updated_at=registry.health_evidence_updated_at,
        approval_policy=registry.approval_policy,
        target_counts_by_source=dict(
            sorted(Counter(target.source for target in selected).items())
        ),
        targets=selected,
    )


def yield_aware_registry(
    registry: ProductionSourceRegistry,
    *,
    cohort: int,
    fairness_limits: dict[str, int],
    selection_state: dict[str, dict[str, str | None]],
    yield_state: dict[str, TargetYieldSignal],
    extra_budget: int = YIELD_PRIORITY_EXTRA_BUDGET,
) -> tuple[ProductionSourceRegistry, dict[str, int]]:
    """Preserve the oldest-due fairness floor and spend only spare capacity on yield.

    The fairness selection is identical to oldest-due-v1. High-yield targets are
    added on top, never substituted for due targets, so the stable-registry
    coverage horizon is not weakened by exploitation.
    """

    fairness = history_aware_registry(
        registry,
        cohort=cohort,
        limits=fairness_limits,
        selection_state=selection_state,
    )
    selected_ids = {target.target_identity for target in fairness.targets}
    spare_capacity = max(0, MAX_REFRESH_TARGETS - len(fairness.targets))
    bonus_budget = min(extra_budget, spare_capacity)
    extras = yield_priority_targets(
        registry,
        already_selected=selected_ids | {
            identity for identity, state in selection_state.items()
            if state.get("repeat_invalid_deferred") == "yes"
            or state.get("pilot_replacement_ineligible") == "yes"
        },
        yield_state=yield_state,
        budget=bonus_budget,
    )

    selected = [*fairness.targets, *extras]
    selected.sort(key=lambda target: target.target_identity)
    bonus_counts = dict(sorted(Counter(target.source for target in extras).items()))
    parent_sha = sha256_json(registry.model_dump(mode="json"))
    identity = sha256_json(
        {
            "parent_registry_sha256": parent_sha,
            "cohort": cohort,
            "fairness_limits": fairness_limits,
            "extra_budget": bonus_budget,
            "selection_strategy": "yield-aware-oldest-due-v1",
            "yield_priority_targets": [
                target.target_identity for target in extras
            ],
            "targets": [target.target_identity for target in selected],
        }
    )[:16]
    return (
        ProductionSourceRegistry(
            registry_id=f"{registry.registry_id}-refresh-{cohort}-{identity}",
            target_universe_git_blob_sha=registry.target_universe_git_blob_sha,
            health_manifest_sha256=registry.health_manifest_sha256,
            health_evidence_updated_at=registry.health_evidence_updated_at,
            approval_policy=registry.approval_policy,
            target_counts_by_source=dict(
                sorted(Counter(target.source for target in selected).items())
            ),
            targets=selected,
        ),
        bonus_counts,
    )


def apply_ordinary_static_invalid_hints(
    registry, *, cohort, fairness_limits, selection_state, yield_state, extra_budget,
    ordinary, ordinary_bonus, hints,
):
    """Replan once; keep original ordinary selection whenever parity is uncertain."""
    sources = {target.target_identity: target.source for target in registry.targets}
    selected = {target.target_identity for target in ordinary.targets}
    eligible = {
        identity for identity, source in hints.items()
        if identity in selected and source in {"ashby", "lever"}
        and sources.get(identity) == source
        and not (identity in yield_state and yield_state[identity].eligible_fresh_jobs)
    }
    if not eligible:
        return ordinary, ordinary_bonus, selection_state
    revised_state = {
        identity: {**value, **({"repeat_invalid_deferred": "yes"} if identity in eligible else {})}
        for identity, value in selection_state.items()
    }
    revised, bonus = yield_aware_registry(
        registry, cohort=cohort, fairness_limits=fairness_limits,
        selection_state=revised_state, yield_state=yield_state, extra_budget=extra_budget,
    )
    revised_ids = {target.target_identity for target in revised.targets}
    removed, added = selected - revised_ids, revised_ids - selected
    if (
        not removed or not removed <= eligible or len(removed) != len(added)
        or revised.target_counts_by_source != ordinary.target_counts_by_source
        or bonus != ordinary_bonus
        or any(sources.get(identity) not in {"ashby", "lever"} for identity in removed | added)
        or any(revised_state[identity].get("repeat_invalid_deferred") == "yes"
               for identity in added)
        or any(revised_state[identity].get("retry_deferred") == "yes"
               for identity in added)
        or any(revised_state[identity].get("pilot_replacement_ineligible") == "yes"
               for identity in added)
    ):
        return ordinary, ordinary_bonus, selection_state
    return revised, bonus, revised_state


def build_history_coverage_capacity(
    registry: ProductionSourceRegistry,
    *,
    limits: dict[str, int],
    selection_strategy: str = "oldest-due-v1",
    selected_counts: dict[str, int] | None = None,
) -> dict[str, object]:
    providers = []
    for source in PROVIDERS:
        count = registry.target_counts_by_source.get(source)
        if count is None:
            continue
        limit = limits[source]
        stable_full_coverage = math.ceil(count / limit)
        providers.append(
            {
                "source": source,
                "registry_targets": count,
                "fairness_targets_per_cohort": limit,
                "selected_targets_per_cohort": (
                    (selected_counts or limits).get(source, limit)
                ),
                "stable_registry_full_coverage_cohorts": stable_full_coverage,
                "fast_provider_horizon_met": (
                    None
                    if source == "workday"
                    else stable_full_coverage <= FAST_PROVIDER_COVERAGE_COHORTS
                ),
            }
        )
    return {
        "selection_strategy": selection_strategy,
        "registry_id": registry.registry_id,
        "registry_sha256": sha256_json(registry.model_dump(mode="json")),
        "growth_semantics": (
            "oldest-due fairness slots are preserved exactly; yield-priority targets "
            "may be added only from spare production capacity, so new admissions "
            "and exploitation cannot reset or displace due targets"
            if selection_strategy == "yield-aware-oldest-due-v1"
            else (
                "up to two selected, repeatedly invalid zero-yield Greenhouse slots "
                "may be replaced by due approved priority boards; other selections remain unchanged"
                if selection_strategy == "yield-aware-oldest-due-priority-greenhouse-v1"
                else "targets are ordered by durable due timestamp; new admissions do not "
                "recompute or reset existing targets' progress"
            )
        ),
        "providers": providers,
    }


def summarize_workday_index_funnel(
    artifacts: list[ShardCollectionArtifact],
) -> dict[str, int | bool | None]:
    """Summarize the existing index evidence, not successful coverage or HTTP requests.

    Legacy, deferred and fallback artifacts may lack these counters. Do not
    turn absent evidence into zero or read the database for this diagnostic.
    Detail attempts count resolved paths, not individual HTTP retry requests.
    """
    keys = (
        "index_unique_postings",
        "index_stale_skipped",
        "index_title_skipped",
        "candidate_paths",
        "detail_attempts",
        "partial_index_detail_deferred",
    )
    totals = dict.fromkeys(keys, 0)
    targets = sampled = 0
    for artifact in artifacts:
        for target in artifact.targets:
            if target.source != "workday":
                continue
            targets += 1
            telemetry = target.telemetry
            if (
                telemetry.get("collection_mode") != "index_first"
                or telemetry.get("fallback_full_collection") is not False
            ):
                continue
            # A capped positive-only slice can deliberately defer candidate paths.
            # Ordinary index paths have no such field.
            values = {key: telemetry.get(key) for key in keys[:-1]}
            values[keys[-1]] = telemetry.get(keys[-1], 0)
            if any(type(value) is not int or value < 0 for value in values.values()):
                continue
            unique, stale, title, candidates, attempts, deferred = (
                values[key] for key in keys
            )
            if (
                unique != target.raw_postings_received
                or stale + title + candidates + deferred != unique
                or attempts > candidates
                or (deferred and telemetry.get("partial_index_positive_only") is not True)
            ):
                continue
            sampled += 1
            for key in keys:
                totals[key] += values[key]
    return {
        "workday_targets": targets,
        "targets_with_index_counters": sampled,
        "counter_coverage_complete": targets > 0 and sampled == targets,
        **{key: totals[key] if sampled else None for key in keys},
    }


def build_fan_in_coverage_payload(
    *,
    repository,
    run_id: str,
    parent_registry: ProductionSourceRegistry,
    selected_registry: ProductionSourceRegistry,
    generated_at: datetime,
    fairness_limits: dict[str, int] | None = None,
    selection_strategy: str = "oldest-due-v1",
) -> dict[str, object]:
    """Build the JSON-ready coverage payload after a successful fan-in."""

    theoretical = build_history_coverage_capacity(
        parent_registry,
        limits=fairness_limits or selected_registry.target_counts_by_source,
        selection_strategy=selection_strategy,
        selected_counts=selected_registry.target_counts_by_source,
    )
    observed = build_observed_coverage_report(
        repository=repository,
        run_id=run_id,
        parent_registry=parent_registry,
        selected_registry=selected_registry,
        generated_at=generated_at,
    )
    return {
        "theoretical": theoretical,
        "observed": observed.model_dump(mode="json"),
    }


def _stable(values):
    return sorted(
        values,
        key=lambda target: (
            hashlib.sha256(target.target_identity.encode()).hexdigest(),
            target.target_identity,
        ),
    )


def _refresh_limits(
    registry: ProductionSourceRegistry,
    limits: dict[str, int] | None,
    *,
    cohort: int,
) -> dict[str, int]:
    if limits is not None:
        values = dict(limits)
    else:
        values = default_refresh_limits(registry)
    if sum(values.values()) > MAX_REFRESH_TARGETS:
        raise ValueError(f"refresh cohort exceeds {MAX_REFRESH_TARGETS}-target safety ceiling")
    return values


def rotating_registry(
    registry: ProductionSourceRegistry,
    *,
    cohort: int,
    limits: dict[str, int] | None = None,
) -> ProductionSourceRegistry:
    """Return one deterministic rotating cohort without weakening source approval."""
    if cohort < 0:
        raise ValueError("cohort must be non-negative")
    providers = tuple(source for source in PROVIDERS if source in registry.target_counts_by_source)
    limits = _refresh_limits(registry, limits, cohort=cohort)
    if set(limits) != set(providers) or any(value < 1 for value in limits.values()):
        raise ValueError("refresh limits must contain positive counts for every provider")

    selected = []
    for source in providers:
        candidates = _stable(target for target in registry.targets if target.source == source)
        limit = limits[source]
        if limit > len(candidates):
            raise ValueError(f"refresh limit exceeds {source} registry size")
        start = (cohort * limit) % len(candidates)
        chosen = [candidates[(start + offset) % len(candidates)] for offset in range(limit)]
        selected.extend(chosen)

    selected.sort(key=lambda target: target.target_identity)
    parent_sha = sha256_json(registry.model_dump(mode="json"))
    identity = sha256_json(
        {
            "parent_registry_sha256": parent_sha,
            "cohort": cohort,
            "limits": limits,
            "targets": [target.target_identity for target in selected],
        }
    )[:16]
    return ProductionSourceRegistry(
        registry_id=f"{registry.registry_id}-refresh-{cohort}-{identity}",
        target_universe_git_blob_sha=registry.target_universe_git_blob_sha,
        health_manifest_sha256=registry.health_manifest_sha256,
        health_evidence_updated_at=registry.health_evidence_updated_at,
        approval_policy=registry.approval_policy,
        target_counts_by_source=dict(
            sorted(Counter(target.source for target in selected).items())
        ),
        targets=selected,
    )



def validate_parent_registry_snapshot(
    *,
    parent_registry: ProductionSourceRegistry,
    refresh_plan: RefreshPlan | None,
) -> None:
    if refresh_plan is None:
        return
    parent_registry_sha = sha256_json(parent_registry.model_dump(mode="json"))
    if (
        refresh_plan.parent_registry_id != parent_registry.registry_id
        or refresh_plan.parent_registry_sha256 != parent_registry_sha
    ):
        raise ValueError("fan-in parent registry does not match refresh-plan snapshot")

def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")



def prepare_scheduled_cohort(
    *,
    repository: SQLiteRepository,
    max_lag_hours: int = 24,
    now: datetime | None = None,
    check_auto_proof_receipts: bool = False,
) -> dict[str, object]:
    """Recover obsolete slots and optionally signal a narrow idle proof receipt."""
    store = InventoryRefreshScheduleStore(repository)
    recovery = store.recover_stale_backlog(max_lag_hours=max_lag_hours, now=now)
    decision = store.next_due(now=now)
    proof_due = False
    if check_auto_proof_receipts and not decision.should_run:
        from job_scout.pending_auto_proofs import has_pending_auto_proofs

        proof_due = has_pending_auto_proofs(repository)
    return {
        **({"proof_receipt_due": proof_due} if check_auto_proof_receipts else {}),
        "should_run": decision.should_run,
        "cohort": decision.cohort,
        "current_cohort": decision.current_cohort,
        "last_completed_cohort": decision.last_completed_cohort,
        "recovery": recovery,
    }

def _scheduled_fan_in_mode(env) -> bool:
    """Reuse the plan job's accepted trigger; do not recheck the timer's wall clock."""
    if env.get("REFRESH_MODE") != "scheduled" or env.get("GITHUB_REF") != "refs/heads/main":
        return False
    if env.get("GITHUB_EVENT_NAME") == "schedule":
        return True
    return (
        env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and env.get("BACKUP_REQUESTED") == "true"
        and env.get("BACKUP_ENABLED") == "true"
        and bool(re.fullmatch(r"[1-9][0-9]*", env.get("BACKUP_ACTOR_ID", "")))
        and env.get("GITHUB_ACTOR_ID") == env.get("BACKUP_ACTOR_ID")
        and bool(env.get("GITHUB_ACTOR"))
        and env.get("GITHUB_TRIGGERING_ACTOR") == env.get("GITHUB_ACTOR")
        and env.get("GITHUB_RUN_ATTEMPT") == "1"
        and bool(re.fullmatch(r"timer-[0-9]{8}T[0-9]{2}(25|55)Z", env.get("BACKUP_SLOT", "")))
    )


def complete_scheduled_cohort(
    *,
    repository: SQLiteRepository,
    cohort: int,
    fan_in_report: Path,
) -> dict[str, object]:
    fan_in_payload = json.loads(fan_in_report.read_text(encoding="utf-8"))
    fan_in = fan_in_payload.get("fan_in")
    fan_in_status = fan_in.get("status") if isinstance(fan_in, dict) else None
    if isinstance(fan_in, dict) and fan_in.get("local_authorization_holds", 0):
        return {
            "cohort": cohort,
            "marked_completed": False,
            "fan_in_status": fan_in_status,
            "reason": "local authorization hold; inventory remains incomplete",
        }
    hpe_deferred = (
        fan_in_status == "partial" and isinstance(fan_in, dict)
        and fan_in.get("hpe_deferred") is True
    )
    if fan_in_status != "success" and not hpe_deferred:
        return {
            "cohort": cohort,
            "marked_completed": False,
            "fan_in_status": fan_in_status,
            "reason": "fan-in is not complete; logical cohort remains due for retry",
        }
    try:
        receipt = FanInReport.model_validate(fan_in)
    except ValueError:
        raise ValueError("scheduled completion requires a native fan-in report") from None
    if receipt.retained_membership_gaps or (receipt.replayed and receipt.hpe_deferred):
        return {
            "cohort": cohort, "marked_completed": False, "fan_in_status": fan_in_status,
            "reason": "retained inventory coverage is incomplete or unconfirmed",
        }
    run = InventoryRunStore(repository).get(receipt.run_id)
    if (
        run is None or run.status != receipt.status or run.completed_at is None
        or run.plan_id != receipt.inventory_plan_id or run.plan_id != receipt.registry_id
        or run.started_at != receipt.collection_started_at
        or run.completed_at != receipt.persisted_at
        or receipt.hpe_deferred != hpe_deferred
        or not re.fullmatch(rf".+-refresh-{cohort}-[0-9a-f]{{16}}", run.plan_id)
    ):
        raise ValueError("scheduled completion has no matching committed same-cohort inventory receipt")
    store = InventoryRefreshScheduleStore(repository)
    changed = store.mark_completed(cohort=cohort)
    return {
        "cohort": cohort,
        "marked_completed": changed,
        "fan_in_status": fan_in_status,
        "hpe_deferred": hpe_deferred,
        "last_completed_cohort": store.next_due().last_completed_cohort,
    }


def build_refresh_plan(
    *,
    registry: ProductionSourceRegistry,
    cohort: int,
    limits: dict[str, int] | None = None,
    shards: dict[str, int] | None = None,
    workday_detail_concurrency: int = DEFAULT_WORKDAY_DETAIL_CONCURRENCY,
    workday_briefs: list[WorkdayBriefBinding] | None = None,
    workday_retained_candidates: list[WorkdayRetainedCandidateBinding] | None = None,
    incremental_target_state: list[IncrementalTargetState] | None = None,
    selection_state: dict[str, dict[str, str | None]] | None = None,
    yield_state: dict[str, TargetYieldSignal] | None = None,
    yield_extra_budget: int = YIELD_PRIORITY_EXTRA_BUDGET,
    manual_repository=None,
    priority_repository=None,
    ordinary_repeat_invalid_scope: frozenset[str] | None = None,
    ordinary_backoff_stats: dict | None = None,
):
    providers = tuple(source for source in PROVIDERS if source in registry.target_counts_by_source)
    fairness_limits = _refresh_limits(registry, limits, cohort=cohort)

    yield_priority_counts: dict[str, int] = {}
    if selection_state is None:
        selection_strategy = "cohort-rotation-v1"
        subset = rotating_registry(
            registry,
            cohort=cohort,
            limits=fairness_limits,
        )
    elif yield_state is None:
        selection_strategy = "oldest-due-v1"
        subset = history_aware_registry(
            registry,
            cohort=cohort,
            limits=fairness_limits,
            selection_state=selection_state,
        )
    else:
        selection_strategy = "yield-aware-oldest-due-v1"
        subset, yield_priority_counts = yield_aware_registry(
            registry,
            cohort=cohort,
            fairness_limits=fairness_limits,
            selection_state=selection_state,
            yield_state=yield_state,
            extra_budget=yield_extra_budget,
        )

    # Aggregate only; no extra database reads or changes to plan selection.
    backoff_stats = ordinary_backoff_stats if ordinary_backoff_stats is not None else {}
    backoff_stats.update(attempted=0, hinted=0, applied=0, reason="not_eligible")
    # Ordinary scheduled path only; preserve the existing Greenhouse priority
    # path. Extra evidence reads are bounded to already-selected static A/L
    # routes and fail open to the unchanged authorized ordinary selection.
    if ordinary_repeat_invalid_scope and priority_repository is not None and (
        manual_repository is None and selection_state is not None and yield_state is not None
    ):
        approved = {
            target.target_identity: target.source for target in subset.targets
            if target.source in {"ashby", "lever"}
            and target.target_identity in ordinary_repeat_invalid_scope
        }
        backoff_stats["attempted"] = len(approved)
        if approved:
            try:
                with priority_repository.connect() as connection:
                    hints = bounded_ordinary_invalid_hints(
                        connection, approved=approved, now=datetime.now(UTC), stats=backoff_stats,
                    )
                backoff_stats["hinted"] = len(hints)
                old_selected = {target.target_identity for target in subset.targets}
                old_state = selection_state
                subset, yield_priority_counts, selection_state = apply_ordinary_static_invalid_hints(
                    registry, cohort=cohort, fairness_limits=fairness_limits,
                    selection_state=selection_state, yield_state=yield_state,
                    extra_budget=yield_extra_budget, ordinary=subset,
                    ordinary_bonus=yield_priority_counts, hints=hints,
                )
                if hints:
                    backoff_stats["applied"] = len(old_selected - {target.target_identity for target in subset.targets})
                    backoff_stats["reason"] = "applied" if backoff_stats["applied"] else (
                        "known_yield" if all(identity in yield_state and yield_state[identity].eligible_fresh_jobs for identity in hints)
                        else "parity"
                    )
                    print(json.dumps({
                        "event": "ordinary_static_invalid_backoff",
                        "hinted": len(hints), "applied": selection_state is not old_state,
                    }))
            except Exception as error:  # noqa: BLE001 - ordinary work must survive optional evidence failure.
                backoff_stats["reason"] = "history_unavailable"
                print(json.dumps({"ordinary_static_invalid_history_unavailable": type(error).__name__}))

    promoted = []
    if manual_repository is not None:
        from job_scout.manual_yield import prioritize

        if selection_state is None or yield_state is None or incremental_target_state is None:
            raise ValueError("manual ranking needs full planning evidence")
        subset, promoted = prioritize(
            manual_repository, registry, subset, yield_state, selection_state,
        )
    priority_swaps = {}
    priority_tracked = None
    if priority_repository is not None:
        if manual_repository is not None or selection_state is None or yield_state is None or incremental_target_state is None:
            raise ValueError("scheduled priority needs ordinary planning evidence")
        from job_scout.priority_greenhouse import PRIORITY
        from job_scout.priority_greenhouse import prioritize as prioritize_greenhouse
        subset, priority_swaps = prioritize_greenhouse(
            priority_repository, registry, subset, yield_state, selection_state,
        )
        selected_ids = {t.target_identity for t in subset.targets}
        priority_tracked = [b for b in PRIORITY if f"greenhouse:{b}" in selected_ids]
        if priority_swaps:
            selection_strategy = "yield-aware-oldest-due-priority-greenhouse-v1"
    effective_limits = dict(subset.target_counts_by_source)
    if shards is None:
        shards = {
            source: min(
                effective_limits[source],
                max(
                    DEFAULT_SHARDS[source],
                    math.ceil(
                        effective_limits[source] / MAX_TARGETS_PER_SHARD[source]
                    ),
                ),
            )
            for source in providers
        }
    else:
        shards = dict(shards)
    if (
        isinstance(workday_detail_concurrency, bool)
        or not isinstance(workday_detail_concurrency, int)
        or not 1 <= workday_detail_concurrency <= 8
    ):
        raise ValueError("Workday detail concurrency must be an integer from 1 to 8")
    if set(shards) != set(providers) or any(value < 1 for value in shards.values()):
        raise ValueError("refresh shards must contain positive counts for every provider")
    for source in providers:
        if shards[source] > subset.target_counts_by_source[source]:
            raise ValueError(f"shard count exceeds selected {source} targets")
        if math.ceil(subset.target_counts_by_source[source] / shards[source]) > (
            MAX_TARGETS_PER_SHARD[source]
        ):
            raise ValueError(f"{source} shard capacity exceeds production bound")
    if sum(shards.values()) > MAX_REFRESH_SHARDS:
        raise ValueError("refresh shard count exceeds production matrix ceiling")
    manifest = build_shard_manifest(subset, shard_counts_by_source=shards)

    planned_retained_candidates = None
    if workday_retained_candidates is not None:
        all_workday_boards = {
            target.source_target().board_id
            for target in registry.targets
            if target.source == "workday"
        }
        selected_workday_boards = {
            target.source_target().board_id
            for target in subset.targets
            if target.source == "workday"
        }
        seen_boards: set[str] = set()
        planned_retained_candidates = []
        for binding in workday_retained_candidates:
            if binding.board_id not in all_workday_boards:
                raise ValueError("retained Workday candidate board is outside production registry")
            if binding.board_id in seen_boards:
                raise ValueError("duplicate retained Workday candidate board")
            seen_boards.add(binding.board_id)
            if binding.board_id in selected_workday_boards:
                planned_retained_candidates.append(binding)

    planned_incremental_state = None
    if incremental_target_state is not None:
        registry_keys = {
            (target.source, target.source_target().board_id.strip())
            for target in registry.targets
            if target.source in (INCREMENTAL_SOURCES | CONDITIONAL_BOARD_SOURCES)
        }
        selected_keys = {
            (target.source, target.source_target().board_id.strip())
            for target in subset.targets
            if target.source in (INCREMENTAL_SOURCES | CONDITIONAL_BOARD_SOURCES)
        }
        states_by_key: dict[tuple[str, str], IncrementalTargetState] = {}
        for state in incremental_target_state:
            key = (state.source, state.board_id)
            if key not in registry_keys:
                raise ValueError("incremental target state is outside production registry")
            if state.source in CONDITIONAL_BOARD_SOURCES and state.board_etag is None:
                raise ValueError("conditional board state requires a validator")
            if key in states_by_key:
                raise ValueError("duplicate incremental target state")
            states_by_key[key] = state
        missing = {key for key in selected_keys if key[0] in INCREMENTAL_SOURCES}.difference(states_by_key)
        if missing:
            raise ValueError("incremental target state is missing a selected target")
        planned_incremental_state = [
            states_by_key[key] for key in sorted(selected_keys & states_by_key.keys())
        ]

    matrix = {
        "include": [
            {"shard_id": shard.shard_id, "source": shard.source}
            for shard in manifest.shards
        ]
    }
    plan = RefreshPlan(
        parent_registry_id=registry.registry_id,
        parent_registry_sha256=sha256_json(registry.model_dump(mode="json")),
        refresh_registry_id=subset.registry_id,
        refresh_registry_sha256=sha256_json(subset.model_dump(mode="json")),
        shard_manifest_sha256=manifest.manifest_sha256,
        target_limits_by_source=effective_limits,
        shard_counts_by_source=shards,
        target_counts_by_source=subset.target_counts_by_source,
        total_targets=len(subset.targets),
        total_shards=len(manifest.shards),
        selection_strategy=selection_strategy,
        fairness_floor_by_source=(
            fairness_limits if selection_state is not None else None
        ),
        yield_priority_targets_by_source=yield_priority_counts,
        yield_signal_sha256=(
            sha256_json(
                {
                    target_identity: signal.model_dump(mode="json")
                    for target_identity, signal in sorted(yield_state.items())
                }
            )
            if yield_state is not None
            else None
        ),
        workday_detail_concurrency=workday_detail_concurrency,
        workday_briefs=(None if workday_briefs is None else list(workday_briefs)),
        workday_retained_candidates=planned_retained_candidates,
        incremental_target_state=planned_incremental_state,
        manual_greenhouse_boards=promoted,
        priority_greenhouse_swaps=priority_swaps,
        priority_greenhouse_tracked=priority_tracked,
        matrix=matrix,
    )
    return plan, subset, manifest


def _refresh_collector_factory(
    source: str,
    *,
    workday_detail_concurrency: int,
    registry: ProductionSourceRegistry,
    workday_briefs,
    workday_retained_candidates,
    incremental_target_state,
    manual_greenhouse_boards=(),
):
    if source == "workday":
        if workday_briefs is None or workday_retained_candidates is None:
            return WorkdayCollector(detail_concurrency=workday_detail_concurrency)
        return IndexFirstWorkdayCollector(
            registry=registry,
            briefs=workday_briefs,
            detail_concurrency=workday_detail_concurrency,
        )
    if incremental_target_state is not None and source == "greenhouse":
        collector = GreenhouseCollector(incremental_states=incremental_target_state)
        collector.list_only_boards = frozenset(manual_greenhouse_boards)
        return collector
    if incremental_target_state is not None and source == "smartrecruiters":
        return SmartRecruitersCollector(incremental_states=incremental_target_state)
    collector = default_collector_factory(source)
    if source == "workable":
        # Use the existing canary request budget. Collection alone is not
        # proof of an accepting application or exact original publication.
        collector.detail_budget = 8
        collector.require_employer_proof = True
    if incremental_target_state is not None and source in CONDITIONAL_BOARD_SOURCES:
        collector.board_etags = {
            state.board_id: state.board_etag for state in incremental_target_state
            if state.source == source and state.board_etag
        }
    return collector


def collect_refresh_shard(
    *,
    registry: ProductionSourceRegistry,
    manifest: CollectionShardManifest,
    plan: RefreshPlan,
    shard_id: str,
    repo_root: Path = Path("."),
    pilot_meter: repeat_invalid_pilot.ReplacementCredits | None = None,
) -> ShardCollectionArtifact:
    """Collect one production refresh shard after validating refresh provenance."""
    registry_sha = sha256_json(registry.model_dump(mode="json"))
    if (
        plan.refresh_registry_id != registry.registry_id
        or plan.refresh_registry_sha256 != registry_sha
        or plan.shard_manifest_sha256 != manifest.manifest_sha256
    ):
        raise ValueError("refresh plan does not match registry/manifest")
    workday_briefs = (
        None
        if plan.workday_briefs is None
        else load_bound_workday_briefs(
            plan.workday_briefs,
            repo_root=repo_root,
        )
    )
    if plan.priority_greenhouse_swaps:
        from job_scout.priority_greenhouse import DONORS, PRIORITY

        selected = {t.target_identity for t in registry.targets}
        swaps = plan.priority_greenhouse_swaps
        if (
            plan.manual_greenhouse_boards or pilot_meter is not None
            or not set(swaps) <= set(PRIORITY)
            or not set(swaps.values()) <= set(DONORS)
            or len(set(swaps.values())) != len(swaps)
            or any(f"greenhouse:{b}" not in selected for b in swaps)
            or any(f"greenhouse:{b}" in selected for b in swaps.values())
            or plan.incremental_target_state is None
            or not set(swaps) <= {
                state.board_id for state in plan.incremental_target_state
                if state.source == "greenhouse"
            }
        ):
            raise ValueError("invalid scheduled priority Greenhouse swap")
    factory = partial(
        _refresh_collector_factory,
        workday_detail_concurrency=plan.workday_detail_concurrency,
        registry=registry,
        workday_briefs=workday_briefs,
        workday_retained_candidates=plan.workday_retained_candidates,
        incremental_target_state=plan.incremental_target_state,
        manual_greenhouse_boards=[*plan.manual_greenhouse_boards, *plan.priority_greenhouse_swaps],
    )

    def target_factory(target):
        if pilot_meter is not None and target.target_identity in pilot_meter.routes:
            if target.source != "ashby" or plan.manual_greenhouse_boards:
                raise ValueError("non-Ashby or manual board in pilot credit set")
            return pilot_meter.collector(target)
        return factory(target.source)

    return collect_shard(
        registry=registry,
        manifest=manifest,
        shard_id=shard_id,
        collector_factory=factory,
        **({"target_collector_factory": target_factory} if pilot_meter is not None else {}),
    )


def _retained_workday_invalidation_identities(
    plan: RefreshPlan,
) -> list[tuple[str, str, str]]:
    if plan.workday_retained_candidates is None:
        return []
    return sorted(
        {
            ("workday", binding.board_id, source_job_id)
            for binding in plan.workday_retained_candidates
            for source_job_id in binding.source_job_ids
        }
    )


def ordinary_static_backoff_enabled(args, env, *, pilot_binding, scheduled_pin, static_trial):
    """The workflow also enables Greenhouse priority for ordinary manual runs."""
    return (
        env.get("REFRESH_MODE") == "scheduled"
        and env.get("GITHUB_REF") == "refs/heads/main"
        and args.scheduled_priority_greenhouse and not args.cypher_ranked
        and not pilot_binding and not scheduled_pin and not static_trial
        and not args.defer_repeated_invalid_targets
    )


def main(*, guarded_schedule_authority=None) -> None:
    parser = argparse.ArgumentParser(prog="python -m job_scout.inventory_refresh")
    commands = parser.add_subparsers(dest="command", required=True)

    plan = commands.add_parser("plan")
    plan.add_argument("--registry", type=Path, required=True)
    plan.add_argument("--cohort", type=int, required=True)
    plan.add_argument("--output-dir", type=Path, required=True)
    plan.add_argument("--public-summary-file", type=Path)
    plan.add_argument("--incremental-checkpoint", type=Path)
    plan.add_argument("--database", type=Path, required=True)
    plan.add_argument("--plan-dir", type=Path, default=Path("config/sourcing_plans"))
    plan.add_argument("--repo-root", type=Path, default=Path("."))
    plan.add_argument(
        "--workday-limit",
        type=int,
        choices=WORKDAY_RAMP_LEVELS,
        default=DEFAULT_LIMITS["workday"],
        help="Explicit guarded Workday ramp level; never auto-escalates.",
    )
    plan.add_argument(
        "--workday-detail-concurrency",
        type=int,
        choices=range(1, 9),
        default=DEFAULT_WORKDAY_DETAIL_CONCURRENCY,
        help="Bounded concurrent Workday detail reads per target.",
    )
    plan.add_argument(
        "--fast-provider-coverage-cohorts",
        type=int,
        choices=FAST_PROVIDER_COVERAGE_OPTIONS,
        default=FAST_PROVIDER_COVERAGE_COHORTS,
        help="Logical cohorts for the approved non-Workday coverage floor.",
    )
    plan.add_argument(
        "--yield-extra-budget",
        type=int,
        choices=range(YIELD_PRIORITY_EXTRA_BUDGET + 1),
        default=YIELD_PRIORITY_EXTRA_BUDGET,
        help=(
            "Extra positive-yield target slots added after the oldest-due fairness floor."
        ),
    )

    plan.add_argument("--defer-recent-hpe-failure", action="store_true")
    plan.add_argument("--cypher-ranked", action="store_true")
    plan.add_argument("--scheduled-priority-greenhouse", action="store_true")
    repeat_invalid_options = plan.add_mutually_exclusive_group()
    repeat_invalid_options.add_argument(
        "--defer-repeated-invalid-targets",
        action="store_true",
        help="Trial: briefly rank repeatedly invalid Ashby, Greenhouse and Lever routes last",
    )

    repeat_invalid_options.add_argument(
        "--defer-repeated-invalid-static-only",
        action="store_true",
        help="Plan-only trial: defer only unchanged, unambiguous routes from a pinned registry",
    )
    repeat_invalid_options.add_argument(
        "--scheduled-repeat-invalid-static-registry-sha256",
        help="Optional scheduled static-only trial; a stale pin leaves ordinary planning in place",
    )
    repeat_invalid_options.add_argument("--repeat-invalid-pilot-spec")
    plan.add_argument(
        "--repeat-invalid-static-registry-sha256",
        help="Required canonical registry SHA-256 for the static-only trial",
    )

    collect = commands.add_parser("collect")
    collect.add_argument("--registry", type=Path, required=True)
    collect.add_argument("--manifest", type=Path, required=True)
    collect.add_argument("--refresh-plan", type=Path, required=True)
    collect.add_argument("--shard-id", required=True)
    collect.add_argument("--output", type=Path, required=True)
    collect.add_argument("--public-summary-file", type=Path)
    collect.add_argument("--repo-root", type=Path, default=Path("."))
    collect.add_argument("--pilot-budget-output", type=Path)

    fan_in = commands.add_parser("fan-in")
    fan_in.add_argument("--registry", type=Path, required=True)
    fan_in.add_argument("--parent-registry", type=Path, required=True)
    fan_in.add_argument("--manifest", type=Path, required=True)
    fan_in.add_argument("--refresh-plan", type=Path)
    fan_in.add_argument("--artifacts-dir", type=Path, required=True)
    fan_in.add_argument("--database", type=Path, required=True)
    fan_in.add_argument("--output", type=Path, required=True)
    fan_in.add_argument("--incremental-checkpoint", type=Path)
    fan_in.add_argument("--retention-hours", type=int, default=72)
    fan_in.add_argument("--skip-retention", action="store_true")
    fan_in.add_argument("--allow-hpe-deferral", action="store_true")
    fan_in.add_argument("--scheduled-cohort", type=int)
    fan_in.add_argument("--schedule-completion-output", type=Path)

    verify_profiles = commands.add_parser("verify-profile-snapshot")
    verify_profiles.add_argument("--refresh-plan", type=Path, required=True)
    verify_profiles.add_argument("--database", type=Path, required=True)
    verify_profiles.add_argument(
        "--plan-dir", type=Path, default=Path("config/sourcing_plans")
    )
    verify_profiles.add_argument("--repo-root", type=Path, default=Path("."))

    prune = commands.add_parser("prune")
    prune.add_argument("--database", type=Path, required=True)
    prune.add_argument("--output", type=Path, required=True)
    prune.add_argument("--retention-hours", type=int, default=72)

    schedule_recover = commands.add_parser("schedule-recover")
    schedule_recover.add_argument("--database", type=Path, required=True)
    schedule_recover.add_argument("--output", type=Path, required=True)
    schedule_recover.add_argument("--max-lag-hours", type=int, default=24)

    schedule_prepare = commands.add_parser("schedule-prepare")
    schedule_prepare.add_argument("--database", type=Path, required=True)
    schedule_prepare.add_argument("--output", type=Path, required=True)
    schedule_prepare.add_argument("--recovery-output", type=Path, required=True)
    schedule_prepare.add_argument("--max-lag-hours", type=int, default=24)
    schedule_prepare.add_argument("--check-auto-proof-receipts", action="store_true")

    schedule_next = commands.add_parser("schedule-next")
    schedule_next.add_argument("--database", type=Path, required=True)
    schedule_next.add_argument("--output", type=Path, required=True)

    schedule_complete = commands.add_parser("schedule-complete")
    schedule_complete.add_argument("--database", type=Path, required=True)
    schedule_complete.add_argument("--cohort", type=int, required=True)
    schedule_complete.add_argument("--fan-in-report", type=Path, required=True)
    schedule_complete.add_argument("--output", type=Path, required=True)

    args = parser.parse_args()
    try:
        if guarded_schedule_authority is not None and args.command != "schedule-prepare":
            raise RuntimeError("schedule transfer admission held")
        if args.command == "schedule-recover":
            args.database.parent.mkdir(parents=True, exist_ok=True)
            repository = create_repository(args.database)
            payload = InventoryRefreshScheduleStore(repository).recover_stale_backlog(
                max_lag_hours=args.max_lag_hours
            )
            _write_json(args.output, payload)
            print(json.dumps(payload, sort_keys=True))
            return

        if args.command == "schedule-prepare":
            args.database.parent.mkdir(parents=True, exist_ok=True)
            # The hourly decision only reads/writes schedule state and may
            # read one pending receipt flag. Legacy delivery-group repair
            # belongs to the existing inventory/delivery consumers, not this
            # preflight. Keep PostgreSQL schema/trigger validation and preserve
            # fresh SQLite initialization for local use.
            backend = selected_backend()
            guard_mode = os.getenv("JOBSIFT_NEON_TRANSFER_GUARD")
            try:
                if guarded_schedule_authority is not None or (
                    backend == "postgres" and guard_mode not in {None, "false"}
                ):
                    from job_scout.neon_guarded_schedule import guarded_schedule_cli_prepare
                    from job_scout.storage.factory import postgres_database_url

                    if backend != "postgres":
                        raise RuntimeError("schedule transfer admission held")
                    try:
                        target_url = postgres_database_url()
                    except ValueError:
                        raise RuntimeError("schedule transfer admission held") from None
                    payload = guarded_schedule_cli_prepare(
                        launcher=guarded_schedule_authority,
                        database_url=target_url,
                        max_lag_hours=args.max_lag_hours,
                        check_auto_proof_receipts=args.check_auto_proof_receipts,
                        repository_factory=lambda _: create_repository(
                            args.database, initialized_only=True,
                        ),
                    )
                else:
                    repository = (
                        create_repository(args.database, initialized_only=True)
                        if backend == "postgres" else create_repository(args.database)
                    )
                    payload = prepare_scheduled_cohort(
                        repository=repository,
                        max_lag_hours=args.max_lag_hours,
                        check_auto_proof_receipts=args.check_auto_proof_receipts,
                    )
            except ScheduleRecoveryBlocked as exc:
                _write_json(args.recovery_output, {
                    "recovered": False,
                    "reason": "active_inventory_receipt",
                    "active_count": exc.active_count,
                    "lag_hours": exc.lag_hours,
                    "limit_hours": exc.limit_hours,
                })
                raise
            recovery = payload.pop("recovery")
            _write_json(args.output, payload)
            _write_json(args.recovery_output, recovery)
            print(json.dumps(payload, sort_keys=True))
            return

        if args.command == "schedule-next":
            args.database.parent.mkdir(parents=True, exist_ok=True)
            repository = create_repository(args.database)
            decision = InventoryRefreshScheduleStore(repository).next_due()
            payload = {
                "should_run": decision.should_run,
                "cohort": decision.cohort,
                "current_cohort": decision.current_cohort,
                "last_completed_cohort": decision.last_completed_cohort,
            }
            _write_json(args.output, payload)
            print(json.dumps(payload, sort_keys=True))
            return

        if args.command == "schedule-complete":
            args.database.parent.mkdir(parents=True, exist_ok=True)
            repository = create_repository(args.database)
            payload = complete_scheduled_cohort(
                repository=repository,
                cohort=args.cohort,
                fan_in_report=args.fan_in_report,
            )
            _write_json(args.output, payload)
            print(json.dumps(payload, sort_keys=True))
            return

        if args.command == "plan":
            pin = args.repeat_invalid_static_registry_sha256
            static_trial = args.defer_repeated_invalid_static_only
            if static_trial != (pin is not None):
                raise ValueError("static-only repeat-invalid trial needs both mode and registry pin")
            base_registry = load_production_registry(args.registry)
            pinned_static_registry = None
            pilot_binding = repeat_invalid_pilot.binding(args.repeat_invalid_pilot_spec, os.environ)
            scheduled_pin = (
                pilot_binding["pin"] if pilot_binding
                else args.scheduled_repeat_invalid_static_registry_sha256
            )
            backoff_status = "off"
            pilot_read_stats = {}
            if scheduled_pin and args.cypher_ranked:
                raise ValueError("scheduled backoff cannot be combined with manual ranking")
            if scheduled_pin:
                # A stale optional activation must never strand a scheduled cohort.
                if scheduled_pin == sha256_json(base_registry.model_dump(mode="json")):
                    pinned_static_registry = base_registry.model_copy(deep=True)
                    backoff_status = "pinned-static"
                else:
                    backoff_status = "registry-pin-mismatch"
            if static_trial:
                if pin != sha256_json(base_registry.model_dump(mode="json")):
                    raise ValueError("static-only repeat-invalid registry pin does not match")
                # Keep the pin's pre-overlay route data separate from the effective objects.
                pinned_static_registry = base_registry.model_copy(deep=True)
            args.database.parent.mkdir(parents=True, exist_ok=True)
            planning_repository = create_repository(args.database)
            if args.cypher_ranked:
                from job_scout.manual_yield import resolve

                resolve(planning_repository)
            discovery_store = SourceDiscoveryStore(planning_repository)
            admitted_targets, admission_health_evidence = (
                discovery_store.admitted_snapshot(
                    now=datetime.now(UTC),
                    max_health_age_hours=48,
                )
            )
            registry, admission_overlay = overlay_admitted_targets(
                base_registry,
                admitted_targets,
            )
            admission_overlay["health_evidence"] = admission_health_evidence
            admission_overlay["health_evidence_sha256"] = sha256_json(
                admission_health_evidence
            )
            limits = default_refresh_limits(
                registry,
                workday_limit=args.workday_limit,
                fast_provider_coverage_cohorts=args.fast_provider_coverage_cohorts,
            )
            workday_briefs = resolve_active_workday_brief_bindings(
                repository=planning_repository,
                plan_dir=args.plan_dir,
                repo_root=args.repo_root,
            )
            loaded_workday_briefs = load_bound_workday_briefs(
                workday_briefs,
                repo_root=args.repo_root,
            )
            workday_retained_candidates = resolve_retained_workday_candidate_bindings(
                repository=planning_repository,
                briefs=loaded_workday_briefs,
            )
            checkpoint = None
            checkpoint_metrics = {}
            if args.incremental_checkpoint is not None:
                checkpoint = IncrementalCheckpointStore.load(args.incremental_checkpoint)
            incremental_target_state = snapshot_incremental_target_state(
                planning_repository,
                registry,
                **({"checkpoint": checkpoint, "metrics": checkpoint_metrics}
                   if checkpoint is not None else {}),
            )
            if checkpoint is not None:
                checkpoint.save_atomic(args.incremental_checkpoint)
                print(json.dumps({"event": "incremental_planning_checkpoint", **checkpoint_metrics}),
                      flush=True)
            selection_state = load_target_selection_state(
                planning_repository,
                registry,
                defer_recent_hpe_failure=args.defer_recent_hpe_failure,
                defer_repeated_invalid_targets=(
                    args.defer_repeated_invalid_targets
                    or (pinned_static_registry is not None and pilot_binding is None)
                ),
                repeat_invalid_static_scope=(
                    _pinned_static_repeat_invalid_scope(
                        pinned_static_registry, registry, admitted_targets
                    )
                    if pinned_static_registry is not None else None
                ),
            )
            yield_state = load_target_yield_state(
                planning_repository,
                registry,
                loaded_workday_briefs,
            )
            ordinary_backoff_stats = {}
            plan_for = partial(
                build_refresh_plan,
                ordinary_backoff_stats=ordinary_backoff_stats,
                registry=registry,
                cohort=args.cohort,
                limits=limits,
                workday_detail_concurrency=args.workday_detail_concurrency,
                workday_briefs=workday_briefs,
                workday_retained_candidates=workday_retained_candidates,
                incremental_target_state=incremental_target_state,
                yield_state=yield_state,
                yield_extra_budget=args.yield_extra_budget,
                manual_repository=planning_repository if args.cypher_ranked else None,
                priority_repository=(
                    planning_repository if args.scheduled_priority_greenhouse
                    and not args.cypher_ranked and not pilot_binding and not scheduled_pin
                    and not static_trial and not args.defer_repeated_invalid_targets else None
                ),
                ordinary_repeat_invalid_scope=(
                    _pinned_static_repeat_invalid_scope(base_registry, registry, admitted_targets)
                    if ordinary_static_backoff_enabled(
                        args, os.environ, pilot_binding=pilot_binding,
                        scheduled_pin=scheduled_pin, static_trial=static_trial,
                    ) else None
                ),
            )
            # Read ordinary state once. The armed Ashby pilot may add only bounded
            # history evidence for ordinary-selected, unchanged static routes.
            if pilot_binding and backoff_status == "pinned-static":
                _, ordinary_subset, _ = plan_for(selection_state=selection_state)
                if repeat_invalid_pilot.budget_ok(
                    os.getenv("JOBSIFT_REPEAT_INVALID_BUDGET"), args.repeat_invalid_pilot_spec
                ):
                    scope = _pinned_static_repeat_invalid_scope(
                        pinned_static_registry, registry, admitted_targets
                    )
                    approved = {
                        t.target_identity: t.source for t in ordinary_subset.targets
                        if t.source == "ashby" and t.target_identity in scope
                    }
                    if approved:
                        try:
                            with planning_repository.connect() as connection:
                                hints = bounded_ashby_pilot_hints(
                                    connection, approved=approved, now=datetime.now(UTC),
                                    stats=pilot_read_stats,
                                )
                        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as error:
                            # Optional trial cannot prevent ordinary inventory. Avoid
                            # printing credentials or connection error text.
                            print(f"Pilot history unavailable: {type(error).__name__}")
                            hints = {}
                            backoff_status = "pilot-history-unavailable"
                        for identity in hints:
                            selection_state[identity]["repeat_invalid_deferred"] = "yes"
                        if hints:
                            mark_ashby_pilot_replacement_ineligible(registry, ordinary_subset, selection_state)
                else:
                    backoff_status = "pilot-budget-unverified"
            refresh, subset, manifest = plan_for(selection_state=selection_state)
            # Compare the optional scheduled hint to the same planning inputs,
            # without a second DB read, collector call or budget change.
            if scheduled_pin:
                hinted = {
                    identity for identity, state in selection_state.items()
                    if state.get("repeat_invalid_deferred") == "yes"
                }
                ordinary_state = {
                    identity: {k: v for k, v in state.items() if k not in {"repeat_invalid_deferred", "pilot_replacement_ineligible"}}
                    for identity, state in selection_state.items()
                }
                ordinary, _ = yield_aware_registry(
                    registry, cohort=args.cohort, fairness_limits=limits,
                    selection_state=ordinary_state, yield_state=yield_state,
                    extra_budget=args.yield_extra_budget,
                )
                selected_ids = {target.target_identity for target in subset.targets}
                ordinary_ids = {target.target_identity for target in ordinary.targets}
                displaced = ordinary_ids - selected_ids
                replacements = selected_ids - ordinary_ids
                if pilot_binding:
                    if (
                        backoff_status != "pinned-static" or not displaced
                        or displaced - hinted or len(displaced) != len(replacements)
                        or ordinary.target_counts_by_source != subset.target_counts_by_source
                        or any(not route.startswith("ashby:") for route in displaced | replacements)
                        or not replacements <= ashby_pilot_replacement_routes(registry)
                    ):
                        # No trial if it would change fairness, budget, or healthy selections.
                        refresh, subset, manifest = plan_for(selection_state=ordinary_state)
                        if backoff_status == "pinned-static":
                            backoff_status = "pilot-ineligible-normal-plan"
                        selected_ids = ordinary_ids
                        displaced, replacements = set(), set()
                    else:
                        _write_json(
                            args.output_dir / "repeat-invalid-pilot.json",
                            {
                                "binding": pilot_binding,
                                "manifest_sha256": manifest.manifest_sha256,
                                "allocations": repeat_invalid_pilot.allocations(manifest, sorted(replacements)),
                                "ordinary_targets": len(ordinary_ids),
                                "displaced_routes": sorted(displaced),
                                "replacement_routes": sorted(replacements),
                            },
                        )
                _write_json(
                    args.output_dir / "repeat-invalid-backoff.json",
                    {
                        "status": backoff_status,
                        "cooldown_hours": 12,
                        "hinted_routes": len(hinted),
                        "hinted_routes_still_selected": len(hinted & selected_ids),
                        "displaced_invalid_routes": len(displaced & hinted),
                        "displaced_other_routes": len(displaced - hinted),
                        "replacement_routes": len(replacements),
                        "displaced_route_ids": sorted(displaced),
                        "replacement_route_ids": sorted(replacements),
                        "ordinary_targets": len(ordinary_ids),
                        "selected_targets": len(selected_ids),
                        **pilot_read_stats,
                    },
                )
            # Bind the existing health evidence only for the ordinary native
            # schedule on main, not manual/protected single-run pilots.
            if (
                os.environ.get("REFRESH_MODE") == "scheduled"
                and os.environ.get("GITHUB_REF") == "refs/heads/main"
                and os.environ.get("GITHUB_EVENT_NAME") == "schedule"
                and not args.cypher_ranked and not static_trial and not pilot_binding
                and not scheduled_pin and not args.defer_repeated_invalid_targets
                and args.registry.resolve()
                == Path("config/source_registries/production_active_v1.json").resolve()
            ):
                refresh = refresh.model_copy(update={
                    "ashby_health_admission_sha256": sha256_json(admission_overlay),
                })
            _write_json(args.output_dir / "parent-registry.json", registry)
            _write_json(args.output_dir / "registry.json", subset)
            _write_json(args.output_dir / "manifest.json", manifest)
            _write_json(args.output_dir / "admission.json", admission_overlay)
            _write_json(args.output_dir / "matrix.json", refresh.matrix)
            _write_json(args.output_dir / "plan.json", refresh)
            _write_json(
                args.output_dir / "coverage.json",
                build_history_coverage_capacity(
                    registry,
                    limits=refresh.fairness_floor_by_source or limits,
                    selection_strategy=refresh.selection_strategy,
                    selected_counts=refresh.target_counts_by_source,
                ),
            )
            _write_json(
                args.output_dir / "refresh.json",
                {
                    "cohort": args.cohort,
                    "parent_registry_id": registry.registry_id,
                    "parent_registry_sha256": sha256_json(
                        registry.model_dump(mode="json")
                    ),
                    "selected_registry_id": subset.registry_id,
                    "selected_targets": len(subset.targets),
                    "priority_greenhouse_swaps": refresh.priority_greenhouse_swaps,
                    "selection_strategy": refresh.selection_strategy,
                    "fairness_floor_by_source": refresh.fairness_floor_by_source,
                    "yield_priority_targets_by_source": (
                        refresh.yield_priority_targets_by_source
                    ),
                    "yield_signal_sha256": refresh.yield_signal_sha256,
                    "yield_extra_budget": args.yield_extra_budget,
                    "ordinary_static_invalid_backoff": ordinary_backoff_stats,
                    "yield_positive_targets": sum(
                        signal.eligible_fresh_jobs > 0
                        for signal in yield_state.values()
                    ),
                    "target_counts_by_source": subset.target_counts_by_source,
                    "shard_counts_by_source": refresh.shard_counts_by_source,
                    "active_workday_briefs": len(refresh.workday_briefs),
                    "retained_workday_candidate_ids": sum(
                        len(binding.source_job_ids)
                        for binding in (refresh.workday_retained_candidates or [])
                    ),
                    "incremental_state_targets": len(
                        refresh.incremental_target_state or []
                    ),
                    "incremental_known_provider_ids": sum(
                        len(state.known_source_job_ids)
                        for state in (refresh.incremental_target_state or [])
                    ),
                    "dynamic_admitted_targets": admission_overlay[
                        "dynamic_admitted_targets"
                    ],
                    "dynamic_admission_sha256": admission_overlay[
                        "dynamic_admission_sha256"
                    ],
                },
            )
            if args.public_summary_file is not None:
                from job_scout.public_log_summary import plan_projection, write_sidecar

                write_sidecar(args.public_summary_file, plan_projection(refresh))
            else:
                print(json.dumps(refresh.model_dump(mode="json"), sort_keys=True))
            return

        if args.command == "verify-profile-snapshot":
            refresh_plan = RefreshPlan.model_validate_json(
                args.refresh_plan.read_text(encoding="utf-8")
            )
            if refresh_plan.workday_briefs is None:
                raise ValueError(
                    "refresh plan predates active Workday SearchBrief snapshot binding"
                )
            args.database.parent.mkdir(parents=True, exist_ok=True)
            repository = create_repository(args.database)
            verify_active_workday_brief_bindings(
                repository=repository,
                plan_dir=args.plan_dir,
                repo_root=args.repo_root,
                expected=refresh_plan.workday_briefs,
            )
            payload = {
                "active_workday_briefs": len(refresh_plan.workday_briefs),
                "snapshot_unchanged": True,
            }
            print(json.dumps(payload, sort_keys=True))
            return

        if args.command == "prune":
            args.database.parent.mkdir(parents=True, exist_ok=True)
            repository = create_repository(args.database)
            retention_started = time.perf_counter()
            retention = repository.prune_stale_inventory(
                retention_hours=args.retention_hours
            )
            membership_retention = InventoryRunStore(repository).prune_memberships(
                retention_hours=args.retention_hours,
                evaluated_at=datetime.now(UTC),
            )
            source_discovery_evidence = SourceDiscoveryStore(
                repository
            ).prune_evidence(retention_days=30)
            payload = {
                "retention": retention,
                "membership_retention": membership_retention,
                "source_discovery_evidence": source_discovery_evidence,
                "source_discovery_evidence_retention_days": 30,
                "retention_seconds": round(
                    time.perf_counter() - retention_started, 3
                ),
            }
            _write_json(args.output, payload)
            print(json.dumps(payload, sort_keys=True))
            return

        registry = load_production_registry(args.registry)
        manifest = CollectionShardManifest.model_validate_json(
            args.manifest.read_text(encoding="utf-8")
        )
        if args.command == "collect":
            refresh_plan = RefreshPlan.model_validate_json(
                args.refresh_plan.read_text(encoding="utf-8")
            )
            proof = repeat_invalid_pilot.load_proof(
                args.refresh_plan.parent / "repeat-invalid-pilot.json", manifest
            )
            meter = None
            if proof is not None and args.shard_id in proof["allocations"]:
                if args.pilot_budget_output is None:
                    raise ValueError("pilot request receipt path is required")
                meter = repeat_invalid_pilot.ReplacementCredits(proof["allocations"][args.shard_id])
            completed = False
            try:
                artifact = collect_refresh_shard(
                    registry=registry,
                    manifest=manifest,
                    plan=refresh_plan,
                    shard_id=args.shard_id,
                    repo_root=args.repo_root,
                    **({"pilot_meter": meter} if meter else {}),
                )
                if meter is not None and meter.exhausted:
                    raise ValueError("pilot shard exhausted its request budget")
                _write_json(args.output, artifact)
                completed = True
                if args.public_summary_file is not None:
                    from job_scout.public_log_summary import shard_projection, write_sidecar

                    write_sidecar(args.public_summary_file, shard_projection(artifact))
                else:
                    print(json.dumps(artifact.model_dump(mode="json"), sort_keys=True))
            finally:
                if meter is not None:
                    receipt = meter.receipt(proof, args.shard_id)
                    receipt["completed"] = completed
                    _write_json(args.pilot_budget_output, receipt)
            return

        refresh_plan: RefreshPlan | None = None
        if args.refresh_plan is not None:
            refresh_plan = RefreshPlan.model_validate_json(
                args.refresh_plan.read_text(encoding="utf-8")
            )
        parent_registry = load_production_registry(args.parent_registry)
        validate_parent_registry_snapshot(
            parent_registry=parent_registry,
            refresh_plan=refresh_plan,
        )

        if args.allow_hpe_deferral:
            if refresh_plan is None:
                raise ValueError("HPE deferral requires the bound refresh plan")
            parent_targets = {t.target_identity: t for t in parent_registry.targets}
            if any(parent_targets.get(t.target_identity) != t for t in registry.targets):
                raise ValueError("HPE deferral cannot persist targets outside the approved registry")

        artifact_paths = sorted(args.artifacts_dir.glob("*.json"))
        if not artifact_paths:
            raise ValueError("no shard artifact files found")
        artifact_load_started = time.perf_counter()
        artifacts = [
            ShardCollectionArtifact.model_validate_json(path.read_text(encoding="utf-8"))
            for path in artifact_paths
        ]
        index_first_used = any(
            target.telemetry.get("collection_mode") == "index_first"
            for artifact in artifacts
            for target in artifact.targets
        )
        invalidated_identities: list[tuple[str, str, str]] = []
        if refresh_plan is not None:
            registry_sha = sha256_json(registry.model_dump(mode="json"))
            if (
                refresh_plan.refresh_registry_id != registry.registry_id
                or refresh_plan.refresh_registry_sha256 != registry_sha
                or refresh_plan.shard_manifest_sha256 != manifest.manifest_sha256
            ):
                raise ValueError("fan-in refresh plan does not match registry/manifest")
            if index_first_used and refresh_plan.workday_retained_candidates is None:
                raise ValueError(
                    "index-first fan-in requires retained Workday candidate snapshot"
                )
            invalidated_identities = _retained_workday_invalidation_identities(
                refresh_plan
            )
        elif index_first_used:
            raise ValueError("index-first fan-in requires --refresh-plan")

        if (args.scheduled_cohort is None) != (args.schedule_completion_output is None):
            raise ValueError("scheduled completion requires both cohort and receipt path")
        if args.scheduled_cohort is not None and (
            refresh_plan is None or args.scheduled_cohort < 0
            or not re.fullmatch(rf".+-refresh-{args.scheduled_cohort}-[0-9a-f]{{16}}", registry.registry_id)
            or not _scheduled_fan_in_mode(os.environ)
        ):
            raise ValueError("scheduled completion requires matching scheduled main refresh plan")

        print(
            json.dumps(
                {
                    "event": "inventory_refresh_artifacts_loaded",
                    "shards": len(artifacts),
                    "elapsed_ms": round(
                        (time.perf_counter() - artifact_load_started) * 1000
                    ),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        args.database.parent.mkdir(parents=True, exist_ok=True)
        repository_started = time.perf_counter()
        repository = create_repository(args.database)
        print(
            json.dumps(
                {
                    "event": "inventory_refresh_repository_ready",
                    "elapsed_ms": round((time.perf_counter() - repository_started) * 1000),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        fan_in_started = time.perf_counter()
        report = persist_shard_artifacts(
            repository=repository,
            registry=registry,
            manifest=manifest,
            artifacts=artifacts,
            payload_retention_hours=args.retention_hours,
            invalidated_identities=invalidated_identities,
            allow_hpe_deferral=args.allow_hpe_deferral,
            **({"scheduled_cohort": args.scheduled_cohort} if args.scheduled_cohort is not None else {}),
            **({"checkpoint_path": args.incremental_checkpoint}
               if args.incremental_checkpoint is not None else {}),
        )
        fan_in_seconds = time.perf_counter() - fan_in_started
        ashby_health_reuse = smartrecruiters_health_reuse = greenhouse_health_reuse = None
        if (
            args.scheduled_cohort is not None
            and os.environ.get("GITHUB_EVENT_NAME") == "schedule"
            and refresh_plan is not None and args.refresh_plan is not None
            and refresh_plan.ashby_health_admission_sha256 is not None
        ):
            # Native fan-in is already committed. Renewal is a separate,
            # bounded use of the same evidence; it must never block delivery.
            from job_scout.ashby_health_reuse import reuse_committed_inventory_health

            try:
                renewed = reuse_committed_inventory_health(
                    repository, now=datetime.now(UTC), report=report,
                    base=load_production_registry(Path("config/source_registries/production_active_v1.json")),
                    parent=parent_registry, selected=registry, manifest=manifest,
                    artifacts=artifacts,
                    admission=json.loads((args.refresh_plan.parent / "admission.json").read_text(encoding="utf-8")),
                    expected_admission_sha256=refresh_plan.ashby_health_admission_sha256,
                    payload_retention_hours=args.retention_hours,
                    invalidated_identities=invalidated_identities,
                )
                ashby_health_reuse = {"status": "checked", "renewed": renewed["ashby"]}
                smartrecruiters_health_reuse = {"status": "checked", "renewed": renewed["smartrecruiters"]}
                greenhouse_health_reuse = {"status": "checked", "renewed": renewed["greenhouse"]}
            except Exception:  # noqa: BLE001 - optional renewal cannot strand committed inventory
                # Optional maintenance must not strand a completed inventory.
                # No raw errors, identifiers or credentials in run reports.
                ashby_health_reuse = {"status": "held", "renewed": 0}
                smartrecruiters_health_reuse = {"status": "held", "renewed": 0}
                greenhouse_health_reuse = {"status": "held", "renewed": 0}
        if args.schedule_completion_output is not None:
            marked_completed = report.atomically_completed_cohort == args.scheduled_cohort
            _write_json(args.schedule_completion_output, {
                "cohort": args.scheduled_cohort,
                "marked_completed": marked_completed,
                "fan_in_status": report.status,
                "hpe_deferred": report.hpe_deferred,
                "last_completed_cohort": args.scheduled_cohort if marked_completed else None,
            })
        print(
            json.dumps(
                {
                    "event": "inventory_refresh_fan_in_complete",
                    "elapsed_ms": round(fan_in_seconds * 1000),
                    "normalized_jobs": report.metrics.unique_normalized_jobs,
                    "inventory_memberships": report.metrics.inventory_memberships,
                    "requested_retained_invalidations": len(invalidated_identities),
                    "hpe_deferred": report.hpe_deferred,
                    "replayed": report.replayed,
                },
                sort_keys=True,
            ),
            flush=True,
        )
        coverage_payload = build_fan_in_coverage_payload(
            repository=repository,
            run_id=report.run_id,
            parent_registry=parent_registry,
            selected_registry=registry,
            generated_at=report.persisted_at,
            fairness_limits=(
                refresh_plan.fairness_floor_by_source
                if refresh_plan is not None
                else None
            ),
            selection_strategy=(
                refresh_plan.selection_strategy
                if refresh_plan is not None
                else "oldest-due-v1"
            ),
        )
        _write_json(args.output.parent / "coverage.json", coverage_payload)
        retention = {}
        membership_retention = {}
        retention_seconds = 0.0
        if not args.skip_retention and not report.local_authorization_holds:
            retention_started = time.perf_counter()
            retention = repository.prune_stale_inventory(
                retention_hours=args.retention_hours
            )
            membership_retention = InventoryRunStore(repository).prune_memberships(
                retention_hours=args.retention_hours,
                evaluated_at=datetime.now(UTC),
            )
            retention_seconds = time.perf_counter() - retention_started
            print(
                json.dumps(
                    {
                        "event": "inventory_refresh_prune_complete",
                        "elapsed_ms": round(retention_seconds * 1000),
                        **retention,
                        **membership_retention,
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
        payload = {
            "fan_in": report.model_dump(mode="json"),
            "coverage": coverage_payload,
            "workday_index_funnel": summarize_workday_index_funnel(artifacts),
            "retention": retention,
            "membership_retention": membership_retention,
            "timings": {
                "fan_in_seconds": round(fan_in_seconds, 3),
                "retention_seconds": round(retention_seconds, 3),
            },
        }
        if ashby_health_reuse is not None:
            payload["ashby_health_reuse"] = ashby_health_reuse
        if smartrecruiters_health_reuse is not None:
            payload["smartrecruiters_health_reuse"] = smartrecruiters_health_reuse
        if greenhouse_health_reuse is not None:
            payload["greenhouse_health_reuse"] = greenhouse_health_reuse
        if refresh_plan is not None and refresh_plan.priority_greenhouse_tracked is not None:
            from job_scout.priority_greenhouse import observation_evidence

            payload["priority_greenhouse"] = observation_evidence(refresh_plan, report, artifacts)
        _write_json(args.output, payload)
        # Public logs contain counts, not the sourcing proof identifiers.
        logged = dict(payload)
        if "priority_greenhouse" in logged:
            proof = logged["priority_greenhouse"]
            logged["priority_greenhouse"] = {
                "swaps": proof["swaps"], "tracked": proof["tracked"],
                "new_fresh_observed": len(proof["jobs"]),
            }
        print(json.dumps(logged, sort_keys=True))
        if report.local_authorization_holds:
            # Completed unrelated work is already durable. Stop the workflow
            # before cohort completion, optional collection or delivery.
            raise SystemExit("inventory refresh held before release")
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        parser.error(f"inventory refresh failed: {exc}")


if __name__ == "__main__":
    from job_scout.service.sentry_errors import run_cli

    run_cli("inventory_refresh", main)

