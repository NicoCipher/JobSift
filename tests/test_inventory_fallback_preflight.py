from datetime import UTC, datetime, timedelta

import pytest

from job_scout.backup_dispatch_receipt import REPOSITORY, WORKFLOW_ID
from job_scout.inventory_fallback_preflight import evaluate_inventory_fallback

NOW = datetime(2026, 12, 14, 16, 40, tzinfo=UTC)
SHA = "a" * 40


def run(**changes):
    return {
        "id": 123,
        "workflow_id": WORKFLOW_ID,
        "repository": {"full_name": REPOSITORY},
        "head_branch": "main",
        "event": "schedule",
        "status": "completed",
        "conclusion": "success",
        "created_at": (NOW - timedelta(minutes=20)).isoformat(),
        **changes,
    }


def decide(rows=(), **changes):
    return evaluate_inventory_fallback(rows, **{
        "observed_at": NOW - timedelta(seconds=10),
        "now": NOW,
        "complete_scan": True,
        "latest_main_sha": SHA,
        "expected_main_sha": SHA,
        "prior_dispatch_unresolved": False,
        "unresolved_collection_failure": False,
        **changes,
    })


@pytest.mark.parametrize("status", ["queued", "pending", "waiting", "requested", "in_progress", "unknown_new_status"])
@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_no_fallback_while_any_inventory_run_can_compete(status, event):
    assert decide([run(status=status, event=event, head_branch="preview")]) == "inventory_run_active"


def test_other_workflow_does_not_block_inventory():
    assert decide([run(workflow_id=10, status="in_progress")]) == "eligible_for_reservation"


def test_success_covers_hour_but_a_queued_older_run_still_blocks():
    assert decide([run()]) == "recent_inventory_run"
    old = run(id=124, status="queued", created_at=(NOW - timedelta(hours=2)).isoformat())
    assert decide([run(), old]) == "inventory_run_active"


@pytest.mark.parametrize("state", ["failure", "cancelled", "timed_out", "skipped"])
def test_recent_non_success_needs_review_not_automatic_retry(state):
    assert decide([run(conclusion=state)]) == "recent_run_needs_review"


@pytest.mark.parametrize("row", [run(id=True), run(created_at="unknown"), run(status=None), run(repository={})])
def test_unknown_run_metadata_is_not_safe(row):
    assert decide([row]) == "unverified_run_state"


def test_old_incomplete_or_duplicate_scan_never_authorizes_retry():
    assert decide(complete_scan=False) == "unverified_run_state"
    assert decide(observed_at=NOW - timedelta(seconds=46)) == "unverified_run_state"
    assert decide([run(), run()]) == "unverified_run_state"


def test_prior_ambiguity_persistent_error_and_head_drift_all_hold():
    assert decide(prior_dispatch_unresolved=True) == "prior_dispatch_unresolved"
    assert decide(unresolved_collection_failure=True) == "collection_failure_unresolved"
    assert decide(latest_main_sha="b" * 40) == "head_changed"
