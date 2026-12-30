"""Disposable regression for a verified destination rebind with unresolved append."""
import os
import socket
import tempfile
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.normalization.core import content_fingerprint
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


class FakeSheets:
    def __init__(self):
        self.worksheets = {"oldfixture": [["Role", "Company", "URL", "Batch"]],
                           "newfixture": [["Role", "Company", "URL", "Batch"]]}
        self.appends = []
        self.lose_reply = True

    def sheet_metadata(self, spreadsheet_id):
        return [{"sheet_id": 1 if spreadsheet_id == "oldfixture" else 2, "title": "Jobs"}]

    def read_rows(self, spreadsheet_id, tab):
        assert tab == "Jobs"
        return [row.copy() for row in self.worksheets[spreadsheet_id]]

    read_table_rows = read_rows

    def append_table_rows(self, spreadsheet_id, tab, rows):
        self.appends.append(spreadsheet_id)
        self.worksheets[spreadsheet_id].extend(row.copy() for row in rows)
        if self.lose_reply:
            self.lose_reply = False
            raise OSError("synthetic committed append; reply lost")

    append_rows = append_table_rows


def register(repository, sheets, spreadsheet):
    return ClientSheetDestinationStore(repository).register_google_sheet(
        client_id="fixture-client", destination_id="fixture-primary", display_name="Fixture",
        spreadsheet=spreadsheet, tab_name="Jobs", gateway=sheets,
        column_mapping={"Job Title": "Role", "Company Name": "Company", "Job Link": "URL", "Batch ID": "Batch"},
    )


def setup(repository, sheets, *, send=True):
    current = register(repository, sheets, "oldfixture")
    now = datetime.now(UTC)
    posting = Job(id="synthetic-posting", source="greenhouse", source_job_id="1",
        source_board_id="fixture", title="Backend Engineer", company="Fixture",
        employer_id="fixture", description_text="Build backend software.",
        job_url="https://example.invalid/jobs/1", canonical_url="https://example.invalid/jobs/1",
        posted_at=now, discovered_at=now, last_seen_at=now,
        content_fingerprint=content_fingerprint(title="Backend Engineer", description="Build backend software.",
                                                location=None, employment_type=None))
    repository.upsert_job(posting)
    repository.save_match(JobMatch(job_id=posting.id, client_id=current.client_id,
        decision="strong_match", evaluated_at=now, matcher_version="fixture"))
    request = DailyBatchRequest(client_id=current.client_id, destination=current.logical_uri,
        destination_id=current.destination_id, destination_config_sha256=current.config_sha256,
        idempotency_key="fixture-run", requested_quota=1, evidence_scope_id="fixture",
        evaluation_id="fixture", candidate_job_ids=(posting.id,),
        evidence_sha256=DailyBatchStore(repository).evidence_digest(current.client_id, (posting.id,)))
    batch = prepare_daily_batch(repository=repository, request=request)
    if not send:
        return current, batch, (None, None)
    lost = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=sheets)
    assert lost.status == "failed" and len(sheets.worksheets["oldfixture"]) == 2
    journal = DailyBatchStore(repository).export_journal(batch.batch_id)
    assert all(journal)
    return current, batch, journal


class UnresolvedRebindTest(unittest.TestCase):
    def setUp(self):
        self.stack = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.stack.cleanup)
        self.env = patch.dict(os.environ, {"TURSO_DATABASE_URL":"", "TURSO_AUTH_TOKEN":""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.dns = patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS disabled"))
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled"))
        self.dns.start()
        self.net.start()
        self.addCleanup(self.dns.stop)
        self.addCleanup(self.net.stop)
        self.repository = SQLiteRepository(Path(self.stack.name)/"fixture.sqlite")
        self.sheets = FakeSheets()

    def test_changed_verified_binding_must_hold_until_unknown_append_reconciles(self):
        old, batch, journal = setup(self.repository, self.sheets)
        with self.assertRaises(BatchConflict):
            register(self.repository, self.sheets, "newfixture")
        self.assertEqual(ClientSheetDestinationStore(self.repository).get(old.client_id, old.destination_id), old)
        self.assertEqual(DailyBatchStore(self.repository).export_journal(batch.batch_id), journal)
        recovered = finalize_daily_batch(repository=self.repository, batch_id=batch.batch_id, sheets_gateway=self.sheets)
        self.assertEqual(recovered.status, "delivered")
        self.assertEqual(self.sheets.appends, ["oldfixture"])

    def test_same_config_and_confirmed_rebind_allowed(self):
        old, batch, journal = setup(self.repository, self.sheets)
        unchanged = register(self.repository, self.sheets, "oldfixture")
        self.assertEqual(unchanged.config_sha256, old.config_sha256)
        self.assertEqual(DailyBatchStore(self.repository).export_journal(batch.batch_id), journal)
        recovered = finalize_daily_batch(repository=self.repository, batch_id=batch.batch_id, sheets_gateway=self.sheets)
        self.assertEqual(recovered.status, "delivered")
        new = register(self.repository, self.sheets, "newfixture")
        self.assertNotEqual(new.config_sha256, old.config_sha256)
        self.assertEqual(self.sheets.appends, ["oldfixture"])

    def test_rebind_can_precede_any_batches(self):
        old = register(self.repository, self.sheets, "oldfixture")
        new = register(self.repository, self.sheets, "newfixture")
        self.assertNotEqual(new.config_sha256, old.config_sha256)
        self.assertEqual(self.sheets.appends, [])

    def test_journal_wins_between_finalize_transactions_rebind_is_held(self):
        old, batch, _ = setup(self.repository, self.sheets, send=False)
        self.sheets.lose_reply = False
        original = self.repository.connect
        attempts = []
        @contextmanager
        def interleave():
            with original() as conn:
                yield conn
            if not attempts:
                with original() as conn:
                    row = conn.execute(
                        "SELECT status,export_after_sha256 FROM daily_batches WHERE batch_id=?",
                        (batch.batch_id,),
                    ).fetchone()
                if row["status"] != "delivered" and row["export_after_sha256"] is not None:
                    attempts.append("between")
                    with self.assertRaises(BatchConflict):
                        register(self.repository, self.sheets, "newfixture")
        with patch.object(self.repository, "connect", interleave):
            delivered = finalize_daily_batch(repository=self.repository, batch_id=batch.batch_id, sheets_gateway=self.sheets)
        self.assertEqual(attempts, ["between"])
        self.assertEqual(delivered.status, "delivered")
        self.assertEqual(self.sheets.appends, ["oldfixture"])
        self.assertEqual(ClientSheetDestinationStore(self.repository).get(old.client_id, old.destination_id), old)

    def test_rebind_wins_before_journal_lock_old_publisher_cannot_append(self):
        from job_scout.export.batch_sheets import ClientSheetPublisher

        old, batch, journal = setup(self.repository, self.sheets, send=False)
        original = ClientSheetPublisher.__init__
        def interleave(publisher, *args, **kwargs):
            original(publisher, *args, **kwargs)
            new = register(self.repository, self.sheets, "newfixture")
            self.assertNotEqual(new.config_sha256, old.config_sha256)
        with patch.object(ClientSheetPublisher, "__init__", interleave):
            held = finalize_daily_batch(repository=self.repository, batch_id=batch.batch_id, sheets_gateway=self.sheets)
        self.assertEqual(held.status, "failed")
        self.assertIn("changed after batch preparation", held.error)
        self.assertEqual(DailyBatchStore(self.repository).export_journal(batch.batch_id), journal)
        self.assertEqual(self.sheets.appends, [])


if __name__ == "__main__":
    unittest.main()
