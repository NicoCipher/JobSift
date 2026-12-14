"""Activation-readiness evidence for the inactive repeat-invalid planner hint."""

from datetime import UTC, datetime, timedelta

import pytest
import test_postgres_integration as postgres_fixtures
from test_shard_fanin import _registry

from job_scout import inventory_refresh
from job_scout.production_registry import ProductionTarget
from job_scout.source_discovery import overlay_admitted_targets
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.source_discovery import SourceDiscoveryStore

POSTGRES_FIXTURE = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
pytestmark = pytest.mark.skipif(
    postgres_fixtures.POSTGRES_URL != POSTGRES_FIXTURE, reason="disposable loopback PostgreSQL only",
)
disposable_postgres = postgres_fixtures.migration_database
NOW = datetime(2026, 12, 14, 5, tzinfo=UTC)
HINT = "repeat_invalid_deferred"


@pytest.fixture
def store(disposable_postgres):
    repository = PostgresRepository(disposable_postgres)
    SourceDiscoveryStore(repository)
    return InventoryRunStore(repository)


def record(store, run_id, targets, started, completed, status="invalid_target"):
    store.create(run_id=run_id, plan_id="fixture", started_at=started)
    store.persist_jobs_and_finish(
        run_id=run_id, jobs=[], memberships=[],
        target_observations=[
            (identity, "greenhouse", status, started, completed, 100, 0, 0, 0, 0)
            for identity in targets
        ],
        status="partial", completed_at=completed,
    )


def repeated(store, targets):
    for n, age in enumerate((timedelta(days=7), timedelta(days=1), timedelta(hours=1))):
        started = NOW - age
        record(store, f"invalid-{n}", targets, started, started + timedelta(seconds=1))


def states(store, registry, *, at=NOW, trial=True):
    return inventory_refresh.load_target_selection_state(
        store.repository, registry, defer_repeated_invalid_targets=trial, now=at,
    )


def test_postgres_exact_seven_day_start_boundary_in_actual_planner(store):
    registry = _registry()
    candidate = "greenhouse:a"
    repeated(store, [candidate])
    assert HINT not in states(store, registry, trial=False)[candidate]
    assert states(store, registry)[candidate][HINT] == "yes"
    assert HINT not in states(store, registry, at=NOW + timedelta(microseconds=1))[candidate]


def test_postgres_transport_scope_includes_admitted_but_not_unapproved_observations(store):
    static, dynamic, absent = "greenhouse:a", "greenhouse:fixture-admitted", "greenhouse:fixture-unapproved"
    repeated(store, [static, dynamic, absent])
    discovery = SourceDiscoveryStore(store.repository)
    discovery.observe_candidate(
        target_identity=absent, source="greenhouse", coordinates={"board": "fixture-unapproved"},
        company_hint="Synthetic discovery only",
        discovery_source="fixture", crawl_id="fixture", query_id="fixture",
        captured_at="20261214050000",
        discovered_url="https://job-boards.greenhouse.io/fixture-unapproved/jobs/1",
        observed_at=NOW,
    )
    base = _registry()
    admitted = ProductionTarget(
        target_identity=dynamic, source="greenhouse", coordinates={"board": "fixture-admitted"},
        company_hint="Synthetic admitted board",
    )
    runtime, metadata = overlay_admitted_targets(base, [admitted])
    assert metadata["dynamic_admitted_targets"] == 1
    assert set(states(store, base)) == {"greenhouse:a", "greenhouse:b"}
    current = states(store, runtime)
    assert current[static][HINT] == current[dynamic][HINT] == "yes"
    assert absent not in current

    # Normal discovery/coverage timestamps are not promoted by an invalid hint.
    ordinary = states(store, runtime, trial=False)
    assert {k: {x: y for x, y in v.items() if x != HINT} for k, v in current.items()} == ordinary


def test_postgres_readiness_gap_text_filter_can_hide_a_newer_bad_completion(store):
    base = _registry()
    target = "greenhouse:a"
    repeated(store, [target])
    recent = NOW - timedelta(minutes=1)
    record(store, "new-rate-limited", [target], recent, recent, "rate_limited")
    assert HINT not in states(store, base)[target]

    # Synthetic old/imported evidence: the core run remains committed with
    # current times, but an unusable target completion sorts below the SQL
    # time bounds. This asserts the known activation blocker, not a desired
    # behavior. Flip to a hold when the deferral query is repaired.
    with store.repository.connect() as c:
        c.execute(
            "UPDATE inventory_target_observations SET completed_at=? "
            "WHERE run_id=? AND target_identity=?",
            ("0000-invalid", "new-rate-limited", target),
        )
    assert store.get("new-rate-limited").completed_at == recent
    assert states(store, base)[target][HINT] == "yes"
