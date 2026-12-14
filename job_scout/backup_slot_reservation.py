"""Single-host durable fallback reservations; never performs a dispatch."""

import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_scout.backup_dispatch_receipt import BackupIntent, reconcile_backup_dispatch

_SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory_backup_intents (
    slot TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    head_sha TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    reserved_at TEXT NOT NULL,
    run_id INTEGER UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('reserved', 'accepted', 'terminal'))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_unresolved_inventory_intent
ON inventory_backup_intents ((1)) WHERE state IN ('reserved', 'accepted');
"""


@dataclass(frozen=True)
class TerminalInventoryEvidence:
    """An authenticated result artifact read back from the dispatch's GitHub run.

    A future host must obtain artifact identity and its schedule-complete.json
    from the same authenticated GitHub artifact response/download. This type
    checks their binding and completion semantics; it is not an API client.
    """

    artifact_run_id: int
    artifact_head_sha: str
    artifact_name: str
    schedule_completion: Mapping[str, object]


def _proves_cohort_completion(
    evidence: TerminalInventoryEvidence | None, *, run_id: int, head_sha: str,
) -> bool:
    if (
        not isinstance(evidence, TerminalInventoryEvidence)
        or type(evidence.artifact_run_id) is not int
        or evidence.artifact_run_id != run_id
        or evidence.artifact_head_sha != head_sha
        or evidence.artifact_name != f"jobsift-refresh-result-{run_id}"
        or not isinstance(evidence.schedule_completion, Mapping)
    ):
        return False
    completion = evidence.schedule_completion
    cohort = completion.get("cohort")
    last = completion.get("last_completed_cohort")
    status = completion.get("fan_in_status")
    hpe_deferred = completion.get("hpe_deferred")
    return (
        type(cohort) is int
        and cohort >= 0
        and type(last) is int
        and last == cohort
        and completion.get("marked_completed") is True
        and (status == "success" and hpe_deferred is False
             or status == "partial" and hpe_deferred is True)
    )


def initialize_storage(connection: sqlite3.Connection) -> None:
    """Initialize a caller-supplied durable file; do not use :memory: for a timer."""
    connection.executescript(_SCHEMA)


def reserve_slot(
    connection: sqlite3.Connection, intent: BackupIntent, *, preflight: str,
) -> bool:
    """Atomically hold a slot. Only the newly recorded owner may attempt a send."""
    if (
        preflight != "eligible_for_reservation"
        or not re.fullmatch(r"[0-9a-f]{32}", intent.request_id)
        or not re.fullmatch(r"[0-9a-f]{40}", intent.head_sha)
        or type(intent.actor_id) is not int
        or intent.actor_id <= 0
        or intent.reserved_at.utcoffset() != timedelta(0)
        or not re.fullmatch(r"timer-[0-9]{8}T[0-9]{2}(?:25|55)Z", intent.slot)
    ):
        return False
    try:
        slot = datetime.strptime(intent.slot, "timer-%Y%m%dT%H%MZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    if not slot <= intent.reserved_at < slot + timedelta(minutes=20):
        return False
    try:
        with connection:
            connection.execute(
                """INSERT INTO inventory_backup_intents
                   (slot,request_id,head_sha,actor_id,reserved_at,state)
                   VALUES (?,?,?,?,?,'reserved')""",
                (intent.slot, intent.request_id, intent.head_sha,
                 intent.actor_id, intent.reserved_at.isoformat()),
            )
    except sqlite3.IntegrityError:
        # Both a reused slot and an unresolved earlier slot fail closed.
        return False
    return True


def reconcile_slot(
    connection: sqlite3.Connection,
    slot: str,
    runs: Sequence[Mapping[str, object]],
    *,
    complete_scan: bool,
    terminal_inventory: TerminalInventoryEvidence | None = None,
) -> str:
    """Bind exact run evidence; never release on absence, age or GitHub green alone."""
    row = connection.execute(
        """SELECT request_id,head_sha,actor_id,reserved_at,run_id,state
           FROM inventory_backup_intents WHERE slot=?""", (slot,),
    ).fetchone()
    if row is None:
        return "unreserved"
    request_id, sha, actor_id, stamp, run_id, state = row
    if state == "terminal":
        return state
    receipt = reconcile_backup_dispatch(
        BackupIntent(slot, request_id, sha, actor_id, datetime.fromisoformat(stamp)),
        runs,
        complete_scan=complete_scan,
        returned_run_id=run_id,
    )
    if receipt.state != "matched" or receipt.run_id is None:
        return receipt.state
    matched = next(item for item in runs if item.get("id") == receipt.run_id)
    terminal = (
        matched.get("status") == "completed"
        and matched.get("conclusion") == "success"
        and _proves_cohort_completion(
            terminal_inventory, run_id=receipt.run_id, head_sha=sha,
        )
    )
    new_state = "terminal" if terminal else "accepted"
    with connection:
        changed = connection.execute(
            """UPDATE inventory_backup_intents SET run_id=?,state=?
               WHERE slot=? AND request_id=? AND state=?
                 AND (run_id IS NULL OR run_id=?)""",
            (receipt.run_id, new_state, slot, request_id, state, receipt.run_id),
        ).rowcount
    # An ambiguous concurrency result never releases a later slot.
    return new_state if changed == 1 else "state_changed"
