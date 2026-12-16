import os
import sqlite3
import tempfile
from pathlib import Path
from unittest import TestCase, mock
from urllib.parse import urlsplit

from job_scout.storage.journal_budget import (
    INITIAL,
    MAX_RESULT,
    RECOVERY,
    Allocation,
    GuardedCopy,
    Hold,
    JournalConnection,
)
from job_scout.storage.postgres import PostgresConnection


class JournalBudgetTest(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "cap"
        self.budget = Allocation(self.path, recovery=False)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def check_query(self, db, path):
        phase = Allocation(path, recovery=False)
        bounded = JournalConnection(db, phase)
        data = "🟢" * 512
        self.assertEqual(bounded.execute("SELECT CAST(? AS TEXT) AS label", [data]).fetchone()["label"], data)
        self.assertGreater(phase.used, len(data) * 3)
        with self.assertRaises(Hold):
            bounded.execute("SELECT CAST(? AS TEXT) AS payload", ["🟢" * (MAX_RESULT // 4)])
        self.assertTrue(phase.closed)
        self.assertLess(phase.used, MAX_RESULT)
        with self.assertRaises(Hold):
            phase.arm()
        another = Allocation(path.parent / "overflow", recovery=False)
        with self.assertRaises(Hold):
            JournalConnection(db, another).execute(" UNION ALL ".join(["SELECT 1 AS n"] * 7))

    def test_local_bound(self):
        self.check_query(self.db, self.path.parent / "sqlite")

    def test_postgres_envelope(self):
        url = os.environ.get("JOBSIFT_TEST_POSTGRES_URL", "")
        if not url or urlsplit(url).hostname != "127.0.0.1":
            self.skipTest("requires loopback CI postgres")
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(url, hostaddr="127.0.0.1", row_factory=dict_row) as db:
            self.check_query(PostgresConnection(db), self.path.parent / "postgres")

    def test_recovery_can_only_read(self):
        self.assertLess(INITIAL + 2 * RECOVERY, 1024 * 1024)
        gateway = mock.Mock()
        with self.assertRaises(Hold):
            Allocation(self.path, recovery=True)
        GuardedCopy(gateway, self.budget).append_table_rows("fixture", "test", [["r"]])
        for _ in range(2):
            slot = Allocation(self.path, recovery=True)
            with self.assertRaises(Hold):
                GuardedCopy(gateway, slot).append_table_rows("fixture", "test", [["r"]])
        with self.assertRaises(Hold):
            Allocation(self.path, recovery=True)
        with self.assertRaises(FileExistsError):
            Allocation(self.path, recovery=False)
        gateway.append_table_rows.assert_called_once()

    def test_fail_before_append(self):
        self.budget.remaining = MAX_RESULT - 1
        gateway = mock.Mock()
        with self.assertRaises(Hold):
            GuardedCopy(gateway, self.budget).append_table_rows("fixture", "test", [["r"]])
        gateway.append_table_rows.assert_not_called()
