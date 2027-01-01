"""Stateful live JobSift runner for one verified sourcing plan and Sheets destination."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest, DailyBatchResult
from job_scout.domain.models import SearchBrief
from job_scout.export.batch_csv import destination_lock, file_digest, plan_csv, publish_csv
from job_scout.export.batch_sheets import (
    ClientSheetPublisher,
    GoogleSheetsGateway,
    sheet_destination,
)
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import (
    EMPLOYER_PUBLICATION_PROOF_TYPES,
    AshbyPublicationProof,
    EmployerPublicationProof,
)
from job_scout.search_brief import load_search_brief
from job_scout.shard_fanin import FanInReport
from job_scout.sourcing_plan import (
    RecentInventorySnapshot,
    SourcingPlan,
    collect_inventory_plan,
    evaluate_inventory_run,
    evaluate_recent_inventory,
    load_sourcing_plan,
)
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.inventory_runs import InventoryRunStore

# Backward-compatible module attribute for older callers/tests; runtime uses create_repository.
SQLiteRepository = create_repository


def _boolean(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().casefold()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _positive_integer(name: str, default: int) -> int:
    raw = os.getenv(name)
    value = default if raw is None else int(raw)
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


@dataclass(frozen=True)
class LiveRunnerConfig:
    plan_path: Path
    database_path: Path
    csv_path: Path
    reports_dir: Path
    spreadsheet_id: str | None
    sheet_tab: str | None
    quota: int
    interval_seconds: int
    timezone: str
    auto_release: bool
    allow_partial: bool
    run_once: bool
    destination_id: str | None = None
    discard_prepared: bool = False
    validation_only: bool = False
    inventory_retention_hours: int = 72
    profile_managed: bool = False
    max_profile_batch_size: int | None = None
    source_before_delivery: bool = True
    manual_export: bool = False
    degraded_refresh: FanInReport | None = None
    include_delivered_selected_jobs: bool = True
    priority_greenhouse_evidence: tuple[FanInReport, dict] | None = None
    # Internal producer only. Must not release any batch during acquisition.
    prepare_for_auto_profile: bool = False

    def __post_init__(self) -> None:
        if self.degraded_refresh is not None and (
            not self.profile_managed
            or self.source_before_delivery
            or not self.degraded_refresh.hpe_deferred
            or self.degraded_refresh.status != "partial"
        ):
            raise ValueError("degraded delivery requires a persisted HPE-deferred profile run")
        if self.manual_export and (
            self.auto_release
            or self.discard_prepared
            or self.validation_only
            or self.profile_managed
        ):
            raise ValueError(
                "manual export cannot be combined with Sheet release, discard, "
                "validation, or profile-managed delivery"
            )

    @classmethod
    def from_env(cls) -> LiveRunnerConfig:
        timezone = os.getenv("JOBSIFT_TIMEZONE", "Africa/Lagos").strip() or "Africa/Lagos"
        ZoneInfo(timezone)
        auto_release = _boolean("JOBSIFT_AUTO_RELEASE")
        discard_prepared = _boolean("JOBSIFT_DISCARD_PREPARED")
        validation_only = _boolean("JOBSIFT_VALIDATION_ONLY")
        manual_export = _boolean("JOBSIFT_MANUAL_EXPORT")
        profile_managed = _boolean("JOBSIFT_PROFILE_MANAGED")
        if auto_release and discard_prepared:
            raise ValueError("release and discard modes cannot both be enabled")
        if validation_only and (auto_release or discard_prepared or manual_export):
            raise ValueError("validation mode cannot release, discard, or export production batches")
        if manual_export and (auto_release or discard_prepared or profile_managed):
            raise ValueError("manual export cannot be combined with Sheet release, discard, or profile-managed delivery")
        destination_id = os.getenv("JOBSIFT_DESTINATION_ID", "").strip() or None
        # Manual CSV export must ignore inherited Sheet settings entirely.
        spreadsheet_id = (
            None if manual_export else os.getenv("JOBSIFT_SHEET_ID", "").strip() or None
        )
        sheet_tab = (
            None if manual_export else os.getenv("JOBSIFT_SHEET_TAB", "").strip() or None
        )
        if not manual_export and (spreadsheet_id is None) != (sheet_tab is None):
            raise ValueError(
                "JOBSIFT_SHEET_ID and JOBSIFT_SHEET_TAB must be configured together"
            )
        return cls(
            plan_path=Path(
                os.getenv(
                    "JOBSIFT_PLAN",
                    "config/sourcing_plans/taiwo_software_remote_us_pilot_v1.json",
                )
            ),
            database_path=Path(_required("JOBSIFT_DATABASE")),
            csv_path=Path(_required("JOBSIFT_CSV")),
            reports_dir=Path(os.getenv("JOBSIFT_REPORTS_DIR", "/var/data/runs")),
            spreadsheet_id=spreadsheet_id,
            sheet_tab=sheet_tab,
            destination_id=destination_id,
            quota=_positive_integer("JOBSIFT_BATCH_QUOTA", 5),
            interval_seconds=_positive_integer("JOBSIFT_INTERVAL_SECONDS", 86400),
            timezone=timezone,
            auto_release=auto_release,
            allow_partial=_boolean("JOBSIFT_ALLOW_PARTIAL"),
            run_once=_boolean("JOBSIFT_RUN_ONCE"),
            discard_prepared=discard_prepared,
            validation_only=validation_only,
            inventory_retention_hours=_positive_integer(
                "JOBSIFT_INVENTORY_RETENTION_HOURS", 72
            ),
            profile_managed=profile_managed,
            source_before_delivery=_boolean("JOBSIFT_SOURCE_BEFORE_DELIVERY", True),
            manual_export=manual_export,
        )


def _resolved(path_value: str, base_dir: Path) -> Path:
    path = Path(path_value)
    return path if path.is_absolute() else (base_dir / path).resolve()


def _runtime_plan(config: LiveRunnerConfig) -> tuple[SourcingPlan, Path]:
    plan_path = config.plan_path.resolve()
    plan = load_sourcing_plan(plan_path)
    plan = plan.model_copy(
        update={
            "database": str(config.database_path.resolve()),
            "csv": str(config.csv_path.resolve()),
        }
    )
    brief_path = _resolved(plan.search_brief, plan_path.parent)
    return plan, brief_path


def _batch_by_idempotency(
    repository: SQLiteRepository,
    *,
    client_id: str,
    destination: str,
    idempotency_key: str,
) -> DailyBatchResult | None:
    with repository.connect() as connection:
        row = connection.execute(
            "SELECT batch_id FROM daily_batches "
            "WHERE client_id=? AND destination=? AND idempotency_key=?",
            (client_id, destination, idempotency_key),
        ).fetchone()
    return DailyBatchStore(repository).get(row[0]) if row else None


def _is_concurrent_batch_recovery(error: BatchConflict) -> bool:
    return str(error) in {"batch not found", "batch revision changed"}


def _is_stale_release_failure(batch: DailyBatchResult) -> bool:
    return batch.status == "failed" and (batch.error or "").startswith(
        "prepared posting is no longer fresh at delivery:"
    )


def _recover_after_stale_release(
    store: DailyBatchStore,
    *,
    client_id: str,
    destination: str,
) -> tuple[str, DailyBatchResult | None]:
    """Classify stale-release recovery from the store state machine.

    recover_unresolved deletes every safe stale/no-journal failure before
    returning. A stale failure returned here therefore requires reconciliation.
    """
    recovered = store.recover_unresolved(client_id, destination)
    if recovered is None:
        return "discarded", None
    if _is_stale_release_failure(recovered):
        return "reconcile", recovered
    return "continue", recovered


def _discard_stale_manual_export_if_unpublished(
    store: DailyBatchStore,
    batch: DailyBatchResult,
    path: Path,
) -> bool:
    """Discard a stale manual batch only when its CSV is still at the journal's before-image."""
    if not _is_stale_release_failure(batch):
        return False
    with destination_lock(path):
        before, _after = store.export_journal(
            batch.batch_id,
            expected_generation_id=batch.generation_id,
        )
        if before is None:
            return False
        observed = file_digest(path)
        if observed != before:
            return False
        store.discard_stale_manual_export(
            batch.batch_id,
            expected_generation_id=batch.generation_id,
            observed_destination_digest=observed,
        )
    return True


def _unresolved_batch(
    repository: SQLiteRepository, *, client_id: str, destination: str
) -> DailyBatchResult | None:
    """Delegate unresolved delivery recovery to the transactional state machine."""
    return DailyBatchStore(repository).recover_unresolved(client_id, destination)


def _materialize_manual_export(
    store: DailyBatchStore, batch: DailyBatchResult, path: Path
) -> None:
    """Rebuild a missing ephemeral artifact from the immutable delivered batch."""
    if batch.status != "delivered":
        return
    with destination_lock(path):
        if path.exists():
            return
        rows = store.export_rows(batch.batch_id)
        before, after = plan_csv(path, rows)
        publish_csv(path, rows, before, after)


def _discard_empty_manual_batch(store: DailyBatchStore, batch: DailyBatchResult):
    """Discard an empty manual batch so it cannot consume the operator's daily slot."""
    if batch.selected_count != 0:
        return None
    store.discard_prepared(
        batch.batch_id,
        expected_generation_id=batch.generation_id,
    )
    return {
        "action": "manual_export_empty",
        "batch_status": "discarded",
        "batch_id": batch.batch_id,
        "selected_count": 0,
        "requested_quota": batch.request.requested_quota,
        "shortfall": batch.shortfall,
    }


def _candidate_job_ids(
    repository: SQLiteRepository,
    *,
    client_id: str,
    plan: SourcingPlan,
    started_at: datetime,
    completed_at: datetime,
) -> tuple[str, ...]:
    target_pairs = sorted(
        {(target.source, target.source_target().board_id) for target in plan.targets}
    )
    clauses = " OR ".join("(j.source=? AND j.source_board_id=?)" for _ in target_pairs)
    params: list[str] = [
        client_id,
        started_at.astimezone(UTC).isoformat(),
        completed_at.astimezone(UTC).isoformat(),
    ]
    for source, board_id in target_pairs:
        params.extend((source, board_id))
    with repository.connect() as connection:
        rows = connection.execute(
            "SELECT j.id FROM jobs j JOIN job_matches m ON m.job_id=j.id "
            "WHERE m.client_id=? AND m.evaluated_at>=? AND m.evaluated_at<=? "
            f"AND ({clauses}) ORDER BY j.id",
            params,
        ).fetchall()
    return tuple(row[0] for row in rows)


def _source_failures(report) -> tuple[str, ...]:
    failures = []
    for target in report.targets:
        if target.status == "success":
            continue
        detail = "; ".join(target.errors) if target.errors else target.status
        failures.append(f"{target.target_identity}: {detail}")
    return tuple(failures)


def _batch_payload(
    store: DailyBatchStore,
    batch: DailyBatchResult,
    *,
    action: str,
    sourcing=None,
    evaluation=None,
    retention=None,
    include_selected_jobs: bool = True,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "action": action,
        "batch_id": batch.batch_id,
        "batch_status": batch.status,
        "destination_id": getattr(batch.request, "destination_id", None),
        "requested_quota": batch.request.requested_quota,
        "selected_count": batch.selected_count,
        "shortfall": batch.shortfall,
        "fresh_eligible_employers": batch.counts.fresh_eligible_employers,
        "match_eligible_postings": batch.counts.match_eligible_postings,
        "needs_review_postings": batch.counts.needs_review_postings,
        "selection_eligible_postings": (
            batch.counts.selection_eligible_postings
            or batch.counts.match_eligible_postings
        ),
        "company_cap_suppressed_groups": batch.counts.company_cap_suppressed_groups,
        "employer_cooldown_suppressed_groups": batch.counts.employer_cooldown_suppressed_groups,
        "stale_posting_suppressed_groups": batch.counts.stale_posting_suppressed_groups,
        "unknown_age_suppressed_groups": batch.counts.unknown_age_suppressed_groups,
        "invalid_time_suppressed_groups": batch.counts.invalid_time_suppressed_groups,
        "completeness": batch.request.completeness,
        "error": batch.error,
    }
    if include_selected_jobs:
        rows = store.export_rows(batch.batch_id)
        payload["selected_jobs"] = [
            {
                "title": row["Job Title"],
                "company": row["Company Name"],
                "link": row["Job Link"],
                "platform": row["Job Platform"],
            }
            for row in rows
        ]
    if retention is not None:
        payload["retention"] = retention
    if evaluation is not None:
        client_funnel = evaluation.funnel.model_dump(mode="json")
        client_funnel["delivery"] = {
            "historically_suppressed_groups": batch.counts.historically_suppressed_groups,
            "previously_delivered_groups": batch.counts.previously_delivered_groups,
            "duplicate_postings_collapsed": batch.counts.duplicate_postings_collapsed,
            "fresh_eligible_groups": batch.counts.fresh_eligible_groups,
            "fresh_eligible_employers": batch.counts.fresh_eligible_employers,
            "employer_cooldown_suppressed_groups": (
                batch.counts.employer_cooldown_suppressed_groups
            ),
            "stale_posting_suppressed_groups": batch.counts.stale_posting_suppressed_groups,
            "unknown_age_suppressed_groups": batch.counts.unknown_age_suppressed_groups,
            "invalid_time_suppressed_groups": batch.counts.invalid_time_suppressed_groups,
            "company_cap_suppressed_groups": batch.counts.company_cap_suppressed_groups,
            "selected_count": batch.selected_count,
            "shortfall": batch.shortfall,
        }
        payload["client_funnel"] = client_funnel
    if sourcing is not None:
        payload["sourcing"] = {
            "status": sourcing.status,
            "inventory_run_id": getattr(sourcing, "run_id", None),
            "received": sourcing.total_received,
            "matched": (
                evaluation.total_matched
                if evaluation is not None
                else getattr(sourcing, "total_matched", 0)
            ),
            "needs_review": (
                getattr(evaluation, "total_needs_review", 0)
                if evaluation is not None
                else 0
            ),
            "rejected": (
                evaluation.total_rejected
                if evaluation is not None
                else getattr(sourcing, "total_rejected", 0)
            ),
            "successful_targets": sourcing.successful_targets,
            "partial_targets": sourcing.partial_targets,
            "failed_targets": sourcing.failed_targets,
        }
    return payload


def run_once(
    config: LiveRunnerConfig,
    *,
    repository=None,
    brief_override: SearchBrief | None = None,
    plan_id_override: str | None = None,
    brief_revision_id_override: str | None = None,
    brief_sha256_override: str | None = None,
    recent_inventory_snapshot: RecentInventorySnapshot | None = None,
    recent_inventory_snapshot_loader: Callable[[SearchBrief], RecentInventorySnapshot] | None = None,
    ashby_publication_proofs: tuple[AshbyPublicationProof, ...] | None = None,
    employer_publication_proofs: tuple[EmployerPublicationProof, ...] | None = None,
) -> dict[str, object]:
    # Explicit trusted producer handoff only; never deserialize an authority
    # from arbitrary Job.raw_metadata or an environment variable. Existing
    # scheduled/discovery callers supply None. Preparation and release are
    # separate so a new intake cannot accidentally release an older batch.
    if ashby_publication_proofs is not None and (
        config.source_before_delivery or config.auto_release or config.manual_export or config.discard_prepared
        or any(not isinstance(proof, AshbyPublicationProof) for proof in ashby_publication_proofs)
    ):
        raise ValueError("Ashby publication proofs require explicit preparation-only shared inventory scope")
    if employer_publication_proofs is not None and (
        config.source_before_delivery or config.auto_release or config.manual_export or config.discard_prepared
        or any(not isinstance(proof, EMPLOYER_PUBLICATION_PROOF_TYPES) for proof in employer_publication_proofs)
    ):
        raise ValueError("Employer publication proofs require explicit preparation-only shared inventory scope")
    if config.prepare_for_auto_profile and (
        ashby_publication_proofs is None and employer_publication_proofs is None
        or not config.profile_managed or not config.run_once or config.validation_only
        or config.auto_release or config.manual_export or config.discard_prepared
        or config.source_before_delivery or config.degraded_refresh is not None
    ):
        raise ValueError("automatic profile proof producer requires explicit preparation-only authority")
    config.database_path.parent.mkdir(parents=True, exist_ok=True)
    config.csv_path.parent.mkdir(parents=True, exist_ok=True)
    config.reports_dir.mkdir(parents=True, exist_ok=True)

    from job_scout.strict_release_guard import active_binding, binding_files, guard_before_mutation

    binding = active_binding()
    static_auto_preparation = bool(
        config.prepare_for_auto_profile and binding is not None and binding.authority == "file"
    )
    if static_auto_preparation:
        from job_scout.compact_core_proof import CoreCompactPublicationProof

        # The original registered file-profile uses the same preparation and
        # duplicate-safe writer, not a managed Review receipt. Only the
        # trusted counted producer can supply the actual form proofs/snapshot.
        # The file binding and current destination are rechecked under the
        # existing preparation lock. The protected caller still must authorize
        # both source and counted transport; this is not an authority issuer.
        proofs = (*(ashby_publication_proofs or ()), *(employer_publication_proofs or ()))
        if (
            (binding.client_id, binding.destination_id) != ("nicocipher", "primary-jobs")
            or config.destination_id != binding.destination_id
            or config.max_profile_batch_size != 1
            or brief_override is not None
            or recent_inventory_snapshot is None
            or len(recent_inventory_snapshot.jobs) != 1
            or len(proofs) != 1
            or isinstance(proofs[0], CoreCompactPublicationProof)
            or proofs[0].job_id != recent_inventory_snapshot.jobs[0].id
            or not (recent_inventory_snapshot.jobs[0].description_text or "").strip()
        ):
            raise ValueError("static automatic preparation requires one exact full native form proof")
    plan: SourcingPlan | None = None
    brief_path: Path | None = None
    if brief_override is not None:
        if config.source_before_delivery:
            raise ValueError("dynamic SearchBriefs require shared-inventory delivery")
        if not plan_id_override or not brief_revision_id_override or not brief_sha256_override:
            raise ValueError("dynamic SearchBrief identity is incomplete")
        brief = brief_override
        plan_id = plan_id_override
        brief_revision_id = brief_revision_id_override
        brief_sha = brief_sha256_override
    else:
        plan, brief_path = _runtime_plan(config)
        brief_sha = None
        if (
            binding is not None and binding.authority == "file"
            and not config.validation_only and not config.manual_export
            and plan.plan_id == binding.plan_id
            and config.destination_id in {None, binding.destination_id}
        ):
            try:
                snapshot = binding_files(binding, config.plan_path)
                if snapshot is None:
                    return {"action": "strict_pending_scope_hold"}
                snap_plan = SourcingPlan.model_validate_json(snapshot.plan_json)
                if snap_plan.plan_id != binding.plan_id:
                    return {"action": "strict_pending_scope_hold"}
                plan = snap_plan.model_copy(update={
                    "database": str(config.database_path.resolve()),
                    "csv": str(config.csv_path.resolve()),
                })
                brief_path = _resolved(snap_plan.search_brief, config.plan_path.resolve().parent)
                brief = SearchBrief.model_validate_json(snapshot.brief_json)
                brief_sha = sha256(snapshot.brief_json).hexdigest()
            except (OSError, TypeError, ValueError):
                return {"action": "strict_pending_scope_hold"}
        else:
            brief = load_search_brief(brief_path)
        plan_id = plan.plan_id
        brief_revision_id = brief_path.stem
    if static_auto_preparation and (
        brief.client_id != binding.client_id or plan_id != binding.plan_id
        or brief_revision_id != binding.revision or brief_sha != binding.digest
    ):
        return {"action": "strict_pending_scope_hold"}
    strict_bound = (
        binding is not None and not config.validation_only and not config.manual_export
        and (brief.client_id == binding.client_id or plan_id == binding.plan_id)
        and config.destination_id in {None, binding.destination_id}
    )
    if strict_bound:
        from job_scout.storage.postgres import PostgresRepository

        preflight = guard_before_mutation(
            config.database_path,
            binding,
            plan_path=config.plan_path if brief_override is None else None,
            reconciliation_allowed=(not config.discard_prepared and ashby_publication_proofs is None
                                    and employer_publication_proofs is None),
            **({"bound_repository": repository} if static_auto_preparation
               and type(repository) is PostgresRepository else {}),
        )
        if preflight is not None:
            return preflight
        effective_digest = brief_sha
        if brief_override is not None:
            from job_scout.operator_clients import brief_sha256

            effective_digest = brief_sha256(brief)
        if (
            ("managed" if brief_override is not None else "file") != binding.authority
            or brief.client_id != binding.client_id
            or plan_id != binding.plan_id
            or brief_revision_id != binding.revision
            or brief_sha != binding.digest
            or effective_digest != binding.digest
            or not brief.work_mode.reject_recurring_in_person_attendance
            or config.discard_prepared
        ):
            return {"action": "strict_pending_scope_hold"}
    if repository is None:
        repository = (
            create_repository(config.database_path, initialized_only=True)
            if strict_bound else create_repository(config.database_path)
        )
    if config.validation_only and repository.remote_url:
        raise ValueError("validation mode must use a local-only repository")
    store = DailyBatchStore(repository)
    destination_record = None
    if config.manual_export:
        if config.profile_managed:
            raise ValueError("manual export cannot use profile-managed Sheet delivery")
        destination = str(config.csv_path.resolve())
    elif config.validation_only:
        destination = (
            sheet_destination(config.spreadsheet_id, config.sheet_tab)
            if config.spreadsheet_id is not None and config.sheet_tab is not None
            else sheet_destination("validation", "Validation")
        )
    else:
        destination_store = ClientSheetDestinationStore(repository)
        if config.destination_id is not None:
            destination_record = destination_store.get(
                brief.client_id, config.destination_id
            )
        else:
            ready_destinations = tuple(
                value
                for value in destination_store.list(brief.client_id)
                if value.status == "ready"
            )
            if len(ready_destinations) == 1:
                destination_record = ready_destinations[0]
            elif len(ready_destinations) > 1:
                raise ValueError(
                    "multiple ready client destinations exist; set JOBSIFT_DESTINATION_ID"
                )

        if destination_record is not None:
            destination = destination_record.logical_uri
        elif config.spreadsheet_id is not None and config.sheet_tab is not None:
            destination = sheet_destination(config.spreadsheet_id, config.sheet_tab)
        else:
            raise ValueError(
                "no ready client destination and no legacy Google Sheet fallback configured"
            )

    profile = None
    profile_store = None
    delivered_today = 0
    effective_quota = config.quota
    profile_auto_release = False
    profile_timezone = config.timezone
    if config.profile_managed:
        if config.validation_only:
            raise ValueError("profile-managed delivery cannot run in validation mode")
        if destination_record is None:
            raise ValueError(
                "profile-managed delivery requires a registered client destination"
            )
        profile_store = ClientDeliveryProfileStore(repository)
        profile = profile_store.get(brief.client_id, destination_record.destination_id)
        if profile.sourcing_plan_id != plan_id:
            raise ValueError(
                "delivery profile sourcing plan does not match the active runner plan"
            )
        profile_timezone = profile.timezone
        delivered_today = profile_store.delivered_today(profile)
        effective_quota = max(0, profile.daily_quota - delivered_today)
        if config.max_profile_batch_size is not None:
            if config.max_profile_batch_size < 1:
                raise ValueError("max_profile_batch_size must be at least 1")
            effective_quota = min(effective_quota, config.max_profile_batch_size)
        profile_auto_release = profile.delivery_mode == "auto"
        if static_auto_preparation:
            from job_scout.manual_yield import _US_TAB

            if (profile.status != "active" or not profile_auto_release
                    or destination_record.purpose != "verified"
                    or not destination_record.column_mapping.get("Job Description")
                    or sha256(f"{destination_record.spreadsheet_id}:{destination_record.sheet_id}".encode()).hexdigest()
                    != _US_TAB):
                return {"action": "strict_pending_scope_hold"}
        if config.prepare_for_auto_profile:
            if not profile_auto_release:
                raise ValueError("automatic proof preparation scope requires active automatic profile mode")
            # Acquisition is preparation only; the independently authorized
            # ordinary managed delivery runner recovers this exact receipt.
            profile_auto_release = False
        elif (ashby_publication_proofs is not None or employer_publication_proofs is not None) and profile_auto_release:
            raise ValueError("Ashby publication proof intake requires a Review-mode profile")
    degraded = config.degraded_refresh
    observation_expires_at = None
    if degraded is not None:
        run = InventoryRunStore(repository).get(degraded.run_id)
        if (
            run is None or run.status != "partial"
            or run.completed_at != degraded.persisted_at
            or run.started_at != degraded.collection_started_at
            or run.plan_id != degraded.inventory_plan_id
        ):
            raise ValueError("degraded delivery report does not match its committed run")
        # Use the earliest observation bound, not the time this worker started.
        observed_now = datetime.now(UTC)
        if run.started_at > observed_now:
            raise ValueError("degraded delivery observation starts in the future")
        observation_expires_at = run.started_at + timedelta(hours=1)
        if observed_now >= observation_expires_at:
            return {"action": "degraded_observation_expired"}
        if not profile_auto_release:
            return {"action": "degraded_review_deferred"}
    unresolved = _unresolved_batch(
        repository, client_id=brief.client_id, destination=destination
    )

    if ashby_publication_proofs is not None and unresolved is not None:
        # Explicit source preparation never reconciles or releases an older
        # batch even if it also carries Ashby proof; that is a separate action.
        return {"action": "ashby_publication_scope_hold", "batch_id": unresolved.batch_id}
    if employer_publication_proofs is not None and unresolved is not None:
        return {"action": "employer_publication_scope_hold", "batch_id": unresolved.batch_id}
    if degraded is not None and unresolved is not None:
        # Reconcile-only when the append already landed. Never allow a degraded
        # run to publish an older pending batch outside its observed job set.
        _before, after = store.export_journal(
            unresolved.batch_id, expected_generation_id=unresolved.generation_id
        )
        if after is None:
            return {"action": "degraded_pending_batch", "batch_id": unresolved.batch_id}
        gateway = GoogleSheetsGateway()
        publisher = ClientSheetPublisher(unresolved, gateway, destination_record)
        if publisher.inspect() != after:
            return {"action": "degraded_pending_batch", "batch_id": unresolved.batch_id}
        # The writer rechecks the after digest under its lock and cannot append.
        recovered = finalize_daily_batch(
            repository=repository, batch_id=unresolved.batch_id,
            expected_generation_id=unresolved.generation_id,
            sheets_gateway=gateway, reconcile_only=True,
        )
        if recovered.status != "delivered":
            return _batch_payload(store, recovered, action="degraded_pending_batch")
        delivered_today = profile_store.delivered_today(profile)
        effective_quota = max(0, profile.daily_quota - delivered_today)
        if config.max_profile_batch_size is not None:
            effective_quota = min(effective_quota, config.max_profile_batch_size)
        unresolved = _unresolved_batch(
            repository, client_id=brief.client_id, destination=destination
        )
        if unresolved is not None:
            return {"action": "degraded_pending_batch", "batch_id": unresolved.batch_id}

    while unresolved is not None:
        # A stale manual CSV batch can be discarded only if its generation-bound
        # journal and the locked destination digest prove that publication never
        # happened. Google Sheets and changed CSV destinations still reconcile.
        if (
            config.manual_export
            and _is_stale_release_failure(unresolved)
            and _discard_stale_manual_export_if_unpublished(
                store, unresolved, config.csv_path.resolve()
            )
        ):
            unresolved = store.recover_unresolved(brief.client_id, destination)
            if unresolved is None:
                break
            continue

        # An empty prepared manual batch must not occupy the daily idempotency
        # slot. Discard with the batch generation so a concurrent replacement
        # cannot be removed accidentally. Journaled publication remains guarded
        # by the store's normal discard checks.
        if (
            config.manual_export
            and unresolved.status == "prepared"
            and unresolved.selected_count == 0
        ):
            empty_result = _discard_empty_manual_batch(store, unresolved)
            if empty_result is not None:
                return empty_result

        # The legacy Live JobSift release workflow predates delivery profiles.
        # If it is releasing a batch for a destination that now has a profile,
        # adopt that profile for this release so pause/quota/reconciliation
        # controls cannot be bypassed by the older entrypoint.
        if (
            profile is None
            and config.auto_release
            and getattr(unresolved.request, "destination_id", None) is not None
        ):
            legacy_profile_store = ClientDeliveryProfileStore(repository)
            try:
                legacy_profile = legacy_profile_store.get(
                    unresolved.request.client_id,
                    unresolved.request.destination_id,
                )
            except BatchConflict:
                legacy_profile = None
            if legacy_profile is not None:
                profile_store = legacy_profile_store
                profile = legacy_profile
                profile_timezone = profile.timezone
                delivered_today = profile_store.delivered_today(profile)
                effective_quota = max(0, profile.daily_quota - delivered_today)
                if config.max_profile_batch_size is not None:
                    if config.max_profile_batch_size < 1:
                        raise ValueError("max_profile_batch_size must be at least 1")
                    effective_quota = min(effective_quota, config.max_profile_batch_size)
                profile_auto_release = profile.delivery_mode == "auto"

        if config.discard_prepared:
            discarded = store.discard_prepared(
                unresolved.batch_id,
                expected_generation_id=unresolved.generation_id,
            )
            return {
                "action": "discarded_prepared",
                "batch_id": discarded.batch_id,
                "selected_count": discarded.selected_count,
                "destination": destination,
            }

        # Pausing a profile or reaching today's quota must not strand an export
        # that is already visible on the Sheet after an uncertain response.
        # guard_batch_release only bypasses those controls when the current
        # destination digest proves the journaled append already happened.
        if (
            profile is not None
            and profile_store is not None
            and (profile.status == "paused" or effective_quota == 0)
        ):
            try:
                unresolved, _reconciliation, effective_quota = (
                    profile_store.guard_batch_release(
                        profile,
                        unresolved.batch_id,
                        gateway=GoogleSheetsGateway(),
                    )
                )
            except BatchConflict as error:
                if _is_concurrent_batch_recovery(error):
                    unresolved = store.recover_unresolved(
                        brief.client_id, destination
                    )
                    if unresolved is None:
                        return {"action": "concurrent_recovery_complete"}
                    continue
                if profile.status == "paused":
                    return {
                        "action": "profile_paused",
                        "client_id": profile.client_id,
                        "destination_id": profile.destination_id,
                        "daily_quota": profile.daily_quota,
                        "delivery_mode": profile.delivery_mode,
                    }
                return {
                    "action": "quota_reached",
                    "client_id": profile.client_id,
                    "destination_id": profile.destination_id,
                    "daily_quota": profile.daily_quota,
                    "delivered_today": delivered_today,
                    "remaining_today": 0,
                    "delivery_mode": profile.delivery_mode,
                }
            try:
                unresolved = finalize_daily_batch(
                    repository=repository,
                    batch_id=unresolved.batch_id,
                    expected_generation_id=unresolved.generation_id,
                )
            except BatchConflict as error:
                if not _is_concurrent_batch_recovery(error):
                    raise
                unresolved = store.recover_unresolved(
                    brief.client_id, destination
                )
                if unresolved is None:
                    return {"action": "concurrent_recovery_complete"}
                continue
            return _batch_payload(store, unresolved, action="recovered_release")

        if config.auto_release or config.manual_export or profile_auto_release:
            if profile is not None and profile_store is not None:
                try:
                    unresolved, _reconciliation, effective_quota = (
                        profile_store.guard_batch_release(
                            profile,
                            unresolved.batch_id,
                            gateway=GoogleSheetsGateway(),
                        )
                    )
                except BatchConflict as error:
                    if _is_concurrent_batch_recovery(error):
                        unresolved = store.recover_unresolved(
                            brief.client_id, destination
                        )
                        if unresolved is None:
                            return {"action": "concurrent_recovery_complete"}
                        continue
                    action = (
                        "release_blocked_quota"
                        if "remaining daily quota" in str(error)
                        else "release_blocked_profile"
                    )
                    return _batch_payload(store, unresolved, action=action)
            try:
                unresolved = finalize_daily_batch(
                    repository=repository,
                    batch_id=unresolved.batch_id,
                    expected_generation_id=unresolved.generation_id,
                )
            except BatchConflict as error:
                if not _is_concurrent_batch_recovery(error):
                    raise
                unresolved = store.recover_unresolved(
                    brief.client_id, destination
                )
                if unresolved is None:
                    return {"action": "concurrent_recovery_complete"}
                continue
            if _is_stale_release_failure(unresolved):
                stale_batch = unresolved
                disposition, recovered = _recover_after_stale_release(
                    store,
                    client_id=brief.client_id,
                    destination=destination,
                )
                if disposition == "discarded":
                    return {
                        "action": "stale_unpublished_discarded",
                        "batch_id": stale_batch.batch_id,
                        "batch_status": stale_batch.status,
                        "destination_id": getattr(
                            stale_batch.request, "destination_id", None
                        ),
                        "selected_count": stale_batch.selected_count,
                        "error": stale_batch.error,
                    }
                if disposition == "reconcile":
                    return _batch_payload(
                        store,
                        recovered,
                        action="stale_release_requires_reconciliation",
                    )
                unresolved = recovered
                continue
            action = "resumed_manual_export" if config.manual_export else "resumed_release"
        else:
            action = "awaiting_release"
        return _batch_payload(store, unresolved, action=action)

    if profile is not None and profile.status == "paused":
        return {
            "action": "profile_paused",
            "client_id": profile.client_id,
            "destination_id": profile.destination_id,
            "daily_quota": profile.daily_quota,
            "delivery_mode": profile.delivery_mode,
        }

    if profile is not None and effective_quota == 0:
        return {
            "action": "quota_reached",
            "client_id": profile.client_id,
            "destination_id": profile.destination_id,
            "daily_quota": profile.daily_quota,
            "delivered_today": delivered_today,
            "remaining_today": 0,
            "delivery_mode": profile.delivery_mode,
        }

    if config.discard_prepared:
        return {
            "action": "nothing_to_discard",
            "plan_id": plan_id,
            "client_id": brief.client_id,
            "destination": destination,
        }

    if config.auto_release and not config.manual_export:
        return {
            "action": "nothing_to_release",
            "plan_id": plan_id,
            "client_id": brief.client_id,
            "destination": destination,
        }

    local_day = datetime.now(ZoneInfo(profile_timezone)).date().isoformat()
    idempotency_key = local_day
    if profile is None:
        today = _batch_by_idempotency(
            repository,
            client_id=brief.client_id,
            destination=destination,
            idempotency_key=idempotency_key,
        )
        if today is not None:
            if config.manual_export:
                _materialize_manual_export(store, today, config.csv_path.resolve())
                return _batch_payload(
                    store,
                    today,
                    action=("already_exported_today" if today.status == "delivered" else "manual_export_unavailable"),
                )
            return _batch_payload(store, today, action="already_ran_today")

    if brief_sha is None:
        assert brief_path is not None
        brief_sha = sha256(brief_path.read_bytes()).hexdigest()
    match_scope_id = brief_sha if profile is not None else None

    report = None
    if config.source_before_delivery:
        if plan is None:
            raise ValueError("sourcing requires a concrete sourcing plan")
        report = collect_inventory_plan(
            plan,
            repository=repository,
            reports_dir=config.reports_dir.resolve(),
        )
        if report.status == "failure":
            return {
                "action": "sourcing_failed",
                "plan_id": plan_id,
                "status": report.status,
                "source_failures": list(_source_failures(report)),
            }
        if report.status != "success" and not config.allow_partial:
            return {
                "action": "partial_sourcing_blocked",
                "plan_id": plan_id,
                "status": report.status,
                "source_failures": list(_source_failures(report)),
            }

    # Retention cleanup is maintenance, not a prerequisite for matching.
    # Inventory reads independently enforce the same payload-age basis, so cleanup
    # can run outside the delivery critical path without widening eligibility.
    retention = None

    if degraded is not None:
        evaluated_at = datetime.now(UTC)
        evaluation = evaluate_inventory_run(
            repository=repository, run_id=degraded.run_id, brief=brief,
            retention_hours=config.inventory_retention_hours,
            evaluated_at=evaluated_at, match_scope_id=match_scope_id,
        )
        candidate_ids = InventoryRunStore(repository).active_job_ids(
            degraded.run_id, retention_hours=config.inventory_retention_hours,
            evaluated_at=evaluated_at,
        )
        scope = f"{plan_id}:{degraded.run_id}"
        failures = ("workday:hpe_deferred",)
        completeness = "partial"
    elif report is not None:
        evaluation = evaluate_inventory_run(
            repository=repository,
            run_id=report.run_id,
            brief=brief,
            retention_hours=config.inventory_retention_hours,
            evaluated_at=report.completed_at,
            match_scope_id=match_scope_id,
        )
        candidate_ids = InventoryRunStore(repository).active_job_ids(
            report.run_id,
            retention_hours=config.inventory_retention_hours,
            evaluated_at=report.completed_at,
        )
        scope = f"{plan_id}:{report.run_id}"
        failures = _source_failures(report)
        completeness = "complete" if report.status == "success" else "partial"
    else:
        if (
            recent_inventory_snapshot is None
            and recent_inventory_snapshot_loader is not None
        ):
            recent_inventory_snapshot = recent_inventory_snapshot_loader(brief)
        evaluation, candidate_ids = evaluate_recent_inventory(
            repository=repository,
            brief=brief,
            retention_hours=config.inventory_retention_hours,
            evaluated_at=(
                recent_inventory_snapshot.evaluated_at
                if recent_inventory_snapshot is not None
                else None
            ),
            match_scope_id=match_scope_id,
            snapshot=recent_inventory_snapshot,
        )
        scope = f"{plan_id}:{evaluation.run_id}"
        failures = ()
        completeness = "complete"

    if profile is not None:
        scope_key = sha256(scope.encode()).hexdigest()[:20]
        idempotency_key = f"{local_day}:scope-{scope_key}"
        existing_scope = _batch_by_idempotency(
            repository,
            client_id=brief.client_id,
            destination=destination,
            idempotency_key=idempotency_key,
        )
        if existing_scope is not None:
            return _batch_payload(
                store, existing_scope, action="already_ran_inventory_scope"
            )

    evidence_sha = store.evidence_digest(
        brief.client_id,
        candidate_ids,
        match_scope_id=match_scope_id,
    )
    evaluation_id = (
        f"{scope}:{brief.client_id}:{evaluation.evaluated_at.astimezone(UTC).isoformat()}"
    )
    candidate_id_set = set(candidate_ids)
    scoped_ashby_proofs = (
        tuple(proof for proof in ashby_publication_proofs if proof.job_id in candidate_id_set)
        if ashby_publication_proofs is not None else None
    )
    scoped_employer_proofs = (
        tuple(proof for proof in employer_publication_proofs if proof.job_id in candidate_id_set)
        if employer_publication_proofs is not None else None
    )
    request = DailyBatchRequest(
        client_id=brief.client_id,
        destination=destination,
        destination_id=(destination_record.destination_id if destination_record else None),
        destination_config_sha256=(
            destination_record.config_sha256 if destination_record else None
        ),
        idempotency_key=idempotency_key,
        requested_quota=effective_quota,
        include_needs_review=(
            profile is not None and profile.delivery_mode == "review"
        ),
        max_jobs_per_employer_per_batch=brief.delivery_policy.max_jobs_per_employer_per_batch,
        employer_cooldown_days=brief.delivery_policy.employer_cooldown_days,
        max_posting_age_hours=brief.posting_freshness.max_age_hours,
        unknown_posting_age_policy=brief.posting_freshness.unknown_policy,
        freshness_evaluated_at=(
            evaluation.evaluated_at
            if brief.posting_freshness.max_age_hours is not None or scoped_ashby_proofs is not None
            or scoped_employer_proofs is not None
            else None
        ),
        observation_expires_at=observation_expires_at,
        evidence_scope_id=scope,
        evaluation_id=evaluation_id,
        candidate_job_ids=candidate_ids,
        evidence_sha256=evidence_sha,
        match_scope_id=match_scope_id,
        brief_revision_id=brief_revision_id,
        brief_sha256=brief_sha,
        completeness=completeness,
        source_failures=failures,
        ashby_publication_proofs=scoped_ashby_proofs,
        employer_publication_proofs=scoped_employer_proofs,
        managed_proof_delivery_mode=(
            "auto" if config.prepare_for_auto_profile and not static_auto_preparation else None
        ),
        static_auto_prepared="static-auto-v1" if static_auto_preparation else None,
    )
    batch = prepare_daily_batch(repository=repository, request=request)
    if config.manual_export:
        empty_export = _discard_empty_manual_batch(store, batch)
        if empty_export is not None:
            return empty_export
    if config.manual_export:
        batch = finalize_daily_batch(
            repository=repository,
            batch_id=batch.batch_id,
            expected_generation_id=batch.generation_id,
        )
        action = "manual_exported" if batch.status == "delivered" else "manual_export_failed"
    else:
        action = "validated" if config.validation_only else "prepared"

    # A review-mode scope with zero selected jobs is not something an operator
    # can meaningfully approve. Do not leave it as an unresolved prepared batch,
    # otherwise it blocks later hourly inventory scopes that may contain fresh
    # matches.
    if (
        profile is not None
        and not config.validation_only
        and (profile.delivery_mode == "review" or config.prepare_for_auto_profile)
        and batch.selected_count == 0
    ):
        empty_payload = _batch_payload(
            store,
            batch,
            action="empty_review_scope",
            sourcing=report,
            evaluation=evaluation,
            retention=retention,
        )
        store.discard_prepared(
            batch.batch_id,
            expected_generation_id=batch.generation_id,
        )
        empty_payload["batch_status"] = "discarded"
        if profile_store is not None:
            delivered_after = profile_store.delivered_today(profile)
            empty_payload["delivery_profile"] = {
                "client_id": profile.client_id,
                "destination_id": profile.destination_id,
                "daily_quota": profile.daily_quota,
                "status": profile.status,
                "delivery_mode": profile.delivery_mode,
                "timezone": profile.timezone,
                "delivered_today": delivered_after,
                "remaining_today": max(0, profile.daily_quota - delivered_after),
            }
        return empty_payload

    if profile_auto_release and profile_store is not None and profile is not None:
        current_profile = profile_store.get(profile.client_id, profile.destination_id)
        profile = current_profile
        if current_profile.sourcing_plan_id != plan_id:
            action = "release_blocked_profile"
        elif current_profile.delivery_mode != "auto":
            action = "prepared"
        else:
            while True:
                try:
                    batch, _reconciliation, _remaining = profile_store.guard_batch_release(
                        current_profile,
                        batch.batch_id,
                        gateway=GoogleSheetsGateway(),
                    )
                except BatchConflict as error:
                    if _is_concurrent_batch_recovery(error):
                        recovered = store.recover_unresolved(
                            brief.client_id, destination
                        )
                        if recovered is None:
                            return {
                                "action": "concurrent_recovery_complete",
                                "batch_id": batch.batch_id,
                                "batch_status": batch.status,
                                "destination_id": getattr(
                                    batch.request, "destination_id", None
                                ),
                                "selected_count": batch.selected_count,
                            }
                        batch = recovered
                        continue
                    action = (
                        "release_blocked_quota"
                        if "remaining daily quota" in str(error)
                        else "release_blocked_profile"
                    )
                    break
                try:
                    batch = finalize_daily_batch(
                        repository=repository,
                        batch_id=batch.batch_id,
                        expected_generation_id=batch.generation_id,
                    )
                except BatchConflict as error:
                    if not _is_concurrent_batch_recovery(error):
                        raise
                    recovered = store.recover_unresolved(
                        brief.client_id, destination
                    )
                    if recovered is None:
                        return {
                            "action": "concurrent_recovery_complete",
                            "batch_id": batch.batch_id,
                            "batch_status": batch.status,
                            "destination_id": getattr(
                                batch.request, "destination_id", None
                            ),
                            "selected_count": batch.selected_count,
                        }
                    batch = recovered
                    continue
                if _is_stale_release_failure(batch):
                    stale_batch = batch
                    disposition, recovered = _recover_after_stale_release(
                        store,
                        client_id=brief.client_id,
                        destination=destination,
                    )
                    if disposition == "discarded":
                        return {
                            "action": "stale_unpublished_discarded",
                            "batch_id": stale_batch.batch_id,
                            "batch_status": stale_batch.status,
                            "destination_id": getattr(
                                stale_batch.request, "destination_id", None
                            ),
                            "selected_count": stale_batch.selected_count,
                            "error": stale_batch.error,
                        }
                    if disposition == "reconcile":
                        return _batch_payload(
                            store,
                            recovered,
                            action="stale_release_requires_reconciliation",
                            sourcing=report,
                            evaluation=evaluation,
                            retention=retention,
                        )
                    batch = recovered
                    continue
                action = "released" if batch.status == "delivered" else "release_failed"
                break
    # Skip the final presentation read only for a confirmed delivered public report.
    summary_options = (
        {"include_selected_jobs": False}
        if not config.include_delivered_selected_jobs
        and getattr(batch, "status", None) == "delivered"
        else {}
    )
    payload = _batch_payload(
        store,
        batch,
        action=action,
        sourcing=report,
        evaluation=evaluation,
        retention=retention,
        **summary_options,
    )
    if profile is not None and profile_store is not None:
        delivered_after = profile_store.delivered_today(profile)
        payload["delivery_profile"] = {
            "client_id": profile.client_id,
            "destination_id": profile.destination_id,
            "daily_quota": profile.daily_quota,
            "status": profile.status,
            "delivery_mode": profile.delivery_mode,
            "timezone": profile.timezone,
            "delivered_today": delivered_after,
            "remaining_today": max(0, profile.daily_quota - delivered_after),
        }
    if config.priority_greenhouse_evidence is not None:
        from job_scout.priority_greenhouse import confirmed_new

        priority_report, proof = config.priority_greenhouse_evidence
        payload["priority_greenhouse_confirmed_new"] = confirmed_new(
            proof, priority_report, batch, action, recent_inventory_snapshot,
        )
    return payload


def main() -> None:
    config = LiveRunnerConfig.from_env()
    while True:
        try:
            result = run_once(config)
            print(json.dumps(result, sort_keys=True), flush=True)
            if (
                config.manual_export
                and result.get("batch_status") != "delivered"
                and result.get("action") != "manual_export_empty"
            ):
                raise RuntimeError("manual CSV export did not reach delivered status")
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            print(
                json.dumps(
                    {
                        "action": "runner_error",
                        "error": f"{type(error).__name__}: {error}",
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
                flush=True,
            )
            if config.run_once:
                raise
        if config.run_once:
            return
        time.sleep(config.interval_seconds)


if __name__ == "__main__":
    from job_scout.service.sentry_errors import run_cli

    run_cli("live_runner", main)
