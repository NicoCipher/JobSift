from __future__ import annotations

from datetime import UTC, datetime

import pytest

from job_scout.delivery_destinations import (
    ClientSheetDestinationStore,
    logical_destination,
    parse_logical_destination,
    spreadsheet_id_from_value,
)
from job_scout.domain.daily_batch import BatchConflict, DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.normalization.core import content_fingerprint
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

CLIENT = "client-a"
NOW = datetime(2026, 9, 30, 10, 0, tzinfo=UTC)


class FakeClientSheet:
    def __init__(self):
        self.values = [["Role", "Company", "URL", "Notes", "Stage", "Batch", "Employer"]]
        self.sheet_id = 321
        self.title = "Jobs"
        self.append_calls = 0
        self.uncertain = False

    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == "sheet123"
        return [{"sheet_id": self.sheet_id, "title": self.title}]

    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == ("sheet123", "Jobs")
        return [row.copy() for row in self.values]

    def read_table_rows(self, spreadsheet_id, tab):
        return self.read_rows(spreadsheet_id, tab)

    def append_table_rows(self, spreadsheet_id, tab, rows):
        assert (spreadsheet_id, tab) == ("sheet123", "Jobs")
        self.append_calls += 1
        self.values.extend([row.copy() for row in rows])
        if self.uncertain:
            self.uncertain = False
            raise OSError("response lost after commit")

    # Legacy methods are unused by mapped destinations but satisfy the runtime protocol.
    def append_rows(self, spreadsheet_id, tab, rows):
        self.append_table_rows(spreadsheet_id, tab, rows)


def job() -> Job:
    description = "Build backend services."
    return Job(
        id="job-1",
        source="greenhouse",
        source_job_id="1",
        source_board_id="acme",
        title="Backend Engineer",
        company="Acme",
        employer_id="acme",
        description_text=description,
        job_url="https://example.com/jobs/1",
        canonical_url="https://example.com/jobs/1",
        posted_at=NOW,
        discovered_at=NOW,
        last_seen_at=NOW,
        content_fingerprint=content_fingerprint(
            title="Backend Engineer",
            description=description,
            location=None,
            employment_type=None,
        ),
    )


def seed(repo: SQLiteRepository, posting: Job) -> None:
    repo.upsert_job(posting)
    repo.save_match(
        JobMatch(
            job_id=posting.id,
            client_id=CLIENT,
            decision="strong_match",
            evaluated_at=NOW,
            matcher_version="test",
        )
    )


def register(repo, gateway, mapping=None):
    return ClientSheetDestinationStore(repo).register_google_sheet(
        client_id=CLIENT,
        destination_id="primary-jobs",
        display_name="Client Jobs",
        spreadsheet="https://docs.google.com/spreadsheets/d/sheet123/edit",
        tab_name="Jobs",
        column_mapping=mapping
        or {
            "Job Title": "Role",
            "Company Name": "Company",
            "Job Link": "URL",
            "Status": "Stage",
            "Batch ID": "Batch",
        },
        gateway=gateway,
    )


def prepared(repo, destination, *, posting=None):
    posting = posting if posting is not None else job()
    seed(repo, posting)
    request = DailyBatchRequest(
        client_id=CLIENT,
        destination=destination.logical_uri,
        destination_id=destination.destination_id,
        destination_config_sha256=destination.config_sha256,
        idempotency_key="day-1",
        requested_quota=1,
        evidence_scope_id="scope",
        evaluation_id="eval",
        candidate_job_ids=(posting.id,),
        evidence_sha256=DailyBatchStore(repo).evidence_digest(CLIENT, (posting.id,)),
    )
    return prepare_daily_batch(repository=repo, request=request)


def test_google_sheet_url_and_logical_destination_are_canonical():
    assert (
        spreadsheet_id_from_value("https://docs.google.com/spreadsheets/d/sheet123/edit#gid=321")
        == "sheet123"
    )
    value = logical_destination("primary-jobs")
    assert value == "client-sheet://primary-jobs"
    assert parse_logical_destination(value) == "primary-jobs"


def test_registration_persists_stable_sheet_identity_and_mapping(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)

    assert destination.sheet_id == 321
    assert destination.tab_name == "Jobs"
    assert destination.column_mapping["Job Link"] == "URL"
    assert destination.logical_uri == "client-sheet://primary-jobs"
    assert ClientSheetDestinationStore(repo).get(CLIENT, "primary-jobs") == destination


def test_physical_worksheet_cannot_be_registered_to_two_clients(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    first = register(repo, gateway)
    assert first.client_id == CLIENT

    with pytest.raises(BatchConflict, match="already registered"):
        ClientSheetDestinationStore(repo).register_google_sheet(
            client_id="client-b",
            destination_id="client-b-jobs",
            display_name="Client B Jobs",
            spreadsheet="https://docs.google.com/spreadsheets/d/sheet123/edit",
            tab_name="Jobs",
            column_mapping={"Job Link": "URL"},
            gateway=gateway,
        )

    assert ClientSheetDestinationStore(repo).get(CLIENT, "primary-jobs") == first


def test_same_client_cannot_alias_one_worksheet_as_two_destinations(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    register(repo, gateway)

    with pytest.raises(BatchConflict, match="already registered"):
        ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=CLIENT,
            destination_id="secondary-jobs",
            display_name="Duplicate Alias",
            spreadsheet="sheet123",
            tab_name="Jobs",
            column_mapping={"Job Link": "URL"},
            gateway=gateway,
        )


def test_registration_requires_unique_existing_mapped_headers(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    with pytest.raises(ValueError, match="Job Link"):
        register(repo, gateway, {"Job Title": "Role"})
    gateway.values[0].append("URL")
    with pytest.raises(ValueError, match="exactly once"):
        register(repo, gateway, {"Job Link": "URL"})


def test_client_owned_sheet_recovers_uncertain_append_while_client_edits_unowned_cells(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    batch = prepared(repo, destination)

    gateway.uncertain = True
    failed = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert failed.status == "failed"
    assert gateway.append_calls == 1
    assert len(gateway.values) == 2

    # The client may update their Notes or mapped Status without breaking recovery.
    gateway.values[1][3] = "reviewed by client"
    gateway.values[1][4] = "Applied"

    recovered = finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway
    )
    assert recovered.status == "delivered"
    assert gateway.append_calls == 1
    assert gateway.values[1][0:3] == ["Backend Engineer", "Acme", "https://example.com/jobs/1"]
    assert gateway.values[1][3] == "reviewed by client"
    assert gateway.values[1][4] == "Applied"
    assert gateway.values[1][5] == batch.batch_id


def test_client_sheet_prejournal_batch_marker_is_retryable(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    batch = prepared(repo, destination)

    gateway.values.append(
        ["existing", "company", "https://example.com/existing", "", "", batch.batch_id, ""]
    )

    with pytest.raises(BatchConflict, match="batch marker"):
        finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)

    current = DailyBatchStore(repo).get(batch.batch_id)
    assert current.status == "prepared"
    assert current.error is None
    assert DailyBatchStore(repo).export_journal(batch.batch_id) == (None, None)
    assert gateway.append_calls == 0

    gateway.values.pop()
    delivered = finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway
    )
    assert delivered.status == "delivered"
    assert gateway.append_calls == 1


def test_disabled_sheet_reenables_only_after_exact_identity_and_header_verification(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    store = ClientSheetDestinationStore(repo)
    registered = register(repo, gateway)

    disabled = store.disable(CLIENT, registered.destination_id)
    assert disabled.status == "disabled"

    reenabled = store.enable_verified(
        CLIENT,
        registered.destination_id,
        gateway=gateway,
    )
    assert reenabled.status == "ready"
    assert store.get(CLIENT, registered.destination_id).status == "ready"

    store.disable(CLIENT, registered.destination_id)
    gateway.title = "Renamed Jobs"
    with pytest.raises(BatchConflict, match="renamed"):
        store.enable_verified(CLIENT, registered.destination_id, gateway=gateway)
    assert store.get(CLIENT, registered.destination_id, require_ready=False).status == "disabled"

    gateway.title = "Jobs"
    gateway.values[0][0] = "Changed Role"
    with pytest.raises(BatchConflict, match="header"):
        store.enable_verified(CLIENT, registered.destination_id, gateway=gateway)
    assert store.get(CLIENT, registered.destination_id, require_ready=False).status == "disabled"


def test_header_or_tab_identity_drift_fails_closed(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    batch = prepared(repo, destination)

    gateway.values[0][0] = "Position"
    with pytest.raises(BatchConflict, match="header"):
        finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert DailyBatchStore(repo).get(batch.batch_id).status == "prepared"
    assert gateway.append_calls == 0

    gateway.values[0][0] = "Role"
    assert (
        finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway
        ).status
        == "delivered"
    )

    # The stable Google sheetId catches tab renames without stranding the batch.
    repo2 = SQLiteRepository(tmp_path / "jobs2.db")
    gateway2 = FakeClientSheet()
    destination2 = register(repo2, gateway2)
    batch2 = prepared(repo2, destination2)
    gateway2.title = "Renamed Jobs"
    with pytest.raises(BatchConflict, match="renamed"):
        finalize_daily_batch(repository=repo2, batch_id=batch2.batch_id, sheets_gateway=gateway2)
    assert DailyBatchStore(repo2).get(batch2.batch_id).status == "prepared"
    assert gateway2.append_calls == 0


def test_destination_reconfiguration_after_prepare_cannot_change_frozen_delivery(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    original = register(repo, gateway)
    batch = prepared(repo, original)

    changed = register(
        repo,
        gateway,
        {
            "Job Title": "Role",
            "Company Name": "Employer",
            "Job Link": "URL",
        },
    )
    assert changed.config_sha256 != original.config_sha256

    failed = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert failed.status == "failed"
    assert "changed after batch preparation" in (failed.error or "")
    assert gateway.append_calls == 0


def test_registration_carries_legacy_sheet_delivery_history_into_logical_destination(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    posting = job()
    seed(repo, posting)

    legacy_destination = "gsheet://sheet123/Jobs"
    repo.mark_exported(posting.id, CLIENT, legacy_destination)

    destination = register(repo, gateway)
    with repo.connect() as connection:
        group = connection.execute(
            "SELECT group_id FROM posting_delivery_groups WHERE job_id=?",
            (posting.id,),
        ).fetchone()[0]
        assert (
            connection.execute(
                "SELECT 1 FROM group_deliveries WHERE group_id=? AND client_id=? AND destination=?",
                (group, CLIENT, destination.logical_uri),
            ).fetchone()
            is not None
        )
        assert (
            connection.execute(
                "SELECT 1 FROM exports WHERE job_id=? AND client_id=? AND destination=?",
                (posting.id, CLIENT, destination.logical_uri),
            ).fetchone()
            is not None
        )

    request = DailyBatchRequest(
        client_id=CLIENT,
        destination=destination.logical_uri,
        destination_id=destination.destination_id,
        destination_config_sha256=destination.config_sha256,
        idempotency_key="day-2",
        requested_quota=1,
        evidence_scope_id="scope-2",
        evaluation_id="eval-2",
        candidate_job_ids=(posting.id,),
        evidence_sha256=DailyBatchStore(repo).evidence_digest(CLIENT, (posting.id,)),
    )
    result = prepare_daily_batch(repository=repo, request=request)

    assert result.selected_count == 0
    assert result.counts.previously_delivered_groups == 1


def test_logical_destination_keeps_duplicate_history_stable_when_physical_mapping_changes(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    first_destination = register(repo, gateway)
    first = prepared(repo, first_destination)
    assert (
        finalize_daily_batch(
            repository=repo, batch_id=first.batch_id, sheets_gateway=gateway
        ).status
        == "delivered"
    )

    # Re-registering physical details keeps the logical destination ID unchanged.
    second_destination = register(
        repo,
        gateway,
        {
            "Job Title": "Role",
            "Company Name": "Employer",
            "Job Link": "URL",
        },
    )
    posting = job()
    request = DailyBatchRequest(
        client_id=CLIENT,
        destination=second_destination.logical_uri,
        destination_id=second_destination.destination_id,
        destination_config_sha256=second_destination.config_sha256,
        idempotency_key="day-2",
        requested_quota=1,
        evidence_scope_id="scope-2",
        evaluation_id="eval-2",
        candidate_job_ids=(posting.id,),
        evidence_sha256=DailyBatchStore(repo).evidence_digest(CLIENT, (posting.id,)),
    )
    result = prepare_daily_batch(repository=repo, request=request)

    assert result.selected_count == 0
    assert result.counts.previously_delivered_groups == 1


def test_degraded_append_is_not_retried_while_outcome_is_unknown(tmp_path):
    from datetime import timedelta

    class DelayedSheet(FakeClientSheet):
        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.append_calls += 1
            self.delayed = [row.copy() for row in rows]
            raise OSError("timed out; append may still be pending")

    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = DelayedSheet()
    destination = register(repo, gateway)
    baseline = prepared(repo, destination)
    scoped = prepare_daily_batch(
        repository=repo,
        request=baseline.request.model_copy(
            update={
                "idempotency_key": "degraded",
                "completeness": "partial",
                "observation_expires_at": datetime.now(UTC) + timedelta(hours=1),
            }
        ),
    )
    kwargs = {"repository": repo, "batch_id": scoped.batch_id, "sheets_gateway": gateway}
    assert finalize_daily_batch(**kwargs).status == "failed"

    # No visible row yet is not proof that the first request failed.
    with pytest.raises(BatchConflict, match="append is uncertain"):
        finalize_daily_batch(**kwargs)
    with pytest.raises(BatchConflict, match="not confirmed"):
        finalize_daily_batch(**kwargs, reconcile_only=True)
    assert gateway.append_calls == 1
    assert len(gateway.values) == 1

    # A later verified read closes the journal without invoking append again.
    gateway.values.extend(gateway.delayed)
    assert finalize_daily_batch(**kwargs, reconcile_only=True).status == "delivered"
    assert gateway.append_calls == 1


def test_degraded_scope_expiry_blocks_unpublished_batch_before_sheet_append(tmp_path):
    from datetime import timedelta

    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    baseline = prepared(repo, destination)
    scoped = prepare_daily_batch(
        repository=repo,
        request=baseline.request.model_copy(
            update={
                "idempotency_key": "expired-degraded",
                "completeness": "partial",
                "observation_expires_at": datetime.now(UTC) - timedelta(seconds=1),
            }
        ),
    )
    result = finalize_daily_batch(
        repository=repo,
        batch_id=scoped.batch_id,
        sheets_gateway=gateway,
    )
    assert result.status == "failed"
    assert "source observation expired" in result.error
    assert gateway.append_calls == 0


def test_missing_journal_cannot_be_published_by_reconcile_only(tmp_path):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    batch = prepared(repo, destination)
    with pytest.raises(BatchConflict, match="no journaled append"):
        finalize_daily_batch(
            repository=repo,
            batch_id=batch.batch_id,
            sheets_gateway=gateway,
            reconcile_only=True,
        )
    assert gateway.append_calls == 0


@pytest.mark.parametrize("expiry_phase", ["plan", "inspect"])
def test_degraded_batch_expiring_before_dispatch_leaves_no_blocking_journal(
    tmp_path,
    monkeypatch,
    expiry_phase,
):
    from datetime import timedelta

    from job_scout.export.batch_sheets import ClientSheetPublisher
    from job_scout.storage import daily_batches

    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=1)
    clock = now

    class ControlledClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    original = getattr(ClientSheetPublisher, expiry_phase)

    def advance_when_reading_sheet(self, *args):
        nonlocal clock
        result = original(self, *args)
        if expiry_phase == "inspect":
            assert all(
                store.export_journal(
                    scoped.batch_id,
                    expected_generation_id=scoped.generation_id,
                )
            )
        clock = deadline
        return result

    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    baseline = prepared(repo, destination)
    store = DailyBatchStore(repo)
    store.discard_prepared(baseline.batch_id, expected_generation_id=baseline.generation_id)
    request = baseline.request.model_copy(
        update={
            "completeness": "partial",
            "observation_expires_at": deadline,
        }
    )
    scoped = prepare_daily_batch(repository=repo, request=request)
    with monkeypatch.context() as patch:
        patch.setattr(daily_batches, "datetime", ControlledClock)
        patch.setattr(ClientSheetPublisher, expiry_phase, advance_when_reading_sheet)
        result = finalize_daily_batch(
            repository=repo,
            batch_id=scoped.batch_id,
            sheets_gateway=gateway,
        )

    assert result.status == "failed"
    assert "source observation expired" in result.error
    assert store.export_journal(scoped.batch_id, expected_generation_id=scoped.generation_id) == (
        None,
        None,
    )
    assert store.recover_unresolved(CLIENT, destination.logical_uri) is None
    assert gateway.append_calls == 0

    fresh_request = request.model_copy(
        update={
            "observation_expires_at": datetime.now(UTC) + timedelta(hours=1),
        }
    )
    fresh = prepare_daily_batch(repository=repo, request=fresh_request)
    assert fresh.generation_id != scoped.generation_id
    assert (
        finalize_daily_batch(
            repository=repo,
            batch_id=fresh.batch_id,
            sheets_gateway=gateway,
        ).status
        == "delivered"
    )
    assert gateway.append_calls == 1
    assert len(gateway.values) == 2


def _retained_workable_batch(repo, gateway, *, idem="test-provider-pause"):
    destination = register(repo, gateway)
    postings = [
        job(),
        job().model_copy(
            update={
                "id": "workable-retained",
                "source": "workable",
                "source_board_id": "lawnstarter",
                "source_job_id": "AABBCCDDEE",
                "title": "Platform Engineer",
                "company": "LawnStarter",
                "employer_id": "lawnstarter",
                "job_url": "https://apply.workable.com/lawnstarter/j/AABBCCDDEE",
                "canonical_url": "https://apply.workable.com/lawnstarter/j/AABBCCDDEE",
                "content_fingerprint": "different-workable-posting",
            }
        ),
    ]
    postings[1] = Job.model_validate(postings[1].model_dump(mode="python"))
    for posting in postings:
        seed(repo, posting)
    ids = tuple(posting.id for posting in postings)
    return prepare_daily_batch(
        repository=repo,
        request=DailyBatchRequest(
            client_id=CLIENT,
            destination=destination.logical_uri,
            destination_id=destination.destination_id,
            destination_config_sha256=destination.config_sha256,
            idempotency_key=idem,
            requested_quota=5,
            evidence_scope_id="scope",
            evaluation_id="eval",
            candidate_job_ids=ids,
            evidence_sha256=DailyBatchStore(repo).evidence_digest(CLIENT, ids),
        ),
    )


def _enable_exact_workable_profile(monkeypatch):
    for key, value in {
        "JOBSIFT_WORKABLE_CANARY_ENABLED": "true",
        "JOBSIFT_WORKABLE_PUBLISH_ENABLED": "true",
        "JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID": CLIENT,
        "JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID": "primary-jobs",
    }.items():
        monkeypatch.setenv(key, value)


def test_workable_rollback_leaves_retained_rows_but_delivers_established_provider(
    tmp_path, monkeypatch
):
    _enable_exact_workable_profile(monkeypatch)
    monkeypatch.setenv("JOBSIFT_WORKABLE_CANARY_ENABLED", "false")
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    batch = _retained_workable_batch(repo, gateway)
    assert batch.counts.provider_paused_suppressed_groups == 1
    assert [item.representative_job_id for item in batch.items] == ["job-1"]
    assert (
        finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway
        ).status
        == "delivered"
    )
    assert gateway.append_calls == 1 and len(gateway.values) == 2
    with repo.connect() as conn:
        assert conn.execute("SELECT id FROM jobs WHERE id='workable-retained'").fetchone()


def test_workable_rollback_blocks_prepublished_batch_for_wrong_profile(tmp_path, monkeypatch):
    _enable_exact_workable_profile(monkeypatch)
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    batch = _retained_workable_batch(repo, gateway)
    assert batch.selected_count == 2
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID", "another-destination")
    blocked = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert blocked.status == "failed" and "provider publication paused" in blocked.error
    assert gateway.append_calls == 0


def test_workable_rollback_never_replays_ambiguous_unconfirmed_append(tmp_path, monkeypatch):
    class NotYetVisible(FakeClientSheet):
        def append_table_rows(self, spreadsheet_id, tab, rows):
            self.append_calls += 1
            raise OSError("append response lost before readback")

    from job_scout.domain.daily_batch import RetryableDestinationConflict

    _enable_exact_workable_profile(monkeypatch)
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = NotYetVisible()
    batch = _retained_workable_batch(repo, gateway)
    assert batch.selected_count == 2
    args = {"repository": repo, "batch_id": batch.batch_id, "sheets_gateway": gateway}
    assert finalize_daily_batch(**args).status == "failed"
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_ENABLED", "false")
    with pytest.raises(RetryableDestinationConflict, match="journaled append is not confirmed"):
        finalize_daily_batch(**args)
    assert gateway.append_calls == 1 and len(gateway.values) == 1


def test_exact_mapped_sheet_after_digest_does_not_reenter_append(tmp_path):
    class VisibilityShift(FakeClientSheet):
        flip = False
        reads_since_arm = 0

        def read_table_rows(self, spreadsheet_id, tab):
            if self.flip:
                self.reads_since_arm += 1
                if self.reads_since_arm == 2:
                    # A second post-recovery read can look like the old image,
                    # even though the committed row is still in the fake store.
                    return [self.values[0].copy()]
            return super().read_table_rows(spreadsheet_id, tab)

    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = VisibilityShift()
    batch = prepared(repo, register(repo, gateway))
    args = {"repository": repo, "batch_id": batch.batch_id, "sheets_gateway": gateway}
    gateway.uncertain = True
    assert finalize_daily_batch(**args).status == "failed"
    assert gateway.append_calls == 1 and len(gateway.values) == 2

    gateway.flip = True
    assert finalize_daily_batch(**args).status == "delivered"
    assert gateway.append_calls == 1 and len(gateway.values) == 2
    assert gateway.reads_since_arm == 1


@pytest.mark.parametrize("host", ("boards.greenhouse.io", "boards.eu.greenhouse.io"))
@pytest.mark.parametrize("already_committed", (False, True))
def test_kalepa_legacy_frozen_sheet_row_cannot_append_but_can_reconcile(
    tmp_path, monkeypatch, host, already_committed,
):
    from pydantic import HttpUrl

    from job_scout.orchestration import daily_batch as batches
    from job_scout.storage import daily_batches as batch_storage

    repo = SQLiteRepository(tmp_path / "legacy-kalepa.sqlite3")
    sheet = FakeClientSheet()
    destination = register(repo, sheet)
    url = HttpUrl(f"https://{host}/kalepa/jobs/6296297004")
    candidate = job().model_copy(update={
        "source_board_id": "kalepa",
        "source_job_id": "6296297004",
        "job_url": url,
        "canonical_url": url,
    })
    monkeypatch.setitem(globals(), "job", lambda: candidate)
    with monkeypatch.context() as old:
        # Reconstruct a batch frozen before the typed-posting hold went live.
        old.setattr(batches, "known_duplicate_or_stale_posting", lambda *_: False)
        batch = prepared(repo, destination)
        assert batch.selected_count == 1
        if already_committed:
            # An old append landed; only its response was lost.
            old.setattr(batch_storage, "known_duplicate_or_stale_export_link", lambda _: False)
            sheet.uncertain = True
            lost = finalize_daily_batch(
                repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet,
            )
            assert lost.status == "failed"
            assert sheet.append_calls == 1 and len(sheet.values) == 2

    result = finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet,
        reconcile_only=already_committed,
    )
    if already_committed:
        assert result.status == "delivered"
        assert sheet.append_calls == 1 and len(sheet.values) == 2
    else:
        assert result.status == "failed" and "provider publication paused" in result.error
        assert sheet.append_calls == 0 and len(sheet.values) == 1
        assert DailyBatchStore(repo).export_journal(batch.batch_id) == (None, None)


@pytest.mark.parametrize(("vacancy_url", "apply_url"), [
    ("https://jobs.lever.co/acme/22222222-2222-4222-8222-222222222222",
     "https://jobs.lever.co/acme/22222222-2222-4222-8222-222222222222/apply"),
    ("https://acme.wd1.myworkdayjobs.com/External/job/Austin/Engineer_R-77", None),
])
def test_job_link_is_frozen_and_after_image_is_reconciled_without_resend(
    tmp_path, vacancy_url, apply_url,
):
    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    posting = Job.model_validate({
        **job().model_dump(), "canonical_url": vacancy_url, "job_url": vacancy_url,
        "apply_url": apply_url,
    })
    batch = prepared(repo, destination, posting=posting)
    expected = apply_url or vacancy_url
    assert DailyBatchStore(repo).export_rows(batch.batch_id)[0]["Job Link"] == expected

    gateway.uncertain = True
    failed = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert failed.status == "failed" and gateway.append_calls == 1
    assert gateway.values[1][2] == expected

    # Reconciliation must honor the original verified after-image, not choose
    # a new link (or send again) after the retained observation has changed.
    repo.upsert_job(Job.model_validate({
        **posting.model_dump(), "apply_url": None if apply_url else vacancy_url + "/apply",
        "content_fingerprint": "different-provider-evidence",
    }))
    recovered = finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
    )
    assert recovered.status == "delivered"
    assert gateway.append_calls == 1 and len(gateway.values) == 2
    assert gateway.values[1][2] == expected


def test_unbound_workday_link_cannot_reach_sheet_append(tmp_path):
    from test_workday import TARGET, client_for_pages, detail

    from job_scout.collectors.workday import WorkdayCollector

    path = "/job/Austin/Engineer_R-77"
    payload = detail(path)
    payload["jobPostingInfo"]["externalUrl"] = "https://acme.wd1.myworkdayjobs.com/External"
    with client_for_pages({}, {path: payload}) as client:
        observed = WorkdayCollector(client, delay=0).hydrate_paths(TARGET, [path])

    repo = SQLiteRepository(tmp_path / "jobs.db")
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    for vacancy in observed.jobs:
        seed(repo, vacancy)
    identities = tuple(vacancy.id for vacancy in observed.jobs)
    batch = prepare_daily_batch(repository=repo, request=DailyBatchRequest(
        client_id=CLIENT, destination=destination.logical_uri,
        destination_id=destination.destination_id,
        destination_config_sha256=destination.config_sha256,
        requested_quota=1, idempotency_key="workday-unbound-no-send",
        evidence_scope_id="scope", evaluation_id="evaluation",
        candidate_job_ids=identities,
        evidence_sha256=DailyBatchStore(repo).evidence_digest(CLIENT, identities),
    ))
    assert batch.selected_count == 0
    finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert gateway.append_calls == 0 and len(gateway.values) == 1
