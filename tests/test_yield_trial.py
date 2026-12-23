from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from test_delivery_delta import captured  # noqa: F401 - pytest fixture registration

from job_scout.yield_trial import summarize


def fixture(capture):
    at = datetime.fromisoformat(capture["before"]["captured_at"])
    end = datetime.fromisoformat(capture["after"]["captured_at"])
    started = at + (end - at) / 3
    completed = at + (end - at) / 2
    run = {
        "fan_in": {
            "fan_in_version": "artifact-fan-in-v1", "run_id": "fixture-original",
            "inventory_plan_id": "fixture", "registry_id": "fixture", "registry_sha256": "a" * 64,
            "shard_manifest_sha256": "b" * 64, "artifact_set_sha256": "c" * 64,
            "collection_started_at": started.isoformat(),
            "collection_completed_at": completed.isoformat(),
            "persisted_at": completed.isoformat(), "status": "partial", "replayed": False,
            "local_authorization_holds": 2,
            "metrics": {
                "targets_attempted": 3, "targets_succeeded": 1, "targets_partial": 1, "targets_failed": 1,
                **dict.fromkeys((
                    "raw_postings_received", "normalized_job_records", "unique_normalized_jobs",
                    "duplicate_job_records_suppressed", "postings_with_trustworthy_timestamps",
                    "postings_at_most_24h_old_at_collection", "inventory_memberships",
                    "target_runtime_p50_ms", "target_runtime_p95_ms",
                ), 0),
            },
        }
    }
    return {
        "window_start": at.isoformat(), "window_end": end.isoformat(), "runs": [run],
        "regional_captures": {"US": capture},
    }


def test_accounting_reuses_exact_receipt_and_only_known_cost(captured):  # noqa: F811
    capture, _ = captured
    evidence = fixture(capture)
    report = summarize(evidence)
    assert report["board_checks"] == {
        "targets_attempted": 3, "targets_succeeded": 1, "targets_partial": 1, "targets_failed": 1,
    }
    assert report["local_authorization_holds"] == 2
    assert report["confirmed_new_by_registered_tab"] == {"US": 1, "Europe": None}
    assert report["summed_collection_seconds"] > 0
    assert report["recorded_ats_requests"] is None
    assert report["summed_recorded_workflow_seconds"] is None
    assert report["per_board_delivery_attribution"] is None
    assert "https://" not in repr(report)

    evidence["runs"] = []
    missing = summarize(evidence)
    assert missing["board_checks"] is None


def test_bound_optional_complete_cost_and_no_double_count(captured):  # noqa: F811
    capture, _ = captured
    evidence = fixture(capture)
    row = evidence["runs"][0]
    row["cost"] = {
        "run_id": "fixture-original", "artifact_set_sha256": "c" * 64,
        "requests": {"count": 10, "complete": True, "basis": "logical_ats_calls_including_retries"},
        "workflow": {
            "id": 42, "attempt": 1, "status": "completed",
            "started_at": evidence["window_start"], "completed_at": evidence["window_end"],
        },
    }
    report = summarize(evidence)
    assert report["recorded_ats_requests"] == 10
    assert report["summed_recorded_workflow_seconds"] >= report["summed_collection_seconds"]
    row["cost"]["requests"]["complete"] = False
    assert summarize(evidence)["recorded_ats_requests"] is None
    evidence["runs"].append(deepcopy(row))
    with pytest.raises(ValueError, match="distinct"):
        summarize(evidence)


def test_wrong_scope_tampering_and_invalid_cost_are_refused(captured):  # noqa: F811
    capture, _ = captured
    evidence = fixture(capture)
    wrong = deepcopy(evidence)
    wrong["regional_captures"] = {"Europe": capture}
    with pytest.raises(ValueError, match="registration"):
        summarize(wrong)
    wrong = deepcopy(evidence)
    wrong["regional_captures"]["US"]["receipts"][0]["export_after_sha256"] = "f" * 64
    with pytest.raises(ValueError):
        summarize(wrong)
    wrong = deepcopy(evidence)
    wrong["runs"][0]["cost"] = {"run_id": "wrong", "artifact_set_sha256": "c" * 64}
    with pytest.raises(ValueError, match="provenance"):
        summarize(wrong)
    wrong = deepcopy(evidence)
    too_late = datetime.fromisoformat(evidence["window_end"]) + timedelta(seconds=1)
    wrong["runs"][0]["fan_in"]["collection_completed_at"] = too_late.isoformat()
    with pytest.raises(ValueError, match="inside"):
        summarize(wrong)
