from datetime import datetime, timedelta

import httpx
import pytest
from test_ashby_board_review import _lead, _row
from test_ashby_publication_proof import _FORM, repo  # noqa: F401
from test_headcountlabs_verify import NOW, US_BRIEF
from test_job34_paired_delivery import Sheet, destination
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401

from job_scout.ashby_board_review import (
    AshbyBoardReviewState,
    stage_verified_ashby_publication,
    verify_ashby_publication,
)
from job_scout.collectors.ashby import AshbyCollector, _AshbyJob
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job, SourceTarget
from job_scout.matching.matcher import match_job
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.storage.daily_batches import DailyBatchStore

BRIEF = US_BRIEF.model_copy(update={"client_id": "ashby-staged-marker-fixture"})


def fresh_native(i=1, *, at=NOW, row=None):
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("no HTTP"))) as client:
        return (
            AshbyCollector(client)
            ._normalize(
                _AshbyJob.model_validate(row or _row(i)),
                SourceTarget(board_id="acme", company="Ashby account: acme"),
                None,
            )
            .model_copy(update={"discovered_at": at, "last_seen_at": at})
        )


def staged(repository):
    calls = []
    row = _row(1)

    def handler(request):
        assert request.method == "GET"
        calls.append(str(request.url))
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        assert str(request.url) == row["applyUrl"]
        return httpx.Response(200, text=_FORM, headers={"content-type": "text/html"})

    state = AshbyBoardReviewState()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status, _, count, job, proof = verify_ashby_publication(
            _lead(1),
            BRIEF,
            employer="Ashby account: acme",
            now=NOW,
            client=client,
            repository=repository,
            state=state,
            remaining_requests=2,
        )
    assert status == "employer_publication_verified" and count == 2 and len(calls) == 2
    assert stage_verified_ashby_publication(
        repository, job, match_job(job, BRIEF), proof, state, NOW
    )
    return job, proof


def request(repository, dest, job, key, *, proof=None, original=None, at=NOW):
    return DailyBatchRequest(
        client_id=BRIEF.client_id,
        destination=dest.logical_uri,
        destination_id=dest.destination_id,
        destination_config_sha256=dest.config_sha256,
        requested_quota=1,
        idempotency_key=key,
        candidate_job_ids=(job.id,),
        evidence_scope_id="fixture",
        evaluation_id=key,
        evidence_sha256=DailyBatchStore(repository).evidence_digest(BRIEF.client_id, (job.id,)),
        max_posting_age_hours=72,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=at,
        ashby_publication_proofs=(proof,) if proof else None,
        original_publication_proofs=(original,) if original else None,
    )


def original_only(job):
    return OriginalPublicationProof(
        job_id=job.id,
        source=job.source,
        board=job.source_board_id,
        provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url),
        content_fingerprint=job.content_fingerprint,
        authority="employer_verified_first_publication",
        evidence_ref="synthetic-negative",
        original_at=job.posted_at,
        verified_at=NOW,
    )


def bypass_replay(repository):
    gateway = Sheet("ashby-staged-marker")
    dest = destination(repository, BRIEF.client_id, gateway)
    job, proof = staged(repository)
    # An old caller sends a native object with no marker, not the staged object.
    assert not repository.select_deliveries([fresh_native()], BRIEF.client_id, "legacy.csv")
    for key, original in (("legacy", None), ("original-only", original_only(job))):
        denied = prepare_daily_batch(
            repository=repository,
            request=request(
                repository,
                dest,
                job,
                key,
                original=original,
            ),
        )
        assert denied.selected_count == 0
        DailyBatchStore(repository).discard_prepared(
            denied.batch_id, expected_generation_id=denied.generation_id
        )
    allowed = prepare_daily_batch(
        repository=repository, request=request(repository, dest, job, "typed", proof=proof)
    )
    assert allowed.selected_count == 1
    gateway.uncertain = True
    assert (
        finalize_daily_batch(
            repository=repository, batch_id=allowed.batch_id, sheets_gateway=gateway
        ).status
        == "failed"
    )
    assert (
        finalize_daily_batch(
            repository=repository, batch_id=allowed.batch_id, sheets_gateway=gateway
        ).status
        == "delivered"
    )
    assert gateway.append_calls == 1
    assert (
        prepare_daily_batch(
            repository=repository, request=request(repository, dest, job, "duplicate", proof=proof)
        ).selected_count
        == 0
    )


def test_ashby_typed_stage_blocks_legacy_delivery(repo):  # noqa: F811
    bypass_replay(repo)


def _load(repository, job):
    with repository.connect() as c:
        row = c.execute("SELECT lifecycle,payload_json FROM jobs WHERE id=?", (job.id,)).fetchone()
    assert row is not None
    return (
        row["lifecycle"],
        Job.model_validate_json(row["payload_json"]),
        len(row["payload_json"].encode()),
    )


def refresh_retention_replay(repository):
    gateway = Sheet("ashby-marker-retention")
    dest = destination(repository, BRIEF.client_id, gateway)
    job, proof = staged(repository)
    ordinary = fresh_native(
        2,
        row=_row(
            2,
            title="Backend Software Engineer",
            descriptionPlain="Work remotely from anywhere in the United States building database software.",
        ),
    )
    repository.upsert_job(ordinary)
    repository.save_match(match_job(ordinary, BRIEF))
    assert not ordinary.raw_metadata.get("employer_publication_required")
    assert {
        j.id
        for j in repository.select_deliveries(
            [fresh_native(), ordinary], BRIEF.client_id, "legacy.csv"
        )
    } == {ordinary.id}
    native_batch = prepare_daily_batch(
        repository=repository, request=request(repository, dest, ordinary, "ordinary")
    )
    assert native_batch.selected_count == 1
    DailyBatchStore(repository).discard_prepared(
        native_batch.batch_id, expected_generation_id=native_batch.generation_id
    )

    # Refresh in both native write entrypoints, never manufacture the typed marker.
    repository.upsert_jobs([fresh_native(at=NOW + timedelta(minutes=1))])
    repository.upsert_job(fresh_native(at=NOW + timedelta(minutes=2)))
    _, current, before = _load(repository, job)
    assert current.raw_metadata.get("employer_publication_required") is True
    assert not repository.select_deliveries([fresh_native()], BRIEF.client_id, "legacy.csv")

    # No batch ever referenced the staged identity. Retention must compact it
    # instead of deleting the marker, including after a process restart.
    counts = repository.prune_stale_inventory(now=NOW + timedelta(hours=80))
    lifecycle, compact, after = _load(repository, job)
    assert counts["compacted_jobs"] >= 1 and lifecycle == "closed"
    assert compact.raw_metadata == {"employer_publication_required": True}
    assert compact.description_html is None and compact.description_text is None
    assert after < before
    print(f"Ashby staged compact payload bytes {before} -> {after}")

    # A later native publication observation may reopen lifecycle, but never
    # silently reset the scoped proof requirement or reuse the old form.
    later = NOW + timedelta(hours=81)
    native = fresh_native(
        at=later, row=_row(1, publishedAt=(later - timedelta(minutes=1)).isoformat())
    )
    repository.upsert_jobs([native])
    repository.save_match(match_job(native, BRIEF))
    _, current, _ = _load(repository, job)
    assert current.raw_metadata.get("employer_publication_required") is True
    assert not proof.matches(current)
    assert not repository.select_deliveries([fresh_native()], BRIEF.client_id, "legacy.csv")
    denied = prepare_daily_batch(
        repository=repository, request=request(repository, dest, current, "after-prune", at=later)
    )
    assert denied.selected_count == 0
    assert gateway.append_calls == 0


def test_ashby_staged_marker_survives_refresh_and_unselected_retention(repo):  # noqa: F811
    refresh_retention_replay(repo)


def invalidation_replay(repository):
    gateway = Sheet("ashby-prior-batch")
    dest = destination(repository, BRIEF.client_id, gateway)
    native = fresh_native()
    repository.upsert_job(native)
    repository.save_match(match_job(native, BRIEF))
    prior = prepare_daily_batch(
        repository=repository, request=request(repository, dest, native, "legacy-before-stage")
    )
    assert prior.selected_count == 1
    marked, _ = staged(repository)
    assert (
        finalize_daily_batch(
            repository=repository, batch_id=prior.batch_id, sheets_gateway=gateway
        ).status
        == "failed"
    )
    assert gateway.append_calls == 0
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        assert (
            repository._compact_invalidated_identities_in_connection(
                c,
                [("ashby", marked.source_board_id, marked.source_job_id)],
                invalidated_at=NOW + timedelta(minutes=1),
            )
            == 1
        )
    lifecycle, current, _ = _load(repository, marked)
    assert lifecycle == "closed" and current.raw_metadata == {"employer_publication_required": True}
    assert not repository.select_deliveries([fresh_native()], BRIEF.client_id, "legacy.csv")


def test_invalidation_keeps_staged_marker_and_blocks_prior_unproved_batch(repo):  # noqa: F811
    invalidation_replay(repo)


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub-CI PostgreSQL",
)
@pytest.mark.parametrize("scenario", ["bypass", "retention", "invalidation"])
def test_native_pg_ashby_stage_marker(migration_database, monkeypatch, scenario):  # noqa: F811
    from job_scout.storage import daily_batches, sqlite
    from job_scout.storage.postgres import PostgresRepository

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Frozen)
    monkeypatch.setattr(sqlite, "datetime", Frozen)
    repository = PostgresRepository(migration_database, initialized_only=True)
    # Same native classes, same tests; only connection backend differs.
    {
        "bypass": bypass_replay,
        "retention": refresh_retention_replay,
        "invalidation": invalidation_replay,
    }[scenario](repository)
