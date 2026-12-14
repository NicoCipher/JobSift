from datetime import datetime, timedelta

import httpx
import pytest
from test_daily_batch import NOW, FakeSheets, prepare, request, seed

from job_scout.collectors.ashby import AshbyCollector
from job_scout.domain.models import CollectionStatus, SourceTarget
from job_scout.export.batch_sheets import sheet_destination
from job_scout.orchestration import daily_batch as batches
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.storage import daily_batches as batch_storage
from job_scout.storage.sqlite import SQLiteRepository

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


def _strict_request(repo, jobs, proofs=()):
    return request(
        repo, DESTINATION, jobs, quota=len(jobs),
        max_posting_age_hours=72,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=NOW,
        original_publication_proofs=proofs,
    )


def _employer_proof(job, original, **overrides):
    fields = {
        "job_id": job.id,
        "source": job.source,
        "board": job.source_board_id,
        "provider_posting_id": job.source_job_id,
        "canonical_url": str(job.canonical_url),
        "content_fingerprint": job.content_fingerprint,
        "authority": "employer_verified_first_publication",
        "evidence_ref": "offline-fixture:employer-first-publication",
        "original_at": original,
        "verified_at": NOW,
    }
    return OriginalPublicationProof(**(fields | overrides))


@pytest.mark.parametrize("earlier_age", [None, 8, 120])
def test_public_republication_does_not_prove_original_age(repo, earlier_age):
    if earlier_age is not None:
        seen = NOW - timedelta(hours=earlier_age)
        prior = _posting(70, publication=seen, seen=seen)
        seed(repo, [prior])
    latest_publication = NOW - timedelta(hours=1)
    modern = _posting(70, publication=latest_publication)
    seed(repo, [modern])
    assert modern.posted_at == latest_publication
    assert datetime.fromisoformat(modern.raw_metadata["publishedAt"]) == latest_publication

    if earlier_age is not None:
        assert prior.id == modern.id
        with repo.connect() as connection:
            row = connection.execute(
                "SELECT first_seen_at FROM jobs WHERE id=?", (modern.id,),
            ).fetchone()
        assert datetime.fromisoformat(row["first_seen_at"]) == seen

    batch = prepare(repo, _strict_request(repo, [modern]))
    assert batch.selected_count == 0
    assert batch.counts.unknown_age_suppressed_groups == 1


def test_exact_independent_original_date_can_deliver_once(repo):
    latest = NOW - timedelta(hours=1)
    verified = _posting(1, board="hightouch-inc", publication=latest)
    old = _posting(2, publication=latest)
    wrong_identity = _posting(3, publication=latest)
    jobs = [verified, old, wrong_identity]
    seed(repo, jobs)

    batch = prepare(repo, _strict_request(repo, jobs, proofs=(
        _employer_proof(verified, NOW - timedelta(hours=72)),
        _employer_proof(old, NOW - timedelta(hours=120)),
        _employer_proof(wrong_identity, NOW - timedelta(hours=20), canonical_url=str(old.canonical_url)),
    )))
    assert batch.counts.stale_posting_suppressed_groups == 1
    assert batch.counts.unknown_age_suppressed_groups == 1
    assert [item.representative_job_id for item in batch.items] == [verified.id]

    fake = FakeSheets()
    fake.uncertain = True
    lost = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=fake,
    )
    assert lost.status == "failed"
    delivered = batches.finalize_daily_batch(
        repository=repo, batch_id=batch.batch_id, sheets_gateway=fake,
    )
    assert delivered.status == "delivered"
    assert fake.append_calls == 1
    assert [row[8] for row in fake.values[1:]] == [verified.id]
