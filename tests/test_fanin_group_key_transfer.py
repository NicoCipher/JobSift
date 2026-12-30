"""Exact group-state and receipt parity for eliminating a redundant fan-in read."""
import json
import os
from datetime import timedelta

import pytest
from pydantic import HttpUrl
from test_daily_batch import CLIENT, NOW, prepare, request, seed
from test_postgres_adapter import _delivery_order_job
from test_postgres_integration import migration_database  # noqa: F401

from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.sqlite import SQLiteRepository


class _TrackedConnection:
    def __init__(self, connection):
        self.connection = connection
        self.key_reads = []

    def execute(self, statement, values=()):
        if statement.startswith("SELECT job_id,kind,value FROM delivery_keys"):
            self.key_reads.append(statement)
        return self.connection.execute(statement, values)

    def __getattr__(self, name):
        return getattr(self.connection, name)


class _BulkFanInReplay(SQLiteRepository):
    """Use the production grouping algorithm on the real disposable SQLite fan-in.

    All other row writes stay with SQLite's reference implementation; only the
    grouping hook is substituted, including repeated provider identities.
    """
    def _assign_group(self, connection, job):
        if getattr(self, "_pending", None) is not None:
            self._pending.append(job.model_copy(deep=True))
        else:
            super()._assign_group(connection, job)

    def _upsert_jobs_in_connection(self, connection, jobs, now):
        self._pending = []
        try:
            result = super()._upsert_jobs_in_connection(connection, jobs, now)
            tracked = _TrackedConnection(connection)
            PostgresRepository._assign_groups_bulk_in_connection(
                object.__new__(PostgresRepository), tracked, self._pending,
            )
            self.key_reads = tracked.key_reads
            return result
        finally:
            self._pending = None


def _snapshot(repo):
    with repo.connect() as conn:
        return {
            name: [tuple(row) for row in conn.execute(query).fetchall()]
            for name, query in {
                "groups": "SELECT job_id,group_id FROM posting_delivery_groups ORDER BY job_id",
                "keys": "SELECT job_id,kind,value FROM delivery_keys ORDER BY job_id,kind,value",
                "deliveries": "SELECT group_id,client_id,destination,job_id FROM group_deliveries ORDER BY 1,2,3,4",
                "membership": "SELECT run_id,job_id,target_identity FROM inventory_run_jobs ORDER BY 1,2,3",
                "retained": "SELECT id,lifecycle FROM jobs ORDER BY id",
            }.items()
        }


def _exercise(tmp_path, repositories, size):
    jobs = [
        _delivery_order_job(str(n), apply_url=f"https://apply.example.com/vacancies/{n}-old")
        .model_copy(update={"posted_at": NOW - timedelta(hours=73 if n == size - 1 else 4)})
        for n in range(size)
    ]
    shared = jobs[0].apply_url
    # Sequential edit removes an old key before another posting claims it;
    # another key is added and removed across two occurrences of the same job.
    changes = [
        jobs[0].model_copy(update={"apply_url": HttpUrl("https://apply.example.com/vacancies/0-new")}),
        jobs[1].model_copy(update={"apply_url": shared}),
        jobs[2].model_copy(update={"apply_url": HttpUrl("https://apply.example.com/vacancies/temporary")}),
        jobs[2].model_copy(update={"apply_url": jobs[3].apply_url}),
        *jobs[4:],
    ]
    fixture_destination = tmp_path / "synthetic.csv"
    results = []
    for repo in repositories:
        seed(repo, [job.model_copy(deep=True) for job in jobs])
        repo.mark_exported(jobs[3].id, CLIENT, str(fixture_destination))
        incoming_ids = sorted({job.id for job in changes})
        with repo.connect() as conn:
            # Exact scope of the removed legacy read, excluding the external
            # holder and counting repeated incoming IDs only once.
            placeholders = ",".join("?" for _ in incoming_ids)
            old_rows = conn.execute(
                f"SELECT job_id,kind,value FROM delivery_keys WHERE job_id IN ({placeholders})",
                incoming_ids,
            ).fetchall()
        bytes_before = sum(len(json.dumps(tuple(row), separators=(",", ":")).encode()) for row in old_rows)
        assert len(old_rows) == (size - 1) * 2
        # Compact logical JSON values only, not observed wire traffic.
        assert bytes_before == {128: 12_649, 8: 665}[size]
        inventory = InventoryRunStore(repo)
        inventory.create_if_absent(run_id="run", plan_id="synthetic", started_at=NOW)
        observed = [job.model_copy(deep=True) for job in changes]
        inventory.persist_jobs_and_finish(
            run_id="run", jobs=observed,
            memberships=[("greenhouse:capacity-order", job) for job in observed],
            status="success", completed_at=NOW,
        )
        if isinstance(repo, _BulkFanInReplay):
            assert repo.key_reads == []
        active = inventory.active_job_ids("run", retention_hours=72, evaluated_at=NOW)
        unique = list({job.id: job for job in observed if job.id in active}.values())
        req = request(repo, fixture_destination, unique, quota=size)
        result = prepare(repo, req)
        results.append((_snapshot(repo), inventory.membership_count("run"),
                        result.counts, result.items, DailyBatchStore(repo).export_rows(result.batch_id),
                        req.evidence_sha256, active))
    assert results[0] == results[1]
    assert results[0][1] == size - 1
    assert len(results[0][-1]) == size - 2  # stale membership retained, not eligible
    assert len(results[0][3]) == size - 3  # exact delivered group suppressed


def test_fanin_relevant_holders_replace_redundant_old_keys_with_same_receipt(tmp_path):
    _exercise(tmp_path, [SQLiteRepository(tmp_path / "legacy.sqlite3"),
                         _BulkFanInReplay(tmp_path / "bulk.sqlite3")], 128)


@pytest.mark.skipif(not os.getenv("JOBSIFT_TEST_POSTGRES_URL"), reason="disposable PostgreSQL required")
def test_native_fanin_key_transfer_matches_reference_receipt(tmp_path, migration_database):  # noqa: F811
    _exercise(tmp_path, [SQLiteRepository(tmp_path / "native-reference.sqlite3"),
                         PostgresRepository(migration_database)], 8)
