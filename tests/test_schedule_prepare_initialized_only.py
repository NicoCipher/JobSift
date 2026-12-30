"""The hourly preflight only needs schedule/receipt state, never legacy group repair."""

import json
import os
import socket
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout import inventory_refresh
from job_scout.storage import refresh_schedule
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore
from job_scout.storage.sqlite import SQLiteRepository

__all__ = ["migration_database"]

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def invoke(monkeypatch, database, output, recovery, *, check=False):
    monkeypatch.setattr(refresh_schedule, "datetime", Clock)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "inventory_refresh",
            "schedule-prepare",
            "--database",
            str(database),
            "--output",
            str(output),
            "--recovery-output",
            str(recovery),
        ]
        + (["--check-auto-proof-receipts"] if check else []),
    )
    inventory_refresh.main()
    return json.loads(output.read_text()), json.loads(recovery.read_text())


@pytest.mark.parametrize("backend", ["postgres", "sqlite"])
@pytest.mark.parametrize("scenario", ["idle", "due", "stale", "blocked"])
def test_actual_schedule_prepare_uses_lean_constructor_only_for_postgres(
    tmp_path, monkeypatch, backend, scenario
):
    path = tmp_path / "schedule.sqlite3"
    repository = SQLiteRepository(path)
    runs = InventoryRunStore(repository)
    schedule = InventoryRefreshScheduleStore(repository)
    anchor = (
        NOW
        if scenario == "idle"
        else NOW - timedelta(hours=30 if scenario in {"stale", "blocked"} else 1)
    )
    first = schedule.next_due(now=anchor)
    assert schedule.mark_completed(cohort=first.cohort, completed_at=anchor)
    if scenario == "blocked":
        runs.create(run_id="synthetic-blocked", plan_id="synthetic-plan", started_at=anchor)
    used = []

    def factory(arg, *, initialized_only=False):
        assert arg == path
        used.append(initialized_only)
        # Simulates PG constructor mode with disposable SQLite semantics below.
        return repository

    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", backend)
    monkeypatch.setattr(inventory_refresh, "create_repository", factory)
    out, recovery = tmp_path / "schedule.json", tmp_path / "recovery.json"
    if scenario == "blocked":
        with pytest.raises(SystemExit) as failure:
            invoke(monkeypatch, path, out, recovery)
        assert failure.value.code == 2 and not out.exists()
        assert json.loads(recovery.read_text()) == {
            "recovered": False,
            "reason": "active_inventory_receipt",
            "active_count": 1,
            "lag_hours": 30,
            "limit_hours": 24,
        }
    else:
        result, audit = invoke(monkeypatch, path, out, recovery)
        assert result["should_run"] == (scenario != "idle")
        assert result["cohort"] == (None if scenario == "idle" else schedule.cohort_for(NOW))
        assert audit["recovered"] == (scenario == "stale")
        assert audit["skipped_cohorts"] == (29 if scenario == "stale" else 0)
    assert used == [backend == "postgres"]
    with repository.connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM inventory_refresh_schedule_recovery_audit"
        ).fetchone()[0]
        assert count == (1 if scenario == "stale" else 0)
        if scenario == "blocked":
            assert (
                connection.execute("SELECT status FROM inventory_runs").fetchone()[0] == "running"
            )
            assert (
                connection.execute(
                    "SELECT last_completed_cohort FROM inventory_refresh_schedule_state"
                ).fetchone()[0]
                == first.cohort
            )


def test_fresh_sqlite_cli_still_initializes_local_schema(tmp_path, monkeypatch):
    path = tmp_path / "new.sqlite3"
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite")
    result, recovery = invoke(monkeypatch, path, tmp_path / "due.json", tmp_path / "recover.json")
    assert result["should_run"] and result["cohort"] == InventoryRefreshScheduleStore.cohort_for(
        NOW
    )
    assert recovery["reason"] == "initialized"
    repository = SQLiteRepository(path, initialized_only=True)
    with repository.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM posting_delivery_groups").fetchone()[0] == 0


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="native disposable CI PostgreSQL only",
)
def test_native_postgres_schedule_prepare_skips_only_legacy_repair(
    migration_database, tmp_path, monkeypatch
):
    from job_scout.storage.factory import create_repository
    from job_scout.storage.postgres import PostgresRepository

    repository = PostgresRepository(migration_database, initialized_only=True)
    schedule = InventoryRefreshScheduleStore(repository)
    first = schedule.next_due(now=NOW)
    assert schedule.mark_completed(cohort=first.cohort, completed_at=NOW)
    repairs = []
    original = PostgresRepository._repair_legacy_delivery_groups_if_needed

    def repair(self, connection):
        repairs.append(True)
        return original(self, connection)

    monkeypatch.setattr(PostgresRepository, "_repair_legacy_delivery_groups_if_needed", repair)
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "postgres")
    monkeypatch.setenv("NEON_DATABASE_URL", migration_database)
    path = tmp_path / "ignored.sqlite3"
    result, recovery = invoke(
        monkeypatch, path, tmp_path / "due.json", tmp_path / "recover.json", check=True
    )
    assert result["should_run"] is False and result["proof_receipt_due"] is False
    assert recovery["reason"] == "within_lag_limit" and repairs == []
    # Other ordinary repository consumers retain the legacy repair path.
    assert not create_repository(path).initialized_only
    assert repairs == [True]


@pytest.mark.skipif(
    os.getenv("JOBSIFT_TEST_POSTGRES_URL")
    != "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
    or not (
        os.getenv("GITHUB_ACTIONS") == "true"
        or os.getenv("JOBSIFT_COUNTABLE_LOCAL_TEST") == "1"
    )
    or any(
        name.startswith("PG")
        or name in {
            "NEON_DATABASE_URL", "DATABASE_URL", "TURSO_DATABASE_URL",
            "TURSO_AUTH_TOKEN", "GOOGLE_SERVICE_ACCOUNT_JSON",
        }
        for name in os.environ
    ),
    reason="requires explicitly authorized sterile disposable loopback PostgreSQL CI service",
)
@pytest.mark.parametrize("scenario", ["idle", "due", "stale", "blocked"])
def test_native_schedule_prepare_reuses_one_physical_session(
    migration_database, monkeypatch, scenario
):
    """Actual PostgreSQL transactions over one lease session; no hosted authority."""
    import psycopg
    from psycopg.rows import dict_row

    from job_scout.storage.countable_repository_session import (
        SequentialCountedRepositorySession,
    )
    from job_scout.storage.postgres import PostgresRepository
    from job_scout.storage.refresh_schedule import ScheduleRecoveryBlocked

    assert migration_database == (
        "postgresql://postgres:postgres@127.0.0.1:5432/jobsift_migration_ci"
    )
    monkeypatch.delenv("JOBSIFT_NEON_TRANSFER_GUARD", raising=False)
    repository = PostgresRepository(migration_database, initialized_only=True)
    schedule = InventoryRefreshScheduleStore(repository)
    anchor = (
        NOW if scenario == "idle"
        else NOW - timedelta(hours=30 if scenario in {"stale", "blocked"} else 1)
    )
    first = schedule.next_due(now=anchor)
    assert schedule.mark_completed(cohort=first.cohort, completed_at=anchor)
    if scenario == "blocked":
        InventoryRunStore(repository).create(
            run_id="synthetic-blocked", plan_id="synthetic-plan", started_at=anchor,
        )

    def deny_python_transport(*_args, **_kwargs):
        raise AssertionError("Python network forbidden in native schedule test")

    monkeypatch.setattr(socket.socket, "connect", deny_python_transport)
    monkeypatch.setattr(socket, "getaddrinfo", deny_python_transport)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    physical = []

    def controlled(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == migration_database
        raw = psycopg.connect(migration_database, **kwargs)
        physical.append(raw)
        return raw

    session = SequentialCountedRepositorySession(
        controlled_connector=controlled, database_url=migration_database,
        row_factory=dict_row, clock=time.monotonic,
        deadline=time.monotonic() + 30, max_leases=8,
    )

    def prepare():
        with session:
            return inventory_refresh.prepare_scheduled_cohort(
                repository=PostgresRepository(migration_database, initialized_only=True),
                now=NOW, check_auto_proof_receipts=True,
            )

    if scenario == "blocked":
        with pytest.raises(ScheduleRecoveryBlocked) as blocked:
            prepare()
        assert (blocked.value.active_count, blocked.value.lag_hours) == (1, 30)
    else:
        result = prepare()
        assert result["should_run"] is (scenario != "idle")
        assert result["cohort"] == (
            None if scenario == "idle" else schedule.cohort_for(NOW)
        )
        assert result["proof_receipt_due"] is False
        assert result["recovery"]["recovered"] is (scenario == "stale")
        assert result["recovery"]["skipped_cohorts"] == (29 if scenario == "stale" else 0)

    assert len(physical) == 1 and physical[0].closed
    assert session._leases == {"idle": 5, "due": 4, "stale": 4, "blocked": 3}[scenario]
    # Independent fixture readback after the single counted session closed.
    monkeypatch.delenv("JOBSIFT_NEON_TRANSFER_GUARD")
    with repository.connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM inventory_refresh_schedule_recovery_audit"
        ).fetchone()[0]
        assert count == (1 if scenario == "stale" else 0)
        completed = connection.execute(
            "SELECT last_completed_cohort FROM inventory_refresh_schedule_state"
        ).fetchone()[0]
        assert completed == (
            schedule.cohort_for(NOW) - 1 if scenario == "stale" else first.cohort
        )
        if scenario == "blocked":
            assert connection.execute("SELECT status FROM inventory_runs").fetchone()[0] == "running"
