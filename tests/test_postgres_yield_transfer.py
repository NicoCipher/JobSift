"""Exercise planner projection against disposable PostgreSQL."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from test_postgres_integration import POSTGRES_URL, migration_database
from test_yield_scheduling import BRIEF, _job, _small_greenhouse_registry

from job_scout import yield_scheduling as lane
from job_scout.domain.models import RemoteStatus
from job_scout.search_brief import load_search_brief
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.postgres import PostgresRepository

__all__ = ["migration_database"]
pytestmark = pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="disposable local CI service only",
)


def test_yield_projection_preserves_rank_inputs_and_avoids_unused_payload_transfer(migration_database, monkeypatch):
    repo = PostgresRepository(migration_database)
    store = InventoryRunStore(repo)
    registry = _small_greenhouse_registry(1)
    target = registry.targets[0]
    observed = datetime(2026, 12, 5, 12, tzinfo=UTC)
    jobs = [
        _job(
            job_id,
            title="Software Engineer",
            country=country,
            remote=RemoteStatus.REMOTE,
            posted_at=observed - timedelta(hours=age),
        ).model_copy(update={
            "description_html": "<p>" + "A" * 16_000 + "</p>",
            "raw_metadata": {"provider_value": "retained" * 4_000, "nested": {"description": "unused"}},
        })
        for job_id, country, age in [
            ("fresh", "United States", 2),
            ("wrong-region", "India", 1),
            ("old", "United States", 30),
        ]
    ]
    store.create(run_id="yield-transfer", plan_id="plan", started_at=observed)
    store.persist_jobs_and_finish(
        run_id="yield-transfer",
        jobs=jobs,
        memberships=[(target.target_identity, job) for job in jobs],
        target_observations=[
            (target.target_identity, target.source, "success", observed, observed, 100, 3, 3, 3, 1)
        ],
        status="success",
        completed_at=observed,
    )

    def signals():
        return lane.load_target_yield_state(repo, registry, [load_search_brief(BRIEF)], now=observed)

    with monkeypatch.context() as m:
        m.setattr(lane, "_POSTGRES_YIELD_PAYLOAD_SQL", lane._FULL_YIELD_PAYLOAD_SQL)
        baseline = signals()
    assert signals() == baseline
    assert baseline[target.target_identity].fresh_jobs == 2
    assert baseline[target.target_identity].eligible_fresh_jobs == 1

    at = (observed - timedelta(hours=72)).isoformat()
    with repo.connect() as c:
        full = c.execute(lane._FULL_YIELD_PAYLOAD_SQL, (at,)).fetchall()
        lean = c.execute(lane._POSTGRES_YIELD_PAYLOAD_SQL, (at,)).fetchall()
    assert sum(len(row["payload_json"].encode()) for row in lean) < sum(
        len(row["payload_json"].encode()) for row in full
    ) / 4
    for row in lean:
        clean = json.loads(row["payload_json"])
        assert "description_html" not in clean
        assert "raw_metadata" not in clean
    for row in full:
        assert json.loads(row["payload_json"])["raw_metadata"]["provider_value"] == "retained" * 4_000

    # Preserve failures rather than silently replacing invalid metadata with {}.
    for invalid in (None, ["invalid"], "invalid", 17):
        bad = jobs[0].model_dump(mode="json")
        bad["raw_metadata"] = invalid
        with repo.connect() as c:
            c.execute("UPDATE jobs SET payload_json=? WHERE id='fresh'", (json.dumps(bad),))
            projected = c.execute(lane._POSTGRES_YIELD_PAYLOAD_SQL, (at,)).fetchall()
        assert json.loads(projected[0]["payload_json"])["raw_metadata"] == invalid
        with pytest.raises(ValidationError, match="raw_metadata"):
            signals()

    # Absent metadata retains Job's original default and matching behavior.
    bad = jobs[0].model_dump(mode="json")
    del bad["raw_metadata"]
    with repo.connect() as c:
        c.execute("UPDATE jobs SET payload_json=? WHERE id='fresh'", (json.dumps(bad),))
    assert signals() == baseline

    bad = jobs[0].model_dump(mode="json")
    bad["raw_metadata"]["provider_value"] = "before\x00after"
    with repo.connect() as c:
        c.execute("UPDATE jobs SET payload_json=? WHERE id='fresh'", (json.dumps(bad),))
        fallback = c.execute(lane._POSTGRES_YIELD_PAYLOAD_SQL, (at,)).fetchall()
    assert json.loads(fallback[0]["payload_json"]) == bad
    assert signals() == baseline

    bad["raw_metadata"] = {}
    bad["description_html"] = 17
    with repo.connect() as c:
        c.execute("UPDATE jobs SET payload_json=? WHERE id='fresh'", (json.dumps(bad),))
    with pytest.raises(ValidationError, match="description_html"):
        signals()
