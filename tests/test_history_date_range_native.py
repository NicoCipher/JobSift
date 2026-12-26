"""Actual month projection SQL on isolated native CI database only."""
import pytest
import test_history_date_range as fixture
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401

from job_scout.service.catalog import Catalog
from job_scout.service.errors import ServiceError
from job_scout.service.queries import history_utc_key
from job_scout.service.read_store import ReadStore
from job_scout.storage.postgres import PostgresRepository


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
                    reason="native disposable PostgreSQL CI only")
def test_native_history_date_range(migration_database, monkeypatch):  # noqa: F811
    case = fixture.HistoryDateRangeTest()
    case.native_repo = PostgresRepository(migration_database, initialized_only=True)
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "postgres")
    monkeypatch.setenv("NEON_DATABASE_URL", migration_database)
    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "false")
    try:
        case.setUp()
        store = ReadStore(Catalog(case.config))
        query = {key: history_utc_key(value) for key, value in fixture.MONTH.items()}
        with pytest.raises(ServiceError, match="EVIDENCE_SCOPE_UNAVAILABLE"):
            store.history(fixture.CLIENT)
        entries = store.history(fixture.CLIENT, query=query)
        assert {entry.history_entry_id for entry in entries} == (
            {f"import-{n}" for n in range(85, 106)} | {"delivery-1", "delivery-2", "delivery-3"}
        )
        assert len(entries) == 24
        deliveries = store.history(fixture.CLIENT, query={**query, "event_type": ("delivery_event",), "destination_id": "primary"})
        assert {entry.history_entry_id for entry in deliveries} == {"delivery-1", "delivery-2", "delivery-3"}
        with case.repo.connect() as c:
            assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 4
            assert c.execute("SELECT COUNT(*) FROM group_deliveries").fetchone()[0] == 5
        # PostgreSQL may otherwise normalize out-of-month 24:00 or second 60
        # while Python rejects them. They must be included as uncertain evidence
        # and hold the dated projection, not become a false empty result.
        for malformed in ("not-a-timestamp", "2026-12-15T24:00:00+00:00", "2026-12-15T23:59:60+00:00",
                          "2026-12-15T00:00:00+01:99"):
            with case.repo.connect() as c:
                c.execute("UPDATE exports SET exported_at=? WHERE job_id='fixture-job-0'", (malformed,))
            with pytest.raises(ServiceError, match="EVIDENCE_SCOPE_UNAVAILABLE"):
                store.history(fixture.CLIENT, query=query)
    finally:
        case.doCleanups()
