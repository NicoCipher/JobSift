from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_daily_batch import FakeSheets, posting, prepare, request, seed
from test_original_publication_batch import proof

from job_scout.export.batch_sheets import sheet_destination
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage import daily_batches as store
from job_scout.storage.sqlite import SQLiteRepository
from validation.greenhouse_deadline_review_v1.hold import ReviewedDeadline, deadline_hold

NOW = datetime(2026, 12, 15, tzinfo=UTC)
END = NOW + timedelta(seconds=1)


def exact_evidence(job):
    return ReviewedDeadline(job.id, job.source_board_id, job.source_job_id, NOW, END)


def test_list_refresh_cannot_erase_frozen_deadline_for_new_preparation(tmp_path):
    repo = SQLiteRepository(tmp_path / "fixture.db")
    job = posting(
        1, posted_at=NOW, raw_metadata={
            "greenhouse_detail_application_deadline": {
                "board": "acme", "post_id": "1", "deadline_utc": END.isoformat(),
            },
        },
    )
    seed(repo, [job])
    reviewed = exact_evidence(job)
    # The ordinary list replaces provider metadata; subsequent review still
    # reads independent frozen proof, not the new row as deadline authority.
    refreshed = job.model_copy(update={"raw_metadata": {}})
    seed(repo, [refreshed])
    with repo.connect() as connection:
        row = connection.execute(
            "SELECT payload_json FROM jobs WHERE id=?", (refreshed.id,),
        ).fetchone()
    refreshed = type(job).model_validate_json(row["payload_json"])
    assert refreshed.raw_metadata == {}
    assert deadline_hold(refreshed, reviewed, END) == "deadline_elapsed"
    assert deadline_hold(refreshed, None, END) == "deadline_unknown"
    assert deadline_hold(refreshed, replace(reviewed, board="other"), NOW) == (
        "deadline_wrong_identity"
    )
    assert deadline_hold(refreshed, replace(reviewed, verified_at=END), NOW) == (
        "deadline_invalid_clock"
    )


@pytest.mark.parametrize("past_boundary", [False, True])
def test_real_review_final_read_and_existing_receipt(tmp_path, monkeypatch, past_boundary):
    repo = SQLiteRepository(tmp_path / "fixture.db")
    job = posting(1, posted_at=NOW)
    seed(repo, [job])
    reviewed = exact_evidence(job)
    clock = [NOW]

    class ControlledClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    class MovingRead(FakeSheets):
        reads = 0

        def read_rows(self, spreadsheet_id, tab):
            values = super().read_rows(spreadsheet_id, tab)
            self.reads += 1
            if past_boundary and self.reads == 3:
                clock[0] = END
            return values

    gateway = MovingRead()
    gateway.uncertain = not past_boundary
    original_check = store.DailyBatchStore._verify_posting_freshness

    def synthetic_review_check(req, selected, evaluated_at, vacancy_original_at=None):
        original_check(req, selected, evaluated_at, vacancy_original_at)
        reason = deadline_hold(selected, reviewed, evaluated_at)
        if reason:
            raise store._OriginalPublicationHeld(reason)

    # Deliberate fixture-only injection into the real strict publication
    # boundary. No runtime caller or change to the original-date policy.
    monkeypatch.setattr(store, "datetime", ControlledClock)
    monkeypatch.setattr(
        store.DailyBatchStore, "_verify_posting_freshness", staticmethod(synthetic_review_check)
    )
    batch = prepare(repo, request(
        repo, sheet_destination("example123", "Sheet1"), [job],
        freshness_evaluated_at=NOW, original_publication_proofs=(proof(job, NOW, NOW),),
    ))
    assert batch.selected_count == 1
    args = {"repository": repo, "batch_id": batch.batch_id, "sheets_gateway": gateway}
    result = finalize_daily_batch(**args)
    assert gateway.reads == 3
    assert result.status == "failed"
    if past_boundary:
        assert gateway.append_calls == 0
        assert "deadline_elapsed" in result.error
        assert store.DailyBatchStore(repo).export_journal(
            batch.batch_id, expected_generation_id=batch.generation_id
        ) == (None, None)
    else:
        assert gateway.append_calls == 1
        clock[0] = END + timedelta(seconds=1)
        assert finalize_daily_batch(**args).status == "delivered"
        assert gateway.reads == 4
        assert gateway.append_calls == 1
