from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout import inventory_refresh as ir
from job_scout import priority_greenhouse as gh
from job_scout.incremental_collection import IncrementalTargetState
from job_scout.production_registry import ProductionTarget
from job_scout.storage.inventory_runs import (
    _ORDINARY_INVALID_FIELDS,
    InventoryRunStore,
    _decode_ordinary_invalid_rows,
    bounded_ordinary_invalid_hints,
)
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.yield_scheduling import TargetYieldSignal

__all__ = ["migration_database"]

now = datetime.now(UTC)
provider_boards = {
    "greenhouse": [*gh.PRIORITY, *gh.DONORS, "other", "yield"],
    "ashby": ["bad", "replacement", "other"],
    "lever": ["bad", "replacement", "other"],
}
targets = [
    ProductionTarget(
        source=s,
        target_identity=(f"lever:global:{b}" if s == "lever" else f"{s}:{b}"),
        coordinates=({"instance": "global", "site": b} if s == "lever" else {"board": b}),
        company_hint=b,
    )
    for s, boards in provider_boards.items()
    for b in boards
]
base = ir.load_production_registry(Path("config/source_registries/production_active_v1.json"))
registry = base.model_copy(
    update={
        "registry_id": "synthetic-priority-parity",
        "targets": sorted(targets, key=lambda t: t.target_identity),
        "target_counts_by_source": dict(Counter(t.source for t in targets)),
    }
)
limits = {"greenhouse": 5, "ashby": 1, "lever": 1}


def signal(s, b, n):
    return TargetYieldSignal(
        target_identity=f"{s}:{b}",
        source=s,
        observations=1,
        fresh_jobs=n,
        eligible_fresh_jobs=n,
        eligible_observations=1,
    )


def selected(s):
    return {t.target_identity for t in s.targets}


def nonal(subset):
    return {t.target_identity for t in subset.targets if t.source not in {"ashby", "lever"}}


def test_bounded_ordinary_backoff_preserves_priority_and_bonus(tmp_path):
    repo = SQLiteRepository(tmp_path / "fixture.sqlite3")
    ir.SourceDiscoveryStore(repo)
    runs = InventoryRunStore(repo)

    def record(i, identity, age, status):
        completed = now - timedelta(hours=age)
        started = completed - timedelta(seconds=3)
        runs.create(run_id=i, plan_id="synthetic", started_at=started)
        runs.persist_jobs_and_finish(
            run_id=i,
            jobs=[],
            memberships=[],
            target_observations=[
                (identity, identity.split(":")[0], status, started, completed, 100, 0, 0, 0, 0)
            ],
            status="success" if status == "success" else "partial",
            completed_at=completed,
        )

    for identity in ["ashby:bad", "lever:global:bad", *[f"greenhouse:{b}" for b in gh.DONORS]]:
        for n, age in enumerate([10, 6, 2]):
            record(identity + str(n), identity, age, "invalid_target")
    for identity in ["ashby:replacement", "lever:global:replacement"]:
        record(identity, identity, 4, "success")
    for identity in ["ashby:other", "lever:global:other", "greenhouse:yield"]:
        record(identity, identity, 1, "success")
    state = ir.load_target_selection_state(repo, registry)
    # Synthetic due ordering for GH priority, aligned with existing priority test.
    for b in gh.PRIORITY:
        state["greenhouse:" + b]["first_discovered_at"] = now.isoformat()
    scope = ir._pinned_static_repeat_invalid_scope(registry, registry, [])
    approved = {
        t.target_identity: t.source
        for t in registry.targets
        if t.source in {"ashby", "lever"} and t.target_identity in scope
    }
    with repo.connect() as con:
        hints = bounded_ordinary_invalid_hints(con, approved=approved, now=now)
    assert hints == {"ashby:bad": "ashby", "lever:global:bad": "lever"}, hints
    signals = {"greenhouse:yield": signal("greenhouse", "yield", 1)}
    ats = [
        IncrementalTargetState(source=t.source, board_id=t.source_target().board_id)
        for t in targets
        if t.source == "greenhouse"
    ]
    plan_args = {
        "registry": registry,
        "cohort": 0,
        "limits": limits,
        "yield_state": signals,
        "yield_extra_budget": 1,
        "incremental_target_state": ats,
        "priority_repository": repo,
    }
    stats = {}
    before, before_subset, before_manifest = ir.build_refresh_plan(
        **plan_args, selection_state=state, ordinary_backoff_stats=stats
    )
    assert stats == {"attempted": 0, "hinted": 0, "applied": 0, "reason": "not_eligible"}
    after, after_subset, after_manifest = ir.build_refresh_plan(
        **plan_args, selection_state=state, ordinary_repeat_invalid_scope=scope, ordinary_backoff_stats=stats
    )
    assert stats == {"attempted": 2, "hinted": 2, "applied": 2, "reason": "applied"}
    assert (
        before.priority_greenhouse_swaps
        == after.priority_greenhouse_swaps
        == {"reddit": "cocoon", "impiricus": "coverahealth"}
    )
    assert (
        nonal(before_subset) == nonal(after_subset) and before.total_targets == after.total_targets
    )
    assert selected(before_subset) - selected(after_subset) == set(hints)
    assert selected(after_subset) - selected(before_subset) == {
        "ashby:replacement",
        "lever:global:replacement",
    }
    assert (
        before.total_shards
        == after.total_shards
        == len(before_manifest.shards)
        == len(after_manifest.shards)
    )
    assert before_subset.target_counts_by_source == after_subset.target_counts_by_source
    drift_signals = {**signals, "ashby:replacement": signal("ashby", "replacement", 10)}
    drift_args = {**plan_args, "yield_state": drift_signals}
    drift_base, drift_subset, _ = ir.build_refresh_plan(**drift_args, selection_state=state)
    drift_plan, drift_after, _ = ir.build_refresh_plan(
        **drift_args, selection_state=state, ordinary_repeat_invalid_scope=scope, ordinary_backoff_stats=stats
    )
    assert stats["reason"] == "parity" and stats["hinted"] == 2 and stats["applied"] == 0
    assert (
        selected(drift_subset) == selected(drift_after)
        and drift_plan.priority_greenhouse_swaps == drift_base.priority_greenhouse_swaps
    )
    # Optional read failure must return the original plan, and the existing
    # Greenhouse evidence provider must still be called normally.
    with patch.object(ir, "bounded_ordinary_invalid_hints", side_effect=RuntimeError("synthetic")):
        failed_plan, failed_subset, _ = ir.build_refresh_plan(
            **plan_args, selection_state=state, ordinary_repeat_invalid_scope=scope, ordinary_backoff_stats=stats
        )
    assert stats == {"attempted": 2, "hinted": 0, "applied": 0, "reason": "history_unavailable"}
    assert selected(failed_subset) == selected(before_subset)
    assert failed_plan.priority_greenhouse_swaps == before.priority_greenhouse_swaps

    known_yield = {**signals, "ashby:bad": signal("ashby", "bad", 1)}
    _, known_subset, _ = ir.build_refresh_plan(
        **{**plan_args, "yield_state": known_yield},
        selection_state=state,
        ordinary_repeat_invalid_scope=scope,
    )
    assert "ashby:bad" in selected(known_subset)
    assert "lever:global:bad" not in selected(known_subset)

    # Running observations must not be treated as finished invalid evidence.
    runs.create(run_id="in-flight", plan_id="synthetic", started_at=now - timedelta(minutes=1))
    with repo.connect() as con:
        con.execute(
            "INSERT INTO inventory_target_observations VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "in-flight",
                "ashby:bad",
                "ashby",
                (now - timedelta(minutes=1)).isoformat(),
                now.isoformat(),
                "invalid_target",
                10,
                0,
                0,
                0,
                0,
            ),
        )
    with repo.connect() as con:
        held = bounded_ordinary_invalid_hints(con, approved=approved, now=now)
    assert held == {"lever:global:bad": "lever"}


def test_bounded_reader_rejects_oversize_foreign_and_excess_route_evidence():
    import json

    from job_scout.storage.postgres import PostgresRow

    class PostgresFixture:
        is_postgres = True

        def __init__(self, body, body_bytes=None, diagnostics=None):
            self.body = body
            self.body_bytes = body_bytes
            self.diagnostics = diagnostics or {}
            self.calls = []

        def execute(self, sql, params=()):
            self.calls.append((sql, params))
            return self

        def fetchone(self):
            return PostgresRow({"body": self.body, "body_bytes": self.body_bytes, **self.diagnostics})

    approved = {"ashby:bad": "ashby", "lever:global:bad": "lever"}
    for value, body_bytes, reason in [
        (None, 128001, "oversize"),
        (None, None, "history_unavailable"),
        (None, 2, "history_unavailable"),
        ("x" * 128001, 128001, "oversize"),
        ("not-json", 8, "history_unavailable"),
        ("{}", 2, "history_unavailable"),
        (json.dumps([{"target_identity": "greenhouse:other", "source": "greenhouse"}]), 60, "history_unavailable"),
        (json.dumps([{"target_identity": "ashby:bad", "source": "lever"}]), 50, "history_unavailable"),
    ]:
        fixture = PostgresFixture(value, body_bytes)
        stats = {}
        assert bounded_ordinary_invalid_hints(fixture, approved=approved, now=now, stats=stats) == {}
        assert stats == {"reason": reason}
        assert len(fixture.calls) == 2
        query, params = fixture.calls[-1]
        assert "picked AS MATERIALIZED" in query and "octet_length(body)<=cap" in query
        assert "octet_length(body) AS body_bytes" in query
        assert params[-3:] == (16, 257, 128000)

    stats = {}
    empty = PostgresFixture("[]")
    assert bounded_ordinary_invalid_hints(empty, approved=approved, now=now, stats=stats) == {}
    assert stats == {"reason": "no_proof"}
    assert len(empty.calls) == 2

    rows = []
    for age in (10, 6, 2):
        completed = now - timedelta(hours=age)
        started = completed - timedelta(seconds=1)
        rows.append({
            "target_identity": "ashby:bad", "source": "ashby",
            "started_at": started.isoformat(), "completed_at": completed.isoformat(),
            "status": "invalid_target", "raw_postings_received": 0, "normalized_jobs": 0,
            "run_status": "partial", "run_started_at": started.isoformat(),
            "run_completed_at": completed.isoformat(),
        })
    compact_rows = [[row[name] for name in _ORDINARY_INVALID_FIELDS] for row in rows]
    assert _decode_ordinary_invalid_rows(compact_rows) == rows
    assert len(json.dumps(compact_rows).encode()) < len(json.dumps(rows).encode())
    first = compact_rows[0]
    for malformed in (
        first[:-1], first + ["extra"], {"target_identity": first[0]},
        [*first[:5], False, *first[6:]],
        [*first[:6], -1, *first[7:]],
        [*first[:9], 1],
        ["greenhouse:other", "greenhouse", *first[2:]],
        [first[0], "lever", *first[2:]],
    ):
        fixture = PostgresFixture(json.dumps([malformed, *compact_rows]))
        stats = {}
        assert bounded_ordinary_invalid_hints(fixture, approved=approved, now=now, stats=stats) == {}
        assert stats == {"reason": "history_unavailable"}
    running = [*first[:7], "running", first[8], None]
    assert _decode_ordinary_invalid_rows([running])[0]["run_completed_at"] is None
    assert bounded_ordinary_invalid_hints(
        PostgresFixture(json.dumps([*compact_rows, running])), approved=approved, now=now
    ) == {}
    counts = {"picked_routes": 2, "packed_routes": 1, "row_cap_skipped_routes": 0, "byte_cap_skipped_routes": 1}
    for diagnostic, expected in [
        (counts, counts),
        ({}, {}),
        ({**counts, "byte_cap_skipped_routes": False}, {}),
        ({**counts, "picked_routes": 1}, {}),
        ({**counts, "packed_routes": 0}, {}),
        ({**counts, "picked_routes": 33, "byte_cap_skipped_routes": 32}, {}),
    ]:
        fixture = PostgresFixture(json.dumps(compact_rows), diagnostics=diagnostic)
        stats = {}
        assert bounded_ordinary_invalid_hints(fixture, approved=approved, now=now, stats=stats) == {
            "ashby:bad": "ashby"
        }
        assert stats == {"reason": "no_proof", **expected}
        assert len(fixture.calls) == 2

    wrong_scope = PostgresFixture("[]")
    assert (
        bounded_ordinary_invalid_hints(
            wrong_scope, approved={"greenhouse:board": "greenhouse"}, now=now
        )
        == {}
    )
    assert wrong_scope.calls == []
    too_many = {f"ashby:board-{i}": "ashby" for i in range(501)}
    assert bounded_ordinary_invalid_hints(wrong_scope, approved=too_many, now=now) == {}
    assert wrong_scope.calls == []


def test_ordinary_cooldown_requires_existing_scheduled_main_mode():
    from types import SimpleNamespace as NS

    args = NS(
        scheduled_priority_greenhouse=True,
        cypher_ranked=False,
        defer_repeated_invalid_targets=False,
    )
    kwargs = {"pilot_binding": None, "scheduled_pin": None, "static_trial": False}
    env = {"REFRESH_MODE": "scheduled", "GITHUB_REF": "refs/heads/main"}
    assert ir.ordinary_static_backoff_enabled(args, env, **kwargs)
    assert not ir.ordinary_static_backoff_enabled(args, {**env, "REFRESH_MODE": "manual"}, **kwargs)
    assert not ir.ordinary_static_backoff_enabled(args, {}, **kwargs)
    assert not ir.ordinary_static_backoff_enabled(
        args, {**env, "GITHUB_REF": "refs/heads/test"}, **kwargs
    )
    assert not ir.ordinary_static_backoff_enabled(
        args, env, **{**kwargs, "pilot_binding": {"run": "one"}}
    )
    assert not ir.ordinary_static_backoff_enabled(args, env, **{**kwargs, "scheduled_pin": "pin"})
    assert not ir.ordinary_static_backoff_enabled(args, env, **{**kwargs, "static_trial": True})
    assert not ir.ordinary_static_backoff_enabled(
        NS(**{**vars(args), "cypher_ranked": True}), env, **kwargs
    )


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="disposable local CI service only",
)
def test_disposable_postgres_ordinary_reader_caps_anchors_and_response(migration_database):
    repo = PostgresRepository(migration_database)
    store = InventoryRunStore(repo)
    approved = {
        f"{source}:{'global:' if source == 'lever' else ''}{index:02}": source
        for source in ("ashby", "lever")
        for index in range(18)
    }
    # The caller supplies exact selected static routes; the 18th route is
    # intentionally outside the 16-per-provider bounded evidence response.
    for index, age in enumerate((10, 6, 2)):
        completed = now - timedelta(hours=age)
        started = completed - timedelta(seconds=1)
        run_id = f"bounded-ordinary-{index}"
        store.create(run_id=run_id, plan_id="synthetic", started_at=started)
        store.persist_jobs_and_finish(
            run_id=run_id,
            jobs=[],
            memberships=[],
            target_observations=[
                (identity, source, "invalid_target", started, completed, 100, 0, 0, 0, 0)
                for identity, source in approved.items()
            ],
            status="partial",
            completed_at=completed,
        )
    stats = {}
    with repo.connect() as connection:
        hints = bounded_ordinary_invalid_hints(connection, approved=approved, now=now, stats=stats)
    assert stats == {"reason": "no_proof", "picked_routes": 32, "packed_routes": 32,
                     "row_cap_skipped_routes": 0, "byte_cap_skipped_routes": 0}
    assert hints == {
        f"{source}:{'global:' if source == 'lever' else ''}{index:02}": source
        for source in ("ashby", "lever")
        for index in range(16)
    }
    with repo.connect() as connection:
        connection.execute(
            "UPDATE inventory_target_observations SET status=? "
            "WHERE run_id=? AND target_identity=?",
            ("x" * 130000, "bounded-ordinary-0", "ashby:00"),
        )
    stats = {}
    with repo.connect() as connection:
        hints = bounded_ordinary_invalid_hints(connection, approved=approved, now=now, stats=stats)
    assert stats == {"reason": "no_proof", "picked_routes": 32, "packed_routes": 31,
                     "row_cap_skipped_routes": 0, "byte_cap_skipped_routes": 1}
    # One oversized route does not erase complete evidence for other boards.
    expected = {
        f"{source}:{'global:' if source == 'lever' else ''}{index:02}": source
        for source in ("ashby", "lever")
        for index in range(16)
    }
    expected.pop("ashby:00")
    assert hints == expected

    # Even when no individual route is too large, a larger historical data set
    # may overflow the aggregate cap. Each included route must be complete.
    for index in range(40):
        completed = now - timedelta(days=8, hours=index)
        started = completed - timedelta(seconds=1)
        run_id = f"bounded-ordinary-old-{index}"
        store.create(run_id=run_id, plan_id="synthetic", started_at=started)
        store.persist_jobs_and_finish(
            run_id=run_id,
            jobs=[],
            memberships=[],
            target_observations=[
                (identity, source, "success", started, completed, 100, 0, 0, 0, 0)
                for identity, source in approved.items()
            ],
            status="success",
            completed_at=completed,
        )

    class Capture:
        is_postgres = True

        def __init__(self, connection):
            self.connection = connection
            self.body = None

        def execute(self, sql, params=()):
            self.query, self.params = sql, params
            self.cursor = self.connection.execute(sql, params)
            return self

        def fetchone(self):
            row = self.cursor.fetchone()
            self.body = row["body"]
            return row

    import json

    stats = {}
    with repo.connect() as connection:
        capture = Capture(connection)
        hints = bounded_ordinary_invalid_hints(capture, approved=approved, now=now, stats=stats)
        # Compare the old complete-object packing using the identical disposable
        # data and exact cap. This second query exists only in the test.
        old_sql = capture.query.replace(
            "jsonb_agg(jsonb_build_array(target_identity,source,started_at,completed_at,status,"
            "\n                           raw_postings_received,normalized_jobs,run_status,run_started_at,run_completed_at))",
            "jsonb_agg(to_jsonb(evidence))",
        )
        assert old_sql != capture.query
        previous = connection.execute(old_sql, capture.params).fetchone()
    rows = _decode_ordinary_invalid_rows(json.loads(capture.body))
    counts = Counter(row["target_identity"] for row in rows)
    old_rows = json.loads(previous["body"])
    old_counts = Counter(row["target_identity"] for row in old_rows)
    assert 0 < len(old_counts) < len(counts) < len(expected)
    assert set(old_counts).issubset(counts)
    assert set(old_counts.values()) == {43}
    # Identical evidence for every previously packed route, not just equal counts.
    for identity in old_counts:
        assert sorted(json.dumps(row, sort_keys=True) for row in old_rows if row["target_identity"] == identity) == sorted(
            json.dumps(row, sort_keys=True) for row in rows if row["target_identity"] == identity
        )
    print(f"Complete histories under same 128 KB: old={len(old_counts)} compact={len(counts)}")
    assert len(capture.body.encode()) <= 128_000
    assert set(counts.values()) == {43}
    assert hints == {identity: expected[identity] for identity in counts}
    assert {row["source"] for row in rows} == {"ashby", "lever"}
    assert stats == {"reason": "no_proof", "picked_routes": 32, "packed_routes": len(counts),
                     "row_cap_skipped_routes": 0, "byte_cap_skipped_routes": 32-len(counts)}

    # 43 existing rows plus 214 old rows exceeds the per-route proof bound.
    # All inserted rows are disposable and linked to distinct committed runs.
    old_start = (now - timedelta(days=9, seconds=1)).isoformat()
    old_end = (now - timedelta(days=9)).isoformat()
    with repo.connect() as connection:
        connection.execute(
            "INSERT INTO inventory_runs(run_id,plan_id,started_at,completed_at,status,membership_count) "
            "SELECT 'row-cap-' || i,'synthetic',?,?,'success',0 FROM generate_series(1,214) AS i",
            (old_start, old_end),
        )
        connection.execute(
            "INSERT INTO inventory_target_observations(run_id,target_identity,source,started_at,completed_at,status,"
            "runtime_ms,raw_postings_received,normalized_jobs,postings_with_trustworthy_timestamps,postings_at_most_24h_old) "
            "SELECT 'row-cap-' || i,'ashby:01','ashby',?,?,'success',100,0,0,0,0 "
            "FROM generate_series(1,214) AS i",
            (old_start, old_end),
        )
    stats = {}
    with repo.connect() as connection:
        capture = Capture(connection)
        hints = bounded_ordinary_invalid_hints(capture, approved=approved, now=now, stats=stats)
    rows = _decode_ordinary_invalid_rows(json.loads(capture.body))
    counts = Counter(row["target_identity"] for row in rows)
    assert stats == {"reason": "no_proof", "picked_routes": 32, "packed_routes": len(counts),
                     "row_cap_skipped_routes": 1, "byte_cap_skipped_routes": 31-len(counts)}
    assert "ashby:01" not in counts and "ashby:01" not in hints
    assert hints == {identity: expected[identity] for identity in counts}
    assert len(capture.body.encode()) <= 128_000

    # A source mismatch is global integrity failure, even on the omitted giant
    # packet; the old reader rejected foreign evidence in the same way.
    with repo.connect() as connection:
        connection.execute(
            "UPDATE inventory_target_observations SET source=? "
            "WHERE run_id=? AND target_identity=?",
            ("lever", "bounded-ordinary-0", "ashby:00"),
        )
    with repo.connect() as connection:
        stats = {}
        assert bounded_ordinary_invalid_hints(connection, approved=approved, now=now, stats=stats) == {}
        assert stats == {"reason": "history_unavailable"}
