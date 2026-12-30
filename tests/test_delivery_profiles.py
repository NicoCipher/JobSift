from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from job_scout import cli
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import (
    ClientDeliveryProfileStore,
    delivery_profile_control_id,
)
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.normalization.core import content_fingerprint
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


class FakeSheet:
    def __init__(self):
        self.values = [["JOB TITLE", "COMPANY NAME", "LINKS", "DESCRIPTION"]]

    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == "sheet123"
        return [{"sheet_id": 7, "title": "Sheet1"}]

    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == ("sheet123", "Sheet1")
        return [row.copy() for row in self.values]

    def read_table_rows(self, spreadsheet_id, tab):
        return self.read_rows(spreadsheet_id, tab)


def register(repo: SQLiteRepository, *, client: str = "client-a", destination: str = "jobs"):
    return ClientSheetDestinationStore(repo).register_google_sheet(
        client_id=client,
        destination_id=destination,
        display_name="Client Jobs",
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


def make_job(job_id: str = "job-1", *, apply_url: str | None = None) -> Job:
    now = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
    description = "Build production software."
    return Job(
        id=job_id,
        source="greenhouse",
        source_job_id=job_id,
        source_board_id="acme",
        title="Software Engineer",
        company="Acme",
        employer_id="acme",
        description_text=description,
        job_url=f"https://example.com/{job_id}",
        apply_url=apply_url,
        canonical_url=f"https://example.com/{job_id}",
        posted_at=now,
        discovered_at=now,
        last_seen_at=now,
        content_fingerprint=content_fingerprint(
            title="Software Engineer",
            description=description,
            location=None,
            employment_type=None,
        ),
    )


def test_profile_requires_registered_destination_and_persists_controls(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    store = ClientDeliveryProfileStore(repo)

    with pytest.raises(BatchConflict, match="destination"):
        store.upsert(
            client_id="client-a",
            destination_id="missing",
            sourcing_plan_id="remote-software-v1",
            daily_quota=100,
            status="active",
            delivery_mode="review",
            timezone="Africa/Lagos",
        )

    register(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=100,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    assert profile.daily_quota == 100
    assert profile.status == "active"
    assert profile.delivery_mode == "review"
    assert store.get("client-a", "jobs") == profile
    assert store.active() == (profile,)


def _setup_review_batch(repo):
    destination = register(repo)
    profile_store = ClientDeliveryProfileStore(repo)
    review_profile = profile_store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=100,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    posting = make_job("reviewable-job")
    repo.upsert_job(posting)
    repo.save_match(
        JobMatch(
            job_id=posting.id,
            client_id="client-a",
            decision="needs_review",
            evaluated_at=datetime.now(UTC),
            matcher_version="test",
        )
    )
    batch_store = DailyBatchStore(repo)
    candidate_ids = (posting.id,)
    request = DailyBatchRequest(
        client_id="client-a",
        destination=destination.logical_uri,
        destination_id=destination.destination_id,
        destination_config_sha256=destination.config_sha256,
        idempotency_key="review-mode-snapshot",
        requested_quota=1,
        include_needs_review=True,
        evidence_scope_id="review-mode-snapshot",
        evaluation_id="review-mode-snapshot",
        candidate_job_ids=candidate_ids,
        evidence_sha256=batch_store.evidence_digest("client-a", candidate_ids),
    )
    prepared = prepare_daily_batch(repository=repo, request=request)
    assert prepared.selected_count == 1
    return review_profile, profile_store, batch_store, request, prepared


def test_set_mode_keeps_pending_review_and_allows_switch_after_explicit_discard(
    tmp_path, monkeypatch, capsys
):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    profile, profiles, batches, request, pending = _setup_review_batch(repo)
    monkeypatch.setattr(
        sys, "argv", [
            "job-scout", "delivery-profile", "set-mode", "--database", str(database),
            "--profile-id", delivery_profile_control_id(profile.client_id, profile.destination_id),
            "--delivery-mode", "auto",
        ],
    )
    with pytest.raises(SystemExit) as rejected:
        cli.main()
    assert rejected.value.code == 2
    error = capsys.readouterr().err
    assert "review-mode batch is unresolved" in error
    assert "discard it if unpublished" in error
    assert profiles.get(profile.client_id, profile.destination_id) == profile
    assert batches.get(pending.batch_id) == pending

    batches.discard_prepared(pending.batch_id, expected_generation_id=pending.generation_id)
    cli.main()
    assert json.loads(capsys.readouterr().out)["delivery_mode"] == "auto"
    # A review runner can still have captured the old profile before the switch.
    with pytest.raises(BatchConflict, match="Reload the delivery profile"):
        prepare_daily_batch(repository=repo, request=request)
    assert batches.recover_unresolved(request.client_id, request.destination) is None

    # Unrelated edits using an old UI snapshot cannot reapply its old mode.
    updated = profiles.update_controls(profile, daily_quota=75)
    assert (updated.delivery_mode, updated.daily_quota) == ("auto", 75)


def test_registration_cannot_upsert_auto_over_journaled_review_failure(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    profile, profiles, batches, _, pending = _setup_review_batch(repo)
    with repo.connect() as connection:
        connection.execute(
            "UPDATE daily_batches SET status='failed', export_before_sha256=?, "
            "export_after_sha256=? WHERE batch_id=?",
            ("a" * 64, "b" * 64, pending.batch_id),
        )

    with pytest.raises(BatchConflict, match="reconcile an uncertain Sheet write"):
        profiles.upsert(
            client_id=profile.client_id,
            destination_id=profile.destination_id,
            sourcing_plan_id=profile.sourcing_plan_id,
            daily_quota=profile.daily_quota,
            status=profile.status,
            delivery_mode="auto",
            timezone=profile.timezone,
        )
    assert profiles.get(profile.client_id, profile.destination_id) == profile
    assert batches.export_journal(
        pending.batch_id, expected_generation_id=pending.generation_id
    ) == ("a" * 64, "b" * 64)


def test_legacy_review_batch_still_cannot_auto_release(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    profile, profiles, _, _, pending = _setup_review_batch(repo)
    # Already-mismatched databases can predate the transition safeguard.
    with repo.connect() as connection:
        connection.execute(
            "UPDATE client_delivery_profiles SET delivery_mode='auto' "
            "WHERE client_id=? AND destination_id=?",
            (profile.client_id, profile.destination_id),
        )
    auto = profiles.get(profile.client_id, profile.destination_id)
    with pytest.raises(BatchConflict, match="review-mode batch"):
        profiles.guard_batch_release(auto, pending.batch_id, gateway=FakeSheet())


def test_disabled_destination_cannot_be_activated(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    register(repo)
    ClientSheetDestinationStore(repo).disable("client-a", "jobs")

    with pytest.raises(BatchConflict, match="ready"):
        ClientDeliveryProfileStore(repo).upsert(
            client_id="client-a",
            destination_id="jobs",
            sourcing_plan_id="remote-software-v1",
            daily_quota=50,
            status="active",
            delivery_mode="auto",
            timezone="Africa/Lagos",
        )


def test_pause_preserves_other_profile_controls(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=150,
        status="active",
        delivery_mode="auto",
        timezone="Africa/Lagos",
    )

    paused = store.set_status("client-a", "jobs", "paused")

    assert paused.status == "paused"
    assert paused.daily_quota == profile.daily_quota
    assert paused.delivery_mode == profile.delivery_mode
    assert paused.sourcing_plan_id == profile.sourcing_plan_id
    assert store.active() == ()


def test_delivered_today_is_scoped_to_destination_and_profile_timezone(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    destination = register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=3,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    posting = make_job()
    repo.upsert_job(posting)

    # 23:30 UTC on Sep 30 is 00:30 Oct 1 in Lagos and must count for Oct 1.
    # Quota is defined by the destination link that was actually observed.
    with repo.connect() as connection:
        connection.execute(
            "INSERT INTO destination_observed_links "
            "(client_id,destination,normalized_url,source,source_board_id,"
            "source_job_id,first_observed_at) VALUES (?,?,?,?,?,?,?)",
            (
                "client-a",
                destination.logical_uri,
                str(posting.canonical_url),
                posting.source,
                posting.source_board_id,
                posting.source_job_id,
                "2026-09-30T23:30:00+00:00",
            ),
        )

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    assert store.delivered_today(profile, now=now) == 1
    assert store.remaining_today(profile, now=now) == 2


def test_reconciliation_makes_existing_sheet_link_prior_surfacing(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeSheet()
    existing = make_job()
    gateway.values.append(
        [
            existing.title,
            existing.company,
            str(existing.canonical_url),
            "Already present in the client Sheet",
        ]
    )
    register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=100,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    first = store.reconcile_destination_sheet(profile, gateway=gateway)
    second = store.reconcile_destination_sheet(profile, gateway=gateway)

    assert first == {"observed_links": 1, "newly_recorded_links": 1}
    assert second == {"observed_links": 1, "newly_recorded_links": 0}
    destination = ClientSheetDestinationStore(repo).get("client-a", "jobs")
    assert repo.is_historically_surfaced(
        existing, "client-a", destination.logical_uri
    )
    assert store.delivered_today(profile) == 1

    # If the same link is also journaled as an automated delivery, quota
    # accounting still counts the URL once.
    repo.upsert_job(existing)
    group_id = repo.delivery_group_id(existing.id)
    with repo.connect() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO group_deliveries VALUES (?,?,?,?,?)",
            (
                group_id,
                "client-a",
                destination.logical_uri,
                existing.id,
                datetime.now(UTC).isoformat(),
            ),
        )
    assert store.delivered_today(profile) == 1


def test_quota_counts_exported_apply_url_once_after_sheet_reconciliation(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    destination = register(repo)
    profile_store = ClientDeliveryProfileStore(repo)
    profile = profile_store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=10,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    posting = make_job(
        "job-apply",
        apply_url="https://apply.example.com/jobs/job-apply",
    )
    repo.upsert_job(posting)
    group_id = repo.delivery_group_id(posting.id)
    DailyBatchStore(repo)
    now = datetime.now(UTC).isoformat()

    repo.observe_destination_links(
        client_id="client-a",
        destination=destination.logical_uri,
        links=[str(posting.apply_url)],
    )
    with repo.connect() as connection:
        connection.execute(
            "INSERT INTO group_deliveries VALUES (?,?,?,?,?)",
            (
                group_id,
                "client-a",
                destination.logical_uri,
                posting.id,
                now,
            ),
        )
        connection.execute(
            "INSERT INTO daily_batches "
            "(batch_id,client_id,destination,idempotency_key,requested_quota,"
            "selected_count,shortfall,status,assembled_at,delivered_at,request_json,"
            "counts_json,dedupe_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "batch-apply",
                "client-a",
                destination.logical_uri,
                "scope-apply",
                1,
                1,
                0,
                "delivered",
                now,
                now,
                "{}",
                "{}",
                "test",
            ),
        )
        connection.execute(
            "INSERT INTO daily_batch_items VALUES (?,?,?,?,?,?,?)",
            (
                "batch-apply",
                1,
                group_id,
                posting.id,
                "a" * 64,
                "test",
                json.dumps({"Job Link": str(posting.apply_url)}),
            ),
        )

    # Reconciliation observes the exact apply URL written to the Sheet, while
    # the delivery journal points at the same posting whose canonical URL is
    # different. The quota must still count one delivered link, not two.
    assert profile_store.delivered_today(profile) == 1


def test_quota_uses_current_group_after_frozen_group_merge(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    destination = register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=10,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    posting = make_job("merged-group-job")
    repo.upsert_job(posting)
    current_group = repo.delivery_group_id(posting.id)
    DailyBatchStore(repo)
    now = datetime.now(UTC).isoformat()

    repo.observe_destination_links(
        client_id="client-a",
        destination=destination.logical_uri,
        links=[str(posting.canonical_url)],
    )
    with repo.connect() as connection:
        connection.execute(
            "INSERT INTO group_deliveries VALUES (?,?,?,?,?)",
            (
                current_group,
                "client-a",
                destination.logical_uri,
                posting.id,
                now,
            ),
        )
        connection.execute(
            "INSERT INTO daily_batches "
            "(batch_id,client_id,destination,idempotency_key,requested_quota,"
            "selected_count,shortfall,status,assembled_at,delivered_at,request_json,"
            "counts_json,dedupe_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "batch-merged-group",
                "client-a",
                destination.logical_uri,
                "scope-merged-group",
                1,
                1,
                0,
                "delivered",
                now,
                now,
                "{}",
                "{}",
                "test",
            ),
        )
        # Simulate a batch frozen before its original delivery group was merged
        # into the posting's current group.
        connection.execute(
            "INSERT INTO daily_batch_items VALUES (?,?,?,?,?,?,?)",
            (
                "batch-merged-group",
                1,
                "obsolete-frozen-group",
                posting.id,
                "a" * 64,
                "test",
                json.dumps({"Job Link": str(posting.canonical_url)}),
            ),
        )

    assert store.delivered_today(profile) == 1


def test_legacy_delivery_quota_survives_later_apply_url_change(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    destination = register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=10,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    original = make_job("legacy-job")
    repo.upsert_job(original)
    group_id = repo.delivery_group_id(original.id)
    repo.observe_destination_links(
        client_id="client-a",
        destination=destination.logical_uri,
        links=[str(original.canonical_url)],
    )
    with repo.connect() as connection:
        connection.execute(
            "INSERT INTO group_deliveries VALUES (?,?,?,?,?)",
            (
                group_id,
                "client-a",
                destination.logical_uri,
                original.id,
                datetime.now(UTC).isoformat(),
            ),
        )

    # A later collection learns a new apply URL. The historical Sheet row still
    # contains the canonical URL that was actually exported.
    refreshed = make_job(
        "legacy-job",
        apply_url="https://apply.example.com/jobs/legacy-job",
    )
    repo.upsert_job(refreshed)

    assert store.delivered_today(profile) == 1


def test_legacy_exported_apply_url_remains_one_quota_link_after_url_changes(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    destination = register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=10,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    original = make_job(
        "legacy-apply-job",
        apply_url="https://external.example/apply/old-token",
    )
    repo.upsert_job(original)
    group_id = repo.delivery_group_id(original.id)

    # This is the URL that actually exists on the client Sheet.
    repo.observe_destination_links(
        client_id="client-a",
        destination=destination.logical_uri,
        links=[str(original.apply_url)],
    )
    with repo.connect() as connection:
        connection.execute(
            "INSERT INTO group_deliveries VALUES (?,?,?,?,?)",
            (
                group_id,
                "client-a",
                destination.logical_uri,
                original.id,
                datetime.now(UTC).isoformat(),
            ),
        )

    # A later provider refresh changes the apply URL. Quota accounting must not
    # invent the new URL or count the one Sheet row twice.
    refreshed = make_job(
        "legacy-apply-job",
        apply_url="https://external.example/apply/new-token",
    )
    repo.upsert_job(refreshed)

    assert store.delivered_today(profile) == 1


def test_control_id_is_stable_opaque_and_resolves_profile(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    register(
        repo,
        client="sensitive-client-name",
        destination="private-sheet-destination",
    )
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="sensitive-client-name",
        destination_id="private-sheet-destination",
        sourcing_plan_id="remote-software-v1",
        daily_quota=100,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )

    control_id = delivery_profile_control_id(
        profile.client_id, profile.destination_id
    )

    assert len(control_id) == 16
    assert "sensitive" not in control_id
    assert "private" not in control_id
    assert store.get_by_control_id(control_id) == profile
    assert store.public_status(profile)["profile_id"] == control_id
    assert "client_id" not in store.public_status(profile)
    assert "destination_id" not in store.public_status(profile)


def test_cli_sheet_controls_use_opaque_profile_id_and_fail_safe(tmp_path, monkeypatch, capsys):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="remote-software-v1",
        daily_quota=100,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )
    control_id = delivery_profile_control_id(
        profile.client_id, profile.destination_id
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "delivery-profile",
            "sheet-disable",
            "--database",
            str(database),
            "--profile-id",
            control_id,
        ],
    )
    cli.main()
    disabled_payload = json.loads(capsys.readouterr().out)
    assert disabled_payload == {
        "profile_id": control_id,
        "profile_status": "paused",
        "sheet_status": "disabled",
    }
    serialized = json.dumps(disabled_payload)
    assert "client-a" not in serialized
    assert "jobs" not in serialized

    monkeypatch.setattr(cli, "GoogleSheetsGateway", FakeSheet)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "delivery-profile",
            "sheet-check",
            "--database",
            str(database),
            "--profile-id",
            control_id,
        ],
    )
    cli.main()
    disabled_check = json.loads(capsys.readouterr().out)
    assert disabled_check == {
        "profile_id": control_id,
        "profile_status": "paused",
        "sheet_status": "disabled",
        "observed_links": 0,
        "newly_recorded_links": 0,
    }

    # Model a legacy/inconsistent state where a disabled Sheet still has an
    # active profile. Re-enable must fail safe by pausing it before verification.
    with repo.connect() as connection:
        connection.execute(
            "UPDATE client_delivery_profiles SET status='active' "
            "WHERE client_id=? AND destination_id=?",
            ("client-a", "jobs"),
        )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "delivery-profile",
            "sheet-enable",
            "--database",
            str(database),
            "--profile-id",
            control_id,
        ],
    )
    cli.main()
    enabled_payload = json.loads(capsys.readouterr().out)
    assert enabled_payload == {
        "profile_id": control_id,
        "profile_status": "paused",
        "sheet_status": "ready",
    }

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "delivery-profile",
            "sheet-check",
            "--database",
            str(database),
            "--profile-id",
            control_id,
        ],
    )
    cli.main()
    checked_payload = json.loads(capsys.readouterr().out)
    assert checked_payload["profile_id"] == control_id
    assert checked_payload["profile_status"] == "paused"
    assert checked_payload["sheet_status"] == "ready"
    assert checked_payload["observed_links"] == 0
    assert checked_payload["newly_recorded_links"] == 0


def test_observed_sheet_links_are_scoped_to_one_destination(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    posting = make_job()
    repo.upsert_job(posting)

    repo.observe_destination_links(
        client_id="client-a",
        destination="client-sheet://sheet-a",
        links=[str(posting.canonical_url)],
    )

    assert repo.is_historically_surfaced(
        posting, "client-a", "client-sheet://sheet-a"
    )
    assert not repo.is_historically_surfaced(
        posting, "client-a", "client-sheet://sheet-b"
    )


def test_profile_rejects_quota_above_product_ceiling(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    register(repo)

    with pytest.raises(ValueError):
        ClientDeliveryProfileStore(repo).upsert(
            client_id="client-a",
            destination_id="jobs",
            sourcing_plan_id="remote-software-v1",
            daily_quota=2001,
            status="active",
            delivery_mode="review",
            timezone="Africa/Lagos",
        )



def test_normal_quota_pg_reader_uses_existing_guarded_link_projection(monkeypatch):
    # Route selection only: the actual SQL and full quota result are exercised
    # by the existing disposable native PostgreSQL projection fixture.
    from job_scout.delivery_profiles import _POSTGRES_DELIVERED_ROWS_SQL, ClientDeliveryProfile

    now = datetime(2026, 12, 24, 13, tzinfo=UTC)
    profile = ClientDeliveryProfile(client_id="fixture", destination_id="jobs",
        sourcing_plan_id="fixture", daily_quota=5, timezone="Africa/Lagos",
        created_at=now, updated_at=now)
    monkeypatch.setattr(ClientSheetDestinationStore, "get", lambda *_a, **_k:
                        SimpleNamespace(logical_uri="client-sheet://jobs"))
    seen = []

    class Connection:
        is_postgres = True

        def execute(self, sql, params=()):
            if "FROM destination_observed_links" in sql:
                return SimpleNamespace(fetchall=lambda: [{"normalized_url": "https://fixture.invalid/one"}])
            if "sqlite_master" in sql:
                return SimpleNamespace(fetchone=lambda: {"present": 1})
            if "FROM daily_batch_items i" in sql:
                seen.append((sql, params))
                return SimpleNamespace(fetchall=lambda: [
                    {"export_row_json": json.dumps({"Job Link": "https://fixture.invalid/one?utm_source=fixture"})},
                    {"export_row_json": json.dumps({"Job Link": "https://fixture.invalid/two"})},
                ])
            raise AssertionError("unexpected count query")

    @contextmanager
    def connect():
        yield Connection()

    repository = SimpleNamespace(initialized_only=True, connect=connect)
    store = ClientDeliveryProfileStore(repository)
    assert store.remaining_today(profile, now=now) == 3
    assert seen == [(_POSTGRES_DELIVERED_ROWS_SQL, (
        "fixture", "client-sheet://jobs", "2026-12-23T23:00:00+00:00", "2026-12-24T23:00:00+00:00",
    ))]


def test_set_employer_cap_changes_only_static_plan_and_reuses_existing_controls(
    tmp_path, monkeypatch, capsys,
):
    from pathlib import Path

    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    client = "nicocipher"
    destination = register(repo, client=client)
    DailyBatchStore(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id=client, destination_id="jobs",
        sourcing_plan_id="taiwo-software-remote-us-v2",
        daily_quota=500, status="active", delivery_mode="auto", timezone="Africa/Lagos",
    )
    plan_dir = Path(__file__).resolve().parents[1] / "config" / "sourcing_plans"
    monkeypatch.setenv("JOBSIFT_PLAN_DIR", str(plan_dir))
    monkeypatch.setattr(cli, "GoogleSheetsGateway", lambda: pytest.fail("no Sheet access"))
    monkeypatch.setattr(sys, "argv", [
        "job-scout", "delivery-profile", "set-employer-cap", "--database", str(database),
        "--profile-id", delivery_profile_control_id(client, "jobs"), "--employer-cap", "3",
    ])
    cli.main()
    public = json.loads(capsys.readouterr().out)
    after = store.get(client, "jobs")
    assert public["employer_cap"] == 3
    assert after.sourcing_plan_id == "taiwo-software-remote-us-v4"
    assert after.model_dump(exclude={"sourcing_plan_id", "updated_at"}) == profile.model_dump(
        exclude={"sourcing_plan_id", "updated_at"}
    )
    assert destination == ClientSheetDestinationStore(repo).get(client, "jobs")
    cli.main()
    assert store.get(client, "jobs") == after
    with pytest.raises(BatchConflict, match="changed"):
        store.update_equivalent_file_plan(profile, new_plan_id="taiwo-software-remote-us-v3")


def test_file_plan_change_preserves_pending_batch(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    profile, profiles, batches, _, pending = _setup_review_batch(repo)
    with pytest.raises(BatchConflict, match="pending delivery batch"):
        profiles.update_equivalent_file_plan(profile, new_plan_id="new-test-plan")
    assert profiles.get(profile.client_id, profile.destination_id) == profile
    assert batches.get(pending.batch_id) == pending


def test_file_plan_change_holds_legacy_physical_pending_batch(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    profile, profiles, _batches, _, pending = _setup_review_batch(repo)
    with repo.connect() as connection:
        connection.execute(
            "UPDATE daily_batches SET destination=? WHERE batch_id=?",
            ("gsheet://sheet123/Sheet1", pending.batch_id),
        )
    with pytest.raises(BatchConflict, match="pending delivery batch"):
        profiles.update_equivalent_file_plan(profile, new_plan_id="new-test-plan")
    assert profiles.get(profile.client_id, profile.destination_id) == profile


def test_set_employer_cap_rejects_active_strict_binding(tmp_path, monkeypatch, capsys):
    db = tmp_path / "jobs.db"
    repo = SQLiteRepository(db)
    register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a", destination_id="jobs", sourcing_plan_id="example-v2",
        daily_quota=500, status="active", delivery_mode="auto", timezone="UTC",
    )
    monkeypatch.setenv("JOBSIFT_STRICT_DELIVERY_BINDING", json.dumps({
        "client_id": profile.client_id, "destination_id": profile.destination_id,
        "authority": "file", "plan_id": profile.sourcing_plan_id,
        "revision": "fixture-v2", "digest": "a" * 64,
    }))
    monkeypatch.setattr(sys, "argv", [
        "job-scout", "delivery-profile", "set-employer-cap", "--database", str(db),
        "--profile-id", delivery_profile_control_id(profile.client_id, profile.destination_id),
        "--employer-cap", "3",
    ])
    with pytest.raises(SystemExit):
        cli.main()
    assert "active strict binding" in capsys.readouterr().err
    assert store.get(profile.client_id, profile.destination_id) == profile
