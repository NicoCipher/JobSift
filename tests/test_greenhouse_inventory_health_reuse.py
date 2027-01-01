"""Use only committed, complete native light-index evidence for board health."""
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_incremental_collection import greenhouse_job
from test_smartrecruiters import posting

from job_scout.ashby_health_reuse import reuse_committed_inventory_health
from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.incremental_collection import (
    IncrementalTargetState,
    snapshot_incremental_target_state,
)
from job_scout.incremental_funnel import IncrementalCheckpointStore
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

NOW = datetime.now(UTC)
PERSISTED = NOW + timedelta(minutes=5)
DYNAMIC, STATIC = "greenhouse:acme", "greenhouse:other"


def _scenario(repository, *, age=40, response_kind="complete", checkpoint_path=None, mixed=False):
    store = SourceDiscoveryStore(repository)
    prior = NOW - timedelta(hours=age)
    targets = []
    states = []
    rows = {}
    stamp = NOW - (timedelta(minutes=10) if checkpoint_path else timedelta(days=5))
    for board in ("acme", "other"):
        target = ProductionTarget(
            source="greenhouse", target_identity=f"greenhouse:{board}",
            coordinates={"board": board}, company_hint=board,
            health_current_postings=1, health_inventory_exact=True,
        )
        targets.append(target)
        store.observe_candidate(
            target_identity=target.target_identity, source=target.source,
            coordinates=target.coordinates, company_hint=target.company_hint,
            discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-synthetic",
            query_id="greenhouse", captured_at="20260901000000",
            discovered_url=f"https://boards.greenhouse.io/{board}",
            observed_at=prior - timedelta(minutes=1),
        )
        store.record_health(
            target_identity=target.target_identity, checked_at=prior,
            result={"classification": "active", "http_status": 200, "request_count": 1,
                    "current_postings": 1, "inventory_exact": True, "error": None},
        )
        row = greenhouse_job(101, first_published=stamp.isoformat())
        row["absolute_url"] = f"https://boards.greenhouse.io/{board}/jobs/101"
        rows[board] = row
        states.append(IncrementalTargetState(
            source="greenhouse", board_id=board, known_source_job_ids=["101"],
            active_posted_at_by_source_job_id={"101": stamp},
            provider_revisions={"101": GreenhouseCollector._revision(_GreenhouseJob.model_validate(row))},
        ))
    if mixed:
        store.observe_candidate(
            target_identity="smartrecruiters:synthetic-sr", source="smartrecruiters",
            coordinates={"board": "synthetic-sr"}, company_hint="synthetic-sr",
            discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-synthetic",
            query_id="smartrecruiters", captured_at="20260901000000",
            discovered_url="https://jobs.smartrecruiters.com/synthetic-sr",
            observed_at=prior + timedelta(minutes=59),
        )
        store.record_health(
            target_identity="smartrecruiters:synthetic-sr", checked_at=prior + timedelta(hours=1),
            result={"classification": "active", "http_status": 200, "request_count": 1,
                    "current_postings": 1, "inventory_exact": True, "error": None},
        )
    base = ProductionSourceRegistry(
        registry_id="synthetic-frozen", target_universe_git_blob_sha="b" * 40,
        health_manifest_sha256="a" * 64, health_evidence_updated_at=prior.isoformat(),
        target_counts_by_source={"greenhouse": 1}, targets=[targets[1]],
    )
    admitted, health = store.admitted_snapshot(now=NOW)
    parent, admission = overlay_admitted_targets(base, admitted)
    admission.update(health_evidence=health, health_evidence_sha256=sha256_json(health))
    selected = parent.model_copy()
    shard_counts = {"greenhouse": 1}
    if mixed:
        shard_counts["smartrecruiters"] = 1
    manifest = build_shard_manifest(selected, shard_counts_by_source=shard_counts)
    requests = []

    def handler(request):
        requests.append(str(request.url))
        board = request.url.path.split("/")[-2]
        assert request.url.host == "boards-api.greenhouse.io"
        row = rows[board]
        if response_kind == "failure":
            return httpx.Response(429)
        if response_kind == "empty":
            return httpx.Response(200, json={"jobs": [], "meta": {"total": 0}})
        if response_kind == "untrusted_light" and request.url.params.get("content") == "false":
            return httpx.Response(200, json={"jobs": [row], "meta": {"total": 1}},
                                  headers={"Content-Range": "items 0-0/1"})
        return httpx.Response(200, json={"jobs": [row], "meta": {"total": 1}})

    def sr_handler(request):
        requests.append(str(request.url))
        assert request.url.host == "api.smartrecruiters.com"
        assert request.url.params["destination"] == "PUBLIC"
        row = posting("1") | {"company": {"identifier": "synthetic-sr", "name": "synthetic-sr"}}
        return httpx.Response(200, json={
            "limit": 1, "offset": 0, "totalFound": 1, "content": [row],
        })

    def factory(source):
        if source == "smartrecruiters":
            collector = SmartRecruitersCollector(
                httpx.Client(transport=httpx.MockTransport(sr_handler)),
                title_filter=lambda _: False,
            )
            collector.page_size = 1
            return collector
        return GreenhouseCollector(httpx.Client(transport=httpx.MockTransport(handler)),
                                   incremental_states=states)

    if checkpoint_path:
        # Actual first full response creates the committed payload and checkpoint.
        cold_states = states
        initial = NOW - timedelta(minutes=2)
        checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
        states = snapshot_incremental_target_state(repository, selected, checkpoint=checkpoint,
                                                   observed_at=initial - timedelta(minutes=1))
        checkpoint.save_atomic(checkpoint_path)
        cold = [collect_shard(registry=selected, manifest=manifest, shard_id=shard.shard_id,
                              collector_factory=factory, now=lambda: initial, monotonic=lambda: 0.0)
                for shard in manifest.shards]
        persist_shard_artifacts(repository=repository, registry=selected, manifest=manifest,
                                artifacts=cold, checkpoint_path=checkpoint_path,
                                now=lambda: initial + timedelta(minutes=1))
        checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
        states = snapshot_incremental_target_state(repository, selected, checkpoint=checkpoint,
                                                   observed_at=NOW)
        assert len(states) == len(cold_states)
        assert all(state.provider_revisions for state in states), [(state, checkpoint.get(state.source,state.board_id)) for state in states]
        checkpoint.save_atomic(checkpoint_path)
        requests.clear()
    artifacts = [collect_shard(registry=selected, manifest=manifest, shard_id=shard.shard_id,
                               collector_factory=factory, now=lambda: NOW, monotonic=lambda: 0.0)
                 for shard in manifest.shards]
    report = persist_shard_artifacts(repository=repository, registry=selected, manifest=manifest,
                                     artifacts=artifacts, now=lambda: PERSISTED, checkpoint_path=checkpoint_path)
    return store, requests, {
        "base": base, "parent": parent, "selected": selected, "manifest": manifest,
        "admission": admission, "expected_admission_sha256": sha256_json(admission),
        "artifacts": artifacts, "report": report,
    }


def _health(store, now=NOW):
    return {x["target_identity"]: x for x in store.admitted_snapshot(now=now)[1]}


def exercise_committed_greenhouse_reuse(repository):
    store, requests, evidence = _scenario(repository)
    before = _health(store)
    assert len(requests) == 2
    assert all("content=false" in url for url in requests)
    assert reuse_committed_inventory_health(repository, now=PERSISTED, **evidence) == {
        "ashby": 0, "smartrecruiters": 0, "greenhouse": 1,
    }
    after = _health(store, PERSISTED)
    assert datetime.fromisoformat(after[DYNAMIC]["health_checked_at"]) == NOW
    assert after[STATIC] == before[STATIC]
    assert after[DYNAMIC]["health_evidence_sha256"] != before[DYNAMIC]["health_evidence_sha256"]
    assert reuse_committed_inventory_health(repository, now=PERSISTED + timedelta(hours=1), **evidence) == {
        "ashby": 0, "smartrecruiters": 0, "greenhouse": 0,
    }
    assert len(requests) == 2


def test_committed_greenhouse_reuse(tmp_path):
    exercise_committed_greenhouse_reuse(SQLiteRepository(tmp_path / "light.sqlite"))


@pytest.mark.parametrize(("age", "kind"), [(23, "complete"), (48, "complete"),
    (40, "empty"), (40, "untrusted_light")])
def test_greenhouse_does_not_renew_unqualified_inventory(tmp_path, age, kind):
    repository = SQLiteRepository(tmp_path / "hold.sqlite")
    store, _, evidence = _scenario(repository, age=age, response_kind=kind)
    before = _health(store)
    assert sum(reuse_committed_inventory_health(repository, now=PERSISTED, **evidence).values()) == 0
    assert _health(store) == before


def test_greenhouse_reuses_actual_committed_retained_revision(tmp_path):
    repository = SQLiteRepository(tmp_path / "retained.sqlite")
    store, requests, evidence = _scenario(repository, checkpoint_path=tmp_path / "checkpoint.json")
    before = _health(store)
    assert len(requests) == 2 and all("content=false" in url for url in requests)
    observations = [target for shard in evidence["artifacts"] for target in shard.targets]
    assert all(target.retained_revisions and not target.jobs for target in observations)
    assert reuse_committed_inventory_health(repository, now=PERSISTED, **evidence) == {
        "ashby": 0, "smartrecruiters": 0, "greenhouse": 1,
    }
    assert _health(store, PERSISTED)[DYNAMIC] != before[DYNAMIC]
    assert _health(store, PERSISTED)[STATIC] == before[STATIC]


@pytest.mark.parametrize(("cap", "expected_sr"), [(1, 0), (2, 1)])
def test_greenhouse_and_smartrecruiters_share_oldest_due_cap(tmp_path, monkeypatch, cap, expected_sr):
    from job_scout import ashby_health_reuse
    from job_scout.storage import source_discovery

    repository = SQLiteRepository(tmp_path / "combined.sqlite")
    store, requests, evidence = _scenario(repository, mixed=True)
    before = _health(store)
    monkeypatch.setattr(ashby_health_reuse, "MAX_HEALTH_CHECKS", cap)
    monkeypatch.setattr(source_discovery, "MAX_HEALTH_CHECKS", cap)
    assert reuse_committed_inventory_health(repository, now=PERSISTED, **evidence) == {
        "ashby": 0, "smartrecruiters": expected_sr, "greenhouse": 1,
    }
    after = _health(store, PERSISTED)
    assert after[DYNAMIC] != before[DYNAMIC]
    assert after[STATIC] == before[STATIC]
    assert (after["smartrecruiters:synthetic-sr"] != before["smartrecruiters:synthetic-sr"]) == bool(expected_sr)
    assert len(requests) == 3
