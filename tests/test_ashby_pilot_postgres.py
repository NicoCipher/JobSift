"""Pilot's additional read paths on the CI disposable PostgreSQL service."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_pilot_attribution import fixture
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout.pilot_attribution import eligible_counts, read_evidence
from job_scout.storage.inventory_runs import InventoryRunStore, bounded_ashby_pilot_hints
from job_scout.storage.postgres import PostgresRepository

__all__ = ["migration_database"]


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="disposable local CI service only",
)
def test_bound_real_postgres_history_and_attribution_query(migration_database, monkeypatch):
    repository = PostgresRepository(migration_database, initialized_only=True)
    store = InventoryRunStore(repository)
    now = datetime.now(UTC)
    invalid, temporary, nonashby = "ashby:broken", "ashby:temporary", "lever:other"
    for i in range(3):
        end = now - timedelta(hours=4-i)
        start = end - timedelta(seconds=1)
        name = f"pilot-history-{i}"
        store.create(run_id=name, plan_id="fixture", started_at=start)
        store.persist_jobs_and_finish(
            run_id=name, jobs=[], memberships=[], status="partial", completed_at=end,
            target_observations=[
                (invalid, "ashby", "invalid_target", start, end, 1, 0, 0, 0, 0),
                (temporary, "ashby", "rate_limited" if i==2 else "invalid_target",
                 start, end, 1, 0, 0, 0, 0),
                (nonashby, "lever", "invalid_target", start, end, 1, 0, 0, 0, 0),
            ],
        )
    with repository.connect() as connection:
        assert bounded_ashby_pilot_hints(connection, approved={
            invalid: "ashby", temporary: "ashby"}, now=now) == {invalid: "ashby"}
        monkeypatch.setattr("job_scout.repeat_invalid_pilot.RESULT_CAP", 1)
        assert bounded_ashby_pilot_hints(connection, approved={invalid: "ashby"}, now=now) == {}
        # This runs the full actual report SQL against the real schema, with no real jobs.
        assert read_evidence(connection, jobs={"fixture": None}, batches={"US": "fixture-batch"},
                             fan=SimpleNamespace(run_id="fixture", collection_started_at=now),
                             replacement_routes=["ashby:replacement"]) == []

    job, fan, row = fixture()
    inventory_id = "fixture"
    store.create(run_id=inventory_id, plan_id="fixture", started_at=fan.collection_started_at)
    store.persist_jobs_and_finish(
        run_id=inventory_id, jobs=[job],
        memberships=[("ashby:replacement", job)], status="success",
        completed_at=fan.persisted_at,
    )
    fan.run_id = inventory_id
    with repository.connect() as connection:
        group = connection.execute(
            "SELECT group_id FROM posting_delivery_groups WHERE job_id=?", (job.id,)
        ).fetchone()["group_id"]
        # Make deterministic exact collection window for the synthetic stored job.
        connection.execute("UPDATE jobs SET first_seen_at=? WHERE id=?",
                           (fan.persisted_at.isoformat(),job.id))
        connection.execute(
            "INSERT INTO daily_batches(batch_id,client_id,destination,idempotency_key,"
            "requested_quota,selected_count,shortfall,status,assembled_at,request_json,"
            "counts_json,dedupe_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("batch","client","destination","unique",1,0,1,"prepared",row["assembled_at"],
             json.dumps({"freshness_evaluated_at":row["evaluated_at"],
                         "original_publication_proofs":[row["proof"]]}),"{}","fixture"),
        )
        connection.execute("INSERT INTO daily_batch_candidates VALUES (?,?,?,?,?,?)",
                           ("batch",job.id,group,"fixture","strong_match","outside_quota"))
        rows = read_evidence(connection, jobs={job.id:job}, batches={"US":"batch"},
                             fan=fan,replacement_routes=["ashby:replacement"])
        assert eligible_counts(rows, {job.id:job}, {"US":"batch"}, [], fan)["verified_new"] == {
            "US": 1,
        }
