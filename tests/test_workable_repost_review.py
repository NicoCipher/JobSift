from datetime import timedelta

import pytest
from pydantic import HttpUrl
from test_client_sheet_destinations import CLIENT, FakeClientSheet, register
from test_postgres_integration import (
    POSTGRES_URL,
    migration_database,  # noqa: F401 - pytest fixture registration
)
from test_workable import (
    CODE,
    DETAIL,
    NOW,
    ROW,
    align_workable_fixture_clocks,  # noqa: F401 - pytest fixture registration
    collect,
)

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job, JobMatch
from job_scout.export.batch_sheets import SHEET_COLUMNS
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.sqlite import SQLiteRepository
from validation.workable_repost_review import assess_workable_repost

DESCRIPTION = "<p>" + (
    "Build durable routing systems and scale data queues. "
    "Investigate production issues with the platform team and own customer uptime. "
    "Write tests and collaborate with engineers across infrastructure deployments. "
) * 2 + "</p>"


# Explicit synthetic snapshots of separately supplied direct-application
# evidence. The receipt review assumes such evidence is already verified;
# these fixtures do not assert that the collector or real provider verified it.
_DIRECT_APPLICATION_EVIDENCE = {
    ("flosum", CODE): "https://apply.workable.com/flosum/j/AABBCCDDEE/apply",
    ("flosum", "1122334455"): "https://apply.workable.com/flosum/j/1122334455/apply",
    ("flosum", "AB12345678"): "https://apply.workable.com/flosum/j/AB12345678/apply",
}


def with_synthetic_direct_application(job: Job) -> Job:
    url = _DIRECT_APPLICATION_EVIDENCE[(job.source_board_id, job.source_job_id)]
    return job.model_copy(update={"apply_url": HttpUrl(url)})


def posting(code, *, created="2026-12-12", published="2026-12-12", description=DESCRIPTION):
    row = {**ROW, "shortcode": code, "created_at": created, "published_on": published}
    detail = {
        **DETAIL,
        "shortcode": code,
        "description": description,
        "published": published + "T00:00:00Z",
    }
    result, _ = collect(rows=[row], detail=detail)
    return result.jobs[0]


@pytest.mark.usefixtures("align_workable_fixture_clocks")
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_workable_repost_review_authenticates_finalized_item_without_changing_delivery(
    backend, tmp_path, request, monkeypatch
):
    if backend == "postgres":
        if not POSTGRES_URL:
            pytest.skip("disposable PostgreSQL CI is not configured")
        repo = PostgresRepository(request.getfixturevalue("migration_database"))
    else:
        repo = SQLiteRepository(tmp_path / "workable-repost.sqlite")

    sheet = FakeClientSheet()
    destination = register(repo, sheet)
    monkeypatch.setenv("JOBSIFT_WORKABLE_CANARY_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID", CLIENT)
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID", destination.destination_id)

    prior = with_synthetic_direct_application(
        posting(CODE, created="2026-12-10", published="2026-12-10")
    )
    native_clone = posting("1122334455")
    assert native_clone.raw_metadata["detail_verified"] is True
    assert native_clone.posted_at is not None
    assert native_clone.apply_url is None
    clone = with_synthetic_direct_application(native_clone)
    match = JobMatch(
        job_id=prior.id, client_id=CLIENT, decision="strong_match",
        evaluated_at=NOW, matcher_version="workable-repost-review-fixture",
    )
    repo.upsert_jobs([prior])
    repo.save_match(match)
    request_data = DailyBatchRequest(
        client_id=CLIENT,
        destination=destination.logical_uri,
        destination_id=destination.destination_id,
        destination_config_sha256=destination.config_sha256,
        idempotency_key="exact-repost-receipt",
        requested_quota=1,
        evidence_scope_id="workable-repost-fixture",
        evaluation_id="workable-repost-eval",
        candidate_job_ids=(prior.id,),
        evidence_sha256=DailyBatchStore(repo).evidence_digest(CLIENT, (prior.id,)),
        max_posting_age_hours=72,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=NOW,
    )
    batch = prepare_daily_batch(repository=repo, request=request_data)
    assert batch.selected_count == 1
    frozen = DailyBatchStore(repo).export_rows(batch.batch_id)
    assert frozen[0]["Job Link"] == _DIRECT_APPLICATION_EVIDENCE[("flosum", CODE)]

    def assess(**changes):
        values = {
            "destination": destination,
            "prior_batch_id": batch.batch_id,
            "prior_job": prior,
            "prior_match": match,
            "candidate": clone,
            "now": NOW,
        }
        with repo.connect() as connection:
            connection.execute(
                "SET TRANSACTION READ ONLY" if backend == "postgres"
                else "PRAGMA query_only = ON"
            )
            return assess_workable_repost(connection, **(values | changes))

    assert assess() == "no_confirmed_receipt"
    assert assess(candidate=native_clone) == "insufficient_candidate_evidence"

    sheet.uncertain = True
    finalize_args = {"repository": repo, "batch_id": batch.batch_id, "sheets_gateway": sheet}
    assert finalize_daily_batch(**finalize_args).status == "failed"
    assert assess() == "no_confirmed_receipt"
    assert finalize_daily_batch(**finalize_args).status == "delivered"

    # A thin later observation removes the original job's semantic key from
    # inventory. The separate batch evidence must still authenticate the snapshot.
    overwritten = with_synthetic_direct_application(posting(CODE, created="2026-12-10"))
    repo.upsert_jobs([overwritten])
    repo.upsert_jobs([clone])
    assert repo.delivery_group_id(prior.id) != repo.delivery_group_id(clone.id)
    assert not repo.is_exported(clone.id, CLIENT, destination.logical_uri)
    assert assess() == "review_exact_repost"
    assert assess(candidate=native_clone) == "insufficient_candidate_evidence"
    assert assess(prior_job=None) == "no_prior_snapshot"
    assert assess(prior_match=None) == "no_prior_snapshot"
    assert assess(prior_job=prior.model_copy(update={"title": "Different"})) == (
        "snapshot_does_not_match_receipt"
    )
    assert assess(prior_job=overwritten) == "different_posting_evidence"
    assert assess(now=NOW - timedelta(seconds=1)) == "no_confirmed_receipt"
    assert assess(
        now=NOW + timedelta(days=8),
        candidate=clone.model_copy(update={"posted_at": NOW + timedelta(days=7)}),
    ) == "no_confirmed_receipt"
    assert assess(now=NOW + timedelta(days=4)) == "insufficient_candidate_evidence"
    assert assess(destination=destination.model_copy(update={"client_id": "other"})) == (
        "snapshot_does_not_match_receipt"
    )
    assert assess(destination=destination.model_copy(update={"destination_id": "alternate"})) == (
        "no_confirmed_receipt"
    )
    assert assess(destination=destination.model_copy(update={"config_sha256": "f" * 64})) == (
        "no_confirmed_receipt"
    )
    assert assess(candidate=clone.model_copy(update={"region": "US-CA"})) == (
        "different_posting_evidence"
    )
    near_clone = with_synthetic_direct_application(
        posting("AB12345678", description=DESCRIPTION.replace("durable", "reliable", 1))
    )
    assert assess(candidate=near_clone) == "different_posting_evidence"
    assert assess(candidate=clone.model_copy(update={"posted_at": NOW + timedelta(seconds=1)})) == (
        "insufficient_candidate_evidence"
    )

    assert sheet.append_calls == 1
    assert len(sheet.values) == 2
    assert sheet.values[1][SHEET_COLUMNS.index("Job Link")] == frozen[0]["Job Link"]
    assert DailyBatchStore(repo).export_rows(batch.batch_id) == frozen
    assert not repo.is_exported(clone.id, CLIENT, destination.logical_uri)
    with repo.connect() as connection:
        assert connection.execute("SELECT COUNT(*) AS n FROM exports").fetchone()["n"] == 1
