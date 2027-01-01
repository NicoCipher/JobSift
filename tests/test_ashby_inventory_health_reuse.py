"""Disposable proof for renewal from the native Ashby inventory response."""
from __future__ import annotations

import copy
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from job_scout.ashby_health_reuse import reuse_committed_ashby_health
from job_scout.collectors.ashby import AshbyCollector
from job_scout.production_registry import (
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
    sha256_json,
)
from job_scout.shard_collection import ShardCollectionArtifact, collect_shard
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.source_discovery import overlay_admitted_targets
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 10, 3, 12, tzinfo=UTC)
PERSISTED = NOW + timedelta(minutes=5)
DYNAMIC = "ashby:synthetic-dynamic"
STATIC = "ashby:synthetic-static"


def _target(identity):
    board = identity.split(":", 1)[1]
    return ProductionTarget(
        source="ashby", target_identity=identity,
        coordinates={"board": board}, company_hint=board,
        health_current_postings=1, health_inventory_exact=True,
    )


def _job(board, identifier=1):
    url = f"https://jobs.ashbyhq.com/{board}/00000000-0000-4000-8000-{identifier:012}"
    return {
        "title": "Synthetic Software Engineer", "location": "Remote, United States",
        "isRemote": True, "isListed": True,
        "publishedAt": (NOW - timedelta(hours=1)).isoformat(),
        "descriptionPlain": "Synthetic fixture only.", "jobUrl": url,
        "applyUrl": url + "/application",
    }


def _scenario(repository, *, age=40, kind="positive", alias=False):
    store = SourceDiscoveryStore(repository)
    prior = NOW - timedelta(hours=age)
    for identity in (DYNAMIC, STATIC):
        target = _target(identity)
        store.observe_candidate(
            target_identity=identity, source=target.source,
            coordinates=target.coordinates, company_hint=target.company_hint,
            discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-synthetic",
            query_id="ashby", captured_at="20260901000000",
            discovered_url=f"https://jobs.ashbyhq.com/{target.coordinates['board']}",
            observed_at=prior - timedelta(minutes=1),
        )
        store.record_health(
            target_identity=identity, checked_at=prior,
            result={"classification": "active", "http_status": 200, "request_count": 1,
                    "current_postings": 1, "inventory_exact": True, "error": None},
        )
    base_targets = [_target(STATIC)]
    if alias:
        base_targets.append(_target("ashby:Synthetic-Dynamic"))
    base_targets.sort(key=lambda t: t.target_identity)
    base = ProductionSourceRegistry(
        registry_id="synthetic-frozen", target_universe_git_blob_sha="b" * 40,
        health_manifest_sha256="a" * 64, health_evidence_updated_at=prior.isoformat(),
        target_counts_by_source={"ashby": len(base_targets)}, targets=base_targets,
    )
    admitted, health = store.admitted_snapshot(now=NOW)
    parent, admission = overlay_admitted_targets(base, admitted)
    admission.update(health_evidence=health, health_evidence_sha256=sha256_json(health))
    selected = parent.model_copy()
    manifest = build_shard_manifest(selected, shard_counts_by_source={"ashby": 1})
    requests = []
    cold = kind == "not_modified"

    def handler(request):
        requests.append(str(request.url))
        board = request.url.path.rsplit("/", 1)[-1]
        assert request.url.host == "api.ashbyhq.com"
        assert list(request.url.params.multi_items()) == [("includeCompensation", "false")]
        if board != "synthetic-dynamic" and kind == "other_invalid":
            return httpx.Response(404)
        if board != "synthetic-dynamic" or kind in {"positive", "other_invalid"}:
            return httpx.Response(200, json={"jobs": [_job(board)]})
        if cold:
            return httpx.Response(200, json={"jobs": [_job(board)]}, headers={"etag": '"fixture"'})
        if kind == "unlisted":
            return httpx.Response(200, json={"jobs": [
                _job(board), _job(board, 2), {"isListed": False},
            ]})
        if kind == "empty":
            return httpx.Response(200, json={"jobs": []})
        if kind == "partial":
            return httpx.Response(200, json={"jobs": [_job(board), {"title": "Malformed"}]})
        if kind == "duplicate":
            return httpx.Response(200, json={"jobs": [_job(board), _job(board)]})
        if kind == "not_modified":
            return httpx.Response(304, headers={"etag": '"fixture"'})
        return httpx.Response(404)

    def collector_factory(_):
        collector = AshbyCollector(httpx.Client(transport=httpx.MockTransport(handler)))
        if kind == "not_modified" and not cold:
            collector.board_etags["synthetic-dynamic"] = '"fixture"'
        return collector

    def collect(observed_at):
        return [
            collect_shard(
                registry=selected, manifest=manifest, shard_id=shard.shard_id,
                collector_factory=collector_factory, now=lambda: observed_at, monotonic=lambda: 0.0,
            )
            for shard in manifest.shards
        ]

    with tempfile.TemporaryDirectory() as tmp:
        checkpoint = Path(tmp) / "checkpoint.json" if kind == "not_modified" else None
        if checkpoint is not None:
            # The 304 must be backed by a real committed full response and
            # its checkpoint. The cold run is ordinary inventory only.
            initial = collect(NOW - timedelta(hours=1))
            persist_shard_artifacts(
                repository=repository, registry=selected, manifest=manifest,
                artifacts=initial, now=lambda: NOW - timedelta(minutes=55),
                checkpoint_path=checkpoint, payload_retention_hours=72,
            )
            cold = False
        artifacts = collect(NOW)
        if kind == "duplicate":
            target = next(t for a in artifacts for t in a.targets if t.target_identity == DYNAMIC)
            assert "ashby_health_full_200" not in target.telemetry
            with pytest.raises(ValueError, match="duplicate normalized job identity"):
                persist_shard_artifacts(
                    repository=repository, registry=selected, manifest=manifest,
                    artifacts=artifacts, now=lambda: PERSISTED,
                )
            return store, prior, requests, None
        report = persist_shard_artifacts(
            repository=repository, registry=selected, manifest=manifest,
            artifacts=artifacts, now=lambda: PERSISTED, checkpoint_path=checkpoint,
            payload_retention_hours=72 if checkpoint is not None else None,
        )
    return store, prior, requests, {
        "base": base, "parent": parent, "selected": selected, "manifest": manifest,
        "admission": admission, "expected_admission_sha256": sha256_json(admission),
        "artifacts": artifacts, "report": report,
        "payload_retention_hours": 72 if kind == "not_modified" else None,
    }


def _health(store, *, now=NOW):
    return {
        row["target_identity"]: row for row in store.admitted_snapshot(now=now)[1]
    }


def exercise_committed_ashby_reuse(repository):
    store, _, requests, evidence = _scenario(repository)
    before = _health(store)
    assert len(requests) == 2
    assert DYNAMIC in {x["target_identity"] for x in store.health_candidates(now=NOW, limit=20)}
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 1
    after = _health(store, now=PERSISTED)
    assert datetime.fromisoformat(after[DYNAMIC]["health_checked_at"]) == NOW
    assert before[DYNAMIC]["health_evidence_sha256"] != after[DYNAMIC]["health_evidence_sha256"]
    assert before[STATIC] == after[STATIC]
    assert DYNAMIC not in {x["target_identity"] for x in store.health_candidates(now=PERSISTED, limit=20)}
    assert DYNAMIC in _health(store, now=NOW + timedelta(hours=12))
    assert DYNAMIC not in _health(store, now=NOW + timedelta(hours=49))
    # Replaying committed inventory cannot move time forward or create another proof.
    with repository.connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) AS total FROM source_discovery_health_evidence WHERE target_identity=?",
            (DYNAMIC,),
        ).fetchone()["total"]
        assert count == 2
    replay = persist_shard_artifacts(
        repository=repository, registry=evidence["selected"], manifest=evidence["manifest"],
        artifacts=evidence["artifacts"], now=lambda: PERSISTED + timedelta(hours=1),
    )
    assert replay.replayed and replay.persisted_at == PERSISTED
    assert reuse_committed_ashby_health(repository, now=PERSISTED + timedelta(hours=1), **(
        evidence | {"report": replay}
    )) == 0
    assert _health(store, now=PERSISTED + timedelta(hours=1)) == after
    assert len(requests) == 2


def test_complete_native_ashby_inventory_renews_only_due_dynamic_board(tmp_path):
    exercise_committed_ashby_reuse(SQLiteRepository(tmp_path / "inventory.sqlite"))


@pytest.mark.parametrize("kind", ["empty", "partial", "not_modified", "invalid"])
def test_unsuccessful_or_cached_ashby_inventory_cannot_renew(tmp_path, kind):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, requests, evidence = _scenario(repository, kind=kind)
    before = _health(store)
    target = next(t for a in evidence["artifacts"] for t in a.targets if t.target_identity == DYNAMIC)
    assert "ashby_health_full_200" not in target.telemetry
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 0
    assert _health(store, now=PERSISTED) == before
    assert len(requests) == (4 if kind == "not_modified" else 2)
    if kind == "not_modified":
        assert target.telemetry.get("board_not_modified_etag") == '"fixture"'
        assert target.raw_postings_received == 0


@pytest.mark.parametrize(("age", "expected"), [(23, 0), (24, 1), (48, 0)])
def test_only_due_and_current_at_observation(tmp_path, age, expected):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    _, _, _, evidence = _scenario(repository, age=age)
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == expected


def test_later_negative_decision_wins_under_discovery_lock(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository)
    store.record_health(
        target_identity=DYNAMIC, checked_at=NOW + timedelta(minutes=1),
        result={"classification": "invalid", "http_status": 404, "request_count": 1,
                "current_postings": None, "inventory_exact": None, "error": "HTTP 404"},
    )
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 0
    assert DYNAMIC not in _health(store, now=PERSISTED)


def test_stale_inventory_observation_or_uncommitted_run_holds(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository)
    assert reuse_committed_ashby_health(repository, now=NOW + timedelta(hours=48), **evidence) == 0
    forged = evidence | {"report": evidence["report"].model_copy(update={"run_id": "missing-run"})}
    with pytest.raises(ValueError, match="committed plan"):
        reuse_committed_ashby_health(repository, now=PERSISTED, **forged)
    assert datetime.fromisoformat(_health(store, now=PERSISTED)[DYNAMIC]["health_checked_at"]) == NOW - timedelta(hours=40)


def test_admission_digest_and_selected_board_must_match(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    _, _, _, evidence = _scenario(repository)
    tampered = copy.deepcopy(evidence["admission"])
    tampered["health_evidence"][0]["health_evidence_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="committed plan"):
        reuse_committed_ashby_health(repository, now=PERSISTED, **(evidence | {"admission": tampered}))
    with pytest.raises(ValueError, match="health digest"):
        reuse_committed_ashby_health(repository, now=PERSISTED, **(
            evidence | {"admission": tampered, "expected_admission_sha256": sha256_json(tampered)}
        ))


def test_ambiguous_case_alias_cannot_renew(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    _, _, _, evidence = _scenario(repository, alias=True)
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 0


def test_old_or_altered_artifact_cannot_mint_fresh_witness(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    _, _, _, evidence = _scenario(repository)
    artifact = evidence["artifacts"][0]
    payload = artifact.model_dump(mode="json")
    target = next(t for t in payload["targets"] if t["target_identity"] == DYNAMIC)
    target["telemetry"].pop("ashby_health_full_200")
    # Removing a committed marker changes its authenticated content.
    with pytest.raises(ValueError):
        ShardCollectionArtifact.model_validate(payload)
    artifact.targets[0].telemetry["received"] = 999
    with pytest.raises(ValueError):
        reuse_committed_ashby_health(repository, now=PERSISTED, **evidence)

def test_unlisted_is_counted_in_raw_health_not_deliverable_inventory(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository, kind="unlisted")
    target = next(t for a in evidence["artifacts"] for t in a.targets if t.target_identity == DYNAMIC)
    assert target.raw_postings_received == 3
    assert len(target.jobs) == 2
    assert target.telemetry["skipped_unlisted"] == 1
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 1
    renewed = next(t for t in store.admitted_targets(now=PERSISTED) if t.target_identity == DYNAMIC)
    assert renewed.health_current_postings == 3

def test_duplicate_job_observation_is_not_committed_or_renewed(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, prior, _, evidence = _scenario(repository, kind="duplicate")
    assert evidence is None
    assert datetime.fromisoformat(_health(store, now=PERSISTED)[DYNAMIC]["health_checked_at"]) == prior

def test_other_failed_board_does_not_erase_committed_success(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository, kind="other_invalid")
    before = _health(store)
    assert evidence["report"].status == "partial"
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 1
    assert _health(store, now=PERSISTED)[STATIC] == before[STATIC]


def test_equal_time_competing_active_evidence_remains_untouched(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository)
    store.record_health(
        target_identity=DYNAMIC, checked_at=NOW,
        result={"classification": "active", "current_postings": 7, "inventory_exact": True,
                "http_status": 200, "request_count": 1, "error": None},
    )
    before = _health(store, now=PERSISTED)
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 0
    assert _health(store, now=PERSISTED) == before


def test_legacy_valid_artifact_without_new_marker_still_commits_but_never_renews(tmp_path):
    from job_scout.shard_collection import _build_artifact

    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository)
    before = _health(store)
    legacy = []
    for artifact in evidence["artifacts"]:
        targets = [
            t.model_copy(update={"telemetry": {
                key: value for key, value in t.telemetry.items()
                if key != "ashby_health_full_200"
            }})
            for t in artifact.targets
        ]
        legacy.append(_build_artifact(
            registry=evidence["selected"], manifest=evidence["manifest"],
            shard_id=artifact.shard_id, source=artifact.source,
            started_at=artifact.started_at, completed_at=artifact.completed_at, targets=targets,
        ))
    report = persist_shard_artifacts(
        repository=repository, registry=evidence["selected"], manifest=evidence["manifest"],
        artifacts=legacy, now=lambda: PERSISTED,
    )
    assert report.status == "success"
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **(
        evidence | {"artifacts": legacy, "report": report}
    )) == 0
    assert _health(store, now=PERSISTED) == before


def test_legacy_refresh_plan_serialization_excludes_optional_binding(tmp_path):
    from job_scout.inventory_refresh import RefreshPlan, build_refresh_plan

    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    _, _, _, evidence = _scenario(repository)
    plan, _, _ = build_refresh_plan(registry=evidence["parent"], cohort=0)
    legacy = plan.model_dump(mode="json")
    assert "ashby_health_admission_sha256" not in legacy
    assert RefreshPlan.model_validate(legacy).ashby_health_admission_sha256 is None
    bound = plan.model_copy(update={
        "ashby_health_admission_sha256": evidence["expected_admission_sha256"],
    })
    assert RefreshPlan.model_validate(bound.model_dump(mode="json")).ashby_health_admission_sha256 == (
        evidence["expected_admission_sha256"]
    )


def test_wrong_bound_parent_or_missing_dynamic_health_cannot_renew(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    _, _, _, evidence = _scenario(repository)
    admission = copy.deepcopy(evidence["admission"])
    admission["health_evidence"] = [
        item for item in admission["health_evidence"] if item["target_identity"] != DYNAMIC
    ]
    admission["health_evidence_sha256"] = sha256_json(admission["health_evidence"])
    with pytest.raises(ValueError, match="missing planned health evidence"):
        reuse_committed_ashby_health(repository, now=PERSISTED, **(
            evidence | {"admission": admission, "expected_admission_sha256": sha256_json(admission)}
        ))
    parent = evidence["parent"].model_copy(update={"registry_id": "other-parent"})
    with pytest.raises(ValueError, match="parent or selected"):
        reuse_committed_ashby_health(repository, now=PERSISTED, **(evidence | {"parent": parent}))

def test_rehashed_artifact_cannot_borrow_previous_committed_run_id(tmp_path):
    from job_scout.shard_collection import _build_artifact
    from job_scout.shard_fanin import _artifact_set_sha

    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository)
    before = _health(store)
    changed = []
    for artifact in evidence["artifacts"]:
        targets = [
            t.model_copy(update={
                "raw_postings_received": t.raw_postings_received + 1,
                "telemetry": t.telemetry | {"received": t.raw_postings_received + 1},
            }) if t.target_identity == DYNAMIC else t
            for t in artifact.targets
        ]
        changed.append(_build_artifact(
            registry=evidence["selected"], manifest=evidence["manifest"],
            shard_id=artifact.shard_id, source=artifact.source,
            started_at=artifact.started_at, completed_at=artifact.completed_at, targets=targets,
        ))
    forged_report = evidence["report"].model_copy(update={
        "artifact_set_sha256": _artifact_set_sha(changed),
    })
    with pytest.raises(ValueError, match="committed plan"):
        reuse_committed_ashby_health(repository, now=PERSISTED, **(
            evidence | {"artifacts": changed, "report": forged_report}
        ))
    assert _health(store, now=PERSISTED) == before


def test_committed_target_observation_mismatch_cannot_renew(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository)
    before = _health(store)
    # Deliberately inconsistent disposable fixture, not a production write.
    with repository.connect() as connection:
        connection.execute(
            "UPDATE inventory_target_observations SET raw_postings_received=2 "
            "WHERE run_id=? AND target_identity=?", (evidence["report"].run_id, DYNAMIC),
        )
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 0
    assert _health(store, now=PERSISTED) == before

def test_active_case_alias_admitted_after_plan_cannot_renew_original(tmp_path):
    repository = SQLiteRepository(tmp_path / "inventory.sqlite")
    store, _, _, evidence = _scenario(repository)
    alias = _target("ashby:Synthetic-Dynamic")
    store.observe_candidate(
        target_identity=alias.target_identity, source=alias.source,
        coordinates=alias.coordinates, company_hint=alias.company_hint,
        discovery_source="commoncrawl-cdx", crawl_id="CC-MAIN-synthetic",
        query_id="ashby", captured_at="20261003120000",
        discovered_url="https://jobs.ashbyhq.com/Synthetic-Dynamic",
        observed_at=NOW + timedelta(minutes=1),
    )
    store.record_health(
        target_identity=alias.target_identity, checked_at=NOW + timedelta(minutes=1),
        result={"classification": "active", "http_status": 200, "request_count": 1,
                "current_postings": 1, "inventory_exact": True, "error": None},
    )
    before = _health(store, now=PERSISTED)
    assert reuse_committed_ashby_health(repository, now=PERSISTED, **evidence) == 0
    assert _health(store, now=PERSISTED) == before
