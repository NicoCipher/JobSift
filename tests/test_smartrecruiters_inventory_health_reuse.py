"""Disposable native SmartRecruiters inventory-to-renewal proof."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_ashby_inventory_health_reuse import _job
from test_smartrecruiters import posting

from job_scout.ashby_health_reuse import reuse_committed_inventory_health
from job_scout.collectors.ashby import AshbyCollector
from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.production_registry import (
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
    sha256_json,
)
from job_scout.shard_collection import collect_shard
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.source_discovery import overlay_admitted_targets
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 10, 3, 12, tzinfo=UTC)
PERSISTED = NOW + timedelta(minutes=5)
DYNAMIC = "smartrecruiters:acme"
STATIC = "smartrecruiters:other"


def _scenario(repository, *, age=40, status=200, mixed=False):
    store = SourceDiscoveryStore(repository)
    prior = NOW - timedelta(hours=age)
    targets = []
    for board in ("acme", "other"):
        t = ProductionTarget(
            source="smartrecruiters", target_identity=f"smartrecruiters:{board}",
            coordinates={"board": board}, company_hint=board,
            health_current_postings=1, health_inventory_exact=True,
        )
        targets.append(t)
        store.observe_candidate(
            target_identity=t.target_identity, source=t.source,
            coordinates=t.coordinates, company_hint=t.company_hint,
            discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-synthetic",
            query_id="smartrecruiters", captured_at="20260901000000",
            discovered_url=f"https://jobs.smartrecruiters.com/{board}",
            observed_at=prior - timedelta(minutes=1),
        )
        store.record_health(
            target_identity=t.target_identity, checked_at=prior,
            result={"classification": "active", "http_status": 200, "request_count": 1,
                    "current_postings": 1, "inventory_exact": True, "error": None},
        )
    if mixed:
        ashby_prior = prior + timedelta(hours=1)
        store.observe_candidate(
            target_identity="ashby:synthetic-ashby", source="ashby",
            coordinates={"board": "synthetic-ashby"}, company_hint="synthetic-ashby",
            discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-synthetic",
            query_id="ashby", captured_at="20260901000000",
            discovered_url="https://jobs.ashbyhq.com/synthetic-ashby",
            observed_at=ashby_prior - timedelta(minutes=1),
        )
        store.record_health(
            target_identity="ashby:synthetic-ashby", checked_at=ashby_prior,
            result={"classification": "active", "http_status": 200, "request_count": 1,
                    "current_postings": 1, "inventory_exact": True, "error": None},
        )
    base = ProductionSourceRegistry(
        registry_id="synthetic-frozen", target_universe_git_blob_sha="b" * 40,
        health_manifest_sha256="a" * 64, health_evidence_updated_at=prior.isoformat(),
        target_counts_by_source={"smartrecruiters": 1}, targets=[targets[1]],
    )
    admitted, health = store.admitted_snapshot(now=NOW)
    parent, admission = overlay_admitted_targets(base, admitted)
    admission.update(health_evidence=health, health_evidence_sha256=sha256_json(health))
    selected = parent.model_copy()
    shard_counts = {"smartrecruiters": 1}
    if mixed:
        shard_counts["ashby"] = 1
    manifest = build_shard_manifest(selected, shard_counts_by_source=shard_counts)
    requests = []

    def handler(request):
        requests.append(str(request.url))
        board = request.url.path.split("/")[-2]
        offset = int(request.url.params["offset"])
        assert request.url.host == "api.smartrecruiters.com"
        assert request.url.params["destination"] == "PUBLIC"
        ids = ["1", "2"] if offset == 0 else ["3"]
        rows = [
            posting(identifier) | {"company": {"identifier": board, "name": board}}
            for identifier in ids
        ]
        return httpx.Response(status, json={
            "limit": 2, "offset": offset, "totalFound": 3, "content": rows,
        })

    def ashby_handler(request):
        requests.append(str(request.url))
        assert request.url.host == "api.ashbyhq.com"
        return httpx.Response(200, json={"jobs": [_job("synthetic-ashby")]})

    def factory(source):
        if source == "ashby":
            return AshbyCollector(httpx.Client(transport=httpx.MockTransport(ashby_handler)))
        collector = SmartRecruitersCollector(
            httpx.Client(transport=httpx.MockTransport(handler)),
            title_filter=lambda _: False,
        )
        collector.page_size = 2
        return collector

    artifacts = [
        collect_shard(
            registry=selected, manifest=manifest, shard_id=shard.shard_id,
            collector_factory=factory, now=lambda: NOW, monotonic=lambda: 0.0,
        )
        for shard in manifest.shards
    ]
    report = persist_shard_artifacts(
        repository=repository, registry=selected, manifest=manifest,
        artifacts=artifacts, now=lambda: PERSISTED,
    )
    return store, requests, {
        "base": base, "parent": parent, "selected": selected, "manifest": manifest,
        "admission": admission, "expected_admission_sha256": sha256_json(admission),
        "artifacts": artifacts, "report": report,
    }


def _health(store, now=NOW):
    return {x["target_identity"]: x for x in store.admitted_snapshot(now=now)[1]}


def exercise_committed_smartrecruiters_reuse(repository):
    store, requests, evidence = _scenario(repository)
    before = _health(store)
    assert len(requests) == 4
    assert DYNAMIC in {x["target_identity"] for x in store.health_candidates(now=NOW, limit=20)}
    assert reuse_committed_inventory_health(repository, now=PERSISTED, **evidence) == {
        "ashby": 0, "smartrecruiters": 1, "greenhouse": 0,
    }
    after = _health(store, PERSISTED)
    assert datetime.fromisoformat(after[DYNAMIC]["health_checked_at"]) == NOW
    assert after[STATIC] == before[STATIC]
    assert after[DYNAMIC]["health_evidence_sha256"] != before[DYNAMIC]["health_evidence_sha256"]
    assert DYNAMIC not in {x["target_identity"] for x in store.health_candidates(now=PERSISTED, limit=20)}
    with repository.connect() as connection:
        row = connection.execute(
            "SELECT health_current_postings FROM source_discovery_targets WHERE target_identity=?",
            (DYNAMIC,),
        ).fetchone()
        assert row["health_current_postings"] == 3
        witness = connection.execute(
            "SELECT request_count,classification FROM source_discovery_health_evidence "
            "WHERE target_identity=? ORDER BY checked_at DESC LIMIT 1",
            (DYNAMIC,),
        ).fetchone()
        assert witness["classification"] == "active" and witness["request_count"] == 2
    assert reuse_committed_inventory_health(repository, now=PERSISTED + timedelta(hours=1), **evidence) == {
        "ashby": 0, "smartrecruiters": 0, "greenhouse": 0,
    }
    assert len(requests) == 4
    assert DYNAMIC not in _health(store, NOW + timedelta(hours=49))


def test_native_smartrecruiters_reuse(tmp_path):
    exercise_committed_smartrecruiters_reuse(SQLiteRepository(tmp_path / "sr.sqlite"))


@pytest.mark.parametrize(("age", "status"), [(23, 200), (48, 200), (40, 206)])
def test_unqualified_smartrecruiters_observation_held(tmp_path, age, status):
    repository = SQLiteRepository(tmp_path / "held.sqlite")
    store, _, evidence = _scenario(repository, age=age, status=status)
    before = _health(store)
    assert reuse_committed_inventory_health(repository, now=PERSISTED, **evidence) == {
        "ashby": 0, "smartrecruiters": 0, "greenhouse": 0,
    }
    assert _health(store) == before


def test_newer_negative_smartrecruiters_health_not_overwritten(tmp_path):
    repository = SQLiteRepository(tmp_path / "negative.sqlite")
    store, _, evidence = _scenario(repository)
    store.record_health(
        target_identity=DYNAMIC, checked_at=NOW + timedelta(minutes=1),
        result={"classification": "valid_empty", "http_status": 200, "request_count": 1,
                "current_postings": 0, "inventory_exact": True, "error": None},
    )
    assert reuse_committed_inventory_health(repository, now=PERSISTED, **evidence) == {
        "ashby": 0, "smartrecruiters": 0, "greenhouse": 0,
    }
    assert DYNAMIC not in _health(store, PERSISTED)


@pytest.mark.parametrize(("cap", "expected_ashby"), [(1, 0), (2, 1)])
def test_mixed_providers_use_one_oldest_due_renewal_cap(tmp_path, monkeypatch, cap, expected_ashby):
    from job_scout import ashby_health_reuse
    from job_scout.storage import source_discovery

    repository = SQLiteRepository(tmp_path / "mixed.sqlite")
    store, requests, evidence = _scenario(repository, mixed=True)
    before = _health(store)
    monkeypatch.setattr(ashby_health_reuse, "MAX_HEALTH_CHECKS", cap)
    monkeypatch.setattr(source_discovery, "MAX_HEALTH_CHECKS", cap)
    result = reuse_committed_inventory_health(repository, now=PERSISTED, **evidence)
    assert result == {"ashby": expected_ashby, "smartrecruiters": 1, "greenhouse": 0}
    assert sum(result.values()) == cap
    assert len(requests) == 5
    after = _health(store, PERSISTED)
    assert after[DYNAMIC] != before[DYNAMIC]
    assert after[STATIC] == before[STATIC]
    assert (after["ashby:synthetic-ashby"] != before["ashby:synthetic-ashby"]) == bool(expected_ashby)
