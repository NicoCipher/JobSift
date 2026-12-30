from contextlib import contextmanager

import pytest
from test_client_sheet_destinations import FakeClientSheet, prepared, register
from test_job34_paired_delivery import EU, US, Sheet, destination, posting, prepare, publish

from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.models import JobLifecycle, JobMatch
from job_scout.export.batch_sheets import ClientSheetPublisher
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.review_snapshot import review_snapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


def set_lifecycle(repo, job, lifecycle):
    # Keep identical posting payload, scope and match on purpose. A separate
    # closed lifecycle has to work even without a compaction/rematch first.
    with repo.connect() as connection:
        changed = connection.execute(
            "UPDATE jobs SET lifecycle=? WHERE id=?", (lifecycle, job.id),
        )
        assert changed.rowcount == 1


@pytest.mark.parametrize("lifecycle", [JobLifecycle.CLOSED, JobLifecycle.POSSIBLY_CLOSED])
@pytest.mark.parametrize("scope", [None, "scoped-review"])
def test_closed_lifecycle_blocks_preparation_and_fresh_append(tmp_path, lifecycle, scope):
    repo = SQLiteRepository(tmp_path / "batch.sqlite3")
    sheet = Sheet("us")
    dest = destination(repo, US, sheet)
    ClientDeliveryProfileStore(repo).upsert(
        client_id=US, destination_id=dest.destination_id, sourcing_plan_id=US,
        daily_quota=5, status="active", delivery_mode="review", timezone="Africa/Lagos",
    )
    job = posting(60101, ["United States"])
    initial = prepare(repo, dest, "before-close", [job])
    if scope is not None:
        repo.save_scoped_match(JobMatch(job_id=job.id, client_id=US, decision="strong_match",
                                        matcher_version="fixture"), scope)
        initial = prepare_daily_batch(repository=repo, request=initial.request.model_copy(update={
            "idempotency_key": scope, "match_scope_id": scope,
            "evidence_sha256": DailyBatchStore(repo).evidence_digest(
                US, (job.id,), match_scope_id=scope,
            ),
        }))
    assert initial.selected_count == 1
    set_lifecycle(repo, job, lifecycle)
    view = review_snapshot(repo, profile_id=delivery_profile_control_id(US, dest.destination_id),
                           batch_id=initial.batch_id)
    assert view["items"][0]["evidence_verified"] is True
    assert view["items"][0]["release_ready"] is False
    assert "closed" in view["items"][0]["warnings"][0]

    new = prepare_daily_batch(repository=repo, request=initial.request.model_copy(
        update={"idempotency_key": "after-close"},
    ))
    assert new.selected_count == 0
    assert new.counts.closed_posting_suppressed_groups == 1
    assert new.counts.stale_posting_suppressed_groups == 0
    refused = publish(repo, initial, sheet)
    assert refused.status == "failed"
    assert "closed" in refused.error
    assert sheet.append_calls == 0
    assert DailyBatchStore(repo).export_journal(initial.batch_id) == (None, None)


@pytest.mark.parametrize("lifecycle", [JobLifecycle.UNKNOWN, JobLifecycle.SEEN])
def test_unknown_or_active_lifecycle_preserves_current_delivery_policy(tmp_path, lifecycle):
    repo = SQLiteRepository(tmp_path / "batch.sqlite3")
    sheet = Sheet("us")
    dest = destination(repo, US, sheet)
    job = posting(60102, ["United States"])
    initial = prepare(repo, dest, "before-observation", [job])
    set_lifecycle(repo, job, lifecycle)
    new = prepare_daily_batch(repository=repo, request=initial.request.model_copy(
        update={"idempotency_key": "after-observation"},
    ))
    assert initial.selected_count == new.selected_count == 1
    assert new.counts.closed_posting_suppressed_groups == 0
    assert publish(repo, new, sheet).status == "delivered"
    assert sheet.append_calls == 1


def test_confirmed_lost_reply_can_reconcile_after_lifecycle_closes(tmp_path):
    repo = SQLiteRepository(tmp_path / "batch.sqlite3")
    us, eu = Sheet("us"), Sheet("europe")
    us_dest, eu_dest = destination(repo, US, us), destination(repo, EU, eu)
    job = posting(60103, ["United States", "Poland"])
    us_batch = prepare(repo, us_dest, "us", [job])
    eu_batch = prepare(repo, eu_dest, "eu", [job])
    us.uncertain = True
    assert publish(repo, us_batch, us).status == "failed"
    set_lifecycle(repo, job, JobLifecycle.CLOSED)
    reconciled = finalize_daily_batch(repository=repo, batch_id=us_batch.batch_id,
                                      sheets_gateway=us, reconcile_only=True)
    assert reconciled.status == "delivered"
    assert publish(repo, eu_batch, eu).status == "failed"
    assert us.append_calls == 1 and eu.append_calls == 0


def test_closure_between_journal_and_append_clears_owned_unsent_journal(tmp_path, monkeypatch):
    repo = SQLiteRepository(tmp_path / "batch.sqlite3")
    sheet = FakeClientSheet()
    dest = register(repo, sheet)
    batch = prepared(repo, dest)
    store = DailyBatchStore(repo)
    publisher = ClientSheetPublisher(batch, sheet, dest)
    original_connect = repo.connect
    updated = False

    @contextmanager
    def close_after_first_committed_journal():
        nonlocal updated
        with original_connect() as connection:
            yield connection
        if not updated:
            with original_connect() as connection:
                row = connection.execute(
                    "SELECT export_after_sha256 FROM daily_batches WHERE batch_id=?",
                    (batch.batch_id,),
                ).fetchone()
                if row["export_after_sha256"] is not None:
                    connection.execute("UPDATE jobs SET lifecycle='closed' WHERE id=?",
                                       (batch.items[0].representative_job_id,))
                    updated = True

    monkeypatch.setattr(repo, "connect", close_after_first_committed_journal)
    result = store.finalize(batch.batch_id, publisher.plan, publisher.inspect, publisher.publish)
    assert updated and result.status == "failed"
    assert "closed" in result.error
    assert store.export_journal(batch.batch_id) == (None, None)
    assert sheet.append_calls == 0
