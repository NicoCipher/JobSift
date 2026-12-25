"""Strict public workflow log projection, never a private artifact serializer.

Hosted callers suppress raw child output, retaining existing machine files.
A tiny sidecar provides aggregate counts without parsing a full shard twice.
Missing summary evidence must not change the underlying runner's exit status.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

_PROVIDERS = frozenset({"greenhouse", "ashby", "lever", "workday", "smartrecruiters"})
_PLAN_COUNTS = ("total_targets", "total_shards")
_SHARD_COUNTS = (
    "targets_attempted", "targets_succeeded", "targets_partial", "targets_failed", "raw_postings_received",
    "postings_with_trustworthy_timestamps", "postings_at_most_24h_old_at_collection", "target_runtime_p50_ms", "target_runtime_p95_ms",
)
_LIVE_COUNTS = (
    "requested_quota", "selected_count", "shortfall", "fresh_eligible_employers", "match_eligible_postings",
    "needs_review_postings", "selection_eligible_postings", "stale_posting_suppressed_groups",
    "company_cap_suppressed_groups", "employer_cooldown_suppressed_groups", "unknown_age_suppressed_groups", "invalid_time_suppressed_groups",
)
_LIVE_ACTIONS = frozenset({
    "ashby_publication_scope_hold", "concurrent_recovery_complete", "degraded_observation_expired", "degraded_pending_batch",
    "degraded_review_deferred", "discarded_prepared", "employer_publication_scope_hold", "manual_export_empty", "nothing_to_discard",
    "nothing_to_release", "partial_sourcing_blocked", "profile_paused", "quota_reached", "runner_error", "sourcing_failed",
    "stale_unpublished_discarded", "strict_pending_scope_hold", "awaiting_release", "manual_exported", "prepared",
    "release_blocked_profile", "released", "resumed_manual_export", "validated", "already_ran_inventory_scope", "already_ran_today",
    "empty_review_scope", "recovered_release", "stale_release_requires_reconciliation", "already_exported_today",
    "manual_export_unavailable", "manual_export_failed", "release_failed", "resumed_release", "release_blocked_quota",
})
_BATCH_STATUSES = frozenset({"prepared", "delivered", "failed", "discarded"})
_BENCHMARK_FAN_IN_COUNTS = (
    *_SHARD_COUNTS, "normalized_job_records", "unique_normalized_jobs",
    "duplicate_job_records_suppressed", "inventory_memberships",
    "active_inventory_jobs", "distinct_matched_employers", "distinct_matched_delivery_groups",
    "total_evaluated", "semantic_matches_before_freshness", "freshness_eligible_matches",
    "matcher_non_matches", "stale_posting_suppressions", "unknown_age_suppressions",
    "invalid_time_suppressions", "local_authorization_holds",
)
_FAN_IN_STATUSES = frozenset({"success", "partial", "failure"})
_MAX_SIDECAR_BYTES = 4096
_MAX_LIVE_RESULT_BYTES = 1_048_576  # Presentation only, never limits the original artifact.
_FORMS = frozenset({"inventory_plan", "inventory_shard", "benchmark_plan", "benchmark_shard", "benchmark_fan_in", "live_runner"})


def _count(value):
    return type(value) is int and 0 <= value <= 10**12


def _counts(value, names):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in names if key in value and _count(value[key])}


def _provider_counts(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in sorted(_PROVIDERS) if key in value and _count(value[key])}


def plan_projection(plan) -> dict:
    """Only existing typed counters; never dump private plan/brief contents."""
    return {**_counts({name: getattr(plan, name, None) for name in _PLAN_COUNTS}, _PLAN_COUNTS),
            "target_counts_by_source": _provider_counts(getattr(plan, "target_counts_by_source", None)),
            "shard_counts_by_source": _provider_counts(getattr(plan, "shard_counts_by_source", None))}


def shard_projection(artifact) -> dict:
    """Only typed counter attributes, not targets/jobs/errors/telemetry."""
    metrics = getattr(artifact, "metrics", None)
    return _counts({name: getattr(metrics, name, None) for name in _SHARD_COUNTS}, _SHARD_COUNTS)


def benchmark_fan_in_projection(report) -> dict:
    """Only numeric benchmark metrics and fixed fan-in status from existing report."""
    fan_in = getattr(report, "fan_in", None)
    metrics = getattr(fan_in, "metrics", None)
    evaluation = getattr(report, "evaluation", None)
    values = {}
    for model in (report, fan_in, metrics, evaluation):
        values.update({name: getattr(model, name) for name in _BENCHMARK_FAN_IN_COUNTS if hasattr(model, name)})
    values["fan_in_status"] = getattr(fan_in, "status", None)
    return _benchmark_fan_in_counts(values)


def _benchmark_fan_in_counts(value):
    result = _counts(value, _BENCHMARK_FAN_IN_COUNTS)
    status = value.get("fan_in_status")
    if isinstance(status, str) and status in _FAN_IN_STATUSES:
        result["fan_in_status"] = status
    return result


def write_sidecar(path: Path | None, payload: dict) -> None:
    if path is None:
        return
    try:
        # Never overwrite an existing machine file, even on accidental path
        # overlap. Hosted caller supplies a fresh private runner temp path.
        with path.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
    except (OSError, TypeError, ValueError):
        # Presentation evidence unavailable; private artifact and runner
        # outcome are unchanged. No raw exception, path or payload printed.
        return


def _live_projection(value):
    if not isinstance(value, dict):
        return {}
    result = _counts(value, _LIVE_COUNTS)
    action = value.get("action")
    status = value.get("batch_status")
    if isinstance(action, str) and action in _LIVE_ACTIONS:
        result["action"] = action
    if isinstance(status, str) and status in _BATCH_STATUSES:
        result["batch_status"] = status
    return result


def public_summary(kind: str, path: Path, child_status: int) -> dict:
    """Second allowlist on tiny sidecar or existing private live result."""
    # Neither unexpected label nor provider/exception strings can be echoed.
    if kind not in _FORMS:
        return {"operation": "unknown", "outcome": "held"}
    result = {"operation": kind, "outcome": "completed" if child_status == 0 else "failed"}
    if child_status:
        return result
    try:
        cap = _MAX_LIVE_RESULT_BYTES if kind == "live_runner" else _MAX_SIDECAR_BYTES
        with path.open("rb") as stream:
            raw = stream.read(cap + 1)
        if len(raw) > cap:
            raise ValueError
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise TypeError
        if kind in {"inventory_plan", "benchmark_plan"}:
            totals = _counts(value, _PLAN_COUNTS)
            if set(totals) != set(_PLAN_COUNTS):
                raise ValueError
            summary = {**totals,
                       "target_counts_by_source": _provider_counts(value.get("target_counts_by_source")),
                       "shard_counts_by_source": _provider_counts(value.get("shard_counts_by_source"))}
        elif kind in {"inventory_shard", "benchmark_shard"}:
            summary = _counts(value, _SHARD_COUNTS)
        elif kind == "benchmark_fan_in":
            summary = _benchmark_fan_in_counts(value)
        else:
            summary = _live_projection(value)
        if not summary:
            raise ValueError
        return {**result, "counts": summary}
    except (OSError, ValueError, TypeError, RecursionError):
        return {**result, "summary": "unavailable"}


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("kind", choices=sorted(_FORMS))
    parser.add_argument("path", type=Path)
    parser.add_argument("status", type=int, choices=range(256))
    args = parser.parse_args()
    try:
        summary = public_summary(args.kind, args.path, args.status)
        print(json.dumps(summary, sort_keys=True))
    except Exception:  # noqa: BLE001 - never print raw exception on public CI
        print(json.dumps({"operation": args.kind, "summary": "unavailable"}, sort_keys=True))
    raise SystemExit(args.status)


if __name__ == "__main__":
    main()
