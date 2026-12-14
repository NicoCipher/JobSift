"""Read-only preflight for a staged inventory fallback. Never dispatches a run."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from job_scout.backup_dispatch_receipt import REPOSITORY, WORKFLOW_ID, _created, _id, _name


def evaluate_inventory_fallback(
    runs: Sequence[Mapping[str, object]],
    *,
    observed_at: datetime,
    now: datetime,
    complete_scan: bool,
    latest_main_sha: str,
    expected_main_sha: str,
    prior_dispatch_unresolved: bool,
    unresolved_collection_failure: bool,
) -> str:
    """Classify evidence just before reservation; eligibility is not authority.

    Read a complete authenticated view covering all active runs and the last
    hour of terminal runs. A scheduler still needs atomic slot reservation and
    the existing shared GitHub queue, because a native run can arrive after
    this observation. Missing/ambiguous dispatch results never renew a slot.
    """
    if (
        complete_scan is not True
        or now.utcoffset() != timedelta(0)
        or observed_at.utcoffset() != timedelta(0)
        or not timedelta(0) <= now - observed_at <= timedelta(seconds=45)
    ):
        return "unverified_run_state"
    if (
        len(expected_main_sha) != 40
        or any(char not in "0123456789abcdef" for char in expected_main_sha)
        or latest_main_sha != expected_main_sha
    ):
        return "head_changed"
    if prior_dispatch_unresolved is not False:
        return "prior_dispatch_unresolved"
    if unresolved_collection_failure is not False:
        return "collection_failure_unresolved"
    cutoff = now - timedelta(hours=1)
    covered = False
    seen = set()
    for row in runs:
        if not isinstance(row, Mapping):
            return "unverified_run_state"
        workflow_id = _id(row.get("workflow_id"))
        if workflow_id is None or _name(row.get("repository")) != REPOSITORY:
            return "unverified_run_state"
        if workflow_id != WORKFLOW_ID:
            continue
        run_id = _id(row.get("id"))
        created = _created(row.get("created_at"))
        if run_id is None or run_id in seen or created is None or created > now:
            return "unverified_run_state"
        seen.add(run_id)
        state = row.get("status")
        if not isinstance(state, str) or not state:
            return "unverified_run_state"
        if state != "completed":
            return "inventory_run_active"
        if created >= cutoff and row.get("head_branch") == "main":
            conclusion = row.get("conclusion")
            if row.get("event") not in ("schedule", "workflow_dispatch") or not isinstance(conclusion, str):
                return "unverified_run_state"
            if conclusion != "success":
                return "recent_run_needs_review"
            covered = True
    return "recent_inventory_run" if covered else "eligible_for_reservation"
