"""Disposable exact legacy Sheet/adoption quota safety; no provider or database network."""
from __future__ import annotations

import json
import os
import socket
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from test_unresolved_destination_rebind import FakeSheets

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import (
    _POSTGRES_DELIVERED_ROWS_SQL,
    ClientDeliveryProfileStore,
    frozen_delivered_links,
)
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

US = "nicocipher"
EU = "europe_software_remote_v1"
LEGACY = "gsheet://oldfixture/Jobs"


class LegacyQuotaAliasTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"TURSO_DATABASE_URL": "", "TURSO_AUTH_TOKEN": ""}))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS denied")))
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("network denied")))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.repo = SQLiteRepository(Path(folder) / "fixture.sqlite")
        self.sheets = FakeSheets()
        self.now = datetime.now(UTC)

    def posting(self, number):
        url = f"https://job-boards.greenhouse.io/fixture/jobs/{number}"
        return Job(id=f"fixture-{number}", source="greenhouse", source_board_id="fixture",
                   source_job_id=str(number), employer_id=f"fixture-{number}", title="Backend Engineer",
                   company="Fixture", description_text="Build backend software", job_url=url,
                   canonical_url=url, apply_url=url, remote_status="remote",
                   eligible_countries={"United States", "Poland"}, posted_at=self.now - timedelta(hours=1),
                   discovered_at=self.now, last_seen_at=self.now, content_fingerprint=f"fixture-{number}")

    def prepare(self, client, destination, jobs, registration=None):
        for job in jobs:
            self.repo.upsert_job(job)
            self.repo.save_match(JobMatch(job_id=job.id, client_id=client, decision="strong_match",
                                         evaluated_at=self.now, matcher_version="fixture"))
        ids = tuple(job.id for job in jobs)
        store = DailyBatchStore(self.repo)
        request = DailyBatchRequest(client_id=client, destination=destination,
            destination_id=registration.destination_id if registration else None,
            destination_config_sha256=registration.config_sha256 if registration else None,
            idempotency_key=str(uuid4()), requested_quota=10, evidence_scope_id="fixture",
            evaluation_id="fixture", candidate_job_ids=ids, evidence_sha256=store.evidence_digest(client, ids))
        return prepare_daily_batch(repository=self.repo, request=request)

    def past_delivery(self, client, destination, job, time):
        batch = self.prepare(client, destination, [job])
        assert batch.selected_count == 1
        # Recreate an earlier confirmed legacy receipt without sending anything.
        with self.repo.connect() as connection:
            connection.execute("UPDATE daily_batches SET status='delivered',delivered_at=? WHERE batch_id=?",
                               (time.isoformat(), batch.batch_id))
        self.repo.mark_exported(job.id, client, destination)
        return batch

    def observe(self, client, destination, *jobs):
        self.repo.observe_destination_links(client_id=client, destination=destination,
            links=[str(job.canonical_url) for job in jobs])
        with self.repo.connect() as connection:
            for job in jobs:
                connection.execute(
                    "UPDATE destination_observed_links SET first_observed_at=? "
                    "WHERE client_id=? AND destination=? AND normalized_url=?",
                    (self.now.isoformat(), client, destination, str(job.canonical_url)),
                )

    def register(self, client, spreadsheet="oldfixture"):
        return ClientSheetDestinationStore(self.repo).register_google_sheet(
            client_id=client, destination_id="fixture-primary", display_name="Fixture",
            spreadsheet=spreadsheet, tab_name="Jobs", gateway=self.sheets,
            column_mapping={"Job Title": "Role", "Company Name": "Company", "Job Link": "URL", "Batch ID": "Batch"})

    def profile(self, destination):
        return ClientDeliveryProfileStore(self.repo).upsert(client_id=destination.client_id,
            destination_id=destination.destination_id, sourcing_plan_id="fixture", daily_quota=10,
            status="paused", delivery_mode="review", timezone="UTC")

    def mark_unknown(self, batch):
        with self.repo.connect() as connection:
            connection.execute("UPDATE daily_batches SET export_before_sha256=?,export_after_sha256=? WHERE batch_id=?",
                               ("a" * 64, "b" * 64, batch.batch_id))

    def ledger(self):
        with self.repo.connect() as connection:
            tables = ("group_deliveries", "exports", "destination_observed_links", "daily_batches")
            present = {row["name"] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            return tuple(tuple(tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY 1,2,3"))
                         if table in present else None for table in tables)

    def test_exact_paired_adoption_preserves_distinct_legacy_and_logical_daily_usage(self):
        jobs = [self.posting(n) for n in range(1, 9)]
        self.past_delivery(US, LEGACY, jobs[0], self.now)
        self.past_delivery(US, LEGACY, jobs[1], self.now - timedelta(days=1))
        self.observe(US, LEGACY, jobs[0], jobs[2], jobs[3])
        with self.repo.connect() as connection:
            connection.execute("UPDATE destination_observed_links SET first_observed_at=? WHERE client_id=? AND destination=? AND normalized_url=?",
                               ((self.now - timedelta(days=1)).isoformat(), US, LEGACY, str(jobs[3].canonical_url)))
        self.observe(EU, LEGACY, jobs[4])
        self.observe("unrelated", LEGACY, jobs[5])
        self.observe(US, "gsheet://otherfixture/Jobs", jobs[6])
        destination = self.register(US)
        profile = self.profile(destination)
        # Model a historical duplicate created by an earlier reconciliation:
        # prior-day legacy observation must win over today's alias duplicate.
        self.observe(US, destination.logical_uri, jobs[2], jobs[3], jobs[7])
        before = self.ledger()
        store = ClientDeliveryProfileStore(self.repo)
        # One confirmed old delivery, one old observed/newly seen link, one
        # logical observed link. Duplicate, old day, peer, other client and
        # other physical workbook do not increase current-day usage.
        assert store.delivered_today(profile, now=self.now) == 3
        assert store.remaining_today(profile, now=self.now) == 7
        assert self.ledger() == before
        assert not self.sheets.appends

    def test_registered_original_identity_retains_legacy_duplicate_suppression(self):
        jobs = [self.posting(n) for n in (1, 2, 3)]
        self.past_delivery(US, LEGACY, jobs[0], self.now)
        self.observe(US, LEGACY, jobs[1])
        destination = self.register(US)
        batch = self.prepare(US, destination.logical_uri, jobs, destination)
        assert batch.selected_count == 1
        assert batch.counts.previously_delivered_groups == 1
        assert batch.counts.historically_suppressed_groups == 1
        assert not self.sheets.appends

    def test_unpaired_profile_retains_ordinary_logical_only_count(self):
        client = "synthetic-unpaired"
        self.observe(client, LEGACY, self.posting(1))
        destination = self.register(client)
        profile = self.profile(destination)
        self.observe(client, destination.logical_uri, self.posting(2))
        assert ClientDeliveryProfileStore(self.repo).delivered_today(profile, now=self.now) == 1
        assert not self.sheets.appends

    def test_registration_and_existing_quota_hold_exact_unknown_legacy_journal(self):
        batch = self.prepare(US, LEGACY, [self.posting(1)])
        self.mark_unknown(batch)
        with self.assertRaisesRegex(BatchConflict, "unresolved legacy Sheet append"):
            self.register(US)
        assert ClientSheetDestinationStore(self.repo).list(US) == ()
        assert DailyBatchStore(self.repo).export_journal(batch.batch_id) == ("a" * 64, "b" * 64)
        # A different physical worksheet is not this alias, and peer history
        # remains separate for quota accounting.
        other = self.register(EU, "newfixture")
        assert ClientDeliveryProfileStore(self.repo).delivered_today(self.profile(other), now=self.now) == 0
        with self.repo.connect() as connection:
            connection.execute("UPDATE daily_batches SET export_before_sha256=NULL,export_after_sha256=NULL WHERE batch_id=?", (batch.batch_id,))
        destination = self.register(US)
        profile = self.profile(destination)
        self.mark_unknown(batch)
        with self.assertRaisesRegex(BatchConflict, "unresolved legacy Sheet append"):
            ClientDeliveryProfileStore(self.repo).remaining_today(profile, now=self.now)
        assert DailyBatchStore(self.repo).export_journal(batch.batch_id) == ("a" * 64, "b" * 64)
        assert not self.sheets.appends

    def test_reconciliation_preserves_old_observation_date_without_duplicate_record(self):
        old, new = self.posting(1), self.posting(2)
        self.observe(US, LEGACY, old)
        earlier = (self.now - timedelta(days=1)).isoformat()
        with self.repo.connect() as connection:
            connection.execute("UPDATE destination_observed_links SET first_observed_at=? WHERE client_id=? AND destination=?",
                               (earlier, US, LEGACY))
        destination = self.register(US)
        profile = self.profile(destination)
        self.sheets.worksheets["oldfixture"].extend([
            ["Backend Engineer", "Fixture", str(old.canonical_url), ""],
            ["Backend Engineer", "Fixture", str(new.canonical_url), ""],
        ])
        store = ClientDeliveryProfileStore(self.repo)
        assert store.reconcile_destination_sheet(profile, gateway=self.sheets) == {
            "observed_links": 2, "newly_recorded_links": 1}
        assert store.reconcile_destination_sheet(profile, gateway=self.sheets) == {
            "observed_links": 2, "newly_recorded_links": 0}
        with self.repo.connect() as connection:
            rows = connection.execute("SELECT destination,normalized_url,first_observed_at FROM destination_observed_links "
                                      "WHERE client_id=? ORDER BY normalized_url", (US,)).fetchall()
        assert len(rows) == 2
        assert tuple(rows[0]) == (LEGACY, str(old.canonical_url), earlier)
        assert rows[1]["destination"] == destination.logical_uri
        assert store.delivered_today(profile, now=datetime.now(UTC)) == 1
        assert not self.sheets.appends

    def test_reconciliation_rebind_after_read_cannot_observe_with_stale_alias(self):
        destination = self.register(US)
        profile = self.profile(destination)
        self.sheets.worksheets["oldfixture"].append(
            ["Backend Engineer", "Fixture", str(self.posting(1).canonical_url), ""])
        original = self.sheets.read_table_rows

        def rebind(spreadsheet, tab):
            rows = original(spreadsheet, tab)
            self.register(US, "newfixture")
            return rows

        self.sheets.read_table_rows = rebind
        before = self.ledger()
        with self.assertRaisesRegex(BatchConflict, "unchanged registered Sheet"):
            ClientDeliveryProfileStore(self.repo).reconcile_destination_sheet(profile, gateway=self.sheets)
        assert self.ledger() == before
        assert ClientSheetDestinationStore(self.repo).get(US, destination.destination_id).spreadsheet_id == "newfixture"
        assert not self.sheets.appends

    def test_paired_rebind_cannot_detach_exact_legacy_history(self):
        job = self.posting(1)
        self.past_delivery(US, LEGACY, job, self.now)
        destination = self.register(US)
        profile = self.profile(destination)
        store = ClientDeliveryProfileStore(self.repo)
        assert store.delivered_today(profile, now=self.now) == 1
        before = self.ledger()
        with self.assertRaisesRegex(BatchConflict, "exact legacy Sheet history"):
            self.register(US, "newfixture")
        assert self.ledger() == before
        assert store.delivered_today(profile, now=self.now) == 1
        assert self.register(US).spreadsheet_id == destination.spreadsheet_id
        assert not self.sheets.appends

    def test_unresolved_partial_legacy_journal_is_held(self):
        batch = self.prepare(US, LEGACY, [self.posting(1)])
        for before, after in (("a" * 64, None), (None, "b" * 64)):
            with self.subTest(before=bool(before), after=bool(after)):
                with self.repo.connect() as connection:
                    connection.execute("UPDATE daily_batches SET export_before_sha256=?,export_after_sha256=? WHERE batch_id=?",
                                       (before, after, batch.batch_id))
                with self.assertRaisesRegex(BatchConflict, "unresolved legacy Sheet append"):
                    self.register(US)
                assert DailyBatchStore(self.repo).export_journal(batch.batch_id) == (before, after)
        assert not self.sheets.appends

    def test_prior_confirmed_legacy_frozen_link_is_not_redated(self):
        old, fresh, nearby = self.posting(1), self.posting(2), self.posting(10)
        batch = self.past_delivery(US, LEGACY, old, self.now - timedelta(days=1))
        # Frozen source URL can include tracking and a trailing slash. Current
        # job data is not authoritative; only this exact frozen link is.
        with self.repo.connect() as connection:
            row = connection.execute("SELECT export_row_json FROM daily_batch_items WHERE batch_id=?",
                                     (batch.batch_id,)).fetchone()
            export = json.loads(row[0])
            export["Job Link"] = str(old.canonical_url) + "/?utm_source=fixture"
            connection.execute("UPDATE daily_batch_items SET export_row_json=? WHERE batch_id=?",
                               (json.dumps(export), batch.batch_id))
        destination = self.register(US)
        profile = self.profile(destination)
        self.sheets.worksheets["oldfixture"].extend([
            ["Backend Engineer", "Fixture", str(job.canonical_url), ""]
            for job in (old, fresh, nearby)
        ])
        store = ClientDeliveryProfileStore(self.repo)
        assert store.reconcile_destination_sheet(profile, gateway=self.sheets) == {
            "observed_links": 3, "newly_recorded_links": 2}
        assert store.delivered_today(profile, now=datetime.now(UTC)) == 2
        # Correct an already-existing misleading logical observation too.
        self.observe(US, destination.logical_uri, old)
        assert store.delivered_today(profile, now=self.now) == 2
        assert not self.sheets.appends

    def test_unrelated_registration_cannot_authorize_legacy_observation(self):
        destination = self.register(US)
        before = self.ledger()
        with self.assertRaises(BatchConflict):
            self.repo.observe_destination_links(client_id="unrelated", destination=destination.logical_uri,
                links=[str(self.posting(1).canonical_url)], legacy_registration=destination)
        assert self.ledger() == before

    def test_native_projection_binds_only_two_exact_destinations(self):
        seen = []

        class Connection:
            is_postgres = True

            def execute(self, sql, params=()):
                seen.append((sql, params))
                return SimpleNamespace(fetchall=lambda: [
                    {"export_row_json": json.dumps({"Job Link": "https://fixture.invalid/job?utm_source=fixture"})},
                    {"export_row_json": json.dumps({"Job Link": "https://fixture.invalid/job"})},
                ])

        end = self.now + timedelta(hours=1)
        result = frozen_delivered_links(Connection(), client_id=US, destination="client-sheet://fixture-primary",
                                        start=self.now, end=end, legacy_destination=LEGACY)
        assert result == {"https://fixture.invalid/job"}
        assert seen == [(_POSTGRES_DELIVERED_ROWS_SQL.replace("b.destination=?", "b.destination IN (?,?)"),
                         (US, "client-sheet://fixture-primary", LEGACY, self.now.isoformat(), end.isoformat()))]
