"""Optional date projection: real local delivery journal, fake Sheet only."""
from __future__ import annotations

import json
import socket
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch
from zoneinfo import ZoneInfo

from job_scout.delivery_destinations import (
    DELIVERY_FIELDS,
    DELIVERY_FIELDS_V2,
    ClientSheetDestinationStore,
)
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.export.batch_sheets import ClientSheetPublisher, GoogleSheetsGateway
from job_scout.normalization.core import content_fingerprint
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

CLIENT = "synthetic-date-client"


class FakeSheet:
    def __init__(self, v2):
        self.header = list(DELIVERY_FIELDS_V2 if v2 else DELIVERY_FIELDS)
        self.values = [self.header.copy()]
        self.appends = 0
        self.reads = 0
        self.projections = 0
        self.lose_append = False
        self.lose_projection = False
        self.projected = []

    def sheet_metadata(self, file):
        assert file == "synthetic-sheet"
        return [{"sheet_id": 321, "title": "Jobs"}]

    def read_rows(self, file, tab):
        assert (file, tab) == ("synthetic-sheet", "Jobs")
        self.reads += 1
        return [row[:9] for row in self.values]

    def read_table_rows(self, file, tab):
        assert (file, tab) == ("synthetic-sheet", "Jobs")
        self.reads += 1
        return [row.copy() for row in self.values]

    def append_table_rows(self, file, tab, rows):
        assert (file, tab) == ("synthetic-sheet", "Jobs")
        self.appends += 1
        self.values.extend(row.copy() for row in rows)
        if self.lose_append:
            self.lose_append = False
            raise OSError("synthetic append acknowledgement lost")

    def replace_delivery_dates(self, file, sheet_id, index, markers, date):
        assert (file, sheet_id, index) == ("synthetic-sheet", 321, 9)
        self.projections += 1
        self.projected.append((markers, date))
        changed = 0
        for row in self.values[1:]:
            if row[index] in markers:
                row[index] = date
                changed += 1
        if self.lose_projection:
            raise OSError("synthetic cosmetic acknowledgement lost")
        return changed == len(markers)


class DateProjectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = SQLiteRepository(Path(tmp.name) / "fixture.db")
        self.addCleanup(patch.stopall)
        patch.object(socket.socket, "connect", side_effect=AssertionError("no network")).start()
        patch("socket.getaddrinfo", side_effect=AssertionError("no DNS")).start()

    def prepare(self, sheet, identifier="1"):
        store = ClientSheetDestinationStore(self.repo)
        try:
            destination = store.get(CLIENT, "primary")
        except ValueError:
            destination = store.register_google_sheet(
                client_id=CLIENT, destination_id="primary", display_name="Synthetic Sheet",
                spreadsheet="synthetic-sheet", tab_name="Jobs",
                column_mapping={name: name for name in sheet.header}, gateway=sheet,
            )
        now = datetime.now(UTC)
        description = "Build backend services."
        posting = Job(
            id=f"fixture-{identifier}", source="lever", source_job_id=identifier, source_board_id="fixture",
            title="Backend Engineer", company="Fixture", employer_id="fixture",
            description_text=description, job_url=f"https://jobs.lever.co/fixture/{identifier}",
            canonical_url=f"https://jobs.lever.co/fixture/{identifier}",
            posted_at=now, discovered_at=now, last_seen_at=now,
            content_fingerprint=content_fingerprint(title="Backend Engineer", description=description,
                                                    location=None, employment_type=None),
        )
        self.repo.upsert_job(posting)
        self.repo.save_match(JobMatch(job_id=posting.id, client_id=CLIENT, decision="strong_match",
                                      evaluated_at=now, matcher_version="test"))
        request = DailyBatchRequest(
            client_id=CLIENT, destination=destination.logical_uri, destination_id=destination.destination_id,
            destination_config_sha256=destination.config_sha256, idempotency_key=f"batch-{identifier}",
            requested_quota=1, evidence_scope_id="scope", evaluation_id="eval",
            candidate_job_ids=(posting.id,), evidence_sha256=DailyBatchStore(self.repo).evidence_digest(
                CLIENT, (posting.id,)
            ),
        )
        return prepare_daily_batch(repository=self.repo, request=request)

    def finalize(self, sheet, batch):
        return finalize_daily_batch(repository=self.repo, batch_id=batch.batch_id, sheets_gateway=sheet)

    def test_v1_untouched_and_no_extra_call(self):
        sheet = FakeSheet(False)
        batch = self.prepare(sheet)
        committed = self.finalize(sheet, batch)
        self.assertEqual(committed.status, "delivered")
        self.assertEqual(sheet.values[0], list(DELIVERY_FIELDS))
        self.assertEqual(len(sheet.values[1]), 9)
        self.assertEqual(sheet.projections, 0)

    def test_v2_committed_date_and_later_batch_no_digest_conflict(self):
        sheet = FakeSheet(True)
        batch = self.prepare(sheet)
        committed = self.finalize(sheet, batch)
        self.assertEqual(committed.status, "delivered")
        self.assertEqual(sheet.appends, 1)
        self.assertEqual(sheet.projections, 1)
        self.assertEqual(sheet.values[1][9], committed.delivered_at.astimezone(
            ZoneInfo("Africa/Lagos")
        ).date().isoformat())
        self.assertEqual(self.finalize(sheet, batch).status, "delivered")
        self.assertEqual((sheet.appends, sheet.projections), (1, 1))
        batch2 = self.prepare(sheet, "2")
        self.assertEqual(self.finalize(sheet, batch2).status, "delivered")
        self.assertEqual((sheet.appends, sheet.projections), (2, 2))
        self.assertEqual(len(sheet.values), 3)
        self.assertNotEqual(sheet.projected[0][0], sheet.projected[1][0])

    def test_concurrent_pre_read_only_actual_committer_projects(self):
        sheet = FakeSheet(True)
        batch = self.prepare(sheet)
        original = DailyBatchStore.finalize
        interleaved = False

        def interleave(store, *args, **kwargs):
            nonlocal interleaved
            if not interleaved:
                # Outer invocation already loaded prepared state. A second
                # worker now completes the existing writer and receipt first.
                interleaved = True
                self.assertEqual(self.finalize(sheet, batch).status, "delivered")
            return original(store, *args, **kwargs)

        with patch.object(DailyBatchStore, "finalize", interleave):
            self.assertEqual(self.finalize(sheet, batch).status, "delivered")
        self.assertEqual((sheet.appends, sheet.projections), (1, 1))
        self.assertEqual(DailyBatchStore(self.repo).get(batch.batch_id).status, "delivered")

    def test_lost_database_commit_ack_never_projects_or_reappends(self):
        sheet = FakeSheet(True)
        batch = self.prepare(sheet)
        original = self.repo.connect
        lost = False

        @contextmanager
        def commit_ack_lost():
            nonlocal lost
            updated = False

            def trace(statement):
                nonlocal updated
                if "UPDATE daily_batches SET status='delivered'" in statement:
                    updated = True

            with original() as connection:
                connection.set_trace_callback(trace)
                yield connection
            if updated and not lost:
                lost = True
                raise OSError("synthetic database commit acknowledgement lost")

        with patch.object(self.repo, "connect", commit_ack_lost):
            self.finalize(sheet, batch)
        self.assertTrue(lost)
        self.assertEqual(DailyBatchStore(self.repo).get(batch.batch_id).status, "delivered")
        self.assertEqual((sheet.appends, sheet.projections), (1, 0))
        self.assertEqual(self.finalize(sheet, batch).status, "delivered")
        self.assertEqual((sheet.appends, sheet.projections), (1, 0))
        self.assertTrue(sheet.values[1][9].startswith("Pending:"))

    def test_midnight_uses_confirmed_lagos_date_not_prepared_date(self):
        sheet = FakeSheet(True)
        batch = self.prepare(sheet)
        destination = ClientSheetDestinationStore(self.repo).get(CLIENT, "primary")
        publisher = ClientSheetPublisher(batch, sheet, destination)
        markers = publisher._date_markers()
        sheet.values.append([""] * 9 + [markers[0]])
        delivered = batch.model_copy(update={
            "status": "delivered",
            "delivered_at": datetime(2026, 12, 26, 23, 30, tzinfo=UTC),
        })
        self.assertTrue(publisher.project_confirmed_dates(delivered))
        self.assertEqual(sheet.values[1][9], "2026-12-27")

    def test_lost_append_recovery_and_lost_projection_never_repeat(self):
        sheet = FakeSheet(True)
        batch = self.prepare(sheet)
        sheet.lose_append = True
        first = self.finalize(sheet, batch)
        self.assertEqual(first.status, "failed")
        self.assertEqual(sheet.projections, 0)
        self.assertTrue(sheet.values[1][9].startswith("Pending:"))
        sheet.lose_projection = True
        recovered = self.finalize(sheet, batch)
        self.assertEqual(recovered.status, "delivered")
        self.assertEqual((sheet.appends, sheet.projections), (1, 1))
        self.assertFalse(sheet.values[1][9].startswith("Pending:"))
        self.assertEqual(self.finalize(sheet, batch).status, "delivered")
        self.assertEqual((sheet.appends, sheet.projections), (1, 1))


class GatewayProjectionTests(unittest.TestCase):
    def test_exact_one_literal_call_and_strict_receipt(self):
        gateway = GoogleSheetsGateway.__new__(GoogleSheetsGateway)
        gateway.session = SimpleNamespace(credentials=SimpleNamespace(token="synthetic", valid=True))
        markers = ("Pending:" + "a" * 64, "Pending:" + "b" * 64)
        receipts = [{"findReplace": {"valuesChanged": 1, "rowsChanged": 1, "occurrencesChanged": 1,
                                     "sheetsChanged": 1}} for _ in markers]

        class Response:
            status_code = 200
            headers: ClassVar[dict[str, str]] = {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def iter_content(self, chunk_size):
                yield json.dumps({"spreadsheetId": "fixture", "replies": receipts}).encode()

        class Session:
            calls: ClassVar[list[tuple[str, dict]]] = []

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                assert not self.trust_env
                return Response()

        with patch.dict(sys.modules, {"requests": SimpleNamespace(Session=Session)}):
            self.assertTrue(gateway.replace_delivery_dates("fixture", 42, 9, markers, "2026-12-27"))
        self.assertEqual(len(Session.calls), 1)
        url, kwargs = Session.calls[0]
        self.assertEqual(url, "https://sheets.googleapis.com/v4/spreadsheets/fixture:batchUpdate")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["json"], {"requests": [
            {"findReplace": {"find": marker, "replacement": "2026-12-27", "matchCase": True,
                             "matchEntireCell": True, "searchByRegex": False, "includeFormulas": False,
                             "range": {"sheetId": 42, "startRowIndex": 1, "startColumnIndex": 9,
                                       "endColumnIndex": 10}}}
            for marker in markers
        ]})
        receipts[0]["findReplace"]["formulasChanged"] = 1
        with patch.dict(sys.modules, {"requests": SimpleNamespace(Session=Session)}):
            self.assertFalse(gateway.replace_delivery_dates("fixture", 42, 9, markers, "2026-12-27"))
        self.assertEqual(len(Session.calls), 2)
        receipts[0]["findReplace"].update(formulasChanged=0, valuesChanged=2, rowsChanged=2, occurrencesChanged=2)
        with patch.dict(sys.modules, {"requests": SimpleNamespace(Session=Session)}):
            self.assertFalse(gateway.replace_delivery_dates("fixture", 42, 9, markers, "2026-12-27"))
            self.assertFalse(gateway.replace_delivery_dates("fixture", 42, 8, markers, "2026-12-27"))
            gateway.session.credentials.valid = False
            self.assertFalse(gateway.replace_delivery_dates("fixture", 42, 9, markers, "2026-12-27"))
        self.assertEqual(len(Session.calls), 3)
