"""Run delivery for every active client profile from the shared inventory."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import replace
from pathlib import Path

from job_scout.collectors.workday import HPE_BOARD_ID
from job_scout.delivery_profiles import (
    ClientDeliveryProfileStore,
    delivery_profile_control_id,
)
from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.domain.models import SearchBrief
from job_scout.export.batch_sheets import GoogleSheetsGateway
from job_scout.live_runner import LiveRunnerConfig, run_once
from job_scout.operator_clients import OperatorClientStore
from job_scout.shard_fanin import FanInReport
from job_scout.sourcing_plan import load_recent_inventory_snapshot, load_sourcing_plan
from job_scout.storage.factory import create_repository
from job_scout.storage.inventory_runs import latest_hpe_observation

# Backward-compatible module attribute for older callers/tests; runtime uses create_repository.
SQLiteRepository = create_repository


def resolve_plan(plan_dir: Path, plan_id: str) -> Path:
    matches: list[Path] = []
    for path in sorted(plan_dir.glob("*.json")):
        plan = load_sourcing_plan(path)
        if plan.plan_id == plan_id:
            matches.append(path.resolve())
    if len(matches) != 1:
        raise ValueError(
            f"expected exactly one sourcing plan for {plan_id!r}; found {len(matches)}"
        )
    return matches[0]


def _public_result(profile, result: dict[str, object]) -> dict[str, object]:
    """Return only non-identifying operational fields safe for public CI logs."""
    allowed = (
        "action",
        "batch_id",
        "batch_status",
        "requested_quota",
        "selected_count",
        "shortfall",
        "fresh_eligible_employers",
        "match_eligible_postings",
        "needs_review_postings",
        "selection_eligible_postings",
        "company_cap_suppressed_groups",
        "employer_cooldown_suppressed_groups",
        "stale_posting_suppressed_groups",
        "unknown_age_suppressed_groups",
        "invalid_time_suppressed_groups",
        "completeness",
        "retention",
        "sheet_reconciliation",
        "client_funnel",
        "priority_greenhouse_confirmed_employers",
    )
    public = {
        "profile_id": delivery_profile_control_id(
            profile.client_id, profile.destination_id
        )
    }
    public.update({key: result[key] for key in allowed if key in result})
    delivery = result.get("delivery_profile")
    if isinstance(delivery, dict):
        public["delivery_profile"] = {
            key: delivery[key]
            for key in (
                "daily_quota",
                "status",
                "delivery_mode",
                "timezone",
                "delivered_today",
                "remaining_today",
            )
            if key in delivery
        }
    return public


def run_active_profiles(
    *,
    database_path: Path,
    plan_dir: Path,
    reports_dir: Path,
    retention_hours: int = 72,
    control_id: str | None = None,
    degraded_refresh: FanInReport | None = None,
    cypher_ranked: bool = False,
    priority_greenhouse_evidence: tuple[FanInReport, dict] | None = None,
) -> list[dict[str, object]]:
    from job_scout.strict_release_guard import (
        active_binding,
        canonical_control_id,
        guard_before_mutation,
        matches,
        reading,
    )
    from job_scout.strict_release_guard import control_id as bound_control_id

    if cypher_ranked:
        from job_scout import manual_yield

        control_id, pinned = manual_yield.resolve(
            create_repository(database_path, initialized_only=True)
        )
    binding = active_binding()
    bound_result = None
    requested_control = canonical_control_id(control_id)
    bound_path = binding is not None and requested_control in {None, bound_control_id(binding)}
    if bound_path:
        plan_path = None
        if binding.authority == "file":
            try:
                plan_path = resolve_plan(plan_dir, binding.plan_id)
            except (OSError, ValueError):
                bound_result = {"action": "strict_pending_scope_hold"}
        if bound_result is None:
            bound_result = guard_before_mutation(database_path, binding, plan_path=plan_path)
        if bound_result is not None:
            bound_result["profile_id"] = bound_control_id(binding)
            if control_id is not None:
                return [bound_result]
            try:
                with reading(database_path) as c:
                    other = c.execute(
                        "SELECT 1 FROM client_delivery_profiles WHERE status='active' "
                        "AND NOT (client_id=? AND destination_id=?) LIMIT 1",
                        (binding.client_id, binding.destination_id),
                    ).fetchone()
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                return [bound_result]
            if other is None:
                return [bound_result]

    repository = (
        create_repository(database_path, initialized_only=True)
        if bound_path else create_repository(database_path)
    )
    profile_store = ClientDeliveryProfileStore(repository)
    operator_clients = OperatorClientStore(repository)
    operator_clients_by_profile = {
        (client.client_id, client.destination_id): client
        for client in operator_clients.list()
    }
    if control_id is None:
        profiles = profile_store.active()
    else:
        selected = profile_store.get_by_control_id(control_id)
        if selected.status != "active":
            return [
                {
                    "profile_id": delivery_profile_control_id(
                        selected.client_id, selected.destination_id
                    ),
                    "action": "profile_paused",
                    "daily_quota": selected.daily_quota,
                    "delivery_mode": selected.delivery_mode,
                }
            ]
        profiles = (selected,)
    results: list[dict[str, object]] = [bound_result] if bound_result is not None else []
    gateway = GoogleSheetsGateway() if profiles else None
    if cypher_ranked:
        if len(profiles) != 1 or (profiles[0].client_id, profiles[0].destination_id) != (
            pinned.client_id, pinned.destination_id
        ):
            raise ValueError("Cypher profile changed")
        before = manual_yield.sheet_links(gateway, pinned)

    # The retained job payloads are the largest recurring Neon read. Load them
    # only when a profile actually reaches matching, then reuse the same
    # immutable snapshot for every later client in this invocation.
    recent_inventory_snapshot = None

    def shared_inventory_snapshot(brief: SearchBrief | None = None):
        nonlocal recent_inventory_snapshot
        if recent_inventory_snapshot is None:
            recent_inventory_snapshot = load_recent_inventory_snapshot(
                repository=repository,
                retention_hours=retention_hours,
                # A single ordinary profile has the authoritative brief now.
                # Multi-client sharing and the special ranked/manual selection
                # still need the original full matching projection.
                **({"matching_brief": brief} if brief is not None and len(profiles) == 1
                   and not cypher_ranked and binding is None else {}),
            )
            if any(
                (job.source, job.source_board_id) == ("workday", HPE_BOARD_ID)
                for job in recent_inventory_snapshot.jobs
            ):
                with repository.connect() as connection:
                    hpe = latest_hpe_observation(connection)
                if hpe is not None and hpe["status"] != "success":
                    recent_inventory_snapshot = replace(
                        recent_inventory_snapshot,
                        jobs=tuple(
                            job for job in recent_inventory_snapshot.jobs
                            if (job.source, job.source_board_id) != ("workday", HPE_BOARD_ID)
                        ),
                    )
            if cypher_ranked:
                recent_inventory_snapshot = replace(
                    recent_inventory_snapshot,
                    jobs=tuple(
                        job for job in recent_inventory_snapshot.jobs
                        if manual_yield.eligible(job, recent_inventory_snapshot.evaluated_at)
                    ),
                )
        return recent_inventory_snapshot

    for profile in profiles:
        if bound_result is not None and matches(binding, profile.client_id, profile.destination_id):
            continue
        try:
            assert gateway is not None
            reconciliation = profile_store.reconcile_destination_sheet(
                profile, gateway=gateway,
                **({"defer_if_pending": True} if binding is not None and matches(
                    binding, profile.client_id, profile.destination_id,
                ) else {}),
            )
            managed = operator_clients_by_profile.get(
                (profile.client_id, profile.destination_id)
            )
            runtime_kwargs: dict[str, object] = {}
            if managed is not None:
                if managed.sourcing_plan_id != profile.sourcing_plan_id:
                    raise ValueError(
                        "operator client sourcing identity does not match delivery profile"
                    )
                plan_path = Path("/tmp/jobsift-dynamic-shared-inventory.json")
                runtime_kwargs = {
                    "brief_override": managed.brief,
                    "plan_id_override": managed.sourcing_plan_id,
                    "brief_revision_id_override": (
                        f"operator-r{managed.brief_revision}"
                    ),
                    "brief_sha256_override": managed.brief_sha256,
                }
            else:
                plan_path = resolve_plan(plan_dir, profile.sourcing_plan_id)
            result = run_once(
                LiveRunnerConfig(
                    plan_path=plan_path,
                    database_path=database_path,
                    csv_path=Path("/tmp/jobsift-profile-delivery.csv"),
                    reports_dir=reports_dir,
                    spreadsheet_id=None,
                    sheet_tab=None,
                    quota=profile.daily_quota,
                    interval_seconds=86400,
                    timezone=profile.timezone,
                    auto_release=False,
                    allow_partial=False,
                    run_once=True,
                    destination_id=profile.destination_id,
                    inventory_retention_hours=retention_hours,
                    profile_managed=True,
                    max_profile_batch_size=50,
                    source_before_delivery=False,
                    degraded_refresh=degraded_refresh,
                    include_delivered_selected_jobs=False,
                    priority_greenhouse_evidence=priority_greenhouse_evidence,
                ),
                repository=repository,
                recent_inventory_snapshot_loader=shared_inventory_snapshot,
                **runtime_kwargs,
            )
            if priority_greenhouse_evidence is not None:
                result.setdefault("priority_greenhouse_confirmed_new", dict.fromkeys(
                    priority_greenhouse_evidence[1]["tracked"], 0,
                ))
                result["priority_greenhouse_confirmed_employers"] = sum(
                    count > 0 for count in result["priority_greenhouse_confirmed_new"].values()
                )
            result["sheet_reconciliation"] = reconciliation
            results.append(_public_result(profile, result))
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            results.append(
                {
                    "profile_id": delivery_profile_control_id(
                        profile.client_id, profile.destination_id
                    ),
                    "action": (
                        "strict_pending_scope_hold"
                        if isinstance(error, RetryableDestinationConflict)
                        and str(error) == "strict_pending_scope_hold"
                        else "profile_runner_error"
                    ),
                    "error_type": type(error).__name__,
                }
            )
    if cypher_ranked:
        if len(results) != 1:
            raise ValueError("Expected a single Cypher result")
        results[0]["new_sheet_links"] = manual_yield.confirmed_count(
            repository, pinned, results[0], before, manual_yield.sheet_links(gateway, pinned)
        )
    return results


def _review_preview_invocation(database_path: Path, control_id: str | None) -> bool:
    """Explicit preview-only invocation; default profile runner is unchanged."""
    enabled = os.getenv("JOBSIFT_REVIEW_PREVIEW_MODE")
    policy_path = os.getenv("JOBSIFT_REVIEW_PREVIEW_POLICY_FILE")
    if enabled in {None, "false"} and policy_path is None:
        return False
    from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS
    from job_scout.operator_transport import transport_key
    from job_scout.review_preview_runner import load_preview_policy, run_review_preview
    from job_scout.strict_release_guard import active_binding

    try:
        if (
            enabled != "true" or not policy_path or not control_id
            or os.getenv("JOBSIFT_FAN_IN_REPORT") is not None
            or os.getenv("JOBSIFT_CYPHER_RANKED") == "true"
        ):
            raise ValueError("incompatible or missing Review preview controls")
        authorization = load_preview_policy(Path(policy_path))
        binding = active_binding()
        if authorization.static_file_sha256 != (binding.digest if binding is not None and binding.authority == "file" else None):
            raise ValueError("incompatible Review preview file scope")
        if binding is not None and binding.authority != "file":
            raise ValueError("Review preview requires explicit file scope or managed registration")
        if control_id != delivery_profile_control_id(
            authorization.client_id, authorization.verified_destination_id,
        ):
            raise ValueError("Review preview requires its exact profile control")
        key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
        if key is None:
            raise ValueError("Review preview protected key required")
        repository = create_repository(database_path, initialized_only=True)
        result = run_review_preview(
            repository=repository, authorization=authorization, key=key,
            gateway_factory=GoogleSheetsGateway,
        )
    except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
        result = {"action": "review_preview_held"}
    print(json.dumps(result, sort_keys=True))
    if result["action"] == "review_preview_held":
        raise SystemExit(1)
    return True


def main() -> None:
    database_path = Path(os.getenv("JOBSIFT_DATABASE", "/tmp/jobsift.sqlite3"))
    plan_dir = Path(os.getenv("JOBSIFT_PLAN_DIR", "config/sourcing_plans"))
    reports_dir = Path(os.getenv("JOBSIFT_REPORTS_DIR", "/tmp/jobsift-runs"))
    retention_hours = int(os.getenv("JOBSIFT_INVENTORY_RETENTION_HOURS", "72"))
    control_id = os.getenv("JOBSIFT_PROFILE_CONTROL_ID", "").strip() or None
    if _review_preview_invocation(database_path, control_id):
        return
    if retention_hours < 1:
        raise ValueError("JOBSIFT_INVENTORY_RETENTION_HOURS must be at least 1")
    report_path = os.getenv("JOBSIFT_FAN_IN_REPORT")
    report = None
    if report_path:
        raw = json.loads(Path(report_path).read_text(encoding="utf-8"))
        report = FanInReport.model_validate(raw["fan_in"])
        if report.local_authorization_holds:
            print(json.dumps({"action": "inventory_local_authorization_hold", "profiles": []}))
            raise SystemExit(1)
    ranked = os.getenv("JOBSIFT_CYPHER_RANKED") == "true"
    if ranked and report is None:
        raise ValueError("Cypher delivery requires the manual fan-in report")
    results = run_active_profiles(
        database_path=database_path,
        plan_dir=plan_dir,
        reports_dir=reports_dir,
        retention_hours=retention_hours,
        control_id=control_id,
        **({"cypher_ranked": True} if ranked else {}),
        degraded_refresh=report if report is not None and report.hpe_deferred else None,
        **({"priority_greenhouse_evidence": (report, raw["priority_greenhouse"])}
           if report is not None and isinstance(raw.get("priority_greenhouse"), dict)
           and not ranked else {}),
    )
    print(json.dumps({"profiles": results}, sort_keys=True))
    failed_actions = {
        "profile_runner_error",
        "sourcing_failed",
        "partial_sourcing_blocked",
        "release_blocked_quota",
        "release_blocked_profile",
        "degraded_pending_batch",
        "strict_pending_scope_hold",
        "degraded_observation_expired",
    }
    if ranked:
        failed_actions.update({
            "stale_release_requires_reconciliation", "awaiting_release",
            "prepared", "profile_paused", "quota_reached", "release_failed",
        })
    if any(
        result.get("action") in failed_actions or result.get("batch_status") == "failed"
        for result in results
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    from job_scout.service.sentry_errors import run_cli

    run_cli("profile_delivery_runner", main)
