from datetime import datetime, timedelta

import httpx
import pytest
from test_daily_batch import NOW, FakeSheets, prepare, request, seed

from job_scout.collectors.ashby import AshbyCollector
from job_scout.domain.daily_batch import BatchConflict
from job_scout.domain.models import CollectionStatus, SourceTarget
from job_scout.export.batch_sheets import sheet_destination
from job_scout.orchestration import daily_batch as batches
from job_scout.storage import daily_batches as batch_storage
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.ashby_original_freshness_v1.evidence import ExactDateEvidence, hold_reason

DESTINATION = sheet_destination("example123", "Sheet1")


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(batch_storage, "datetime", FrozenDateTime)
    return SQLiteRepository(tmp_path / "ashby-original-fixture.sqlite")


def _posting(identifier, *, board="apollo", publication, seen=NOW):
    canonical = f"https://jobs.ashbyhq.com/{board}/00000000-0000-4000-8000-{identifier:012}"
    row = {
        "id": f"synthetic-{identifier}",
        "title": f"Synthetic Software Engineer Fixture {identifier}",
        "isRemote": True,
        "isListed": True,
        "location": "Remote, United States",
        "publishedAt": publication.isoformat(),
        "descriptionPlain": f"Independent synthetic posting {identifier} for release proof.",
        "jobUrl": canonical,
        "applyUrl": canonical + "/application",
    }

    def handler(request):
        assert request.url.host == "api.ashbyhq.com"
        return httpx.Response(200, json={"jobs": [row]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        collected = AshbyCollector(http).collect(
            SourceTarget(board_id=board, company=f"synthetic-{board}-{identifier}")
        )
    assert collected.status is CollectionStatus.SUCCESS
    return collected.jobs[0].model_copy(update={"discovered_at": seen, "last_seen_at": seen})


def _facts(job, *, observation=None, original=None):
    assert job.source_board_id
    return ExactDateEvidence(
        job.source_board_id, job.source_job_id, str(job.canonical_url), observation, original,
    )


def _strict_request(repo, jobs):
    return request(
        repo, DESTINATION, jobs, quota=len(jobs),
        max_posting_age_hours=72,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=NOW,
    )


def _shadow_proof(monkeypatch, facts):
    # Standalone validation only: inject into existing seams for this test.
    # Production neither imports this helper nor gets an activation flag.
    original_select = batches._freshness_disposition
    original_verify = DailyBatchStore._verify_selected

    def selected(req, candidate):
        if req.max_posting_age_hours == 72:
            outcome = hold_reason(
                candidate.job, facts.get(candidate.job.id), req.freshness_evaluated_at
            )
            if outcome is not None:
                return outcome
        return original_select(req, candidate)

    def preappend(store, connection, result):
        reason = original_verify(store, connection, result)
        if result.request.max_posting_age_hours != 72:
            return reason
        candidates = store._candidates(
            connection,
            result.request.client_id,
            tuple(item.representative_job_id for item in result.items),
            result.request.destination,
            result.request.match_scope_id,
        )
        for candidate in candidates:
            hold = hold_reason(candidate.job, facts.get(candidate.job.id), NOW)
            if hold is not None:
                raise BatchConflict(
                    f"prepared posting is no longer fresh at delivery: {hold}"
                )
        return reason

    monkeypatch.setattr(batches, "_freshness_disposition", selected)
    monkeypatch.setattr(DailyBatchStore, "_verify_selected", preappend)


@pytest.mark.parametrize("earlier_age", [None, 120, 8])
def test_unmodified_path_accepts_synthetic_republish_under_strict_72h(repo, earlier_age):
    if earlier_age is not None:
        seen = NOW - timedelta(hours=earlier_age)
        old = _posting(70, publication=seen, seen=seen)
        seed(repo, [old])
    latest_publication = NOW - timedelta(hours=1)
    modern = _posting(70, publication=latest_publication)
    seed(repo, [modern])
    assert modern.posted_at == latest_publication
    assert datetime.fromisoformat(modern.raw_metadata["publishedAt"]) == latest_publication

    if earlier_age is not None:
        assert old.id == modern.id
        with repo.connect() as connection:
            row = connection.execute(
                "SELECT first_seen_at FROM jobs WHERE id=?", (modern.id,)
            ).fetchone()
        assert datetime.fromisoformat(row["first_seen_at"]) == seen

    batch = prepare(repo, _strict_request(repo, [modern]))
    assert batch.selected_count == 1
    fake = FakeSheets()
    delivered = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=fake
    )
    assert delivered.status == "delivered"
    assert fake.append_calls == 1
    assert fake.values[1][8] == modern.id


def test_offline_exact_original_proof_blocks_unknown_or_older_but_keeps_verified_control(
    repo, monkeypatch
):
    latest = NOW - timedelta(hours=1)
    never = _posting(1, publication=latest)
    old = _posting(2, board="hightouch-inc", publication=latest)
    recently_seen = _posting(3, publication=latest)
    verified = _posting(4, board="hightouch-inc", publication=latest)
    other_board = _posting(5, board="apollo-graphql", publication=latest)
    wrong_url = _posting(6, publication=latest)
    jobs = [never, old, recently_seen, verified, other_board, wrong_url]
    seed(repo, jobs)
    wrong_fact = ExactDateEvidence(
        wrong_url.source_board_id, wrong_url.source_job_id, str(other_board.canonical_url),
        independently_verified_original=NOW - timedelta(hours=20),
    )
    facts = {
        old.id: _facts(old, observation=NOW - timedelta(hours=100)),
        recently_seen.id: _facts(recently_seen, observation=NOW - timedelta(hours=5)),
        verified.id: _facts(
            verified,
            observation=NOW - timedelta(hours=10),
            original=NOW - timedelta(hours=20),
        ),
        wrong_url.id: wrong_fact,
    }
    _shadow_proof(monkeypatch, facts)

    batch = prepare(repo, _strict_request(repo, jobs))
    assert batch.counts.stale_posting_suppressed_groups == 1
    assert batch.counts.unknown_age_suppressed_groups == 3
    assert {item.representative_job_id for item in batch.items} == {verified.id, other_board.id}
    fake = FakeSheets()
    delivered = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=fake
    )
    assert delivered.status == "delivered"
    assert {row[8] for row in fake.values[1:]} == {verified.id, other_board.id}


@pytest.mark.parametrize("first_attempt", ["never", "not_committed", "exact_after"])
def test_preappend_holds_new_or_unconfirmed_appends_but_reconciles_exact_prior_append(
    repo, monkeypatch, first_attempt
):
    job = _posting(13, board="hightouch-inc", publication=NOW - timedelta(hours=2))
    seed(repo, [job])
    batch = prepare(repo, _strict_request(repo, [job]))
    assert batch.selected_count == 1
    fake = FakeSheets()
    if first_attempt != "never":
        fake.uncertain = first_attempt == "exact_after"
        fake.fail_before = first_attempt == "not_committed"
        first = batches.finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, sheets_gateway=fake
        )
        assert first.status == "failed"

    _shadow_proof(monkeypatch, {})
    result = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=fake
    )

    assert fake.append_calls == (0 if first_attempt == "never" else 1)
    if first_attempt == "exact_after":
        assert len(fake.values) == 2
        assert result.status == "delivered"
        assert fake.values[1][8] == job.id
    else:
        assert len(fake.values) == 1
        assert result.status == "failed"
        assert "posting_age_unknown" in result.error
