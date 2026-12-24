"""Fairness planner should transfer only approved target timestamp evidence."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401

from job_scout import inventory_refresh
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.postgres import translate_sql
from job_scout.storage.sqlite import SQLiteRepository


@pytest.fixture(params=["sqlite","postgres"])
def repo(request, tmp_path):
    if request.param=="sqlite":
        return SQLiteRepository(tmp_path/"selection.sqlite")
    if POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres":
        pytest.skip("requires native disposable GitHub-CI PostgreSQL")
    from job_scout.storage.postgres import PostgresRepository

    return PostgresRepository(request.getfixturevalue("migration_database"), initialized_only=True)


def test_selection_scope_transfer_preserves_fairness_without_inactive_history(repo, monkeypatch):
    # All 2,044 frozen approved targets. Additional rows represent accumulated
    # formerly seen/inactive employers; no provider requests or actual data.
    registry=inventory_refresh.load_production_registry(Path("config/source_registries/production_active_v1.json"))
    InventoryRunStore(repo)
    inventory_refresh.SourceDiscoveryStore(repo)
    moment=datetime(2026,12,23,8,tzinfo=UTC)
    targets=[(target.target_identity,target.source) for target in registry.targets]
    all_targets=targets+[(f"greenhouse:retired-{n:05}","greenhouse") for n in range(4096)]
    approved={identity for identity,_ in targets}
    expected={identity:{"last_observed_at":None,"first_discovered_at":None} for identity in approved}
    with repo.connect() as c:
        coverage=[]
        discovery=[]
        for index,(identity,source) in enumerate(all_targets):
            stamp=(moment+timedelta(minutes=index)).isoformat()
            if index%4!=0:
                coverage.append((identity,source,stamp,None,stamp,1,"fixture"))
                if identity in approved:
                    expected[identity]["last_observed_at"]=stamp
            if index%3!=0:
                discovery.append((identity,source,"{}","Fixture",stamp,stamp,"fixture","fixture","https://example.invalid"))
                if identity in approved:
                    expected[identity]["first_discovered_at"]=stamp
        c.executemany("INSERT INTO inventory_target_coverage_state VALUES (?,?,?,?,?,?,?)",coverage)
        c.executemany("INSERT INTO source_discovery_targets "
                      "(target_identity,source,coordinates_json,company_hint,first_discovered_at,last_discovered_at,"
                      "last_discovery_source,last_discovery_crawl_id,last_discovery_url) VALUES (?,?,?,?,?,?,?,?,?)",discovery)

    def bytes_of(rows):
        return sum(len(json.dumps(dict(row),separators=(",",":")).encode()) for row in rows)

    with repo.connect() as c:
        baseline_rows=[*c.execute("SELECT target_identity,last_observed_at FROM inventory_target_coverage_state").fetchall(),
                       *c.execute("SELECT target_identity,first_discovered_at FROM source_discovery_targets").fetchall()]
    old_bytes=bytes_of(baseline_rows)
    queries=[]
    new_rows=[]
    param_bytes=0
    connect=repo.connect

    class TracedConnection:
        def __init__(self, c):
            self.c=c

        def execute(self, sql, params=()):
            nonlocal param_bytes
            result=self.c.execute(sql,params)
            if sql.startswith(("SELECT target_identity,last_observed_at", "SELECT target_identity,first_discovered_at", "WITH approved")):
                queries.append(sql)
                if sql.startswith("WITH approved"):
                    # Same adapter generates the native PG placeholders. Casting
                    # each identity fixes the CTE's value type in both dialects.
                    assert len(params)<=500
                    translated,_=translate_sql(sql)
                    assert translated.count("CAST(%s AS TEXT)")==len(params)
                    assert "?" not in translated
                param_bytes+=len(json.dumps(params,separators=(",",":")).encode())
                rows=result.fetchall()
                new_rows.extend(rows)
                return type("Buffered",(),{"fetchall":lambda _:rows})()
            return result

        def __getattr__(self,name):
            return getattr(self.c,name)

    @contextmanager
    def traced(*args,**kwargs):
        with connect(*args,**kwargs) as c:
            yield TracedConnection(c)
    monkeypatch.setattr(repo,"connect",traced)
    result=inventory_refresh.load_target_selection_state(repo,registry)
    assert result==expected
    assert all(row["target_identity"] in approved for row in new_rows)
    assert len(queries)==5
    assert len({row["target_identity"] for row in new_rows})==len(new_rows)
    after_bytes=bytes_of(new_rows)
    sql_bytes=sum(len(sql.encode()) for sql in queries)
    assert after_bytes+param_bytes+sql_bytes<old_bytes/2
    before=inventory_refresh.history_aware_registry(
        registry,cohort=1,limits=inventory_refresh.default_refresh_limits(registry),selection_state=expected)
    after=inventory_refresh.history_aware_registry(
        registry,cohort=1,limits=inventory_refresh.default_refresh_limits(registry),selection_state=result)
    assert before==after
    print(json.dumps({"approved":len(approved),"historical_extra":4096,"baseline_rows":len(baseline_rows),
                      "projected_rows":len(new_rows),"baseline_json_bytes":old_bytes,
                      "projected_json_bytes":after_bytes,"parameter_json_bytes":param_bytes,
                      "query_text_bytes":sql_bytes},
                     sort_keys=True))

def test_cold_selection_returns_only_unknowns_and_later_query_failure_is_not_partial(repo, monkeypatch):
    registry=inventory_refresh.load_production_registry(Path("config/source_registries/production_active_v1.json"))
    InventoryRunStore(repo)
    inventory_refresh.SourceDiscoveryStore(repo)
    connect=repo.connect
    seen=[]
    fail=False
    class TracedConnection:
        def __init__(self,c):
            self.c=c

        def execute(self,sql,params=()):
            if sql.startswith("WITH approved"):
                seen.append(len(params))
                if fail and len(seen)==2:
                    raise sqlite3.OperationalError("synthetic later projection failure")
            return self.c.execute(sql,params)

        def __getattr__(self,name):
            return getattr(self.c,name)
    @contextmanager
    def traced(*args,**kwargs):
        with connect(*args,**kwargs) as c:
            yield TracedConnection(c)
    monkeypatch.setattr(repo,"connect",traced)
    result=inventory_refresh.load_target_selection_state(repo,registry)
    assert seen==[500,500,500,500,44]
    assert all(value=={"last_observed_at":None,"first_discovered_at":None} for value in result.values())
    seen.clear()
    fail=True
    with pytest.raises(sqlite3.OperationalError,match="later projection failure"):
        inventory_refresh.load_target_selection_state(repo,registry)
    assert seen==[500,500]
