"""Activation-readiness evidence for the inactive repeat-invalid planner hint."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
import test_postgres_integration as postgres_fixtures
from test_shard_fanin import _registry

from job_scout import inventory_refresh
from job_scout.production_registry import ProductionTarget, canonical_json
from job_scout.source_discovery import overlay_admitted_targets
from job_scout.storage import inventory_runs
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

POSTGRES_FIXTURE = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
disposable_postgres = postgres_fixtures.migration_database
NOW = datetime(2026, 12, 14, 5, tzinfo=UTC)
HINT = "repeat_invalid_deferred"


@pytest.fixture(params=[
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.skipif(
        postgres_fixtures.POSTGRES_URL != POSTGRES_FIXTURE, reason="disposable loopback PostgreSQL only",
    )),
])
def store(request, tmp_path, monkeypatch):
    if request.param == "postgres":
        repository = PostgresRepository(request.getfixturevalue("disposable_postgres"))
    else:
        monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
        monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
        repository = SQLiteRepository(tmp_path / "exact-evidence.sqlite")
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


def test_exact_seven_day_start_boundary_in_actual_planner(store):
    registry = _registry()
    candidate = "greenhouse:a"
    repeated(store, [candidate])
    assert HINT not in states(store, registry, trial=False)[candidate]
    assert states(store, registry)[candidate][HINT] == "yes"
    assert HINT not in states(store, registry, at=NOW + timedelta(microseconds=1))[candidate]


def test_transport_scope_includes_admitted_but_not_unapproved_observations(store):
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


def test_malformed_newer_completion_cannot_hide_an_intervening_throttle(store):
    base = _registry()
    target = "greenhouse:a"
    other = "greenhouse:b"
    repeated(store, [target, other])
    recent = NOW - timedelta(minutes=1)
    record(store, "new-rate-limited", [target], recent, recent, "rate_limited")
    assert HINT not in states(store, base)[target]

    # The committed parent remains recent. Its malformed target completion
    # would have sorted below a textual SQL lower bound.
    with store.repository.connect() as c:
        c.execute(
            "UPDATE inventory_target_observations SET completed_at=? "
            "WHERE run_id=? AND target_identity=?",
            ("0000-invalid", "new-rate-limited", target),
        )
    assert store.get("new-rate-limited").completed_at == recent
    actual = states(store, base)
    assert HINT not in actual[target]
    assert actual[other][HINT] == "yes"


def test_recent_valid_offset_is_ranked_by_time_not_its_text(store):
    target = "greenhouse:a"
    repeated(store, [target])
    newest = (NOW - timedelta(minutes=1)).astimezone(timezone(timedelta(hours=-10)))
    record(store, "offset-throttle", [target], newest, newest, "rate_limited")
    assert HINT not in states(store, _registry())[target]


def test_tie_with_the_fourth_attempt_has_no_chronological_proof(store):
    target = "greenhouse:a"
    repeated(store, [target])
    started = NOW - timedelta(days=7)
    record(store, "tied-throttle", [target], started, started + timedelta(seconds=1), "rate_limited")
    assert HINT not in states(store, _registry())[target]


def test_evidence_cap_holds_only_its_overflow_route(store, monkeypatch):
    target, other = "greenhouse:a", "greenhouse:b"
    repeated(store, [target, other])
    old = NOW - timedelta(days=10)
    record(store, "extra-history", [target], old, old)
    monkeypatch.setattr(inventory_runs, "_REPEAT_INVALID_ROUTE_LIMIT", 3)
    actual = states(store, _registry())
    assert HINT not in actual[target]
    assert actual[other][HINT] == "yes"


def test_default_does_not_open_trial_scan_and_state_bytes_match_explicit_off(store, monkeypatch):
    baseline = _registry()
    repeated(store, ["greenhouse:a"])

    def forbidden(*_args, **_kwargs):
        pytest.fail("default planning must not read trial evidence")

    monkeypatch.setattr(inventory_refresh, "recently_persistent_invalid_targets", forbidden)
    default = inventory_refresh.load_target_selection_state(store.repository, baseline)
    assert canonical_json(default) == canonical_json(states(store, baseline, trial=False))


@pytest.mark.parametrize("status", [
    "success", "partial", "rate_limited", "forbidden", "parse_failure",
    "network_failure", "provider_error", "authentication_failure",
])
def test_newer_noninvalid_receipt_ends_three_strike_cooldown(store, status):
    target = "greenhouse:a"
    repeated(store, [target])
    assert HINT in states(store, _registry())[target]
    newest = NOW - timedelta(minutes=1)
    record(store, "newer-observation", [target], newest, newest, status)
    assert HINT not in states(store, _registry())[target]


def test_twelve_hour_boundary_keeps_manual_day_unchanged(store):
    target = "greenhouse:a"
    for n, age in enumerate((timedelta(days=2), timedelta(days=1), timedelta(hours=1))):
        started = NOW - age
        record(store, f"boundary-{n}", [target], started, started + timedelta(seconds=1))
    latest = NOW - timedelta(hours=1) + timedelta(seconds=1)
    expiry = latest + timedelta(hours=12)
    with store.repository.connect() as c:
        hints = inventory_runs.recently_persistent_invalid_targets
        assert hints(c, now=latest + timedelta(hours=6)) == {target: "greenhouse"}
        assert hints(c, now=expiry - timedelta(microseconds=1)) == {target: "greenhouse"}
        assert hints(c, now=expiry) == {}
        assert hints(c, now=expiry, manual_day=True) == {target: "greenhouse"}
        assert hints(c, now=latest + timedelta(hours=24), manual_day=True) == {}
