import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

from job_scout.backup_dispatch_receipt import REPOSITORY, WORKFLOW_ID, BackupIntent
from job_scout.backup_slot_reservation import (
    initialize_storage,
    reconcile_slot,
    reserve_slot,
)

SLOT = "timer-20261214T1625Z"
LATER = "timer-20261214T1655Z"
HEAD = "a" * 40


def intent(slot=SLOT, token="b" * 32):
    dt = datetime.strptime(slot, "timer-%Y%m%dT%H%MZ").replace(tzinfo=UTC)
    return BackupIntent(slot, token, HEAD, 42, dt)


def run(item, status="queued", conclusion=None):
    return dict(
        id=123, workflow_id=WORKFLOW_ID, head_sha=HEAD, head_branch="main",
        display_title=f"JobSift backup timer {item.slot} [{item.request_id}]",
        repository={"full_name": REPOSITORY}, head_repository={"full_name": REPOSITORY},
        actor={"id": 42}, triggering_actor={"id": 42}, run_attempt=1, event="workflow_dispatch",
        created_at=item.reserved_at.isoformat(), status=status, conclusion=conclusion,
    )


def test_two_process_equivalent_connections_get_one_slot(tmp_path):
    filename = tmp_path / "durable.sqlite"
    with sqlite3.connect(filename) as connection:
        initialize_storage(connection)
    barrier = Barrier(2)

    def contender(code):
        with sqlite3.connect(filename) as connection:
            barrier.wait(timeout=5)
            return reserve_slot(connection, intent(token=code * 32), preflight="eligible_for_reservation")

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(contender, ["b", "c"]))
    assert sorted(results) == [False, True]


def test_lost_response_never_reopens_slot_or_later_slot_after_restart(tmp_path):
    filename = tmp_path / "durable.sqlite"
    with sqlite3.connect(filename) as c:
        initialize_storage(c)
        assert reserve_slot(c, intent(), preflight="eligible_for_reservation")
    with sqlite3.connect(filename) as c:
        assert reconcile_slot(c, SLOT, [], complete_scan=True) == "missing"
        assert not reserve_slot(c, intent(LATER, "c" * 32), preflight="eligible_for_reservation")
        assert not reserve_slot(c, intent(token="c" * 32), preflight="eligible_for_reservation")


def test_queued_or_only_green_receipt_does_not_release_later_slot(tmp_path):
    with sqlite3.connect(tmp_path / "durable.sqlite") as c:
        initialize_storage(c)
        it = intent()
        later = intent(LATER, "c" * 32)
        assert reserve_slot(c, it, preflight="eligible_for_reservation")
        assert reconcile_slot(c, SLOT, [run(it)], complete_scan=True,
                              verified_terminal_inventory=True) == "accepted"
        good = run(it, status="completed", conclusion="success")
        assert reconcile_slot(c, SLOT, [good], complete_scan=True) == "accepted"
        assert not reserve_slot(c, later, preflight="eligible_for_reservation")
        assert reconcile_slot(c, SLOT, [good], complete_scan=True,
                              verified_terminal_inventory=True) == "terminal"
        assert reserve_slot(c, later, preflight="eligible_for_reservation")
        assert not reserve_slot(c, it, preflight="eligible_for_reservation")


def test_bad_preflight_and_ambiguous_receipt_are_not_permission(tmp_path):
    with sqlite3.connect(tmp_path / "durable.sqlite") as c:
        initialize_storage(c)
        it = intent()
        assert not reserve_slot(c, it, preflight="inventory_run_active")
        assert reserve_slot(c, it, preflight="eligible_for_reservation")
        assert reconcile_slot(c, SLOT, [run(it), run(it)], complete_scan=True) == "ambiguous"
        assert not reserve_slot(c, intent(LATER, "c" * 32), preflight="eligible_for_reservation")
