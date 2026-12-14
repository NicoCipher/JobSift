import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from test_daily_batch import CLIENT, FakeSheets, posting, prepare, request, seed

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.export import batch_csv
from job_scout.export.batch_sheets import sheet_destination
from job_scout.orchestration import daily_batch as batches
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.storage import daily_batches as batch_store
from job_scout.storage.sqlite import SQLiteRepository


@pytest.fixture
def repo(tmp_path):
    return SQLiteRepository(tmp_path / "proof.db")


def proof(job, original, checked, **overrides):
    values = {
        "job_id": job.id,
        "source": job.source,
        "board": job.source_board_id,
        "provider_posting_id": job.source_job_id,
        "canonical_url": str(job.canonical_url),
        "content_fingerprint": job.content_fingerprint,
        "authority": "greenhouse_direct_first_published",
        "evidence_ref": "fixture:exact-detail:first_published",
        "original_at": original,
        "verified_at": checked,
    }
    return OriginalPublicationProof(**(values | overrides))


def test_strict_batch_distinguishes_exact_age_from_updates_and_wrong_evidence(repo, tmp_path):
    now = datetime(2026, 12, 14, 19, tzinfo=UTC)
    jobs = [
        posting(n, posted_at=now, updated_at=now, company=f"Company {n}")
        for n in range(1, 7)
    ]
    seed(repo, jobs)
    age_limit = now - timedelta(hours=72)
    strict = request(
        repo, tmp_path / "strict.csv", jobs, quota=6,
        max_posting_age_hours=96, freshness_evaluated_at=now,
        unknown_posting_age_policy="allow",
        original_publication_proofs=(
            proof(jobs[0], age_limit, now),
            proof(jobs[1], age_limit - timedelta(microseconds=1), now),
            proof(jobs[3], now, now, provider_posting_id="different-job"),
            proof(jobs[4], now, now + timedelta(seconds=1)),
            proof(jobs[5], now, now, content_fingerprint="different-revision"),
        ),
    )
    result = prepare(repo, strict)
    assert [item.representative_job_id for item in result.items] == [jobs[0].id]
    assert result.counts.stale_posting_suppressed_groups == 1
    assert result.counts.unknown_age_suppressed_groups == 3
    assert result.counts.invalid_time_suppressed_groups == 1
    assert result.request.original_publication_proofs == strict.original_publication_proofs


def test_missing_original_evidence_is_held_only_with_explicit_opt_in(repo, tmp_path):
    now = datetime(2026, 12, 14, 19, tzinfo=UTC)
    job = posting(1, source="ashby", posted_at=now)
    seed(repo, [job])
    legacy = request(
        repo, tmp_path / "legacy.csv", [job], max_posting_age_hours=72,
        freshness_evaluated_at=now,
    )
    assert "original_publication_proofs" not in legacy.model_dump(mode="json")
    assert "original_publication_proofs" not in legacy.model_dump_json()
    assert prepare(repo, legacy).selected_count == 1
    strict = request(
        repo, tmp_path / "strict.csv", [job], freshness_evaluated_at=now,
        original_publication_proofs=(),
    )
    assert strict.model_dump(mode="json")["original_publication_proofs"] == []
    assert prepare(repo, strict).selected_count == 0
    with pytest.raises(ValidationError, match="another provider"):
        proof(job, now, now)


def test_preappend_rechecks_original_age_but_reconciles_exact_prior_append(repo, monkeypatch):
    now = datetime.now(UTC)
    gateway = FakeSheets()
    gateway.uncertain = True
    destination = sheet_destination("example123", "Sheet1")
    # The exact prior append occurs inside the age window.
    first = posting(1, posted_at=now)
    second = posting(2, posted_at=now, company="Another employer")
    seed(repo, [first, second])
    original = now - timedelta(hours=71)
    batch = prepare(repo, request(
        repo, destination, [first], freshness_evaluated_at=now,
        original_publication_proofs=(proof(first, original, now),),
    ))
    lost = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
    )
    assert lost.status == "failed"
    assert gateway.append_calls == 1

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return (now + timedelta(hours=2)).astimezone(tz)

    monkeypatch.setattr(batch_store, "datetime", Later)
    recovered = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
    )
    assert recovered.status == "delivered"
    assert gateway.append_calls == 1

    # A new attempt from a historical preparation has expired before append.
    past = now - timedelta(hours=3)
    old = prepare(repo, request(
        repo, destination, [second], idempotency_key="next",
        freshness_evaluated_at=past,
        original_publication_proofs=(proof(second, past - timedelta(hours=70), past),),
    ))
    assert old.selected_count == 1
    held = batches.finalize_daily_batch(
        repository=repo, batch_id=old.batch_id, sheets_gateway=gateway,
    )
    assert held.status == "failed"
    assert "stale_posting" in (held.error or "")
    assert gateway.append_calls == 1


@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize(
    ("over_limit", "fault"),
    [(False, None), (True, None), (True, "sql"), (True, "before_commit"), (True, "after_commit")],
)
def test_final_sheet_read_checks_exact_72h_boundary(repo, monkeypatch, mapped, over_limit, fault):
    now = datetime(2026, 12, 14, 19, tzinfo=UTC)
    clock = [now]
    job = posting(1, posted_at=now)
    seed(repo, [job])

    class ControlledClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    class MovingRead(FakeSheets):
        reads = 0

        def sheet_metadata(self, spreadsheet_id):
            assert spreadsheet_id == "example123"
            return [{"sheet_id": 1, "title": "Sheet1"}]

        def read_rows(self, spreadsheet_id, tab):
            values = super().read_rows(spreadsheet_id, tab)
            self.reads += 1
            if self.reads == 3:  # plan, storage inspect, then publisher's final inspect
                clock[0] = now + timedelta(seconds=1, microseconds=int(over_limit))
            return values

        def read_table_rows(self, spreadsheet_id, tab):
            return self.read_rows(spreadsheet_id, tab)

        def append_table_rows(self, spreadsheet_id, tab, rows):
            return self.append_rows(spreadsheet_id, tab, rows)

    gateway = MovingRead()
    opts = {}
    destination = sheet_destination("example123", "Sheet1")
    if mapped:
        gateway.values = [["Role", "Company", "URL"]]
        registered = ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=CLIENT, destination_id="jobs", display_name="Jobs",
            spreadsheet="example123", tab_name="Sheet1", gateway=gateway,
            column_mapping={"Job Title": "Role", "Company Name": "Company", "Job Link": "URL"},
        )
        destination = registered.logical_uri
        opts = {
            "destination_id": registered.destination_id,
            "destination_config_sha256": registered.config_sha256,
        }
    gateway.reads = 0
    # Positive case reaches the gateway at exactly 72h and loses the reply.
    gateway.uncertain = not over_limit
    monkeypatch.setattr(batch_store, "datetime", ControlledClock)
    original = now + timedelta(seconds=1) - timedelta(hours=72)
    batch = prepare(repo, request(
        repo, destination, [job], freshness_evaluated_at=now,
        original_publication_proofs=(proof(job, original, now),), **opts,
    ))
    assert batch.selected_count == 1

    if fault is not None:
        if fault == "sql":
            def broken_cleanup(*_args, **_kwargs):
                raise sqlite3.OperationalError("cleanup transaction failed")

            monkeypatch.setattr(
                batch_store.DailyBatchStore, "_clear_unattempted_journal", broken_cleanup,
            )
        else:
            real_connect = repo.connect
            commit_fault_seen = False

            @contextmanager
            def fault_at_transaction_exit():
                nonlocal commit_fault_seen
                with real_connect() as connection:
                    yield connection
                    if not commit_fault_seen and gateway.reads == 3:
                        new_state = connection.execute(
                            "SELECT status,export_after_sha256 FROM daily_batches WHERE batch_id=?",
                            (batch.batch_id,),
                        ).fetchone()
                        if new_state["status"] == "failed" and new_state["export_after_sha256"] is None:
                            commit_fault_seen = True
                            if fault == "after_commit":
                                connection.commit()
                            raise sqlite3.OperationalError("cleanup transaction commit reply failed")

            monkeypatch.setattr(repo, "connect", fault_at_transaction_exit)
        message = "unsent journal" if fault == "sql" else "transaction exit"
        with pytest.raises(RetryableDestinationConflict, match=message):
            batches.finalize_daily_batch(
                repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
            )
        store = batch_store.DailyBatchStore(repo)
        state = store.get(batch.batch_id)
        before, after = store.export_journal(batch.batch_id, expected_generation_id=batch.generation_id)
        assert gateway.reads == 3
        if fault == "after_commit":
            assert state.status == "failed" and before is None and after is None
            assert "stale_posting" in (state.error or "")
            assert "reply failed" not in (state.error or "")
        else:
            assert state.status == "prepared" and before and after and before != after
            assert state.error is None
            with pytest.raises(RetryableDestinationConflict, match="append is uncertain"):
                batches.finalize_daily_batch(
                    repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
                )
        assert gateway.append_calls == 0
        return

    initial = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
    )
    assert gateway.reads == 3
    assert initial.status == "failed"
    if over_limit:
        assert "stale_posting" in (initial.error or "")
        assert len(gateway.values) == 1
        assert gateway.append_calls == 0
        assert batch_store.DailyBatchStore(repo).export_journal(
            batch.batch_id, expected_generation_id=batch.generation_id,
        ) == (None, None)
    else:
        assert gateway.append_calls == 1
        clock[0] = now + timedelta(seconds=2)
        recovered = batches.finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
        )
        assert recovered.status == "delivered"
        assert gateway.reads == 4  # receipt only, no new publish path
        assert len(gateway.values) == 2
        assert gateway.append_calls == 1


def test_final_csv_read_blocks_aged_posting_before_replace(repo, tmp_path, monkeypatch):
    now = datetime(2026, 12, 14, 19, tzinfo=UTC)
    clock = [now]
    job = posting(1, posted_at=now)
    seed(repo, [job])
    path = tmp_path / "strict.csv"
    original = now + timedelta(seconds=1) - timedelta(hours=72)
    batch = prepare(repo, request(
        repo, path, [job], freshness_evaluated_at=now,
        original_publication_proofs=(proof(job, original, now),),
    ))

    class ControlledClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    digest = batch_csv.file_digest
    reads = 0

    def delay_last_digest(value):
        nonlocal reads
        snapshot = digest(value)
        reads += 1
        if reads == 3:
            clock[0] = now + timedelta(seconds=1, microseconds=1)
        return snapshot

    monkeypatch.setattr(batch_store, "datetime", ControlledClock)
    monkeypatch.setattr(batch_csv, "file_digest", delay_last_digest)
    held = batches.finalize_daily_batch(repository=repo, batch_id=batch.batch_id)
    assert reads == 3
    assert held.status == "failed"
    assert "stale_posting" in (held.error or "")
    assert not path.exists()
    assert sorted(file.name for file in tmp_path.glob(".strict.csv.*")) == [
        ".strict.csv.daily-batch.lock"
    ]
