from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import pytest

from job_scout.cli import main
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import (
    ClientDeliveryProfileStore,
    delivery_profile_control_id,
)
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.domain.models import Job, JobMatch, SearchBrief
from job_scout.normalization.core import content_fingerprint
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.strict_generation_scope import Binding
from job_scout.strict_release_guard import guard_before_mutation


class FakeSheet:
    def __init__(self):
        self.values = [["Role", "Company", "URL"]]

    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == "sheet123"
        return [{"sheet_id": 1, "title": "Jobs"}]

    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == ("sheet123", "Jobs")
        return [row.copy() for row in self.values]

    def read_table_rows(self, spreadsheet_id, tab):
        return self.read_rows(spreadsheet_id, tab)

    def append_table_rows(self, spreadsheet_id, tab, rows):
        assert (spreadsheet_id, tab) == ("sheet123", "Jobs")
        self.values.extend([row.copy() for row in rows])

    def append_rows(self, spreadsheet_id, tab, rows):
        self.append_table_rows(spreadsheet_id, tab, rows)


def make_job(job_id: str, company: str) -> Job:
    now = datetime.now(UTC)
    description = "Build production software."
    return Job(
        id=job_id,
        source="greenhouse",
        source_job_id=job_id,
        source_board_id=company.casefold(),
        title="Software Engineer",
        company=company,
        employer_id=company.casefold(),
        description_text=description,
        job_url=f"https://example.com/{job_id}",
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


def setup_profile(
    repo: SQLiteRepository, *, quota: int = 2, gateway: FakeSheet | None = None
):
    gateway = gateway or FakeSheet()
    destination = ClientSheetDestinationStore(repo).register_google_sheet(
        client_id="client-a",
        destination_id="jobs",
        display_name="Client Jobs",
        spreadsheet="sheet123",
        tab_name="Jobs",
        column_mapping={
            "Job Title": "Role",
            "Company Name": "Company",
            "Job Link": "URL",
        },
        gateway=gateway,
    )
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a",
        destination_id="jobs",
        sourcing_plan_id="software-us-v1",
        daily_quota=quota,
        status="active",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )
    return gateway, destination, store, profile


def prepare(
    repo: SQLiteRepository, destination, jobs: list[Job], *,
    binding=None, idempotency_key="scope-1", before_prepare=None,
):
    for posting in jobs:
        repo.upsert_job(posting)
        match = JobMatch(
            job_id=posting.id,
            client_id="client-a",
            decision="strong_match",
            evaluated_at=datetime.now(UTC),
            matcher_version="test",
        )
        if binding is None:
            repo.save_match(match)
        else:
            repo.save_scoped_match(match, binding.digest)
    ids = tuple(posting.id for posting in jobs)
    store = DailyBatchStore(repo)
    request = DailyBatchRequest(
        client_id="client-a",
        destination=destination.logical_uri,
        destination_id=destination.destination_id,
        destination_config_sha256=destination.config_sha256,
        idempotency_key=idempotency_key,
        requested_quota=len(jobs),
        max_jobs_per_employer_per_batch=1,
        max_posting_age_hours=24,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=datetime.now(UTC),
        evidence_scope_id="scope-1",
        evaluation_id="eval-1",
        candidate_job_ids=ids,
        match_scope_id=binding.digest if binding is not None else None,
        brief_sha256=binding.digest if binding is not None else None,
        brief_revision_id=binding.revision if binding is not None else None,
        evidence_sha256=store.evidence_digest(
            "client-a", ids, match_scope_id=binding.digest if binding is not None else None,
        ),
    )
    if before_prepare is not None:
        before_prepare()
    return prepare_daily_batch(repository=repo, request=request)


def test_review_selection_removes_only_requested_rows_and_changes_generation(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    _gateway, destination, _store, _profile = setup_profile(repo, quota=2)
    batch = prepare(
        repo,
        destination,
        [make_job("job-1", "Acme"), make_job("job-2", "Beta")],
    )
    original_generation = batch.generation_id
    original_order = [item.representative_job_id for item in batch.items]
    removed_job_id = original_order[0]

    updated = DailyBatchStore(repo).remove_prepared_items(
        batch.batch_id,
        (1,),
        expected_generation_id=original_generation,
    )

    assert updated.generation_id != original_generation
    assert updated.selected_count == 1
    assert updated.shortfall == 1
    assert [item.representative_job_id for item in updated.items] == original_order[1:]
    assert [item.ordinal for item in updated.items] == [1]
    with repo.connect() as connection:
        disposition = connection.execute(
            "SELECT disposition FROM daily_batch_candidates "
            "WHERE batch_id=? AND job_id=?",
            (batch.batch_id, removed_job_id),
        ).fetchone()[0]
    assert disposition == "operator_removed"


def test_review_selection_cannot_remove_every_prepared_job(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    _gateway, destination, _store, _profile = setup_profile(repo, quota=1)
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])

    with pytest.raises(BatchConflict, match="discard the batch"):
        DailyBatchStore(repo).remove_prepared_items(
            batch.batch_id,
            (1,),
            expected_generation_id=batch.generation_id,
        )


def test_release_guard_blocks_batch_after_quota_is_reduced(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway, destination, store, profile = setup_profile(repo, quota=2)
    batch = prepare(
        repo,
        destination,
        [make_job("job-1", "Acme"), make_job("job-2", "Beta")],
    )
    assert batch.selected_count == 2

    profile = store.update_controls(profile, daily_quota=1)

    with pytest.raises(BatchConflict, match="remaining daily quota"):
        store.guard_batch_release(profile, batch.batch_id, gateway=gateway)


def test_release_guard_blocks_paused_profile(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway, destination, store, profile = setup_profile(repo, quota=1)
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])
    profile = store.update_controls(profile, status="paused")

    with pytest.raises(BatchConflict, match="paused"):
        store.guard_batch_release(profile, batch.batch_id, gateway=gateway)


def test_reconcile_before_release_blocks_manually_added_duplicate(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway, destination, store, profile = setup_profile(repo, quota=2)
    posting = make_job("job-1", "Acme")
    batch = prepare(repo, destination, [posting])

    # The client adds the same job manually after the review batch was prepared.
    gateway.values.append([posting.title, posting.company, str(posting.canonical_url)])

    guarded, reconciliation, remaining = store.guard_batch_release(
        profile, batch.batch_id, gateway=gateway
    )
    assert guarded.batch_id == batch.batch_id
    assert reconciliation["observed_links"] == 1
    assert remaining == 1

    failed = finalize_daily_batch(
        repository=repo,
        batch_id=batch.batch_id,
        sheets_gateway=gateway,
    )
    assert failed.status == "failed"
    assert len(gateway.values) == 2

def test_release_guard_recovers_already_applied_uncertain_export_before_quota_check(tmp_path):
    class UncertainSheet(FakeSheet):
        def __init__(self):
            super().__init__()
            self.fail_once = True

        def append_table_rows(self, spreadsheet_id, tab, rows):
            super().append_table_rows(spreadsheet_id, tab, rows)
            if self.fail_once:
                self.fail_once = False
                raise OSError("simulated lost append response")

    repo = SQLiteRepository(tmp_path / "jobs.db")
    uncertain = UncertainSheet()
    gateway, destination, store, profile = setup_profile(
        repo, quota=1, gateway=uncertain
    )
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])

    failed = finalize_daily_batch(
        repository=repo,
        batch_id=batch.batch_id,
        sheets_gateway=gateway,
    )
    assert failed.status == "failed"
    assert len(gateway.values) == 2

    guarded, reconciliation, remaining = store.guard_batch_release(
        profile, batch.batch_id, gateway=gateway
    )
    assert guarded.batch_id == batch.batch_id
    assert reconciliation["observed_links"] == 1
    assert remaining == 0

    recovered = finalize_daily_batch(
        repository=repo,
        batch_id=batch.batch_id,
        sheets_gateway=gateway,
    )
    assert recovered.status == "delivered"
    assert len(gateway.values) == 2
    assert store.delivered_today(profile) == 1

def test_generic_batch_release_rejects_profile_attributed_client_sheet_batch(
    tmp_path, monkeypatch, capsys
):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _store, _profile = setup_profile(repo, quota=1)
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "batch",
            "release",
            "--database",
            str(database),
            "--batch-id",
            batch.batch_id,
            "--confirm-batch-id",
            batch.batch_id,
        ],
    )

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 2
    assert "delivery-profile release-batch" in capsys.readouterr().err
    assert DailyBatchStore(repo).get(batch.batch_id).status == "prepared"

def test_generic_batch_release_allows_registered_destination_without_profile(
    tmp_path, monkeypatch
):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    gateway = FakeSheet()
    destination = ClientSheetDestinationStore(repo).register_google_sheet(
        client_id="client-a",
        destination_id="jobs",
        display_name="Client Jobs",
        spreadsheet="sheet123",
        tab_name="Jobs",
        column_mapping={
            "Job Title": "Role",
            "Company Name": "Company",
            "Job Link": "URL",
        },
        gateway=gateway,
    )
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])
    called = []

    def fake_finalize(*, repository, batch_id, expected_generation_id):
        called.append((batch_id, expected_generation_id))
        current = DailyBatchStore(repository).get(batch_id)
        return current.model_copy(update={"status": "delivered"})

    monkeypatch.setattr("job_scout.cli.finalize_daily_batch", fake_finalize)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "batch",
            "release",
            "--database",
            str(database),
            "--batch-id",
            batch.batch_id,
            "--confirm-batch-id",
            batch.batch_id,
        ],
    )

    main()

    assert called == [(batch.batch_id, batch.generation_id)]

def test_profile_cli_release_binds_guarded_generation(tmp_path, monkeypatch):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    gateway, destination, _store, _profile = setup_profile(repo, quota=1)
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])
    called = []

    def fake_finalize(*, repository, batch_id, expected_generation_id):
        called.append((batch_id, expected_generation_id))
        current = DailyBatchStore(repository).get(batch_id)
        return current.model_copy(update={"status": "delivered"})

    monkeypatch.setattr("job_scout.cli.GoogleSheetsGateway", lambda: gateway)
    monkeypatch.setattr("job_scout.cli.finalize_daily_batch", fake_finalize)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "delivery-profile",
            "release-batch",
            "--database",
            str(database),
            "--profile-id",
            delivery_profile_control_id("client-a", "jobs"),
            "--batch-id",
            batch.batch_id,
            "--confirm-batch-id",
            batch.batch_id,
        ],
    )

    main()

    assert called == [(batch.batch_id, batch.generation_id)]

def test_profile_cli_release_selection_rejects_replayed_review_generation(
    tmp_path, monkeypatch
):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    gateway, destination, _store, _profile = setup_profile(repo, quota=3)
    batch = prepare(
        repo,
        destination,
        [
            make_job("job-1", "Acme"),
            make_job("job-2", "Beta"),
            make_job("job-3", "Gamma"),
        ],
    )
    reviewed_generation = batch.generation_id
    assert reviewed_generation is not None
    reviewed_order = [item.representative_job_id for item in batch.items]

    def fake_finalize(*, repository, batch_id, expected_generation_id):
        current = DailyBatchStore(repository).get(batch_id)
        assert expected_generation_id == current.generation_id
        return current.model_copy(update={"status": "delivered"})

    monkeypatch.setattr("job_scout.cli.GoogleSheetsGateway", lambda: gateway)
    monkeypatch.setattr("job_scout.cli.finalize_daily_batch", fake_finalize)

    argv = [
        "job-scout",
        "delivery-profile",
        "release-selection",
        "--database",
        str(database),
        "--profile-id",
        delivery_profile_control_id("client-a", "jobs"),
        "--batch-id",
        batch.batch_id,
        "--expected-generation-id",
        reviewed_generation,
        "--removed-ordinals",
        "1",
        "--confirm-batch-id",
        batch.batch_id,
    ]
    monkeypatch.setattr(sys, "argv", argv)
    main()

    after_first = DailyBatchStore(repo).get(batch.batch_id)
    assert after_first.generation_id != reviewed_generation
    assert [item.representative_job_id for item in after_first.items] == reviewed_order[1:]

    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code != 0
    after_retry = DailyBatchStore(repo).get(batch.batch_id)
    assert after_retry.generation_id == after_first.generation_id
    assert [item.representative_job_id for item in after_retry.items] == reviewed_order[1:]


def test_profile_cli_discard_binds_loaded_generation(tmp_path, monkeypatch):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _store, _profile = setup_profile(repo, quota=1)
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])
    called = []

    def fake_discard(self, batch_id, *, expected_generation_id):
        called.append((batch_id, expected_generation_id))
        return self.get(batch_id)

    monkeypatch.setattr(DailyBatchStore, "discard_prepared", fake_discard)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "job-scout",
            "delivery-profile",
            "discard-batch",
            "--database",
            str(database),
            "--profile-id",
            delivery_profile_control_id("client-a", "jobs"),
            "--batch-id",
            batch.batch_id,
        ],
    )

    main()

    assert called == [(batch.batch_id, batch.generation_id)]



def test_strict_commit_only_recovers_one_proved_append_without_repeating_it(tmp_path):
    class LostReply(FakeSheet):
        calls = 0

        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.calls += 1
            super().append_table_rows(spreadsheet_id, tab, rows)
            raise OSError("simulated lost append reply")

    repo = SQLiteRepository(tmp_path / "strict.db")
    gateway, destination, profiles, profile = setup_profile(repo, quota=1, gateway=LostReply())
    batch = prepare(repo, destination, [make_job("strict-prior", "Acme")])
    kwargs = {
        "repository": repo, "batch_id": batch.batch_id, "expected_generation_id": batch.generation_id,
        "sheets_gateway": gateway,
    }
    assert finalize_daily_batch(**kwargs).status == "failed"
    assert gateway.calls == 1
    for _ in range(2):
        result = finalize_daily_batch(**kwargs, reconcile_only=True, confirmed_existing_only=True)
        assert result.status == "delivered"
    assert gateway.calls == 1
    assert len(gateway.values) == 2
    assert profiles.delivered_today(profile) == 1
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1


@pytest.mark.parametrize("journal", [None, ("a" * 64, "a" * 64), ("a" * 64, "b" * 64)])
def test_strict_commit_only_holds_unconfirmed_generation_without_failure_write(tmp_path, journal):
    repo = SQLiteRepository(tmp_path / "strict.db")
    gateway, destination, _profiles, _profile = setup_profile(repo)
    batch = prepare(repo, destination, [make_job("strict-unconfirmed", "Acme")])
    if journal is not None:
        with repo.connect() as c:
            c.execute(
                "UPDATE daily_batches SET export_before_sha256=?, export_after_sha256=? "
                "WHERE batch_id=?", (*journal, batch.batch_id),
            )
    store = DailyBatchStore(repo, initialize=False)
    before = store.get(batch.batch_id)
    digests = store.export_journal(batch.batch_id, expected_generation_id=batch.generation_id)
    with pytest.raises(BatchConflict):
        finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
            sheets_gateway=gateway, reconcile_only=True, confirmed_existing_only=True,
        )
    assert store.get(batch.batch_id) == before
    assert store.export_journal(batch.batch_id, expected_generation_id=batch.generation_id) == digests
    assert len(gateway.values) == 1
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0


def strict_fixture_brief():
    return SearchBrief.model_validate({
        "brief_version": "operator-style-sourcing-brief-v1",
        "client_id": "client-a",
        "target_roles": ["Backend Engineer"],
        "target_market": {
            "countries": ["United States"], "intent": "must", "unknown_policy": "reject",
        },
        "work_mode": {
            "modes": ["remote"], "intent": "must", "unknown_policy": "reject",
            "reject_recurring_in_person_attendance": True,
        },
    })


def bind_strict_profile(repo, monkeypatch):
    brief = strict_fixture_brief()
    saved = OperatorClientStore(repo).upsert(
        client_id="client-a", display_name="Client", destination_id="jobs",
        destination_name="Jobs", sourcing_plan_id="software-us-v1", brief=brief,
    )
    binding = Binding(
        "client-a", "jobs", "software-us-v1", "managed",
        f"operator-r{saved.brief_revision}", saved.brief_sha256,
    )
    monkeypatch.setenv("JOBSIFT_STRICT_DELIVERY_BINDING", json.dumps(asdict(binding)))
    return binding


@pytest.mark.parametrize("command", ["release-batch", "release-selection"])
def test_bound_manual_stale_scope_holds_before_factory_or_ordinal_edit(
    tmp_path, monkeypatch, capsys, command,
):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _profiles, _profile = setup_profile(repo)
    batch = prepare(repo, destination, [make_job("job-1", "Acme"), make_job("job-2", "Beta")])
    bind_strict_profile(repo, monkeypatch)
    snapshot = database.read_bytes()

    def forbidden(*_args, **_kwargs):
        pytest.fail("bound hold invoked repository startup or ordinal mutation")

    monkeypatch.setattr("job_scout.cli.create_repository", forbidden)
    monkeypatch.setattr("job_scout.strict_release_guard.create_repository", forbidden)
    monkeypatch.setattr(DailyBatchStore, "remove_prepared_items", forbidden)
    argv = [
        "job-scout", "delivery-profile", command, "--database", str(database),
        "--profile-id", "  " + delivery_profile_control_id("client-a", "jobs").upper() + " ",
        "--batch-id", batch.batch_id, "--confirm-batch-id", batch.batch_id,
    ]
    if command == "release-selection":
        argv.extend(("--expected-generation-id", batch.generation_id, "--removed-ordinals", "1"))
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"action": "strict_pending_scope_hold"}
    assert database.read_bytes() == snapshot


@pytest.mark.parametrize("explicit_control", [False, True])
def test_bound_profile_dispatch_holds_before_global_store_or_link_observation(
    tmp_path, monkeypatch, explicit_control,
):
    from job_scout.profile_delivery_runner import run_active_profiles

    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _profiles, _profile = setup_profile(repo)
    prepare(repo, destination, [make_job("job-1", "Acme")])
    bind_strict_profile(repo, monkeypatch)
    snapshot = database.read_bytes()

    def forbidden(*_args, **_kwargs):
        pytest.fail("bound hold bootstrapped a repo or inspected a Sheet")

    monkeypatch.setattr("job_scout.profile_delivery_runner.create_repository", forbidden)
    monkeypatch.setattr("job_scout.strict_release_guard.create_repository", forbidden)
    monkeypatch.setattr("job_scout.profile_delivery_runner.GoogleSheetsGateway", forbidden)
    actor = delivery_profile_control_id("client-a", "jobs")
    assert run_active_profiles(
        database_path=database, plan_dir=tmp_path, reports_dir=tmp_path,
        control_id=f"  {actor.upper()} " if explicit_control else None,
    ) == [{"action": "strict_pending_scope_hold", "profile_id": actor}]
    assert database.read_bytes() == snapshot


def test_bound_scope_cold_start_and_exact_pending_are_not_blocked(tmp_path, monkeypatch):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _profiles, _profile = setup_profile(repo)
    DailyBatchStore(repo)  # Provision the empty fixture schema before opting in.
    binding = bind_strict_profile(repo, monkeypatch)
    assert guard_before_mutation(database, binding) is None
    batch = prepare(repo, destination, [make_job("job-1", "Acme")], binding=binding)
    assert guard_before_mutation(database, binding, requested_batch_id=batch.batch_id) is None


def test_bound_stale_afterimage_reconciles_via_gate_once_without_startup_repairs(tmp_path, monkeypatch):
    class LostReply(FakeSheet):
        calls = 0

        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.calls += 1
            super().append_table_rows(spreadsheet_id, tab, rows)
            raise OSError("simulated lost append reply")

    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    gateway, destination, _profiles, _profile = setup_profile(repo, gateway=LostReply())
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])
    assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway).status == "failed"
    bind = bind_strict_profile(repo, monkeypatch)
    monkeypatch.setattr("job_scout.orchestration.daily_batch.GoogleSheetsGateway", lambda: gateway)
    assert guard_before_mutation(database, bind) == {
        "action": "strict_prior_append_reconciled", "batch_status": "delivered",
    }
    assert guard_before_mutation(database, bind, requested_batch_id=batch.batch_id) == {
        "action": "strict_already_delivered", "batch_status": "delivered",
    }
    assert gateway.calls == 1
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1


def test_direct_finalizer_cannot_append_old_scope_even_if_entrypoint_is_bypassed(tmp_path, monkeypatch):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    gateway, destination, _profiles, _profile = setup_profile(repo)
    batch = prepare(repo, destination, [make_job("job-1", "Acme")])
    bind_strict_profile(repo, monkeypatch)
    before = DailyBatchStore(repo, initialize=False).get(batch.batch_id)
    with pytest.raises(BatchConflict, match="strict_pending_scope_hold"):
        finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
            sheets_gateway=gateway,
        )
    assert DailyBatchStore(repo, initialize=False).get(batch.batch_id) == before
    assert len(gateway.values) == 1


def test_bound_profile_global_hold_still_processes_an_unrelated_active_profile(tmp_path, monkeypatch):
    from job_scout.profile_delivery_runner import run_active_profiles

    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _profiles, _profile = setup_profile(repo)
    prepare(repo, destination, [make_job("job-1", "Acme")])
    bind_strict_profile(repo, monkeypatch)
    # A separate active profile is sufficient for fanout; its reader is stubbed
    # so this test does not exercise any company or Sheet data.
    with repo.connect() as c:
        c.execute(
            "INSERT INTO client_delivery_profiles "
            "SELECT 'other-client','other-dest','other-plan',daily_quota,status,delivery_mode,"
            "timezone,created_at,updated_at FROM client_delivery_profiles"
        )
    processed = []
    before = database.read_bytes()

    def reconcile(_self, value, *, gateway):
        assert value.client_id == "other-client"
        processed.append("other-reconciled")
        return {"observed_links": 0, "newly_recorded_links": 0}

    def run(config, *, repository, **_kwargs):
        assert config.destination_id == "other-dest"
        assert repository.initialized_only is True
        processed.append("other-ran")
        return {"action": "prepared"}

    monkeypatch.setattr("job_scout.profile_delivery_runner.GoogleSheetsGateway", lambda: object())
    monkeypatch.setattr(ClientDeliveryProfileStore, "reconcile_destination_sheet", reconcile)
    monkeypatch.setattr("job_scout.profile_delivery_runner.resolve_plan", lambda *_: tmp_path)
    monkeypatch.setattr("job_scout.profile_delivery_runner.run_once", run)
    results = run_active_profiles(database_path=database, plan_dir=tmp_path, reports_dir=tmp_path)
    assert [value["action"] for value in results] == ["strict_pending_scope_hold", "prepared"]
    assert processed == ["other-reconciled", "other-ran"]
    assert database.read_bytes() == before


def test_bound_same_policy_uncertain_append_is_never_retried_on_unchanged_read(tmp_path, monkeypatch):
    class DelayedAppend(FakeSheet):
        calls = 0
        delayed = None

        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.calls += 1
            self.delayed = (spreadsheet_id, tab, rows)
            raise OSError("accepted but delayed, response timed out")

        def reveal(self):
            super().append_table_rows(*self.delayed)

    repo = SQLiteRepository(tmp_path / "strict.db")
    gateway, destination, _profiles, _profile = setup_profile(repo, gateway=DelayedAppend())
    binding = bind_strict_profile(repo, monkeypatch)
    batch = prepare(repo, destination, [make_job("job-delayed", "Acme")], binding=binding)
    arguments = {
        "repository": repo, "batch_id": batch.batch_id,
        "expected_generation_id": batch.generation_id, "sheets_gateway": gateway,
    }
    assert finalize_daily_batch(**arguments).status == "failed"
    assert len(gateway.values) == 1 and gateway.calls == 1
    before = DailyBatchStore(repo, initialize=False).get(batch.batch_id)
    with pytest.raises(BatchConflict, match="strict Sheet append is uncertain"):
        finalize_daily_batch(**arguments)
    assert DailyBatchStore(repo, initialize=False).get(batch.batch_id) == before
    assert len(gateway.values) == 1 and gateway.calls == 1

    gateway.reveal()
    assert finalize_daily_batch(**arguments).status == "delivered"
    assert finalize_daily_batch(**arguments).status == "delivered"
    assert len(gateway.values) == 2 and gateway.calls == 1
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1


@pytest.mark.parametrize("race", ["managed_revision", "replacement_generation", "new_pending"])
def test_bound_link_observation_holds_if_authority_or_generation_changes_during_read(
    tmp_path, monkeypatch, race,
):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    _gateway, destination, profiles, profile = setup_profile(repo)
    DailyBatchStore(repo)
    binding = bind_strict_profile(repo, monkeypatch)
    batch = (
        prepare(repo, destination, [make_job("review-me", "Acme")], binding=binding)
        if race != "new_pending" else None
    )

    class RaceSheet(FakeSheet):
        def read_table_rows(self, spreadsheet_id, tab):
            if race == "new_pending":
                prepare(repo, destination, [make_job("new-pending", "Acme")], binding=binding)
            else:
                with repo.connect() as c:
                    c.execute("BEGIN IMMEDIATE")
                    if race == "managed_revision":
                        c.execute("UPDATE operator_clients SET brief_revision=brief_revision+1")
                    else:
                        c.execute(
                            "UPDATE daily_batches SET generation_id=? WHERE batch_id=?",
                            (str(uuid4()), batch.batch_id),
                        )
            return super().read_table_rows(spreadsheet_id, tab)

    gateway = RaceSheet()
    gateway.values.append(["Manual role", "Manual employer", "https://example.test/jobs/other"])
    with pytest.raises(BatchConflict, match="strict_pending_scope_hold"):
        if batch is None:
            profiles.reconcile_destination_sheet(profile, gateway=gateway, defer_if_pending=True)
        else:
            profiles.guard_batch_release(profile, batch.batch_id, gateway=gateway)
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM destination_observed_links").fetchone()[0] == 0
    assert len(gateway.values) == 2


def test_bound_review_pending_skips_proactive_link_observation(tmp_path, monkeypatch):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    _gateway, destination, profiles, profile = setup_profile(repo)
    binding = bind_strict_profile(repo, monkeypatch)
    prepare(repo, destination, [make_job("review-me", "Acme")], binding=binding)

    class NoRead(FakeSheet):
        def sheet_metadata(self, *_):
            pytest.fail("pending review batch should not trigger a proactive Sheet read")

    assert profiles.reconcile_destination_sheet(profile, gateway=NoRead(), defer_if_pending=True) == {
        "observed_links": 0, "newly_recorded_links": 0,
    }


@pytest.mark.parametrize(
    ("change_at_read", "cleanup_fails"), [(0, False), (1, False), (3, False), (3, True)],
)
def test_file_authority_change_during_last_network_read_cannot_append(
    tmp_path, monkeypatch, change_at_read, cleanup_fails,
):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    _gateway, destination, _profiles, _profile = setup_profile(repo)
    OperatorClientStore(repo)  # An empty initialized table proves no managed override.
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()
    brief_path = plan_dir / "fixture-v2.brief"
    data = strict_fixture_brief().model_dump_json().encode()
    brief_path.write_bytes(data)
    (plan_dir / "plan.json").write_text(json.dumps({
        "plan_id": "software-us-v1", "search_brief": brief_path.name,
        "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "greenhouse", "company": "Sample", "board": "sample"}],
    }))
    binding = Binding(
        "client-a", "jobs", "software-us-v1", "file",
        brief_path.stem, sha256(data).hexdigest(),
    )
    monkeypatch.setenv("JOBSIFT_PLAN_DIR", str(plan_dir))
    monkeypatch.setenv("JOBSIFT_STRICT_DELIVERY_BINDING", json.dumps(asdict(binding)))
    batch = prepare(repo, destination, [make_job("file-scope", "Acme")], binding=binding)

    class ChangedFile(FakeSheet):
        reads = 0
        calls = 0

        def read_table_rows(self, spreadsheet_id, tab):
            self.reads += 1
            values = super().read_table_rows(spreadsheet_id, tab)
            if self.reads == change_at_read:
                brief_path.write_bytes(data + b" ")
            return values

        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.calls += 1
            return super().append_table_rows(spreadsheet_id, tab, rows)

    gateway = ChangedFile()
    if change_at_read == 0:
        original_connection = repo.connect
        changed_between_transactions = False

        @contextmanager
        def racing_connection():
            nonlocal changed_between_transactions
            with original_connection() as connection:
                yield connection
            if changed_between_transactions:
                return
            with original_connection() as connection:
                journal = connection.execute(
                    "SELECT export_after_sha256 FROM daily_batches WHERE batch_id=?",
                    (batch.batch_id,),
                ).fetchone()[0]
            if journal is not None:
                # Once txn-1 has committed its journal, but before the txn-2
                # authority check and before another Sheet read.
                brief_path.write_bytes(data + b" ")
                changed_between_transactions = True

        monkeypatch.setattr(repo, "connect", racing_connection)
    if cleanup_fails:
        def broken_cleanup(*_args, **_kwargs):
            raise sqlite3.OperationalError("cleanup transaction failed")

        monkeypatch.setattr(DailyBatchStore, "_clear_unattempted_journal", broken_cleanup)
    with pytest.raises(BatchConflict, match="strict_pending_scope_hold"):
        finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
            sheets_gateway=gateway,
        )
    assert gateway.reads == (change_at_read or 1)
    assert gateway.calls == 0
    store = DailyBatchStore(repo, initialize=False)
    assert store.get(batch.batch_id).status == "prepared"
    state = store.export_journal(batch.batch_id, expected_generation_id=batch.generation_id)
    assert (state == (None, None)) is not cleanup_fails
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0

    brief_path.write_bytes(data)
    if cleanup_fails:
        with pytest.raises(BatchConflict, match="strict Sheet append is uncertain"):
            finalize_daily_batch(
                repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
                sheets_gateway=gateway,
            )
        assert gateway.calls == 0
        return
    same = finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
        sheets_gateway=gateway,
    )
    assert same.status == "delivered"
    assert gateway.calls == 1


@pytest.mark.parametrize("authority", ["file", "managed"])
def test_bound_runner_does_not_hash_different_brief_bytes_from_ones_parsed(
    tmp_path, monkeypatch, authority,
):
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.operator_clients import brief_sha256

    current = strict_fixture_brief()
    previous = current.model_copy(update={"preferred_terms": ["synthetic-previous-criteria"]})
    raw = current.model_dump_json().encode()
    path = tmp_path / "approved-v1.brief"
    path.write_text(previous.model_dump_json())
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({
        "plan_id": "software-us-v1", "search_brief": path.name,
        "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "greenhouse", "company": "Sample", "board": "sample"}],
    }))
    binding = Binding(
        "client-a", "jobs", "software-us-v1", authority,
        path.stem if authority == "file" else "operator-r1",
        sha256(raw).hexdigest() if authority == "file" else brief_sha256(current),
    )
    monkeypatch.setenv("JOBSIFT_STRICT_DELIVERY_BINDING", json.dumps(asdict(binding)))

    def fake_preflight(*_args, **_kwargs):
        # The authority lookup sees the approved bytes, but evaluation
        # parsed the older criteria before that swap.
        path.write_bytes(raw)

    def no_factory(*_args, **_kwargs):
        pytest.fail("mismatched matched-content digest must hold before repository startup")

    monkeypatch.setattr("job_scout.strict_release_guard.guard_before_mutation", fake_preflight)
    monkeypatch.setattr("job_scout.live_runner.create_repository", no_factory)
    config = LiveRunnerConfig(
        plan_path=plan, database_path=tmp_path / "jobs.db", csv_path=tmp_path / "jobs.csv",
        reports_dir=tmp_path, spreadsheet_id=None, sheet_tab=None, quota=1, interval_seconds=60,
        timezone="UTC", auto_release=True, allow_partial=False, run_once=True,
        destination_id="jobs", source_before_delivery=False,
    )
    options = (
        {
            "brief_override": previous, "plan_id_override": binding.plan_id,
            "brief_revision_id_override": binding.revision, "brief_sha256_override": binding.digest,
        } if authority == "managed" else {}
    )
    assert run_once(config, **options) == {"action": "strict_pending_scope_hold"}


@pytest.mark.parametrize("race", ["managed_revision", "competing_batch"])
def test_bound_preparation_rechecks_authority_and_no_pending_after_evaluation(
    tmp_path, monkeypatch, race,
):
    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _profiles, _profile = setup_profile(repo)
    DailyBatchStore(repo)
    binding = bind_strict_profile(repo, monkeypatch)
    assert guard_before_mutation(database, binding) is None

    def after_evaluation():
        if race == "managed_revision":
            with repo.connect() as c:
                c.execute("BEGIN IMMEDIATE")
                c.execute("UPDATE operator_clients SET brief_revision=brief_revision+1")
        else:
            prepare(
                repo, destination, [make_job("winner", "Beta")],
                binding=binding, idempotency_key="winner",
            )

    with pytest.raises(BatchConflict, match="strict_pending_scope_hold"):
        prepare(
            repo, destination, [make_job("evaluated", "Acme")],
            binding=binding, idempotency_key="stale-attempt", before_prepare=after_evaluation,
        )
    with repo.connect() as c:
        assert [row["idempotency_key"] for row in c.execute(
            "SELECT idempotency_key FROM daily_batches"
        )] == (["winner"] if race == "competing_batch" else [])


def test_bound_prepare_checks_file_after_local_assembly_before_inserting(tmp_path, monkeypatch):
    from job_scout.orchestration import daily_batch

    database = tmp_path / "jobs.db"
    repo = SQLiteRepository(database)
    _gateway, destination, _profiles, _profile = setup_profile(repo)
    DailyBatchStore(repo)
    OperatorClientStore(repo)
    plans = tmp_path / "plans"
    plans.mkdir()
    brief = plans / "fixture-v2.brief"
    raw = strict_fixture_brief().model_dump_json().encode()
    brief.write_bytes(raw)
    (plans / "plan.json").write_text(json.dumps({
        "plan_id": "software-us-v1", "search_brief": brief.name,
        "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "greenhouse", "company": "Sample", "board": "sample"}],
    }))
    binding = Binding(
        "client-a", "jobs", "software-us-v1", "file", brief.stem, sha256(raw).hexdigest(),
    )
    monkeypatch.setenv("JOBSIFT_PLAN_DIR", str(plans))
    monkeypatch.setenv("JOBSIFT_STRICT_DELIVERY_BINDING", json.dumps(asdict(binding)))
    assert guard_before_mutation(database, binding) is None

    real_assemble = daily_batch._assemble

    def change_file_during_assembly(request, candidates):
        result = real_assemble(request, candidates)
        brief.write_bytes(raw + b" ")
        return result

    monkeypatch.setattr(daily_batch, "_assemble", change_file_during_assembly)
    with pytest.raises(BatchConflict, match="strict_pending_scope_hold"):
        prepare(repo, destination, [make_job("candidate", "Acme")], binding=binding)
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM daily_batches").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM daily_batch_items").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM daily_batch_candidates").fetchone()[0] == 0


@pytest.mark.parametrize("landed", [False, True])
def test_narrow_kalepa_fence_only_reconciles_confirmed_registered_sheet_appends(
    tmp_path, monkeypatch, landed,
):
    class LostReply(FakeSheet):
        calls = 0

        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.calls += 1
            if landed:
                super().append_table_rows(spreadsheet_id, tab, rows)
            raise OSError("simulated lost append reply")

    repo = SQLiteRepository(tmp_path / "kalepa-narrow.db")
    gateway, destination, profiles, profile = setup_profile(repo, gateway=LostReply())
    raw = make_job("6296297004", "Kalepa").model_dump()
    link = "https://job-boards.greenhouse.io/kalepa/jobs/6296297004"
    stale = Job.model_validate({**raw, "job_url": link, "canonical_url": link})
    unaffected = make_job("job-control", "OtherCo")
    with monkeypatch.context() as old:
        old.setattr(
            "job_scout.orchestration.daily_batch.known_duplicate_or_stale_posting",
            lambda *_: False,
        )
        old.setattr(
            "job_scout.storage.daily_batches.known_duplicate_or_stale_export_link",
            lambda *_: False,
        )
        batch = prepare(repo, destination, [stale, unaffected])
        args = {
            "repository": repo, "batch_id": batch.batch_id,
            "expected_generation_id": batch.generation_id,
            "sheets_gateway": gateway,
        }
        assert batch.selected_count == 2
        assert finalize_daily_batch(**args).status == "failed"

    if landed:
        assert finalize_daily_batch(
            **args, reconcile_only=True, confirmed_existing_only=True,
        ).status == "delivered"
    else:
        with pytest.raises(BatchConflict, match="publication paused"):
            finalize_daily_batch(**args)

    assert profiles.delivered_today(profile) == (2 if landed else 0)
    assert gateway.calls == 1
    assert len(gateway.values) == (3 if landed else 1)
