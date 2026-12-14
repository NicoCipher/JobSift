from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from test_daily_batch import FakeSheets, posting, prepare, request, seed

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
