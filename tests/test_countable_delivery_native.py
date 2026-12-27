"""Native disposable one-session compact publication; no live transport or Sheet."""
import hashlib
import os
import socket
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_postgres_integration import migration_database  # noqa: F401
from test_private_delivery_receiver import BOARD, CANONICAL, FORM, POST, Gateway

from job_scout.application_proof import probe_application
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.models import Job, SearchBrief
from job_scout.exact_core_posting import (
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
)
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.private_delivery_evidence import utc_text
from job_scout.private_delivery_receiver import (
    PrivateDeliveryFixtureScope,
    _stage_compact_fixture,
    fixture_scope_sha256,
)
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.source_discovery import SourceDiscoveryStore

# Gate before pytest resolves the destructive migration_database fixture. Only
# the known disposable CI loopback service (or explicit identical local test)
# is admitted; never use an arbitrary DB URL, even if it is on loopback.
_LOCAL_ADMIN = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
_LOCAL_DB = "postgresql://postgres:postgres@127.0.0.1:5432/jobsift_migration_ci"
_FORBIDDEN_ENV = {
    "NEON_DATABASE_URL", "DATABASE_URL", "TURSO_DATABASE_URL",
    "TURSO_AUTH_TOKEN", "GOOGLE_SERVICE_ACCOUNT_JSON",
}
pytestmark = pytest.mark.skipif(
    os.getenv("JOBSIFT_TEST_POSTGRES_URL") != _LOCAL_ADMIN
    or not (os.getenv("GITHUB_ACTIONS") == "true" or os.getenv("JOBSIFT_COUNTABLE_LOCAL_TEST") == "1")
    or any(name.startswith("PG") or name in _FORBIDDEN_ENV for name in os.environ),
    reason="requires explicitly authorized sterile disposable loopback PostgreSQL CI service",
)


def test_native_counted_compact_stage_and_release(migration_database, monkeypatch):  # noqa: F811
    """Exercise the existing native stage and writer, not a hosted receiver."""
    import psycopg
    from psycopg.rows import dict_row

    assert migration_database == _LOCAL_DB
    assert not any(name.startswith("PG") or name in _FORBIDDEN_ENV for name in os.environ)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")

    def deny_python_transport(*_args, **_kwargs):
        raise AssertionError("Python network forbidden in native test")

    # Native libpq uses the exact numeric loopback DSN; deny all Python
    # socket traffic so incidental HTTP/Google connections cannot escape.
    monkeypatch.setattr(socket.socket, "connect", deny_python_transport)
    monkeypatch.setattr(socket, "getaddrinfo", deny_python_transport)
    now = datetime.now(UTC)
    posted = now - timedelta(hours=8)
    brief = SearchBrief.model_validate({
        "client_id": "native-counted-fixture", "target_roles": ["Software Engineer"],
        "target_market": {"countries": ["United States"], "intent": "must", "unknown_policy": "review"},
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "review"},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
        "preferred_terms": [],
    })
    calls = []

    def employer(request):
        calls.append(request.url.host)
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={
                "id": POST, "name": "Senior Software Engineer", "active": True,
                "releasedDate": posted.isoformat(), "postingUrl": CANONICAL,
                "applyUrl": CANONICAL + "/apply", "company": {"identifier": BOARD, "name": "Fictional"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Develop software remotely. " + "Build software. " * 40}}},
            })
        assert request.url.host == "jobs.smartrecruiters.com"
        return httpx.Response(200, text=FORM, headers={"Content-Type": "text/html"})

    physical = []

    def controlled(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == _LOCAL_DB
        physical.append(1)
        return psycopg.connect(_LOCAL_DB, **kwargs)

    gateway = Gateway()
    session = SequentialCountedRepositorySession(
        controlled_connector=controlled, database_url=_LOCAL_DB, row_factory=dict_row,
        clock=time.monotonic, deadline=time.monotonic() + 60, max_leases=64,
    )
    with session, httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as ats:
        repo = PostgresRepository(_LOCAL_DB, initialized_only=True)
        destination = ClientSheetDestinationStore(repo).register_google_sheet(
            client_id=brief.client_id, destination_id="fixture-dest", display_name="Fixture",
            spreadsheet="fixture-sheet", tab_name="Jobs",
            column_mapping={"Job Title": "Role", "Company Name": "Company", "Job Link": "URL"},
            gateway=gateway,
        )
        profiles = ClientDeliveryProfileStore(repo)
        profile = profiles.upsert(
            client_id=brief.client_id, destination_id=destination.destination_id,
            sourcing_plan_id="fixture-plan", daily_quota=1, timezone="UTC",
            status="paused", delivery_mode="review",
        )
        managed = OperatorClientStore(repo).upsert(
            client_id=brief.client_id, display_name="Fixture", destination_id=destination.destination_id,
            destination_name="Fixture", sourcing_plan_id="fixture-plan", brief=brief,
        )
        profile = profiles.update_controls(profile, status="active")
        expiry = now + timedelta(minutes=10)
        scope = PrivateDeliveryFixtureScope(
            1, 1, "a" * 40, hashlib.sha256(b"synthetic stage test").hexdigest(), str(uuid4()),
            utc_text(expiry), 2, brief.client_id, delivery_profile_control_id(brief.client_id, destination.destination_id),
            destination.destination_id, destination.config_sha256, destination.spreadsheet_id, destination.sheet_id,
            _stable_brief_fingerprint(brief), "smartrecruiters", BOARD, "Fictional",
            allow_compact_prepare=True, managed_revision=managed.brief_revision,
            managed_brief_sha256=managed.brief_sha256,
        )
        grant = {"grant_id":scope.grant_id,"policy_sha256":fixture_scope_sha256(scope),
                 "expires_at":expiry,"max_requests":2,"now":now}
        assert SourceDiscoveryStore(repo).claim_publication_grant(**grant)
        assert not SourceDiscoveryStore(repo).claim_publication_grant(**grant)

        # Mock employer verification is unchanged. This tests only the
        # compact stage's native transaction sequence, not hosted authority.
        observed = observe_exact_core_posting(
            ExactPostingRequest({"source": "smartrecruiters", "coordinates": {"board": BOARD}}, "Fictional", POST, None),
            origin=DiscoveryOrigin("headcountlabs", "fixture-record", {}), client=ats, now=now,
        )
        detail_at = datetime.now(UTC)
        assert observed.job is not None and observed.status == "verified"
        assert observed.freshness_status == "fresh_72h"
        match = match_job(observed.job, brief)
        assert match.decision.value == "possible_match"
        form = probe_application(observed.job, ats, remaining_requests=1, retain_observed_form_url=True)
        form_at = datetime.now(UTC)
        assert form.status == "visible_application_controls" and len(calls) == 2
        batch = _stage_compact_fixture(
            repository=repo, job=observed.job, match=match, brief=brief, scope=scope,
            expiry=expiry, form=form, now=now, detail_observed_at=detail_at,
            form_observed_at=form_at, source_record_id="fixture-record",
        )
        assert batch.selected_count == 1
        with repo.connect() as connection:
            row = connection.execute("SELECT payload_json FROM jobs WHERE id=?", (observed.job.id,)).fetchone()
        stored = Job.model_validate_json(row["payload_json"])
        assert stored.description_text is None and stored.description_html is None
        checked, _, remaining = profiles.guard_batch_release(profile, batch.batch_id, gateway=gateway)
        assert checked.generation_id == batch.generation_id and remaining == 1
        # A write that succeeds but loses its reply must retain the first
        # durable journal transaction. The same generation reconciles only.
        gateway.lose_ack = True
        uncertain = finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
            sheets_gateway=gateway,
        )
        assert uncertain.status != "delivered" and gateway.appends == 1
        delivered = finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
            sheets_gateway=gateway,
        )
        assert delivered.status == "delivered" and gateway.appends == 1
        replay = finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, expected_generation_id=batch.generation_id,
            sheets_gateway=gateway,
        )
        assert replay.status == "delivered" and gateway.appends == 1
        paused = profiles.update_controls(profile, status="paused")
        assert paused.status == "paused"
        assert len(physical) == 1 and 4 < session._leases <= 64
    assert len(physical) == 1 and session._raw.closed
