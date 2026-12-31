from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import (
    _DELIVERED_ROWS_SQL,
    _POSTGRES_DELIVERED_ROWS_SQL,
    ClientDeliveryProfileStore,
    delivery_profile_control_id,
)
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job, JobMatch, SearchBrief
from job_scout.normalization.core import canonicalize_url, content_fingerprint
from job_scout.operator_clients import OperatorClientStore
from job_scout.operator_snapshot import (
    _day_window,
    main,
    snapshot,
)
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.review_snapshot import review_snapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


class FakeSheet:
    def sheet_metadata(self, spreadsheet_id):
        return [{"sheet_id": 7, "title": "Sheet1"}]

    def read_rows(self, spreadsheet_id, tab):
        return [["JOB TITLE", "COMPANY NAME", "LINKS", "DESCRIPTION"]]


def test_snapshot_keeps_prepared_batch_when_profile_is_paused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(
        "JOBSIFT_CONTROL_REQUEST_ID",
        "01234567-89ab-4cde-8fab-0123456789ab",
    )
    monkeypatch.setenv(
        "JOBSIFT_PROVISIONING_KEY",
        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    )
    repo = SQLiteRepository(tmp_path / "jobs.db")
    destination = ClientSheetDestinationStore(repo).register_google_sheet(
        client_id="client-a",
        destination_id="jobs",
        display_name="Acme Jobs",
        spreadsheet="sheet123",
        tab_name="Sheet1",
        column_mapping={
            "Job Title": "JOB TITLE",
            "Company Name": "COMPANY NAME",
            "Job Link": "LINKS",
            "Job Description": "DESCRIPTION",
        },
        gateway=FakeSheet(),
    )
    profiles = ClientDeliveryProfileStore(repo)
    profiles.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=100,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    OperatorClientStore(repo).upsert(
        client_id="client-a",
        display_name="Acme",
        destination_id="jobs",
        destination_name="Acme Jobs",
        sourcing_plan_id="remote-software-v1",
        brief=SearchBrief(client_id="client-a", target_roles=["Software Engineer"]),
    )

    now = datetime(2026, 10, 6, 18, 0, tzinfo=UTC)
    job = Job(
        id="job-1",
        source="greenhouse",
        source_job_id="job-1",
        source_board_id="acme",
        title="Software Engineer",
        company="Acme",
        employer_id="acme",
        description_text="Build software.",
        job_url="https://example.com/job-1",
        apply_url="https://example.com/job-1/apply",
        canonical_url="https://example.com/job-1",
        posted_at=now,
        discovered_at=now,
        last_seen_at=now,
        content_fingerprint=content_fingerprint(
            title="Software Engineer",
            description="Build software.",
            location=None,
            employment_type=None,
        ),
    )
    repo.upsert_job(job)
    repo.save_match(
        JobMatch(
            job_id=job.id,
            client_id="client-a",
            decision="strong_match",
            matched_reasons=["role title matched", "remote policy satisfied"],
            evaluated_at=now,
            matcher_version="test",
        )
    )
    batches = DailyBatchStore(repo)
    prepared = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id="client-a",
            destination=destination.logical_uri,
            destination_id=destination.destination_id,
            destination_config_sha256=destination.config_sha256,
            idempotency_key="operator-snapshot",
            requested_quota=1,
            evidence_scope_id="operator-snapshot",
            evaluation_id="operator-snapshot",
            candidate_job_ids=(job.id,),
            evidence_sha256=batches.evidence_digest("client-a", (job.id,)),
        ),
    )
    profiles.set_status("client-a", "jobs", "paused")

    state = snapshot(repo)
    assert state["schema_version"] == "operator-state-v1"
    assert state["control_request_id"] == "01234567-89ab-4cde-8fab-0123456789ab"
    assert state["truncated"] is False
    row = state["profiles"][0]
    assert row["profile_status"] == "paused"
    assert row["operator_managed"] is True
    assert row["sheet_ciphertext"].startswith("v1.")
    serialized_state = json.dumps(state)
    assert "sheet123" not in serialized_state
    assert "gid=7" not in serialized_state
    assert "sheet_url" not in serialized_state
    assert row["pending_batch"]["batch_id"] == prepared.batch_id
    assert row["pending_batch"]["selected_count"] == 1
    assert row["pending_batch"]["counts"]["selected_groups"] == 1
    assert "preview" not in row["pending_batch"]
    version, iv, body, tag = row["pending_batch"]["preview_ciphertext"].split(".")
    assert version == "v1"

    def decode(value):
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

    context = f"jobsift-operator-preview-v1:{row['profile_id']}:{prepared.batch_id}".encode()
    decrypted = AESGCM(bytes(32)).decrypt(decode(iv), decode(body) + decode(tag), context)
    assert json.loads(decrypted) == [
        {
            "ordinal": 1,
            "title": "Software Engineer",
            "company": "Acme",
            "link": "https://example.com/job-1/apply",
            "platform": "Greenhouse",
        }
    ]
    assert row["pending_batch"]["preview_truncated"] is False
    assert row["pending_batch"]["recovery_required"] is False

    with repo.connect() as connection:
        connection.execute(
            "UPDATE daily_batches SET status='failed',export_before_sha256=?,"
            "export_after_sha256=?,error=? WHERE batch_id=?",
            ("a" * 64, "b" * 64, "Google Sheets append outcome uncertain", prepared.batch_id),
        )

    recovery = snapshot(repo)["profiles"][0]["pending_batch"]
    assert recovery["batch_id"] == prepared.batch_id
    assert recovery["status"] == "failed"
    assert recovery["recovery_required"] is True
    assert "error" not in recovery

    monkeypatch.setattr("job_scout.operator_snapshot.create_repository", lambda _: repo)
    main()
    log = capsys.readouterr().out
    assert "https://example.com/job-1/apply" not in log
    assert "Software Engineer" not in log
    assert "Google Sheets append outcome uncertain" not in log
    log_batch = json.loads(log.removeprefix("JOBSIFT_OPERATOR_STATE="))["profiles"][0]["pending_batch"]
    assert log_batch["selected_count"] == 1 and log_batch["recovery_required"] is True
    assert log_batch["preview_ciphertext"].startswith("v1.")

    # Status and recovery remain available if there is no encryption key.
    monkeypatch.delenv("JOBSIFT_PROVISIONING_KEY")
    main()
    log = capsys.readouterr().out
    assert "https://example.com/job-1/apply" not in log
    no_key = json.loads(log.removeprefix("JOBSIFT_OPERATOR_STATE="))["profiles"][0]["pending_batch"]
    assert no_key["preview_ciphertext"] is None
    assert no_key["selected_count"] == 1 and no_key["recovery_required"] is True


def test_review_snapshot_exposes_only_current_frozen_evidence(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    destination = ClientSheetDestinationStore(repo).register_google_sheet(
        client_id="client-a",
        destination_id="jobs",
        display_name="Acme Jobs",
        spreadsheet="sheet123",
        tab_name="Sheet1",
        column_mapping={
            "Job Title": "JOB TITLE",
            "Company Name": "COMPANY NAME",
            "Job Link": "LINKS",
            "Job Description": "DESCRIPTION",
        },
        gateway=FakeSheet(),
    )
    profile = ClientDeliveryProfileStore(repo).upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=10,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )
    now = datetime.now(UTC)
    job = Job(
        id="review-job",
        source="greenhouse",
        source_job_id="review-job",
        source_board_id="acme",
        title="Software Engineer",
        company="Acme",
        description_text="Build remote software.",
        job_url="https://example.com/review-job",
        apply_url="https://example.com/review-job/apply",
        canonical_url="https://example.com/review-job",
        location_text="Remote - United States",
        country="US",
        remote_status="remote",
        posted_at=now,
        discovered_at=now,
        last_seen_at=now,
        content_fingerprint=content_fingerprint(
            title="Software Engineer",
            description="Build remote software.",
            location="Remote - United States",
            employment_type=None,
        ),
    )
    repo.upsert_job(job)
    repo.save_match(
        JobMatch(
            job_id=job.id,
            client_id="client-a",
            decision="strong_match",
            matched_reasons=["role title matched", "remote policy satisfied"],
            evaluated_at=now,
            matcher_version="test",
        )
    )
    batches = DailyBatchStore(repo)
    prepared = prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id="client-a",
            destination=destination.logical_uri,
            destination_id=destination.destination_id,
            destination_config_sha256=destination.config_sha256,
            idempotency_key="review-snapshot",
            requested_quota=1,
            max_posting_age_hours=24,
            unknown_posting_age_policy="reject",
            freshness_evaluated_at=now,
            evidence_scope_id="review-snapshot",
            evaluation_id="review-snapshot",
            candidate_job_ids=(job.id,),
            evidence_sha256=batches.evidence_digest("client-a", (job.id,)),
        ),
    )
    profile_id = delivery_profile_control_id(profile.client_id, profile.destination_id)

    review = review_snapshot(repo, profile_id=profile_id, batch_id=prepared.batch_id)
    assert review["safe_to_release"] is True
    assert review["generation_id"] == prepared.generation_id
    assert review["items"][0]["evidence_verified"] is True
    assert review["items"][0]["release_ready"] is True
    assert review["items"][0]["remote_status"] == "remote"
    assert review["items"][0]["location"] == "Remote - United States"
    assert review["items"][0]["matched_reasons"] == [
        "role title matched",
        "remote policy satisfied",
    ]

    repo.save_match(
        JobMatch(
            job_id=job.id,
            client_id="client-a",
            decision="reject",
            rejection_reasons=["criteria changed"],
            evaluated_at=datetime.now(UTC),
            matcher_version="test-2",
        )
    )
    changed = review_snapshot(repo, profile_id=profile_id, batch_id=prepared.batch_id)
    assert changed["safe_to_release"] is False
    assert changed["items"][0]["evidence_verified"] is False
    assert changed["items"][0]["matched_reasons"] == []
    assert any(
        "evidence changed" in warning.casefold()
        for warning in changed["items"][0]["warnings"]
    )



def exercise_delivered_today_projection(repo):
    """Use actual frozen batch writes, then model previously confirmed delivery.

    No real Sheet/database: the status timestamps below are deliberate historical
    fixtures, not a claim of a publication test. The actual operator snapshot reads
    these rows in its normal read transaction.
    """
    from test_daily_batch import posting, seed

    profiles = ClientDeliveryProfileStore(repo)
    now = datetime.now(UTC)

    def register(client, destination_id):
        destination = ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=client, destination_id=destination_id,
            display_name=destination_id, spreadsheet=f"fixture-{client}-{destination_id}",
            tab_name="Sheet1", column_mapping={
                "Job Title": "JOB TITLE", "Company Name": "COMPANY NAME",
                "Job Link": "LINKS", "Job Description": "DESCRIPTION",
            }, gateway=FakeSheet(),
        )
        profile = profiles.upsert(
            client_id=client, destination_id=destination_id,
            sourcing_plan_id="remote-software-v1", daily_quota=500,
            status="active", delivery_mode="review", timezone="Africa/Lagos",
        )
        return destination, profile

    destination, profile = register("projection-main", "jobs")
    peer_destination, peer_profile = register("projection-peer", "jobs-peer")
    other_destination, other_profile = register("projection-main", "other-jobs")
    start, end = _day_window(profile, now)

    def freeze(client, dest, key, count, delivered_at):
        jobs = [posting(
            f"{key}-{i}",
            description_text=(f"Role {key}-{i} — diverse synthetic text. " * 128),
            company=f"Employer {key}-{i}", employer_id=f"emp-{key}-{i}",
            canonical_url=f"https://fixture.invalid/{key}/{i}?utm_source=fixture",
            job_url=f"https://fixture.invalid/{key}/{i}?utm_source=fixture",
            posted_at=now, discovered_at=now, last_seen_at=now,
        ) for i in range(count)]
        seed(repo, jobs, client=client)
        ids = tuple(job.id for job in jobs)
        result = prepare_daily_batch(repository=repo, request=DailyBatchRequest(
            client_id=client, destination=dest.logical_uri,
            destination_id=dest.destination_id, destination_config_sha256=dest.config_sha256,
            idempotency_key=key, requested_quota=count, evidence_scope_id=key,
            evaluation_id=key, candidate_job_ids=ids,
            evidence_sha256=DailyBatchStore(repo).evidence_digest(client, ids),
        ))
        assert result.selected_count == count
        if delivered_at is not None:
            with repo.connect() as c:
                c.execute("UPDATE daily_batches SET status='delivered',delivered_at=? WHERE batch_id=?",
                          (delivered_at.isoformat(), result.batch_id))
        return result

    main_batch = freeze("projection-main", destination, "main-today", 180, start)
    freeze("projection-main", destination, "yesterday", 2, start - timedelta(microseconds=1))
    freeze("projection-main", destination, "tomorrow", 1, end)
    freeze("projection-main", destination, "pending", 1, None)
    freeze("projection-peer", peer_destination, "peer-today", 1, start)
    freeze("projection-main", other_destination, "other-today", 1, start)

    params = (profile.client_id, destination.logical_uri, start.isoformat(), end.isoformat())
    with repo.connect() as c:
        existing = c.execute("SELECT ordinal,export_row_json FROM daily_batch_items "
                             "WHERE batch_id=? ORDER BY ordinal LIMIT 3", (main_batch.batch_id,)).fetchall()
        legacy_nul = json.loads(existing[0]["export_row_json"])
        legacy_nul["Job Description"] += chr(0)
        legacy_missing = json.loads(existing[1]["export_row_json"])
        # Preserve unusual legacy missing-field count behavior exactly.
        del legacy_missing["Job Link"]
        legacy_null = json.loads(existing[2]["export_row_json"])
        legacy_null["Job Link"] = None
        fallback_rows = [json.dumps(v, ensure_ascii=False) for v in (legacy_nul, legacy_missing, legacy_null)]
        for item, encoded in zip(existing, fallback_rows):
            c.execute("UPDATE daily_batch_items SET export_row_json=? WHERE batch_id=? AND ordinal=?",
                      (encoded, main_batch.batch_id, item["ordinal"]))
        canonical = canonicalize_url(legacy_nul["Job Link"])
        # A same-link observed receipt does not increase count; one new observed
        # link does, alongside the exact destination's frozen delivered history.
        for url, observed_at in ((canonical, start), ("https://fixture.invalid/manual", start),
                                 ("https://fixture.invalid/old-manual", start - timedelta(microseconds=1))):
            c.execute("INSERT INTO destination_observed_links "
                      "(client_id,destination,normalized_url,first_observed_at) VALUES (?,?,?,?)",
                      (profile.client_id, destination.logical_uri, url, observed_at.isoformat()))
        baseline = [r[0] for r in c.execute(_DELIVERED_ROWS_SQL, params).fetchall()]
        assert len(baseline) == 180
        is_postgres = getattr(c, "is_postgres", False)
        if is_postgres:
            projected = [r[0] for r in c.execute(_POSTGRES_DELIVERED_ROWS_SQL, params).fetchall()]
            assert len(projected) == len(baseline)
            assert sorted(str(json.loads(r).get("Job Link", "")) for r in projected) == sorted(
                str(json.loads(r).get("Job Link", "")) for r in baseline)
            assert all(raw in projected for raw in fallback_rows)
            raw_bytes = sum(len(r.encode("utf-8")) for r in baseline)
            projected_bytes = sum(len(r.encode("utf-8")) for r in projected)
            print(f"Operator delivered count PostgreSQL result payloads: {raw_bytes:,} to {projected_bytes:,} B")
            assert projected_bytes < raw_bytes / 10
        else:
            # Explicitly a local shape comparison, not a PostgreSQL execution or
            # Neon transfer estimate. Native CI measures the actual projection.
            projected = [r if r in fallback_rows else json.dumps({"Job Link": json.loads(r)["Job Link"]})
                         for r in baseline]
            raw_bytes = sum(len(r.encode("utf-8")) for r in baseline)
            projected_bytes = sum(len(r.encode("utf-8")) for r in projected)
            print(f"Operator snapshot fixture logical payload shape: {raw_bytes:,} to {projected_bytes:,} B")
            assert projected_bytes < raw_bytes / 10

    # Exercise the actual registered profile quota reader five times, like
    # repeated checks of a warm preparation/release scope. Trace exactly the
    # shared read and actual returned bytes; no caching or quota decision change.
    connect = repo.connect
    query = _POSTGRES_DELIVERED_ROWS_SQL if is_postgres else _DELIVERED_ROWS_SQL
    seen_bytes = []

    class TracedConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        def execute(self, sql, *args):
            cursor = self.wrapped.execute(sql, *args)
            if sql != query:
                return cursor
            rows = cursor.fetchall()
            seen_bytes.append(sum(len(r[0].encode("utf-8")) for r in rows))
            return SimpleNamespace(fetchall=lambda: rows)

    @contextmanager
    def traced_connect():
        with connect() as c:
            yield TracedConnection(c)

    with patch.object(repo, "connect", traced_connect):
        assert [profiles.remaining_today(profile, now=now) for _ in range(5)] == [320] * 5
    assert seen_bytes == [projected_bytes if is_postgres else raw_bytes] * 5
    print(f"Five warm quota reads logical payloads: {raw_bytes * 5:,} -> {projected_bytes * 5:,} B "
          f"({'native PostgreSQL' if is_postgres else 'projected shape only'})")
    assert profiles.delivered_today(peer_profile, now=now) == 1
    assert profiles.delivered_today(other_profile, now=now) == 1

    state = snapshot(repo)
    counts = {r["profile_id"]: r["delivered_today"] for r in state["profiles"]}
    assert counts == {
        delivery_profile_control_id(profile.client_id, profile.destination_id): 180,
        delivery_profile_control_id(peer_profile.client_id, peer_profile.destination_id): 1,
        delivery_profile_control_id(other_profile.client_id, other_profile.destination_id): 1,
    }
    assert "fixture.invalid" not in json.dumps(state)

    # A corrupted legacy frozen row still fails the whole operator read; the
    # projection must not convert corrupt evidence into a misleading count.
    malformed = '{"Job Link":'
    with repo.connect() as c:
        c.execute("UPDATE daily_batch_items SET export_row_json=? WHERE batch_id=? AND ordinal=?",
                  (malformed, main_batch.batch_id, existing[0]["ordinal"]))
        if getattr(c, "is_postgres", False):
            assert malformed in [r[0] for r in c.execute(_POSTGRES_DELIVERED_ROWS_SQL, params).fetchall()]
    with pytest.raises(json.JSONDecodeError):
        snapshot(repo)
    with pytest.raises(json.JSONDecodeError):
        profiles.remaining_today(profile, now=now)


def test_delivered_today_snapshot_historical_rows_and_scope(tmp_path):
    exercise_delivered_today_projection(SQLiteRepository(tmp_path / "delivered-count.sqlite3"))


def exercise_receipt_delivery_report(repo):
    """A real fake-Sheet append/readback, not a guessed status or write count."""
    from test_job34_paired_delivery import US, Sheet, destination, posting, prepare, publish

    from job_scout.delivery_destinations import paired_legacy_destination
    from job_scout.operator_snapshot import _today_delivery_report

    sheet = Sheet("receipt-us")
    dest = destination(repo, US, sheet)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id=US, destination_id=dest.destination_id, sourcing_plan_id=US,
        daily_quota=10, status="active", delivery_mode="review", timezone="Africa/Lagos",
    )
    manual = "https://example.invalid/manual"
    sheet.values.append(["Manual role", "Manual employer", manual, "", "", "", ""])
    store.reconcile_destination_sheet(profile, gateway=sheet)
    batch = prepare(repo, dest, "receipt-report", [
        posting(40201, ["United States"]), posting(40202, ["United States"]),
    ])
    assert batch.selected_count == 2
    assert publish(repo, batch, sheet).status == "delivered"
    assert publish(repo, batch, sheet).status == "delivered"
    assert sheet.append_calls == 1 and len(sheet.values) == 4
    store.reconcile_destination_sheet(profile, gateway=sheet)
    now = datetime.now(UTC)
    start, end = _day_window(profile, now)

    def report(at=now, binding=dest.config_sha256):
        with repo.connect() as c:
            return _today_delivery_report(c, profile=profile, destination=dest.logical_uri,
                                          binding_sha256=binding, observed_at=at)

    actual = report()
    assert actual == {
        "delivered_today": 3, "receipt_confirmed_links": 2,
        "receipt_report_complete": True,
        "delivery_report_window_start": start.isoformat(), "delivery_report_window_end": end.isoformat(),
    }
    state = next(r for r in snapshot(repo)["profiles"] if r["profile_id"] == delivery_profile_control_id(US, dest.destination_id))
    assert all(state[k] == v for k, v in actual.items())
    assert "example.invalid" not in json.dumps(state)
    assert report(at=end)["receipt_confirmed_links"] == 0
    assert report(at=end)["delivered_today"] == 0
    wrong_binding = report(binding="0" * 64)
    assert wrong_binding["delivered_today"] == 3
    assert wrong_binding["receipt_confirmed_links"] == 0
    assert wrong_binding["receipt_report_complete"] is False

    # A prior-day legacy observation re-seen on the registered URI is still
    # included by the existing operator snapshot, but not the writer's quota.
    # Preserve the snapshot union and report its scope honestly in the UI.
    alias = paired_legacy_destination(US, dest)
    old_link = "https://example.invalid/previous-day-reobserved"
    with repo.connect() as c:
        for locator, timestamp in ((alias, start - timedelta(microseconds=1)), (dest.logical_uri, start)):
            c.execute("INSERT INTO destination_observed_links "
                      "(client_id,destination,normalized_url,first_observed_at) VALUES (?,?,?,?)",
                      (US, locator, old_link, timestamp.isoformat()))
    assert report()["delivered_today"] == 4
    assert store.delivered_today(profile, now=now) == 3
    assert report()["receipt_confirmed_links"] == 2

    # A delivered flag without exact receipt evidence cannot become a confirmed count.
    with repo.connect() as c:
        c.execute("UPDATE daily_batches SET export_after_sha256=export_before_sha256 WHERE batch_id=?", (batch.batch_id,))
    degraded = report()
    assert degraded["delivered_today"] == 4
    assert degraded["receipt_confirmed_links"] == 0 and degraded["receipt_report_complete"] is False


def test_receipt_delivery_report(tmp_path):
    exercise_receipt_delivery_report(SQLiteRepository(tmp_path / "receipt-report.sqlite3"))


def test_legacy_receipt_report_counts_links_without_inventing_witness():
    import sqlite3

    from job_scout.operator_snapshot import _today_delivery_report

    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE daily_batches (
                batch_id TEXT, client_id TEXT, destination TEXT, status TEXT,
                delivered_at TEXT, request_json TEXT, export_before_sha256 TEXT,
                export_after_sha256 TEXT
            );
            CREATE TABLE daily_batch_items (batch_id TEXT, export_row_json TEXT);
            CREATE TABLE destination_observed_links (
                client_id TEXT, destination TEXT, normalized_url TEXT, first_observed_at TEXT
            );
        """)
        now = datetime(2026, 12, 31, 12, tzinfo=UTC)
        stamp = now.isoformat()
        binding = "a" * 64
        connection.execute("INSERT INTO daily_batches VALUES (?,?,?,?,?,?,?,?)",
            ("batch", "client", "sheet", "delivered", stamp,
             json.dumps({"destination_config_sha256": binding}), "b" * 64, "c" * 64))
        connection.execute("INSERT INTO daily_batch_items VALUES (?,?)",
            ("batch", json.dumps({"Job Link": "https://example.invalid/receipt"})))
        connection.execute("INSERT INTO destination_observed_links VALUES (?,?,?,?)",
            ("client", "sheet", "https://example.invalid/manual", stamp))
        profile = SimpleNamespace(client_id="client", timezone="UTC")
        actual = _today_delivery_report(
            connection, profile=profile, destination="sheet",
            binding_sha256=binding, observed_at=now,
        )
        assert actual["delivered_today"] == 2
        assert actual["receipt_confirmed_links"] == 0
        assert actual["receipt_report_complete"] is False
        empty = _today_delivery_report(
            connection, profile=profile, destination="sheet",
            binding_sha256=binding, observed_at=now + timedelta(days=1),
        )
        assert empty["delivered_today"] == 0
        assert empty["receipt_confirmed_links"] == 0
        assert empty["receipt_report_complete"] is False
        assert "example.invalid" not in json.dumps(actual)
