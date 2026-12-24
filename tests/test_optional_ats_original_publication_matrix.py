"""Offline delivery contract for the nine proposed ATS providers.

Synthetic employer attestations here exercise the delivery boundary only.
A passing case is not evidence that a public source provides that attestation.
"""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from test_daily_batch import finalize, posting, prepare, request, rows, seed

from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.storage.sqlite import SQLiteRepository

NINE = (
    "workable",
    "pinpoint",
    "breezy",
    "personio",
    "teamtailor",
    "rippling",
    "recruitee",
    "bamboohr",
    "gem",
)


@pytest.fixture
def repo(tmp_path):
    return SQLiteRepository(tmp_path / "ats-delivery.db")


@pytest.mark.parametrize("provider", NINE)
def test_optional_ats_keeps_missing_and_wrong_opening_proof_out_of_delivery(
    repo, tmp_path, provider, monkeypatch,
):
    # The repository’s existing Workable publication fence stays off here.
    monkeypatch.delenv("JOBSIFT_WORKABLE_PUBLISH_ENABLED", raising=False)
    now = datetime.now(UTC)
    jobs = [
        posting(
            i,
            source=provider,
            source_board_id="same-fixture-board",
            company=f"Distinct fixture employer {i}",
            title=f"Fixture Software Engineer {i}",
            posted_at=now,
            updated_at=now,
        )
        for i in range(1, 6)
    ]
    seed(repo, jobs)

    def evidence(job, original_at, **changes):
        fields = {
            "job_id": job.id,
            "source": job.source,
            "board": job.source_board_id,
            "provider_posting_id": job.source_job_id,
            "canonical_url": str(job.canonical_url),
            "content_fingerprint": job.content_fingerprint,
            "authority": "employer_verified_first_publication",
            "evidence_ref": "fixture:synthetic-employer-original-opening",
            "original_at": original_at,
            "verified_at": now,
        }
        return OriginalPublicationProof(**(fields | changes))

    with pytest.raises(ValidationError, match="another provider"):
        evidence(jobs[0], now, authority="greenhouse_direct_first_published")

    # Recent provider date isn't enough: compare exact, old vacancy, wrong
    # posting revision, missing provenance, and a future attestation.
    dest = tmp_path / f"{provider}.csv"
    batch = prepare(
        repo,
        request(
            repo,
            dest,
            jobs,
            quota=5,
            freshness_evaluated_at=now,
            original_publication_proofs=(
                evidence(jobs[0], now - timedelta(hours=24)),
                evidence(jobs[1], now - timedelta(hours=73)),
                evidence(jobs[2], now, content_fingerprint="wrong-revision"),
                evidence(jobs[4], now, verified_at=now + timedelta(seconds=1)),
            ),
        ),
    )
    # Workable remains canary-gated. Gem, Teamtailor, Pinpoint, Recruitee, Personio and Breezy require typed employer
    # publication AND exact application evidence; an original-only
    # synthetic attestation must not bypass that new mandatory proof.
    if provider in {"workable", "gem", "teamtailor", "pinpoint", "recruitee", "personio", "breezy"}:
        assert batch.selected_count == 0
        assert batch.counts.provider_paused_suppressed_groups == len(jobs)
        assert batch.counts.historically_suppressed_groups == 0
        assert not dest.exists()
        return

    assert [item.representative_job_id for item in batch.items] == [jobs[0].id]
    assert batch.counts.stale_posting_suppressed_groups == 1
    assert batch.counts.unknown_age_suppressed_groups == 2
    assert batch.counts.invalid_time_suppressed_groups == 1
    assert finalize(repo, batch).status == "delivered"
    assert finalize(repo, batch).status == "delivered"
    assert len(rows(dest)) == 1
