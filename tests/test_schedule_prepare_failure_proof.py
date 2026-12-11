import json
import sys
from datetime import UTC, datetime, timedelta

import pytest

from job_scout import inventory_refresh
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore
from job_scout.storage.sqlite import SQLiteRepository


def test_cli_captures_guard_failure_without_cursor_or_receipt_changes(tmp_path, monkeypatch):
    database = tmp_path / "disposable.sqlite"
    repository = SQLiteRepository(database)
    runs = InventoryRunStore(repository)
    store = InventoryRefreshScheduleStore(repository)
    anchor = datetime.now(UTC) - timedelta(hours=30)
    first = store.next_due(now=anchor)
    assert store.mark_completed(cohort=first.cohort, completed_at=anchor)
    runs.create(run_id="fixture-inflight", plan_id="fixture-plan", started_at=anchor)
    recovery = tmp_path / "schedule-recovery.json"
    due = tmp_path / "schedule.json"
    monkeypatch.setattr(inventory_refresh, "create_repository", lambda path: repository)
    monkeypatch.setattr(sys, "argv", [
        "inventory_refresh", "schedule-prepare", "--database", str(database),
        "--max-lag-hours", "24", "--output", str(due), "--recovery-output", str(recovery),
    ])
    with pytest.raises(SystemExit) as failure:
        inventory_refresh.main()
    assert failure.value.code == 2
    evidence = json.loads(recovery.read_text())
    assert evidence == {"recovered": False, "reason": "active_inventory_receipt",
                        "active_count": 1, "lag_hours": evidence["lag_hours"], "limit_hours": 24}
    assert evidence["lag_hours"] in {30, 31}
    assert not due.exists()
    with repository.connect() as conn:
        assert conn.execute("SELECT last_completed_cohort FROM inventory_refresh_schedule_state").fetchone()[0] == first.cohort
        assert conn.execute("SELECT COUNT(*) FROM inventory_refresh_schedule_recovery_audit").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM inventory_runs").fetchone()[0] == "running"
