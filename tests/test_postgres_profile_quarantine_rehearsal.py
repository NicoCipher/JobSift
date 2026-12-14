"""Real PostgreSQL rehearsal; no runtime imports, CLI or deployed migration."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from urllib.parse import quote
from uuid import uuid4

import pytest
from test_delivery_profile_release_guards import make_job, prepare, setup_profile
from test_file_plan_alias_rehearsal import LostReply
from test_postgres_integration import POSTGRES_URL, _bootstrap_schema

from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.export.batch_sheets import sheet_destination
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres import PostgresRepository

SQL = Path("validation/profile_writer_quarantine_v1/fixture_only.sql")
ERROR = "fixture profile writer quarantine"
CI_SERVICE = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
pytestmark = pytest.mark.skipif(POSTGRES_URL != CI_SERVICE, reason="disposable local CI service only")

_INSERT = """
    INSERT INTO daily_batches(batch_id,client_id,destination,idempotency_key,requested_quota,
        selected_count,shortfall,status,assembled_at,request_json,counts_json,dedupe_version)
    VALUES (%s,%s,%s,%s,1,0,1,'prepared',%s,'{}','{}','fixture')"""


@pytest.fixture
def isolated_repo(monkeypatch):
    import psycopg
    from psycopg import sql

    monkeypatch.delenv("JOBSIFT_STRICT_DELIVERY_BINDING", raising=False)
    name = f"jobsift_fence_fixture_{uuid4().hex}"
    dsn = f"{POSTGRES_URL.rsplit('/', 1)[0]}/{name}"
    with psycopg.connect(POSTGRES_URL, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        _bootstrap_schema(dsn)
        with psycopg.connect(dsn) as c:
            c.execute(SQL.read_text(encoding="utf-8"))
        yield PostgresRepository(dsn)
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as c:
            c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _arm_in_fixture(repo, expected, registration, *, before_profile_lock=None):
    """Never call from the runtime; take the exact existing prep/finalize writer lock."""
    with repo.connect() as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        c.execute("BEGIN IMMEDIATE")
        if before_profile_lock is not None:
            before_profile_lock()
        current = c.execute(
            "SELECT * FROM client_delivery_profiles "
            "WHERE client_id=? AND destination_id=? FOR UPDATE",
            (expected.client_id, expected.destination_id),
        ).fetchone()
        if current is None or ClientDeliveryProfileStore._from_row(current) != expected:
            return "profile_changed"
        registered = c.execute(
            "SELECT status,config_sha256 FROM client_sheet_destinations "
            "WHERE client_id=? AND destination_id=? FOR UPDATE",
            (expected.client_id, expected.destination_id),
        ).fetchone()
        if registered is None or (registered["status"], registered["config_sha256"]) != (
            "ready", registration.config_sha256,
        ):
            return "registration_changed"
        pending = c.execute(
            "SELECT 1 FROM daily_batches WHERE client_id=? AND destination IN (?,?) "
            "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
            "OR export_after_sha256 IS NOT NULL OR (status='failed' AND delivered_at IS NULL "
            "AND error LIKE 'prepared posting is no longer fresh at delivery:%')) LIMIT 1",
            (expected.client_id, registration.logical_uri,
             sheet_destination(registration.spreadsheet_id, registration.tab_name)),
        ).fetchone()
        if pending is not None:
            return "unresolved"
        armed = c.execute(
            "UPDATE client_delivery_profiles SET validation_writer_quarantine=TRUE "
            "WHERE client_id=? AND destination_id=? AND NOT validation_writer_quarantine",
            (expected.client_id, expected.destination_id),
        )
        return "armed" if armed.rowcount == 1 else "already_armed"


def _insert(c, batch_id, client, uri):
    c.execute(_INSERT, (batch_id, client, uri, batch_id, datetime.now(UTC).isoformat()))


def test_real_old_prepare_and_finalize_are_quarantined_without_env(isolated_repo):
    import psycopg

    repo = isolated_repo
    gateway, destination, profiles, profile = setup_profile(repo, gateway=LostReply())
    store = DailyBatchStore(repo)
    # With no marker (and no environment binding), ordinary preparation works.
    batch = prepare(repo, destination, [make_job("fixture-landing", "Test")])
    assert _arm_in_fixture(repo, profile, destination) == "unresolved"
    old = {
        "repository": repo, "batch_id": batch.batch_id,
        "expected_generation_id": batch.generation_id, "sheets_gateway": gateway,
    }
    assert finalize_daily_batch(**old).status == "failed"
    assert gateway.calls == 1
    pending = store.export_journal(batch.batch_id)
    assert _arm_in_fixture(repo, profile, destination) == "unresolved"
    assert store.export_journal(batch.batch_id) == pending
    assert finalize_daily_batch(**old, reconcile_only=True).status == "delivered"

    # Existing failed, unjournaled generation is not allowed to start a send
    # after arming; the fixture does not erase its generation or error.
    halted = prepare(
        repo, destination, [make_job("fixture-retry", "Retry")], idempotency_key="retry"
    )
    failed = store.fail(halted.batch_id, RuntimeError("fixture pre-journal failure"))
    assert _arm_in_fixture(repo, profile, destination) == "armed"
    assert _arm_in_fixture(repo, profile, destination) == "already_armed"
    with pytest.raises(sqlite3.DatabaseError, match=ERROR):
        prepare(repo, destination, [make_job("fixture-late", "Late")], idempotency_key="late")
    with pytest.raises(sqlite3.DatabaseError, match=ERROR):
        finalize_daily_batch(
            repository=repo, batch_id=halted.batch_id,
            expected_generation_id=halted.generation_id, sheets_gateway=gateway,
        )
    assert store.get(halted.batch_id) == failed
    with psycopg.connect(repo.database_url) as c:
        with pytest.raises(psycopg.Error, match=ERROR):
            c.execute("DELETE FROM daily_batches WHERE batch_id=%s", (halted.batch_id,))
        c.rollback()
    assert store.export_journal(batch.batch_id) == pending
    assert finalize_daily_batch(**old, reconcile_only=True).status == "delivered"
    assert gateway.calls == 1
    assert profiles.get(profile.client_id, profile.destination_id) == profile
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 1

    # Logical and physical old request shapes both get the same exact lock.
    for uri in (destination.logical_uri, sheet_destination(destination.spreadsheet_id, "Jobs")):
        with psycopg.connect(repo.database_url) as c:
            with pytest.raises(psycopg.Error, match=ERROR):
                _insert(c, "legacy-target", profile.client_id, uri)
            c.rollback()
    for attempted_move in (
        "UPDATE client_sheet_destinations SET tab_name='fixture-new-tab' ",
        "DELETE FROM client_sheet_destinations ",
        "UPDATE client_delivery_profiles SET validation_writer_quarantine=FALSE ",
        "DELETE FROM client_delivery_profiles ",
    ):
        with psycopg.connect(repo.database_url) as c:
            with pytest.raises(psycopg.Error, match=ERROR):
                c.execute(
                    attempted_move + "WHERE client_id=%s AND destination_id=%s",
                    (profile.client_id, profile.destination_id),
                )
            c.rollback()

    with psycopg.connect(repo.database_url) as c:
        _insert(c, "other-client", "fixture-other-client", destination.logical_uri)
        _insert(c, "other-route", profile.client_id, "client-sheet://fixture-sibling")
        tab = "Fixture tab + å/"
        assert c.execute(
            "SELECT public.validation_profile_fence_uri_component(%s)", (tab,),
        ).fetchone()[0] == quote(tab, safe="")



def test_arm_waits_for_a_direct_old_writer_then_sees_its_pending_row(isolated_repo):
    import psycopg

    repo = isolated_repo
    _, destination, _, profile = setup_profile(repo)
    started = Event()
    with psycopg.connect(repo.database_url) as old, ThreadPoolExecutor(max_workers=1) as pool:
        # No JobSift advisory lock or env. The enforced trigger has already
        # acquired the shared profile/registration row locks in this transaction.
        _insert(old, "fixture-before-arm", profile.client_id, destination.logical_uri)
        result = pool.submit(
            _arm_in_fixture, repo, profile, destination, before_profile_lock=started.set,
        )
        try:
            assert started.wait(5)
            assert not result.done()
        finally:
            old.commit()
        assert result.result(timeout=7) == "unresolved"
    with repo.connect() as c:
        condition = c.execute(
            "SELECT validation_writer_quarantine FROM client_delivery_profiles "
            "WHERE client_id=? AND destination_id=?",
            (profile.client_id, profile.destination_id),
        ).fetchone()
        assert condition[0] is False


@pytest.mark.parametrize(
    ("isolation", "error_code"),
    [("READ COMMITTED", "55000"), ("REPEATABLE READ", "40001"), ("SERIALIZABLE", "40001")],
)
def test_pre_marker_database_snapshot_cannot_prepare_after_arming(isolated_repo, isolation, error_code):
    import psycopg
    from psycopg import IsolationLevel

    repo = isolated_repo
    _, destination, _, profile = setup_profile(repo)
    with (
        psycopg.connect(repo.database_url) as old,
        psycopg.connect(repo.database_url) as old_registration,
    ):
        for c in (old, old_registration):
            c.isolation_level = IsolationLevel[isolation.replace(" ", "_")]
            row = c.execute(
                "SELECT validation_writer_quarantine FROM client_delivery_profiles "
                "WHERE client_id=%s AND destination_id=%s",
                (profile.client_id, profile.destination_id),
            ).fetchone()
            assert row == (False,)
        assert _arm_in_fixture(repo, profile, destination) == "armed"
        with pytest.raises(psycopg.Error) as refused:
            _insert(old, "late-with-old-snapshot", profile.client_id, destination.logical_uri)
        assert refused.value.sqlstate == error_code
        old.rollback()
        with pytest.raises(psycopg.Error) as refused_move:
            old_registration.execute(
                "UPDATE client_sheet_destinations SET tab_name='fixture-old-client' "
                "WHERE client_id=%s AND destination_id=%s",
                (profile.client_id, profile.destination_id),
            )
        assert refused_move.value.sqlstate == error_code
        old_registration.rollback()
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM daily_batches").fetchone()[0] == 0
