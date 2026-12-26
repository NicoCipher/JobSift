"""Read-only monthly history projections over actual disposable delivery evidence."""
import hashlib
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from job_scout.domain.models import Job, JobMatch
from job_scout.history import HistoricalRecord
from job_scout.service.config import ServiceConfig
from job_scout.service.read_store import ReadStore
from job_scout.storage.sqlite import SQLiteRepository

try:
    from fastapi.testclient import TestClient

    from job_scout.service.app import create_app
except ImportError:
    TestClient = None
    create_app = None

CLIENT = "fixture-client"
ROOT = f"/api/v1/clients/{CLIENT}/history"
MONTH = {"from": "2027-01-01T00:00:00Z", "before": "2027-02-01T00:00:00Z"}


@unittest.skipUnless(TestClient is not None, "optional service dependencies unavailable")
class HistoryDateRangeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fixture.sqlite"
        self.repo = getattr(self, "native_repo", None) or SQLiteRepository(self.path)
        delivery_dates = (
            "2026-12-31T23:59:59.999999+00:00",  # exclude before lower boundary
            "2027-01-01T01:00:00+01:00",         # include exact lower boundary
            "2027-01-15T00:00:00+00:00",         # include group receipt without export row
            "2027-01-31T23:59:59.999999+00:00",  # include exact upper - 1 microsecond
            "2027-02-01T00:00:00+00:00",         # exclude exact upper boundary
        )
        captured = datetime(2026, 12, 1, tzinfo=UTC)
        for n, stamp in enumerate(delivery_dates):
            job = Job(id=f"fixture-job-{n}", source="greenhouse", source_job_id=str(n), source_board_id="fixture",
                      employer_id=f"fixture-{n}", title=f"Software Engineer {n}", company=f"Fixture {n}",
                      description_text=f"Synthetic distinct software role {n}",
                      job_url=f"https://example.invalid/jobs/{n}", canonical_url=f"https://example.invalid/jobs/{n}",
                      content_fingerprint=f"fixture-{n}", discovered_at=captured, last_seen_at=captured)
            self.repo.upsert_job(job)
            self.repo.save_match(JobMatch(job_id=job.id, client_id=CLIENT, decision="strong_match",
                                          evaluated_at=captured, matcher_version="fixture"))
            self.repo.mark_exported(job.id, CLIENT, "client-sheet://fixture-primary")
            with self.repo.connect() as c:
                c.execute("UPDATE exports SET exported_at=? WHERE job_id=?", (stamp, job.id))
                c.execute("UPDATE group_deliveries SET exported_at=? WHERE job_id=?", (stamp, job.id))
                if n == 2:
                    c.execute("DELETE FROM exports WHERE job_id=?", (job.id,))
        records = [HistoricalRecord(f"https://example.invalid/history/{n}", f"https://example.invalid/history/{n}",
                                   None, None, None, "Synthetic historical", "Fixture", "unknown", "History", n + 1)
                   for n in range(107)]
        self.repo.import_historical_records(client_id=CLIENT, workbook_sha256="a" * 64, records=records)
        with self.repo.connect() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM historical_job_links ORDER BY id")]
            # More older rows than the service's cap. Monthly date predicates
            # must run before projection, not filter already-rejected history.
            c.execute("UPDATE historical_job_links SET imported_at='2026-12-15T00:00:00+00:00'")
            for id in ids[85:106]:
                c.execute("UPDATE historical_job_links SET imported_at='2027-01-05T12:00:00+00:00' WHERE id=?", (id,))
            c.execute("UPDATE historical_job_links SET imported_at='2027-02-01T00:00:00+00:00' WHERE id=?", (ids[-1],))
        self.config = ServiceConfig(mode="development", trusted_development=True, operator_id="fixture",
            allowed_client_ids=(CLIENT,), database_path=self.path, max_projection_rows=80,
            clients=({"client_id": CLIENT, "display_name": "Fixture"},),
            destinations=({"client_id": CLIENT, "destination_id": "primary", "display_name": "Fixture sheet",
                           "domain_key": "client-sheet://fixture-primary"},),
            history=tuple([{"history_entry_id": f"import-{n}", "client_id": CLIENT, "historical_row_id": id}
                           for n, id in enumerate(ids)] +
                          [{"history_entry_id": f"delivery-{n}", "client_id": CLIENT,
                            "posting_id": f"fixture-job-{n}", "destination_id": "primary"}
                           for n in range(5)]))

    def client(self, config=None):
        return TestClient(create_app(config or self.config), base_url="http://127.0.0.1:8000")

    def test_month_filter_precedes_bounded_projection_and_preserves_receipts(self):
        before = hashlib.sha256(self.path.read_bytes()).hexdigest() if self.path.exists() else None
        api = self.client()
        self.assertEqual(api.get(ROOT).status_code, 409)
        counts = []
        original = ReadStore.bounded

        def bounded(store, c, sql, params=()):
            rows = original(store, c, sql, params)
            if "FROM historical_job_links" in sql or "FROM exports e JOIN jobs" in sql:
                counts.append(len(rows))
            return rows

        with patch.object(ReadStore, "bounded", bounded):
            response = api.get(ROOT, params={**MONTH, "event_type": "delivery_event", "destination_id": "primary"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(counts, [3])
        data = response.json()["data"]
        self.assertEqual({r["history_entry_id"] for r in data}, {"delivery-1", "delivery-2", "delivery-3"})
        self.assertTrue(all(r["event_type"] == "delivery_event" and r["destination_id"] == "primary" for r in data))
        if before is not None:
            self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)
        with self.repo.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM exports").fetchone()[0], 4)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0], 5)

    def test_snapshot_pagination_boundaries_and_date_alias(self):
        api = self.client()
        query = {"from": "2027-01-01T01:00:00+01:00", "before": MONTH["before"], "limit": "20"}
        first = api.get(ROOT, params=query)
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        cursor = body["page"]["next_cursor"]
        self.assertTrue(cursor)
        second = api.get(ROOT, params={"cursor": cursor, **MONTH})
        self.assertEqual(second.status_code, 200, second.text)
        first_ids = {r["history_entry_id"] for r in body["data"]}
        second_ids = {r["history_entry_id"] for r in second.json()["data"]}
        self.assertEqual((len(first_ids), len(second_ids)), (20, 4))
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(first_ids | second_ids, {f"import-{n}" for n in range(85, 106)} | {"delivery-1", "delivery-2", "delivery-3"})
        self.assertEqual(api.get(ROOT, params={"cursor": cursor, "from": "2027-01-02T00:00:00Z"}).status_code, 400)

    def test_invalid_or_unknown_ranges_fail_closed(self):
        api = self.client()
        for query in ({"from": "2027-01-01"}, {"before": "2027-02-01T00:00:00"},
                      {"from": "2027-02-30T00:00:00Z"}, {"from": "2027-01-01T00:00:00+01:99"},
                      {"from": "2027-01-01T24:00:00Z"}, {"from": "2027-01-01T23:59:60Z"},
                      {"from": MONTH["before"], "before": MONTH["from"]},
                      {"from": MONTH["from"], "before": MONTH["from"]}):
            with self.subTest(query=query):
                self.assertEqual(api.get(ROOT, params=query).status_code, 422)
        self.assertEqual(api.get(ROOT, params={"from": "2026-01-01T00:00:00Z", "before": "2028-01-01T00:00:00Z"}).status_code, 409)
        missing = self.config.model_copy(update={"history": tuple(h for h in self.config.history if h.history_entry_id != "delivery-1")})
        self.assertEqual(self.client(missing).get(ROOT, params=MONTH).status_code, 409)
        for malformed in ("not-a-timestamp", "2026-12-15T24:00:00+00:00", "2026-12-15T23:59:60+00:00",
                          "2026-12-15T00:00:00+01:99"):
            with self.subTest(malformed=malformed):
                with self.repo.connect() as c:
                    c.execute("UPDATE exports SET exported_at=? WHERE job_id='fixture-job-0'", (malformed,))
                self.assertEqual(self.client().get(ROOT, params=MONTH).status_code, 409)
        self.assertEqual(self.client().get("/api/v1/clients/foreign/history", params=MONTH).status_code, 404)


if __name__ == "__main__":
    unittest.main()
