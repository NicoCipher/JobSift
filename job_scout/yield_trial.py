"""Summarize captured collection costs and confirmed Sheet deltas independently."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from job_scout.delivery_delta import reconcile
from job_scout.shard_fanin import FanInReport

_CLIENT_BY_REGION = {"US": "nicocipher", "Europe": "europe_software_remote_v1"}
_BOARD_COUNTERS = ("targets_attempted", "targets_succeeded", "targets_partial", "targets_failed")


def _time(value):
    if not isinstance(value, str):
        raise TypeError("capture timestamps must be ISO strings")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("capture timestamps must have a timezone")
    return stamp


def _run_cost(row, fan_in):
    """Return optional captured measures, not data inferred from the provider count."""
    cost = row.get("cost")
    if cost is None:
        return None, None, None
    if (
        cost["run_id"] != fan_in.run_id
        or cost["artifact_set_sha256"] != fan_in.artifact_set_sha256
    ):
        raise ValueError("run cost has different provenance")
    requests = None
    measurement = cost.get("requests")
    if measurement is not None:
        value = measurement["count"]
        if (
            type(value) is not int or value < 0
            or measurement["basis"] != "logical_ats_calls_including_retries"
            or type(measurement["complete"]) is not bool
        ):
            raise ValueError("invalid provider request measurement")
        if measurement["complete"]:
            requests = value
    workflow = cost.get("workflow")
    if workflow is None:
        return requests, None, None
    started = _time(workflow["started_at"])
    completed = _time(workflow["completed_at"])
    identity = (workflow["id"], workflow["attempt"])
    if (
        workflow["status"] != "completed"
        or any(type(value) is not int or value < 1 for value in identity)
        or not started <= fan_in.collection_started_at <= fan_in.collection_completed_at <= completed
    ):
        raise ValueError("workflow capture does not enclose the collection")
    return requests, (completed - started).total_seconds(), identity


def _sum_if_known(values):
    return sum(values) if values and all(value is not None for value in values) else None


def summarize(evidence):
    opening = _time(evidence["window_start"])
    closing = _time(evidence["window_end"])
    if opening >= closing:
        raise ValueError("invalid observation window")
    totals = dict.fromkeys(_BOARD_COUNTERS, 0)
    run_ids, artifact_hashes, workflow_attempts = set(), set(), set()
    collection, durations, request_counts = [], [], []
    local_holds = 0
    for row in evidence.get("runs", []):
        payload = row["fan_in"]
        report = FanInReport.model_validate(payload)
        if (
            not report.run_id or report.run_id in run_ids
            or re.fullmatch(r"[0-9a-f]{64}", report.artifact_set_sha256) is None
            or report.artifact_set_sha256 in artifact_hashes
            or payload["replayed"] is not False
            or report.collection_started_at.utcoffset() is None
            or report.collection_completed_at.utcoffset() is None
            or not opening <= report.collection_started_at <= report.collection_completed_at <= closing
        ):
            raise ValueError("require distinct original collection runs inside the observation window")
        metrics = payload["metrics"]
        if any(type(metrics[key]) is not int or metrics[key] < 0 for key in _BOARD_COUNTERS):
            raise ValueError("invalid board counters")
        if metrics["targets_attempted"] != sum(metrics[key] for key in _BOARD_COUNTERS[1:]):
            raise ValueError("board outcomes do not reconcile")
        run_ids.add(report.run_id)
        artifact_hashes.add(report.artifact_set_sha256)
        for key in totals:
            totals[key] += metrics[key]
        local_holds += report.local_authorization_holds
        collection.append((report.collection_completed_at - report.collection_started_at).total_seconds())
        requests, duration, workflow_attempt = _run_cost(row, report)
        if workflow_attempt is not None:
            if workflow_attempt in workflow_attempts:
                raise ValueError("duplicate workflow attempt")
            workflow_attempts.add(workflow_attempt)
        request_counts.append(requests)
        durations.append(duration)

    regional = evidence.get("regional_captures", {})
    if not isinstance(regional, dict) or not set(regional) <= _CLIENT_BY_REGION.keys():
        raise ValueError("unknown regional capture scope")
    counts = dict.fromkeys(_CLIENT_BY_REGION)
    for region, capture in regional.items():
        if (
            capture["registration"]["client_id"] != _CLIENT_BY_REGION[region]
            or _time(capture["before"]["captured_at"]) != opening
            or _time(capture["after"]["captured_at"]) != closing
        ):
            raise ValueError("regional tab registration or window does not match")
        counts[region] = reconcile(capture)["unique_new"]

    return {
        "window_start": opening.isoformat(),
        "window_end": closing.isoformat(),
        "accounting_scope": "supplied_original_runs_only_not_complete_day",
        "captured_runs": len(run_ids),
        "board_checks": totals if run_ids else None,
        "local_authorization_holds": local_holds if run_ids else None,
        "summed_collection_seconds": _sum_if_known(collection),
        "summed_recorded_workflow_seconds": _sum_if_known(durations),
        "recorded_ats_requests": _sum_if_known(request_counts),
        "confirmed_new_by_registered_tab": counts,
        "per_board_delivery_attribution": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    try:
        report = summarize(json.loads(args.evidence.read_text(encoding="utf-8")))
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        parser.exit(2, "Captured evidence is missing, invalid, or inconsistent. No accounting output.\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
