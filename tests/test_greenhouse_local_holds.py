"""Synthetic cross-path holds with ordinary collectors and mock transport."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx
import pytest

from job_scout import inventory_refresh, profile_delivery_runner, source_discovery
from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.greenhouse_request import (
    CommittedClaim,
    Permit,
    Scope,
    greenhouse_attempt_permit,
    scoped_attempt_gate,
)
from job_scout.inventory_refresh import complete_scheduled_cohort
from job_scout.production_registry import (
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
)
from job_scout.shard_collection import ShardCollectionArtifact, ShardLocalStatus, collect_shard
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.target_universe_health_v1 import run as alternate

NOW = datetime(2026, 12, 14, 21, tzinfo=UTC)
SLUGS = ("synthetic-a", "synthetic-block", "synthetic-burn", "synthetic-z")
BEFORE = SLUGS[1]
BURNED = SLUGS[2]
PIN = "a" * 64
TOKEN = b"synthetic approval only"
HOLD_COUNTS = {"before_egress": 1, "claim_burned_or_unknown": 1}
Client = httpx.Client


def identity(board):
    return f"greenhouse:{board}"


def target(board):
    return {
        "target_identity": identity(board),
        "source": "greenhouse",
        "coordinates": {"board": board},
        "historical_occurrence_count": 1,
    }


def scope(board):
    token = TOKEN if board == BURNED else b"not supplied"
    return Scope(
        board, PIN, "fixture-slot", "fixture-generation", NOW + timedelta(minutes=1),
        NOW - timedelta(seconds=1), NOW + timedelta(minutes=2), sha256(token).hexdigest(),
    )


class MockWork:
    def __init__(self, ordinary_jobs=None):
        self.ordinary = []
        self.committed = 0
        self.physical = 0
        self.ordinary_jobs = ordinary_jobs

    def client(self, **kwargs):
        def respond(request):
            assert request.url.host == "boards-api.greenhouse.io"
            board = request.url.path.split("/")[-2]
            self.ordinary.append(board)
            jobs = [] if self.ordinary_jobs is None else self.ordinary_jobs(board)
            return httpx.Response(200, json={"jobs": jobs})

        return Client(transport=httpx.MockTransport(respond), trust_env=False, **kwargs)

    def claim(self, scope, permit):
        assert scope.board == permit.board == BURNED
        self.committed += 1
        return CommittedClaim(scope, "synthetic durable receipt")

    def protected(self, request):
        assert request.url.path.endswith(f"/{BURNED}/jobs")
        assert self.committed == 1
        self.physical += 1
        return httpx.Response(429)

    def install(self, boards=(BEFORE, BURNED)):
        return scoped_attempt_gate(
            [scope(board) for board in boards],
            clock=lambda: NOW, claim=self.claim,
            single_hop_transport=httpx.MockTransport(self.protected),
        )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "NEON_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    return SQLiteRepository(tmp_path / "synthetic.sqlite")


def registry(boards=SLUGS):
    return ProductionSourceRegistry(
        registry_id="synthetic-registry",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={"greenhouse": len(boards)} if boards else {},
        targets=[
            ProductionTarget(
                target_identity=identity(board), source="greenhouse", coordinates={"board": board},
                company_hint="Synthetic Employer",
            )
            for board in boards
        ],
    )


def test_native_continues_and_flushes_only_two_real_checks(repo, tmp_path, monkeypatch):
    store = SourceDiscoveryStore(repo)
    for board in SLUGS:
        url = f"https://job-boards.greenhouse.io/{board}/jobs/1"
        store.observe_candidate(
            **source_discovery.candidate_from_url(url),
            discovery_source="synthetic-ordinary", crawl_id="fixture", query_id="fixture",
            captured_at=NOW.isoformat(), discovered_url=url, observed_at=NOW,
        )
    mock = MockWork()
    monkeypatch.setattr(source_discovery, "create_repository", lambda path: repo)
    monkeypatch.setattr(source_discovery, "load_production_registry", lambda path: registry(()))
    monkeypatch.setattr(source_discovery.httpx, "Client", mock.client)

    with mock.install(), greenhouse_attempt_permit(Permit(BURNED, PIN, "fixture-slot", "fixture-generation", TOKEN)):
        report = source_discovery.run_once(
            database=tmp_path / "ignored.sqlite", base_registry_path=tmp_path / "unused.json",
            output=tmp_path / "private-result.json", skip_discovery=True, now=NOW, health_delay_seconds=0,
        )

    assert mock.ordinary == [SLUGS[0], SLUGS[-1]]
    assert mock.committed == mock.physical == 1  # odd transport state is not reported as provider health
    assert report["health"] == {
        "checked": 2, "selection_reasons": {"new_candidate": 2}, "classifications": {"valid_empty": 2},
        "newly_admitted": 0, "reactivated": 0, "local_authorization_holds": HOLD_COUNTS,
    }
    with repo.connect() as db:
        rows = db.execute(
            "SELECT target_identity,latest_health_classification,latest_health_checked_at,admitted "
            "FROM source_discovery_targets ORDER BY target_identity",
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        (identity(SLUGS[0]), "valid_empty", NOW.isoformat(), 0),
        (identity(BEFORE), None, None, 0),
        (identity(BURNED), None, None, 0),
        (identity(SLUGS[-1]), "valid_empty", NOW.isoformat(), 0),
    ]


@pytest.mark.parametrize("full", [False, True])
def test_alternate_continues_without_fake_checkpoints(full, tmp_path, monkeypatch):
    mock = MockWork()
    manifest = {"manifest_sha256": "canonical", "targets": [target(board) for board in SLUGS]}
    monkeypatch.setattr(alternate, "load_manifest", lambda: manifest)
    monkeypatch.setattr(alternate, "load_full_manifest", lambda _: manifest)
    monkeypatch.setattr(alternate, "CHECKPOINTS", tmp_path / "pilot-checkpoints")
    monkeypatch.setattr(alternate, "PILOT_RESULTS", tmp_path / "pilot.json")
    monkeypatch.setattr(alternate, "PILOT_REPORT", tmp_path / "pilot.md")
    monkeypatch.setattr(alternate.httpx, "Client", mock.client)

    with (
        alternate.full_output_paths(tmp_path / "full-health"),
        mock.install(),
        greenhouse_attempt_permit(Permit(BURNED, PIN, "fixture-slot", "fixture-generation", TOKEN)),
    ):
        report = alternate.run_full(0, 4) if full else alternate.run_pilot(0)

        assert alternate.completed(target(BEFORE), manifest, full=full) is None
        assert alternate.completed(target(BURNED), manifest, full=full) is None
        for board in (SLUGS[0], SLUGS[-1]):
            checkpoint = alternate.completed(target(board), manifest, full=full)
            assert checkpoint["classification"] == "valid_empty"
            assert checkpoint["request_count"] == 1
        results_file = alternate.FULL_RESULTS if full else alternate.PILOT_RESULTS
        persisted = json.loads(results_file.read_text(encoding="utf-8"))

    assert [row["target_identity"] for row in persisted["results"]] == [
        identity(SLUGS[0]), identity(SLUGS[-1]),
    ]
    assert mock.ordinary == [SLUGS[0], SLUGS[-1]]
    assert mock.committed == mock.physical == 1
    assert report["local_authorization_holds"] == HOLD_COUNTS
    if full:
        assert (report["completed"], report["remaining"]) == (2, 2)


@pytest.mark.parametrize("all_held", [False, True])
def test_inventory_continues_but_hold_is_never_provider_evidence_or_complete(all_held, repo, tmp_path):
    boards = (BEFORE,) if all_held else (SLUGS[0], BEFORE, SLUGS[-1])
    primary = registry(boards)
    manifest = build_shard_manifest(primary, shard_counts_by_source={"greenhouse": 1})

    def jobs(board):
        assert board in boards
        return [{
            "id": boards.index(board) + 1,
            "title": "Synthetic engineer",
            "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/1",
            "first_published": (NOW - timedelta(days=1)).isoformat(),
        }]

    # Establish prior legitimate board coverage. A later local hold must not
    # renew it, invalidate jobs, or replace it with a provider failure row.
    prior_registry = registry((BEFORE,))
    prior_manifest = build_shard_manifest(prior_registry, shard_counts_by_source={"greenhouse": 1})
    prior_mock = MockWork(ordinary_jobs=jobs)
    earlier = NOW - timedelta(minutes=30)
    prior_artifact = collect_shard(
        registry=prior_registry, manifest=prior_manifest, shard_id=prior_manifest.shards[0].shard_id,
        collector_factory=lambda _: GreenhouseCollector(prior_mock.client()), now=lambda: earlier,
    )
    prior = persist_shard_artifacts(
        repository=repo, registry=prior_registry, manifest=prior_manifest, artifacts=[prior_artifact],
        now=lambda: earlier,
    )
    assert prior.status == "success"
    assert "local_authorization_holds" not in prior.model_dump(mode="json")

    mock = MockWork(ordinary_jobs=jobs)
    with mock.install((BEFORE,)):
        artifact = collect_shard(
            registry=primary, manifest=manifest, shard_id=manifest.shards[0].shard_id,
            collector_factory=lambda _: GreenhouseCollector(mock.client()), now=lambda: NOW,
        )
    # Real artifact serialization / authenticated validation, not an unvalidated object.
    artifact = ShardCollectionArtifact.model_validate_json(artifact.model_dump_json())
    held = next(row for row in artifact.targets if row.target_identity == identity(BEFORE))
    assert held.status is ShardLocalStatus.AUTHORIZATION_HOLD
    assert held.authorization_held and held.jobs == [] and held.raw_postings_received == 0
    assert held.telemetry == {"local_authorization_hold": "before_egress"}
    with pytest.raises(ValueError, match="cannot include provider evidence"):
        type(held).model_validate({**held.model_dump(), "raw_postings_received": 1})
    legitimate = [board for board in boards if board != BEFORE]
    assert mock.ordinary == legitimate
    assert mock.committed == mock.physical == 0
    assert artifact.metrics.targets_succeeded == artifact.metrics.targets_attempted == len(legitimate)
    assert artifact.metrics.targets_failed == 0

    with pytest.raises(ValueError, match="successful authoritative target collection"):
        persist_shard_artifacts(
            repository=repo, registry=primary, manifest=manifest, artifacts=[artifact],
            invalidated_identities=[("greenhouse", BEFORE, "1")], now=lambda: NOW,
        )
    report = persist_shard_artifacts(
        repository=repo, registry=primary, manifest=manifest, artifacts=[artifact], now=lambda: NOW,
    )
    assert report.status == ("failure" if all_held else "partial")
    assert report.metrics.targets_attempted == len(legitimate)
    assert report.metrics.targets_failed == 0
    assert report.local_authorization_holds == 1
    replay = persist_shard_artifacts(
        repository=repo, registry=primary, manifest=manifest, artifacts=[artifact], now=lambda: NOW,
    )
    assert replay.replayed and replay.local_authorization_holds == 1
    with repo.connect() as db:
        for table in ("inventory_target_observations", "inventory_run_jobs"):
            rows = db.execute(
                f"SELECT target_identity FROM {table} WHERE run_id=? ORDER BY target_identity",
                (report.run_id,),
            ).fetchall()
            assert [row[0] for row in rows] == [identity(board) for board in legitimate]
        prior_coverage = db.execute(
            "SELECT last_run_id,observation_count FROM inventory_target_coverage_state "
            "WHERE target_identity=?", (identity(BEFORE),),
        ).fetchone()
        assert tuple(prior_coverage) == (prior.run_id, 1)
        preserved = db.execute(
            "SELECT lifecycle FROM jobs WHERE source_board_id=?", (BEFORE,),
        ).fetchone()
        assert preserved[0] != "closed"
    report_path = tmp_path / "fanin.json"
    report_path.write_text(json.dumps({"fan_in": report.model_dump(mode="json")}))
    completion = complete_scheduled_cohort(repository=repo, cohort=1, fan_in_report=report_path)
    assert completion["marked_completed"] is False


def test_inventory_cli_persists_sibling_and_report_but_stops_before_workflow_release(
    repo, tmp_path, monkeypatch,
):
    primary = registry((SLUGS[0], BEFORE))
    manifest = build_shard_manifest(primary, shard_counts_by_source={"greenhouse": 1})
    mock = MockWork()
    with mock.install((BEFORE,)):
        artifact = collect_shard(
            registry=primary, manifest=manifest, shard_id=manifest.shards[0].shard_id,
            collector_factory=lambda _: GreenhouseCollector(mock.client()), now=lambda: NOW,
        )
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(primary.model_dump_json())
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(manifest.model_dump_json())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "synthetic-shard.json").write_text(artifact.model_dump_json())
    report_path = tmp_path / "fan-in.json"
    monkeypatch.setattr(inventory_refresh, "create_repository", lambda path: repo)
    monkeypatch.setattr(sys, "argv", [
        "inventory-refresh", "fan-in", "--registry", str(registry_path),
        "--parent-registry", str(registry_path), "--manifest", str(manifest_path),
        "--artifacts-dir", str(artifacts), "--database", str(tmp_path / "ignored.sqlite"),
        "--retention-hours", "72", "--skip-retention", "--output", str(report_path),
    ])
    with pytest.raises(SystemExit, match="held before release"):
        inventory_refresh.main()
    payload = json.loads(report_path.read_text())
    assert payload["fan_in"]["status"] == "partial"
    assert payload["fan_in"]["local_authorization_holds"] == 1
    assert payload["fan_in"]["metrics"]["targets_attempted"] == 1
    with repo.connect() as db:
        rows = db.execute("SELECT target_identity FROM inventory_target_observations").fetchall()
        assert [row[0] for row in rows] == [identity(SLUGS[0])]
    # This independently callable guarded path also rejects the same report
    # before beginning profile reconciliation, even if the workflow was bypassed.
    monkeypatch.setenv("JOBSIFT_FAN_IN_REPORT", str(report_path))
    monkeypatch.setattr(profile_delivery_runner, "run_active_profiles", lambda **_: pytest.fail(
        "a held source report must not reach profile delivery",
    ))
    with pytest.raises(SystemExit) as blocked:
        profile_delivery_runner.main()
    assert blocked.value.code == 1
