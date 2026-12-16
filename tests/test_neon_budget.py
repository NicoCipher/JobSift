"""Run only against a disposable local PostgreSQL test database."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from job_scout.neon_budget import PROJECT, SCHEMA, claim


@unittest.skipUnless(os.getenv("JOBSIFT_LOCAL_BUDGET_TEST_PORT"), "local Postgres only")
class BudgetRace(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.schema = "trial_" + uuid4().hex
        self.connect = lambda: psycopg.connect(
            host="127.0.0.1", port=int(os.environ["JOBSIFT_LOCAL_BUDGET_TEST_PORT"]),
            user="test", dbname="postgres", autocommit=True,
            options="-c search_path=" + self.schema)
        self.db = self.enterContext(self.connect())
        self.db.execute("CREATE SCHEMA " + self.schema)
        self.addCleanup(self.db.execute, "DROP SCHEMA " + self.schema + " CASCADE")
        self.db.execute(SCHEMA)
        self.db.execute("""
            INSERT INTO jobsift_neon_budget VALUES
            (%s, now()-interval '1 day', now()+interval '1 day', now(),
             3925697989, 70302011, 4000000, 4000000, 0, '{}')
        """, (PROJECT,))

    def race(self, names):
        barrier = Barrier(2, timeout=5)

        def start(name):
            with self.connect() as conn:
                barrier.wait()
                return claim(conn, name, "100:1")

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(start, names))

    def test_last_four_mb(self):
        for _ in range(30):
            self.db.execute("UPDATE jobsift_neon_budget SET claims='{}', reserved_bytes=0")
            wins = self.race(["delivery", "discovery"])
            self.assertEqual(sum(wins), 1)
            self.assertEqual(self.db.execute(
                "SELECT reserved_bytes FROM jobsift_neon_budget").fetchone(), (4000000,))
            self.assertFalse(claim(self.db, "delivery", "101:1"))

    def test_room_for_both(self):
        self.db.execute("UPDATE jobsift_neon_budget SET other_bytes=66302011")
        self.assertEqual(sum(self.race(["delivery", "discovery"])), 2)
        self.assertEqual(self.db.execute(
            "SELECT reserved_bytes FROM jobsift_neon_budget").fetchone(), (8000000,))

    def test_duplicate_attempt(self):
        self.db.execute("UPDATE jobsift_neon_budget SET other_bytes=1")
        self.assertEqual(sum(self.race(["delivery", "delivery"])), 1)

    def test_skip(self):
        for change in ("used_bytes=used_bytes+1", "other_bytes=NULL",
                       "discovery_bytes=NULL", "measured_at=now()-interval '61 seconds'",
                       "period_end=now()+interval '20 minutes'"):
            self.db.execute("UPDATE jobsift_neon_budget SET " + change)
            self.assertFalse(claim(self.db, "discovery", "102:1"))
            self.db.execute("""UPDATE jobsift_neon_budget SET used_bytes=3925697989,
                other_bytes=70302011, discovery_bytes=4000000, measured_at=now(),
                period_end=now()+interval '1 day'""")


class WorkflowBudget(unittest.TestCase):
    def test_shared_check_precedes_work(self):
        from pathlib import Path
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        for file, operation, command in [
            ("targeted-us.yml", "delivery", "from job_scout.targeted_delivery import run_locked"),
            ("live-source-discovery.yml", "discovery", "python -m job_scout.source_discovery run"),
        ]:
            text = (workflows / file).read_text()
            gate = text.index("python -m job_scout.neon_budget " + operation)
            start = text.index(command)
            self.assertLess(gate, start)
            self.assertIn("if: steps.budget.outputs.allowed == 'true'", text[gate:start])
