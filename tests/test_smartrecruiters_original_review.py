"""Offline reproducible SmartRecruiters re-release and original-age review boundary."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401

from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import CollectionStatus, MatchDecision, SearchBrief, SourceTarget
from job_scout.incremental_collection import snapshot_incremental_target_state
from job_scout.matching.matcher import match_job
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.review_snapshot import review_snapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.sqlite import SQLiteRepository, compatible_row_factory

_BOARD = "fixturesr"
_CLIENT = "sr-proof-fixture"
_DESTINATION = "fixture-jobs"
_ID = "701"
_LINK = f"https://jobs.smartrecruiters.com/{_BOARD}/{_ID}-fixture-software-engineer"


class MemoryRepository(SQLiteRepository):
    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, uri=True)) as connection:
            connection.row_factory = compatible_row_factory
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                yield connection


@pytest.fixture(params=["sqlite", "postgres"])
def repository(monkeypatch, request):
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    if request.param == "postgres":
        if not POSTGRES_URL:
            pytest.skip("disposable PostgreSQL is not configured")
        yield PostgresRepository(request.getfixturevalue("migration_database"))
        return
    uri = f"file:{uuid4().hex}?mode=memory&cache=shared"
    with closing(sqlite3.connect(uri, uri=True)):
        yield MemoryRepository(uri)


def _collect(released_at, states=None):
    posting = {
        "id": _ID,
        "uuid": "8bb6399b-4300-47e7-a488-eaa7ba05d25d",
        "name": "Backend Software Engineer",
        "refNumber": "FIXTURE-701",
        "company": {"identifier": _BOARD, "name": "Fixture Company"},
        "location": {"country": "us", "remote": True},
        "releasedDate": released_at.isoformat() if released_at else None,
    }
    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert request.method == "GET" and request.url.host == "api.smartrecruiters.com"
        path = f"/v1/companies/{_BOARD}/postings"
        if request.url.path == path:
            assert request.url.params["destination"] == "PUBLIC"
            return httpx.Response(200, json={
                "limit": 100, "offset": 0, "totalFound": 1, "content": [posting],
            })
        assert request.url.path == f"{path}/{_ID}"
        return httpx.Response(200, json={
            **posting, "postingUrl": _LINK, "applyUrl": _LINK, "active": True,
            "jobAd": {"sections": {"jobDescription": {
                "text": "<p>Build backend APIs in Python. Fully remote within the United States.</p>",
            }}},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = SmartRecruitersCollector(client, incremental_states=states).collect(
            SourceTarget(board_id=_BOARD, company="Fixture Company", employer_id=_BOARD)
        )
    assert result.status is CollectionStatus.SUCCESS
    assert len(calls) == 2 and len(result.jobs) == 1
    return result.jobs[0]


def _refresh(repository, *, now, prior_date):
    prior_seen = prior_date + timedelta(minutes=1) if prior_date else now - timedelta(days=9)
    old = _collect(prior_date).model_copy(update={"discovered_at": prior_seen})
    repository.upsert_job(old)
    registry = ProductionSourceRegistry(
        registry_id="fixture",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="a" * 64,
        health_evidence_updated_at=now.isoformat(),
        target_counts_by_source={"smartrecruiters": 1},
        targets=[ProductionTarget(
            target_identity=f"smartrecruiters:{_BOARD}", source="smartrecruiters",
            coordinates={"board": _BOARD}, company_hint="Fixture Company",
        )],
    )
    states = snapshot_incremental_target_state(repository, registry)
    assert states[0].known_source_job_ids == [_ID]
    assert states[0].active_posted_at_by_source_job_id.get(_ID) == prior_date
    released = now - timedelta(hours=3)
    job = _collect(released, states)
    assert job.id == old.id
    assert job.posted_at == released
    repository.upsert_job(job)

    brief = SearchBrief(
        client_id=_CLIENT,
        target_roles=["Backend Software Engineer", "Software Engineer"],
        target_market={"intent": "must", "countries": ["United States"], "unknown_policy": "reject"},
        work_mode={"intent": "must", "modes": ["remote"], "unknown_policy": "reject"},
    )
    match = match_job(job, brief)
    assert match.decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
    repository.save_match(match)
    with repository.connect() as connection:
        row = connection.execute("SELECT first_seen_at FROM jobs WHERE id=?", (job.id,)).fetchone()
    assert datetime.fromisoformat(row["first_seen_at"]) == prior_seen
    return job


class NoSendGateway:
    def __init__(self):
        self.append_calls = 0

    def read_rows(self, spreadsheet_id, tab):
        assert (spreadsheet_id, tab) == ("fixture123", "Sheet1")
        return [["Role", "Link"]]

    read_table_rows = read_rows

    def sheet_metadata(self, spreadsheet_id):
        assert spreadsheet_id == "fixture123"
        return [{"sheet_id": 1, "title": "Sheet1"}]

    def append_rows(self, *_):
        self.append_calls += 1
        raise OSError("fixture stopped at append entry; no rows written")

    append_table_rows = append_rows


def _setup(repository, job, *, evaluated, proof):
    gateway = NoSendGateway()
    destination = ClientSheetDestinationStore(repository).register_google_sheet(
        client_id=_CLIENT, destination_id=_DESTINATION, display_name="Fixture review",
        spreadsheet="fixture123", tab_name="Sheet1", gateway=gateway,
        column_mapping={"Job Title": "Role", "Job Link": "Link"},
    )
    ClientDeliveryProfileStore(repository).upsert(
        client_id=_CLIENT, destination_id=_DESTINATION, sourcing_plan_id="fixture-plan",
        daily_quota=1, status="active", delivery_mode="review", timezone="UTC",
    )
    request = DailyBatchRequest(
        client_id=_CLIENT, destination=destination.logical_uri, destination_id=_DESTINATION,
        destination_config_sha256=destination.config_sha256, idempotency_key="fixture-prepare",
        requested_quota=1, max_posting_age_hours=72, unknown_posting_age_policy="reject",
        freshness_evaluated_at=evaluated, evidence_scope_id="fixture-scope",
        evaluation_id="fixture-evaluation", candidate_job_ids=(job.id,), completeness="complete",
        evidence_sha256=DailyBatchStore(repository).evidence_digest(_CLIENT, (job.id,)),
        original_publication_proofs=proof,
    )
    return request, gateway


@pytest.mark.parametrize("has_old_date", [True, False])
def test_rerelease_does_not_count_as_original_publication_when_opted_in(repository, has_old_date):
    now = datetime.now(UTC)
    prior = now - timedelta(days=9) if has_old_date else None
    job = _refresh(repository, now=now, prior_date=prior)
    request, gateway = _setup(repository, job, evaluated=now, proof=())
    held = prepare_daily_batch(repository=repository, request=request)
    assert held.selected_count == held.counts.stale_posting_suppressed_groups == 0
    assert held.counts.unknown_age_suppressed_groups == 1
    legacy = prepare_daily_batch(repository=repository, request=request.model_copy(update={
        "idempotency_key": "fixture-legacy", "original_publication_proofs": None,
    }))
    assert legacy.selected_count == 1
    review = review_snapshot(
        repository, profile_id=delivery_profile_control_id(_CLIENT, _DESTINATION),
        batch_id=legacy.batch_id,
    )
    assert review["safe_to_release"] is True
    assert gateway.append_calls == 0
    attempted = finalize_daily_batch(
        repository=repository, batch_id=legacy.batch_id, sheets_gateway=gateway,
    )
    assert attempted.status == "failed"
    assert gateway.append_calls == 1  # Fixture stopped at entry; no Sheet was reached.


@pytest.mark.parametrize("original_age", [71, 73])
def test_review_uses_original_age_at_the_same_gate_as_preappend(repository, original_age):
    now = datetime.now(UTC)
    original = now - timedelta(hours=original_age)
    prepared_at = now - timedelta(hours=2)
    job = _refresh(repository, now=now, prior_date=original)
    proof = OriginalPublicationProof(
        job_id=job.id, source=job.source, board=job.source_board_id,
        provider_posting_id=job.source_job_id, canonical_url=str(job.canonical_url),
        content_fingerprint=job.content_fingerprint, authority="employer_verified_first_publication",
        evidence_ref="fixture:independent employer original publication", original_at=original,
        verified_at=prepared_at,
    )
    request, gateway = _setup(repository, job, evaluated=prepared_at, proof=(proof,))
    request = request.model_copy(update={"max_posting_age_hours": 96})
    prepared = prepare_daily_batch(repository=repository, request=request)
    assert prepared.selected_count == 1
    review = review_snapshot(
        repository, profile_id=delivery_profile_control_id(_CLIENT, _DESTINATION),
        batch_id=prepared.batch_id,
    )
    still_fresh = original_age == 71
    assert review["safe_to_release"] is still_fresh
    assert review["freshness_limit_hours"] == 72
    (item,) = review["items"]
    assert item["release_ready"] is still_fresh
    assert item["posted_at"] == original.isoformat()
    assert item["age_hours"] >= original_age
    held = finalize_daily_batch(
        repository=repository, batch_id=prepared.batch_id, sheets_gateway=gateway,
    )
    assert held.status == "failed"
    if still_fresh:
        assert gateway.append_calls == 1
    else:
        assert "stale_posting" in (held.error or "")
        assert gateway.append_calls == 0
