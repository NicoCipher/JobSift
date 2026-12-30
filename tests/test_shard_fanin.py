from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from job_scout import inventory_refresh
from job_scout.domain.models import CollectionResult, CollectionStatus, Job, SourceTarget
from job_scout.production_registry import build_production_registry, build_shard_manifest
from job_scout.shard_collection import ShardCollectionArtifact, collect_shard
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
PERSISTED = datetime(2026, 9, 30, 12, 5, tzinfo=UTC)


def _registry():
    universe = {
        "target_records": [
            {
                "target_identity": "greenhouse:a",
                "source": "greenhouse",
                "coordinates": {"board": "a"},
                "company_hint": "Alpha",
            },
            {
                "target_identity": "greenhouse:b",
                "source": "greenhouse",
                "coordinates": {"board": "b"},
                "company_hint": "Beta",
            },
        ]
    }
    health = {
        "manifest_sha256": "a" * 64,
        "updated_at": "2026-09-09T05:13:04+00:00",
        "results": [
            {
                "target_identity": item["target_identity"],
                "source": "greenhouse",
                "classification": "active",
                "current_postings": 2,
                "inventory_exact": True,
                "manifest_sha256": "a" * 64,
            }
            for item in universe["target_records"]
        ],
    }
    return build_production_registry(
        universe=universe,
        health=health,
        target_universe_git_blob_sha="b" * 40,
        registry_id="test-registry",
    )


def _job(
    target: SourceTarget,
    *,
    suffix: str = "",
    board: str | None = None,
    company: str | None = None,
) -> Job:
    source_id = f"job-{target.board_id}{suffix}"
    return Job(
        id=source_id,
        source="greenhouse",
        source_job_id=source_id,
        source_board_id=board or target.board_id,
        title="Software Engineer",
        company=company or target.company,
        description_text="Build reliable software systems.",
        job_url=f"https://example.test/{target.board_id}/{source_id}",
        canonical_url=f"https://example.test/{target.board_id}/{source_id}",
        country="United States",
        eligible_countries={"United States"},
        posted_at=NOW - timedelta(hours=2),
        discovered_at=NOW,
        last_seen_at=NOW,
        content_fingerprint=f"fp-{source_id}",
    )


def _artifact(
    registry,
    manifest,
    shard_id: str,
    *,
    duplicate_jobs: bool = False,
    partial_board: str | None = None,
    stale_board: str | None = None,
    aging_board: str | None = None,
    wrong_board: bool = False,
    provider_company: str | None = None,
    observed_at: datetime = NOW,
    empty_board: str | None = None,
    filtered_board: str | None = None,
) -> ShardCollectionArtifact:
    class Collector:
        client = None

        def __init__(self, source: str) -> None:
            self.source = source

        def collect(self, target: SourceTarget) -> CollectionResult:
            job = _job(
                target,
                board="wrong" if wrong_board else None,
                company=provider_company,
            )
            if target.board_id == stale_board:
                job = job.model_copy(update={"posted_at": NOW - timedelta(hours=96)})
            elif target.board_id == aging_board:
                job = job.model_copy(update={"posted_at": NOW - timedelta(hours=71)})
            job = job.model_copy(update={"last_seen_at": observed_at, "discovered_at": observed_at})
            jobs = [job, job.model_copy(deep=True)] if duplicate_jobs else [job]
            if target.board_id in {empty_board, filtered_board}:
                jobs = []
            partial = target.board_id == partial_board
            return CollectionResult(
                source=self.source,
                target=target,
                status=CollectionStatus.PARTIAL if partial else CollectionStatus.SUCCESS,
                jobs=jobs,
                errors=["one provider row was rejected"] if partial else [],
                raw_postings_received=len(jobs) + (1 if partial or target.board_id == filtered_board else 0),
            )

    return collect_shard(
        registry=registry,
        manifest=manifest,
        shard_id=shard_id,
        collector_factory=Collector,
        now=lambda: observed_at,
        monotonic=lambda: 0.0,
    )


def _inventory_table_exists(repository: SQLiteRepository) -> bool:
    with repository.connect() as connection:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='inventory_runs'"
            ).fetchone()
            is not None
        )


def test_non_incremental_stale_jobs_do_not_fill_identity_ledger(tmp_path: Path) -> None:
    target = _registry().targets[0].source_target()
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    workday = _job(target).model_copy(
        update={
            "id": "workday-stale",
            "source": "workday",
            "source_job_id": "workday-stale",
            "source_board_id": "workday-board",
            "posted_at": NOW - timedelta(hours=96),
        }
    )

    assert repository.record_pruned_identities([workday], pruned_at=PERSISTED) == 1
    repository.upsert_job(workday)
    result = repository.prune_stale_inventory(retention_hours=72, now=PERSISTED)

    assert result["deleted_jobs"] == 1
    with repository.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM job_identity_ledger"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT 1 FROM jobs WHERE id=?",
            (workday.id,),
        ).fetchone() is None


def test_non_incremental_invalidated_jobs_compact_without_ledger_rows(
    tmp_path: Path,
) -> None:
    target = _registry().targets[0].source_target()
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    workday = _job(target).model_copy(
        update={
            "id": "workday-invalidated",
            "source": "workday",
            "source_job_id": "workday-invalidated",
            "source_board_id": "workday-board",
        }
    )
    repository.upsert_job(workday)

    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "INSERT INTO job_matches VALUES (?,?,?,?,?,?,?,?)",
            (
                workday.id,
                "workday-client",
                "eligible",
                90,
                "[]",
                "[]",
                PERSISTED.isoformat(),
                "test-matcher",
            ),
        )
        compacted = repository._compact_invalidated_identities_in_connection(
            connection,
            [("workday", "workday-board", "workday-invalidated")],
            invalidated_at=PERSISTED,
        )

    assert compacted == 1
    with repository.connect() as connection:
        row = connection.execute(
            "SELECT lifecycle,payload_json FROM jobs WHERE id=?",
            (workday.id,),
        ).fetchone()
        assert row is not None
        assert row["lifecycle"] == "closed"
        assert Job.model_validate_json(row["payload_json"]).description_text is None
        assert connection.execute(
            "SELECT COUNT(*) FROM job_identity_ledger"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM job_matches WHERE job_id=?",
            (workday.id,),
        ).fetchone()[0] == 0


def test_successful_fan_in_can_write_history_coverage_report(tmp_path: Path) -> None:
    registry = _registry()
    manifest = build_shard_manifest(
        registry,
        shard_counts_by_source={"greenhouse": 2},
    )
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000"),
        _artifact(registry, manifest, "greenhouse-001"),
    ]
    repository = SQLiteRepository(tmp_path / "coverage-after-fanin.sqlite3")

    report = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        now=lambda: PERSISTED,
    )
    assert report.status == "success"

    coverage_payload = inventory_refresh.build_fan_in_coverage_payload(
        repository=repository,
        run_id=report.run_id,
        parent_registry=registry,
        selected_registry=registry,
        generated_at=report.persisted_at,
    )
    coverage_path = tmp_path / "coverage.json"
    inventory_refresh._write_json(coverage_path, coverage_payload)

    written = json.loads(coverage_path.read_text(encoding="utf-8"))
    assert written["theoretical"]["selection_strategy"] == "oldest-due-v1"
    assert written["theoretical"]["providers"][0]["source"] == "greenhouse"
    assert written["observed"]["run_id"] == report.run_id
    assert written["observed"]["providers"][0]["current_targets_attempted"] == 2


def test_fan_in_persists_once_and_replays_without_mutating_artifacts(tmp_path: Path) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", duplicate_jobs=True),
        _artifact(registry, manifest, "greenhouse-001"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    first = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        now=lambda: PERSISTED,
    )

    assert first.status == "success"
    assert first.replayed is False
    assert first.metrics.targets_attempted == 2
    assert first.metrics.raw_postings_received == 3
    assert first.metrics.normalized_job_records == 3
    assert first.metrics.unique_normalized_jobs == 2
    assert first.metrics.duplicate_job_records_suppressed == 1
    assert first.metrics.inventory_memberships == 2

    store = InventoryRunStore(repository)
    assert len(
        store.active_job_ids(
            first.run_id,
            retention_hours=72,
            evaluated_at=first.collection_completed_at,
        )
    ) == 2
    assert store.get(first.run_id) is not None
    assert store.get(first.run_id).status == "success"

    with repository.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM inventory_run_jobs WHERE run_id=?",
                (first.run_id,),
            ).fetchone()[0]
            == 2
        )
        observations = connection.execute(
            "SELECT target_identity,status,raw_postings_received,normalized_jobs,"
            "postings_with_trustworthy_timestamps,postings_at_most_24h_old "
            "FROM inventory_target_observations WHERE run_id=? "
            "ORDER BY target_identity",
            (first.run_id,),
        ).fetchall()
        assert len(observations) == 2
        assert [row["status"] for row in observations] == ["success", "success"]
        assert sum(row["raw_postings_received"] for row in observations) == 3
        assert sum(row["normalized_jobs"] for row in observations) == 3
        assert sum(row["postings_with_trustworthy_timestamps"] for row in observations) == 3
        assert sum(row["postings_at_most_24h_old"] for row in observations) == 3

    second = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        now=lambda: PERSISTED + timedelta(hours=1),
    )

    assert second.run_id == first.run_id
    assert second.replayed is True
    assert second.persisted_at == first.persisted_at
    ShardCollectionArtifact.model_validate(artifacts[0].model_dump(mode="json"))

    with repository.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM inventory_run_jobs WHERE run_id=?",
                (first.run_id,),
            ).fetchone()[0]
            == 2
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM inventory_target_observations WHERE run_id=?",
            (first.run_id,),
        ).fetchone()[0] == 2


def test_fan_in_fails_closed_before_inventory_mutation_for_missing_shard(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifact = _artifact(registry, manifest, "greenhouse-000")
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    with pytest.raises(ValueError, match="incomplete"):
        persist_shard_artifacts(
            repository=repository,
            registry=registry,
            manifest=manifest,
            artifacts=[artifact],
        )

    assert _inventory_table_exists(repository) is False
    with repository.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_fan_in_fails_closed_on_job_target_provenance_before_mutation(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 1})
    artifact = _artifact(
        registry,
        manifest,
        "greenhouse-000",
        wrong_board=True,
    )
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    with pytest.raises(ValueError, match="job provenance"):
        persist_shard_artifacts(
            repository=repository,
            registry=registry,
            manifest=manifest,
            artifacts=[artifact],
        )

    assert _inventory_table_exists(repository) is False
    with repository.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_fan_in_retention_routes_expired_payloads_directly_to_identity_ledger(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", stale_board="a"),
        _artifact(registry, manifest, "greenhouse-001", stale_board="a"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    report = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        payload_retention_hours=72,
        now=lambda: PERSISTED,
    )

    assert report.status == "success"
    assert report.metrics.normalized_job_records == 2
    assert report.metrics.unique_normalized_jobs == 2
    assert report.metrics.inventory_memberships == 1

    with repository.connect() as connection:
        jobs = connection.execute(
            "SELECT source_job_id,payload_json FROM jobs ORDER BY source_job_id"
        ).fetchall()
        ledger = connection.execute(
            "SELECT source_job_id,pruned_at FROM job_identity_ledger ORDER BY source_job_id"
        ).fetchall()
        memberships = connection.execute(
            "SELECT job_id FROM inventory_run_jobs WHERE run_id=?",
            (report.run_id,),
        ).fetchall()

    assert [row["source_job_id"] for row in jobs] == ["job-b"]
    assert [row["source_job_id"] for row in ledger] == ["job-a"]
    assert ledger[0]["pruned_at"] == PERSISTED.isoformat()
    assert len(memberships) == 1


def test_stale_identity_path_never_downgrades_delivered_history(
    tmp_path: Path,
) -> None:
    registry = _registry()
    target = registry.targets[0].source_target()
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    stale = _job(target).model_copy(update={"posted_at": NOW - timedelta(hours=96)})

    with repository.connect() as connection:
        connection.execute(
            "INSERT INTO job_identity_ledger "
            "(source,source_board_id,source_job_id,canonical_url,employer_id,company,"
            "first_seen_at,last_seen_at,pruned_at,was_delivered) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                stale.source,
                stale.source_board_id,
                stale.source_job_id,
                str(stale.canonical_url),
                stale.employer_id,
                stale.company,
                (NOW - timedelta(days=10)).isoformat(),
                (NOW - timedelta(days=1)).isoformat(),
                (NOW - timedelta(days=1)).isoformat(),
                1,
            ),
        )

    repository.record_pruned_identities([stale], pruned_at=PERSISTED)

    with repository.connect() as connection:
        row = connection.execute(
            "SELECT was_delivered FROM job_identity_ledger "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            (stale.source, stale.source_board_id, stale.source_job_id),
        ).fetchone()

    assert row is not None
    assert row["was_delivered"] == 1


def test_stale_identity_path_preserves_latest_reobservation_through_prune(
    tmp_path: Path,
) -> None:
    registry = _registry()
    target = registry.targets[0].source_target()
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    original_first_seen = NOW - timedelta(days=10)
    stale = _job(target).model_copy(
        update={
            "posted_at": NOW - timedelta(hours=96),
            "discovered_at": original_first_seen,
            "last_seen_at": NOW,
        }
    )
    repository.upsert_job(stale)

    reobserved = stale.model_copy(
        update={"discovered_at": PERSISTED, "last_seen_at": PERSISTED}
    )
    repository.record_pruned_identities([reobserved], pruned_at=PERSISTED)
    repository.prune_stale_inventory(retention_hours=72, now=PERSISTED)

    with repository.connect() as connection:
        row = connection.execute(
            "SELECT first_seen_at,last_seen_at FROM job_identity_ledger "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            (stale.source, stale.source_board_id, stale.source_job_id),
        ).fetchone()
        live = connection.execute(
            "SELECT 1 FROM jobs WHERE source=? AND source_board_id=? AND source_job_id=?",
            (stale.source, stale.source_board_id, stale.source_job_id),
        ).fetchone()

    assert row is not None
    assert row["first_seen_at"] == original_first_seen.isoformat()
    assert row["last_seen_at"] == PERSISTED.isoformat()
    assert live is None


def test_incoming_stale_posted_at_prunes_existing_unknown_payload(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    target = next(
        target for target in registry.targets if target.target_identity == "greenhouse:a"
    )
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    stored_unknown = _job(target.source_target()).model_copy(
        update={
            "posted_at": None,
            "job_url": "https://example.test/a/old-job-a",
            "canonical_url": "https://example.test/a/old-job-a",
        }
    )
    repository.upsert_job(stored_unknown)

    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", stale_board="a"),
        _artifact(registry, manifest, "greenhouse-001", stale_board="a"),
    ]
    incoming_url = str(artifacts[0].targets[0].jobs[0].canonical_url)
    persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        payload_retention_hours=72,
        now=lambda: PERSISTED,
    )
    repository.prune_stale_inventory(retention_hours=72, now=PERSISTED)

    with repository.connect() as connection:
        live = connection.execute(
            "SELECT 1 FROM jobs WHERE source=? AND source_board_id=? AND source_job_id=?",
            (
                stored_unknown.source,
                stored_unknown.source_board_id,
                stored_unknown.source_job_id,
            ),
        ).fetchone()
        ledger = connection.execute(
            "SELECT canonical_url,last_seen_at FROM job_identity_ledger "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            (
                stored_unknown.source,
                stored_unknown.source_board_id,
                stored_unknown.source_job_id,
            ),
        ).fetchone()

    assert live is None
    assert ledger is not None
    assert ledger["canonical_url"] == incoming_url


def test_fresh_upsert_clears_prior_stale_retention_evidence(
    tmp_path: Path,
) -> None:
    registry = _registry()
    target = registry.targets[0].source_target()
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    stored = _job(target)
    repository.upsert_job(stored)

    stale = stored.model_copy(update={"posted_at": NOW - timedelta(hours=96)})
    repository.record_pruned_identities([stale], pruned_at=PERSISTED)

    fresh = stored.model_copy(
        update={
            "posted_at": PERSISTED - timedelta(hours=2),
            "last_seen_at": PERSISTED,
            "content_fingerprint": "fp-fresh-correction",
        }
    )
    repository.upsert_job(fresh)
    repository.prune_stale_inventory(retention_hours=72, now=PERSISTED)

    with repository.connect() as connection:
        live = connection.execute(
            "SELECT payload_json FROM jobs "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            (fresh.source, fresh.source_board_id, fresh.source_job_id),
        ).fetchone()
        evidence = connection.execute(
            "SELECT 1 FROM job_retention_evidence WHERE job_id=?",
            (fresh.id,),
        ).fetchone()

    assert live is not None
    assert Job.model_validate_json(live["payload_json"]).posted_at == fresh.posted_at
    assert evidence is None


def test_fan_in_replay_identity_includes_retention_policy(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", stale_board="a"),
        _artifact(registry, manifest, "greenhouse-001", stale_board="a"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    strict = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        payload_retention_hours=72,
        now=lambda: PERSISTED,
    )
    wider = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        payload_retention_hours=168,
        now=lambda: PERSISTED,
    )

    assert strict.run_id != wider.run_id
    assert strict.replayed is False
    assert wider.replayed is False
    assert strict.metrics.inventory_memberships == 1
    assert wider.metrics.inventory_memberships == 2
    assert len(
        InventoryRunStore(repository).active_job_ids(
            wider.run_id,
            retention_hours=168,
            evaluated_at=PERSISTED,
        )
    ) == 2


def test_completed_replay_reports_persisted_memberships_after_cutoff_moves(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", aging_board="a"),
        _artifact(registry, manifest, "greenhouse-001", aging_board="a"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    first = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        payload_retention_hours=72,
        now=lambda: PERSISTED,
    )
    replay = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        payload_retention_hours=72,
        now=lambda: PERSISTED + timedelta(hours=2),
    )

    assert first.metrics.inventory_memberships == 2
    assert replay.run_id == first.run_id
    assert replay.replayed is True
    assert replay.metrics.inventory_memberships == 2
    assert InventoryRunStore(repository).membership_count(first.run_id) == 2


def test_fan_in_rejects_invalid_payload_retention_before_mutating_inventory(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 1})
    artifact = _artifact(registry, manifest, "greenhouse-000")
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    with pytest.raises(ValueError, match="payload_retention_hours must be at least 1"):
        persist_shard_artifacts(
            repository=repository,
            registry=registry,
            manifest=manifest,
            artifacts=[artifact],
            payload_retention_hours=0,
            now=lambda: PERSISTED,
        )

    assert _inventory_table_exists(repository) is False


def test_fan_in_marks_complete_artifact_set_partial_when_one_target_is_partial(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", partial_board="a"),
        _artifact(registry, manifest, "greenhouse-001", partial_board="a"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    report = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        now=lambda: PERSISTED,
    )

    assert report.status == "partial"
    assert report.metrics.targets_succeeded == 1
    assert report.metrics.targets_partial == 1
    assert report.metrics.targets_failed == 0
    assert InventoryRunStore(repository).get(report.run_id).status == "partial"


def test_fan_in_resumes_running_receipt_after_persistence_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", stale_board="a"),
        _artifact(registry, manifest, "greenhouse-001", stale_board="a"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    original_upsert = repository._upsert_job_in_connection

    def fail_once(connection, job, now):
        raise RuntimeError("simulated persistence failure")

    with monkeypatch.context() as patch:
        patch.setattr(repository, "_upsert_job_in_connection", fail_once)
        with pytest.raises(RuntimeError, match="simulated persistence failure"):
            persist_shard_artifacts(
                repository=repository,
                registry=registry,
                manifest=manifest,
                artifacts=artifacts,
                now=lambda: PERSISTED,
            )

    with repository.connect() as connection:
        row = connection.execute(
            "SELECT run_id,status FROM inventory_runs ORDER BY run_id"
        ).fetchone()
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert (
            connection.execute("SELECT COUNT(*) FROM inventory_run_jobs").fetchone()[0]
            == 0
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM job_identity_ledger"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM job_retention_evidence"
        ).fetchone()[0] == 0
    assert row is not None
    assert row["status"] == "running"

    monkeypatch.setattr(repository, "_upsert_job_in_connection", original_upsert)
    resumed = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        now=lambda: PERSISTED,
    )

    assert resumed.replayed is False
    assert resumed.run_id == row["run_id"]
    assert resumed.status == "success"
    assert InventoryRunStore(repository).get(resumed.run_id).status == "success"


def test_fan_in_reverifies_artifact_hash_before_inventory_mutation(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000"),
        _artifact(registry, manifest, "greenhouse-001"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    artifacts[0].targets[0].jobs[0].title = "Tampered after validation"

    with pytest.raises(ValueError, match="artifact hash"):
        persist_shard_artifacts(
            repository=repository,
            registry=registry,
            manifest=manifest,
            artifacts=artifacts,
        )

    assert _inventory_table_exists(repository) is False
    with repository.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_fan_in_accepts_provider_company_name_different_from_registry_hint(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 1})
    artifact = _artifact(
        registry,
        manifest,
        "greenhouse-000",
        provider_company="Alpha Holdings, Inc.",
    )
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    report = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=[artifact],
        now=lambda: PERSISTED,
    )

    assert report.status == "success"
    with repository.connect() as connection:
        companies = {
            Job.model_validate_json(row["payload_json"]).company
            for row in connection.execute("SELECT payload_json FROM jobs")
        }
    assert "Alpha Holdings, Inc." in companies


def test_fan_in_atomically_closes_skipped_identity_and_reopens_rehydrated_identity(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000"),
        _artifact(registry, manifest, "greenhouse-001"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")

    target_a = registry.targets[0].source_target()
    rehydrated = _job(target_a)
    previous = rehydrated.model_copy(
        update={
            "title": "Old Matching Title",
            "content_fingerprint": "old-fingerprint",
        }
    )
    skipped = rehydrated.model_copy(
        update={
            "id": "retained-skipped",
            "source_job_id": "retained-skipped",
            "content_fingerprint": "retained-skipped-fp",
        }
    )
    repository.upsert_job(previous)
    repository.upsert_job(skipped)

    report = persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        invalidated_identities=[
            ("greenhouse", target_a.board_id, previous.source_job_id),
            ("greenhouse", target_a.board_id, skipped.source_job_id),
        ],
        now=lambda: PERSISTED,
    )

    assert report.replayed is False
    with repository.connect() as connection:
        rows = {
            row["source_job_id"]: row["lifecycle"]
            for row in connection.execute(
                "SELECT source_job_id,lifecycle FROM jobs "
                "WHERE source=? AND source_board_id=?",
                ("greenhouse", target_a.board_id),
            ).fetchall()
        }
    assert rows[previous.source_job_id] != "closed"
    assert rows[skipped.source_job_id] == "closed"


def test_fan_in_invalidation_rolls_back_if_atomic_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000"),
        _artifact(registry, manifest, "greenhouse-001"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    target_a = registry.targets[0].source_target()
    retained = _job(target_a).model_copy(
        update={
            "id": "retained-before-failure",
            "source_job_id": "retained-before-failure",
            "content_fingerprint": "retained-before-failure-fp",
        }
    )
    repository.upsert_job(retained)

    def fail_upsert(*_args, **_kwargs):
        raise RuntimeError("simulated persistence failure")

    monkeypatch.setattr(repository, "_upsert_job_in_connection", fail_upsert)

    with pytest.raises(RuntimeError, match="simulated persistence failure"):
        persist_shard_artifacts(
            repository=repository,
            registry=registry,
            manifest=manifest,
            artifacts=artifacts,
            invalidated_identities=[
                ("greenhouse", target_a.board_id, retained.source_job_id)
            ],
            now=lambda: PERSISTED,
        )

    with repository.connect() as connection:
        lifecycle = connection.execute(
            "SELECT lifecycle FROM jobs "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            ("greenhouse", target_a.board_id, retained.source_job_id),
        ).fetchone()["lifecycle"]
    assert lifecycle != "closed"


def test_fan_in_run_identity_includes_invalidation_snapshot(tmp_path: Path) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000"),
        _artifact(registry, manifest, "greenhouse-001"),
    ]

    first = persist_shard_artifacts(
        repository=SQLiteRepository(tmp_path / "first.sqlite3"),
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        now=lambda: PERSISTED,
    )
    second = persist_shard_artifacts(
        repository=SQLiteRepository(tmp_path / "second.sqlite3"),
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        invalidated_identities=[("greenhouse", "a", "retained")],
        now=lambda: PERSISTED,
    )

    assert first.run_id != second.run_id


def test_fan_in_refuses_invalidation_when_target_collection_is_partial(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", partial_board="a"),
        _artifact(registry, manifest, "greenhouse-001"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    target_a = registry.targets[0].source_target()
    retained = _job(target_a).model_copy(
        update={
            "id": "retained-partial",
            "source_job_id": "retained-partial",
            "content_fingerprint": "retained-partial-fp",
        }
    )
    repository.upsert_job(retained)

    with pytest.raises(
        ValueError,
        match="requires successful authoritative target collection",
    ):
        persist_shard_artifacts(
            repository=repository,
            registry=registry,
            manifest=manifest,
            artifacts=artifacts,
            invalidated_identities=[
                ("greenhouse", target_a.board_id, retained.source_job_id)
            ],
            now=lambda: PERSISTED,
        )

    with repository.connect() as connection:
        row = connection.execute(
            "SELECT lifecycle,payload_json FROM jobs "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            ("greenhouse", target_a.board_id, retained.source_job_id),
        ).fetchone()
    assert row is not None
    assert row["lifecycle"] != "closed"
    assert Job.model_validate_json(row["payload_json"]).description_text is not None
    assert _inventory_table_exists(repository) is False


def test_fan_in_compacts_invalidated_payload_and_preserves_identity_ledger(
    tmp_path: Path,
) -> None:
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000"),
        _artifact(registry, manifest, "greenhouse-001"),
    ]
    repository = SQLiteRepository(tmp_path / "jobs.sqlite3")
    target_a = registry.targets[0].source_target()
    retained = _job(target_a).model_copy(
        update={
            "id": "retained-compact",
            "source_job_id": "retained-compact",
            "description_text": "Sensitive full description",
            "description_html": "<p>Sensitive full description</p>",
            "raw_metadata": {"provider": "full-payload"},
            "offices": ["Remote"],
            "content_fingerprint": "retained-compact-fp",
        }
    )
    repository.upsert_job(retained)

    persist_shard_artifacts(
        repository=repository,
        registry=registry,
        manifest=manifest,
        artifacts=artifacts,
        invalidated_identities=[
            ("greenhouse", target_a.board_id, retained.source_job_id)
        ],
        now=lambda: PERSISTED,
    )

    with repository.connect() as connection:
        row = connection.execute(
            "SELECT lifecycle,payload_json FROM jobs "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            ("greenhouse", target_a.board_id, retained.source_job_id),
        ).fetchone()
        ledger = connection.execute(
            "SELECT pruned_at FROM job_identity_ledger "
            "WHERE source=? AND source_board_id=? AND source_job_id=?",
            ("greenhouse", target_a.board_id, retained.source_job_id),
        ).fetchone()
        retention = connection.execute(
            "SELECT 1 FROM job_retention_evidence WHERE job_id=?",
            (retained.id,),
        ).fetchone()

    assert row is not None
    assert row["lifecycle"] == "closed"
    compact = Job.model_validate_json(row["payload_json"])
    assert compact.description_text is None
    assert compact.description_html is None
    assert compact.raw_metadata == {}
    assert compact.offices == []
    assert ledger is not None
    assert ledger["pruned_at"] == PERSISTED.isoformat()
    assert retention is None


def test_runtime_checkpoint_retains_filtered_jobs_and_closes_only_complete_board(tmp_path):
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 2})
    repository = SQLiteRepository(tmp_path / "checkpoint-runtime.sqlite3")
    path = tmp_path / "checkpoint.json"

    def artifacts(observed, **kwargs):
        return [_artifact(registry, manifest, shard.shard_id, observed_at=observed, **kwargs)
                for shard in manifest.shards]

    def persist(values, observed):
        return persist_shard_artifacts(
            repository=repository, registry=registry, manifest=manifest,
            artifacts=values, now=lambda: observed + timedelta(minutes=1), checkpoint_path=path,
        )

    persist(artifacts(NOW), NOW)
    assert IncrementalCheckpointStore.load(path).get("greenhouse", "a").postings["job-a"].status == "active"
    later = NOW + timedelta(hours=1)
    persist(artifacts(later, filtered_board="a"), later)
    assert IncrementalCheckpointStore.load(path).get("greenhouse", "a").postings["job-a"].status == "active"
    with repository.connect() as connection:
        assert connection.execute("SELECT lifecycle FROM jobs WHERE id='job-a'").fetchone()[0] != "closed"

    final = later + timedelta(hours=1)
    final_artifacts = artifacts(final, empty_board="a")
    closed = persist(final_artifacts, final)
    assert IncrementalCheckpointStore.load(path).get("greenhouse", "a").postings["job-a"].status == "closed"
    with repository.connect() as connection:
        assert connection.execute("SELECT lifecycle FROM jobs WHERE id='job-a'").fetchone()[0] == "closed"
        assert connection.execute("SELECT lifecycle FROM jobs WHERE id='job-b'").fetchone()[0] != "closed"
    replay = persist(final_artifacts, final)
    assert replay.run_id == closed.run_id and replay.replayed


def test_runtime_checkpoint_does_not_advance_when_storage_fails(tmp_path, monkeypatch):
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 1})
    repo = SQLiteRepository(tmp_path / "failure-checkpoint.sqlite3")
    path = tmp_path / "failed-checkpoint.json"
    original = repo._upsert_job_in_connection

    def fail(*args, **kwargs):
        raise RuntimeError("simulated transaction failure")

    monkeypatch.setattr(repo, "_upsert_job_in_connection", fail)
    values = [_artifact(registry, manifest, manifest.shards[0].shard_id)]
    with pytest.raises(RuntimeError, match="transaction failure"):
        persist_shard_artifacts(repository=repo, registry=registry, manifest=manifest,
                                artifacts=values, checkpoint_path=path, now=lambda: PERSISTED)
    assert not path.exists()
    monkeypatch.setattr(repo, "_upsert_job_in_connection", original)
    persist_shard_artifacts(repository=repo, registry=registry, manifest=manifest,
                            artifacts=values, checkpoint_path=path, now=lambda: PERSISTED)
    assert path.exists()


def test_checkpoint_closure_cannot_override_newer_official_observation(tmp_path):
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 1})
    repo = SQLiteRepository(tmp_path / "competing-observation.sqlite3")
    path = tmp_path / "checkpoint.json"
    initial = [_artifact(registry, manifest, manifest.shards[0].shard_id)]
    persist_shard_artifacts(repository=repo, registry=registry, manifest=manifest,
                            artifacts=initial, checkpoint_path=path, now=lambda: PERSISTED)
    stale_at = NOW + timedelta(hours=1)
    newer_at = NOW + timedelta(hours=2)
    old_absence = [_artifact(registry, manifest, manifest.shards[0].shard_id,
                             observed_at=stale_at, empty_board="a")]
    a = next(t.source_target() for t in registry.targets if t.target_identity == "greenhouse:a")
    fresh = _job(a).model_copy(update={"last_seen_at": newer_at, "posted_at": newer_at})
    repo.upsert_job(fresh)
    persist_shard_artifacts(repository=repo, registry=registry, manifest=manifest,
                            artifacts=old_absence, checkpoint_path=path,
                            now=lambda:newer_at + timedelta(minutes=1))
    with repo.connect() as c:
        row = c.execute("SELECT lifecycle,payload_json FROM jobs WHERE id='job-a'").fetchone()
        assert row["lifecycle"] != "closed"
        assert Job.model_validate_json(row["payload_json"]).posted_at == newer_at
    assert IncrementalCheckpointStore.load(path).get("greenhouse", "a").postings["job-a"].status == "active"


def test_headcount_competing_observation_holds_explicit_closure_and_stale_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBSIFT_HEADCOUNTLABS_ENABLED", "true")
    registry = _registry()
    manifest = build_shard_manifest(registry, shard_counts_by_source={"greenhouse": 1})
    repo = SQLiteRepository(tmp_path / "direct-race.sqlite3")
    board = next(t.source_target() for t in registry.targets if t.target_identity == "greenhouse:a")
    direct_at = NOW + timedelta(hours=3)
    fresh = _job(board).model_copy(update={"posted_at": direct_at, "last_seen_at": direct_at})
    repo.upsert_job(fresh)
    old_positive = [_artifact(registry, manifest, manifest.shards[0].shard_id,
                             observed_at=NOW + timedelta(hours=1))]
    persist_shard_artifacts(repository=repo, registry=registry, manifest=manifest,
                            artifacts=old_positive, now=lambda: direct_at + timedelta(minutes=1))
    with repo.connect() as c:
        row = c.execute("SELECT payload_json FROM jobs WHERE id='job-a'").fetchone()
        assert Job.model_validate_json(row["payload_json"]).posted_at == direct_at
    old_absence = [_artifact(registry, manifest, manifest.shards[0].shard_id,
                            observed_at=NOW + timedelta(hours=2), empty_board="a")]
    persist_shard_artifacts(repository=repo, registry=registry, manifest=manifest,
                            artifacts=old_absence, now=lambda: direct_at + timedelta(minutes=2),
                            invalidated_identities=[("greenhouse","a","job-a")])
    with repo.connect() as c:
        row = c.execute("SELECT lifecycle,payload_json FROM jobs WHERE id='job-a'").fetchone()
        assert row["lifecycle"] != "closed"
        assert Job.model_validate_json(row["payload_json"]).posted_at == direct_at


@pytest.mark.parametrize("mixed_age", [False, True])
def test_runtime_warm_greenhouse_reads_only_changed_details(tmp_path, monkeypatch, mixed_age):
    import httpx

    from job_scout.collectors.greenhouse import GreenhouseCollector
    from job_scout.incremental_collection import snapshot_incremental_target_state
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    registry = _registry()
    repo = SQLiteRepository(tmp_path / "lightweight.sqlite3")
    checkpoint_path = tmp_path / "checkpoint.json"
    initial = datetime.now(UTC) - timedelta(minutes=5)
    items = {
        i: {
            "id": i, "title": "Software Engineer",
            "absolute_url": f"https://boards.greenhouse.io/a/jobs/{i}",
            "location": {"name": "Remote, United States"},
            "updated_at": initial.isoformat(), "first_published": initial.isoformat(),
            "content": "<p>" + ("Build our reliable remote software products. " * 300) + "</p>",
            "departments": [{"name": "Engineering"}],
            "offices": [{"name": "Remote", "location": "United States"}],
            "metadata": [{"name": "Employment Type", "value": "Full Time"}],
        } for i in range(1, 9)
    }
    if mixed_age:
        # The planner already knows most boards' old publications. They
        # should not force an 80-detail storm or a fallback board download.
        older = initial - timedelta(days=5)
        target = registry.targets[0].source_target()
        for pid in range(100, 180):
            items[pid] = {
                **items[1], "id": pid, "absolute_url": f"https://boards.greenhouse.io/a/jobs/{pid}",
                "updated_at": older.isoformat(), "first_published": older.isoformat(),
            }
        repo.upsert_jobs([_job(target).model_copy(update={
            "id": f"older-{pid}", "source_job_id": str(pid), "posted_at": older,
            "content_fingerprint": f"older-{pid}",
        }) for pid in range(100, 180)])
    requests = []
    underfilled = False

    def handler(request):
        parts = request.url.path.split("/")
        if parts[3] == "b":
            value = {"jobs": [], "meta": {"total": 0}}
        elif len(parts) == 5:
            jobs = list(items.values())
            if request.url.params["content"] == "false":
                jobs = [{key: value for key, value in job.items() if key != "content"} for job in jobs]
            value = {"jobs": jobs, "meta": {"total": len(jobs) + int(underfilled)}}
        else:
            value = items[int(parts[-1])]
        response = httpx.Response(200, json=value)
        requests.append((request.url.path, request.url.params.get("content"), len(response.content)))
        return response

    def factory(*args, **kwargs):
        return GreenhouseCollector(httpx.Client(transport=httpx.MockTransport(handler)), **kwargs)

    monkeypatch.setattr(inventory_refresh, "GreenhouseCollector", factory)

    def run(observed):
        checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
        states = snapshot_incremental_target_state(repo, registry, checkpoint=checkpoint, observed_at=observed)
        checkpoint.save_atomic(checkpoint_path)
        plan, subset, manifest = inventory_refresh.build_refresh_plan(
            registry=registry, cohort=0, incremental_target_state=states,
        )
        artifacts = [inventory_refresh.collect_refresh_shard(
            registry=subset, manifest=manifest, plan=plan, shard_id=shard.shard_id,
        ) for shard in manifest.shards]
        report = persist_shard_artifacts(
            repository=repo, registry=subset, manifest=manifest, artifacts=artifacts,
            checkpoint_path=checkpoint_path, now=lambda: datetime.now(UTC),
        )
        return report, artifacts

    baseline, _ = run(initial)
    assert baseline.metrics.inventory_memberships == 8
    assert requests[0][0:2] == ("/v1/boards/a/jobs", "true")
    full_bytes = sum(request[2] for request in requests)
    requests.clear()
    warm, _ = run(datetime.now(UTC))
    assert warm.metrics.inventory_memberships == 8
    assert warm.metrics.normalized_job_records == 0
    assert requests[0][0:2] == ("/v1/boards/a/jobs", "false")
    assert all(path.count("/") == 4 for path, _, _ in requests)
    warm_bytes = sum(request[2] for request in requests)
    print(f"Greenhouse HTTP fixture cold={full_bytes} warm={warm_bytes} bytes")
    assert warm_bytes < full_bytes / 5
    assert InventoryRunStore(repo).job_ids(warm.run_id) == InventoryRunStore(repo).job_ids(baseline.run_id)
    with repo.connect() as c:
        before = c.execute("SELECT source_job_id,payload_json FROM jobs ORDER BY source_job_id").fetchall()
    # A malformed warm index must not reuse the previously active row or
    # advance the board checkpoint/close another row that disappeared.
    saved_board = IncrementalCheckpointStore.load(checkpoint_path).get("greenhouse", "a")
    saved_first, saved_last = items[1].copy(), items.pop(8)
    for malformed_url in (
        "https://boards.greenhouse.io/a/jobs/2", "https://boards.greenhouse.io/embed/job_app?for=a&token=2",
        "https://job-boards.greenhouse.io/a", "https://careers.example/jobs?gh_jid=2",
    ):
        items[1]["absolute_url"] = malformed_url
        requests.clear()
        conflicted, _ = run(datetime.now(UTC))
        assert conflicted.status == "partial"
        assert [(path, content) for path, content, _ in requests if "/boards/a/" in path] == [
            ("/v1/boards/a/jobs", "false"),
        ]
        assert IncrementalCheckpointStore.load(checkpoint_path).get("greenhouse", "a") == saved_board
        with repo.connect() as c:
            assert c.execute("SELECT lifecycle FROM jobs WHERE source_job_id='8'").fetchone()["lifecycle"] != "closed"
    items[1], items[8] = saved_first, saved_last
    requests.clear()
    items[1]["updated_at"] = (initial + timedelta(minutes=1)).isoformat()
    items[1]["content"] = "<p>Changed description, same publication date.</p>"
    del items[8]
    changed, _ = run(datetime.now(UTC))
    assert changed.metrics.normalized_job_records == 1
    assert changed.metrics.inventory_memberships == 7
    assert [path for path, _, _ in requests if path.count("/") == 5] == ["/v1/boards/a/jobs/1"]
    with repo.connect() as c:
        after = c.execute("SELECT source_job_id,payload_json,lifecycle FROM jobs ORDER BY source_job_id").fetchall()
    after_by_id = {row["source_job_id"]: row for row in after}
    before_by_id = {row["source_job_id"]: row for row in before}
    assert Job.model_validate_json(after[0]["payload_json"]).posted_at == initial
    assert Job.model_validate_json(after[0]["payload_json"]).description_text == "Changed description, same publication date."
    # A deliberately age-filtered observation cannot invalidate an unseen
    # row; a fully covered unfiltered board can.
    assert (after_by_id["8"]["lifecycle"] == "closed") is not mixed_age
    assert all(before_by_id[str(pid)]["payload_json"] == after_by_id[str(pid)]["payload_json"] for pid in range(2, 8))
    # An HTTP 200 body with an advertised total greater than its records
    # cannot close an absent job, even after the optimized path falls back.
    underfilled = True
    del items[1]
    requests.clear()
    run(datetime.now(UTC))
    assert ("/v1/boards/a/jobs", "true") in [r[:2] for r in requests]
    with repo.connect() as c:
        assert c.execute("SELECT lifecycle FROM jobs WHERE source_job_id='1'").fetchone()["lifecycle"] != "closed"


@pytest.mark.parametrize("provider", ["ashby", "lever"])
def test_runtime_conditional_board_requires_committed_strong_validator(tmp_path, monkeypatch, provider):
    from dataclasses import replace

    import httpx
    from test_ashby import raw_job as ashby_job
    from test_lever import raw_job as lever_job

    from job_scout.collectors.ashby import AshbyCollector
    from job_scout.collectors.lever import LeverCollector
    from job_scout.incremental_collection import snapshot_incremental_target_state
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    target_id = "lever:global:acme" if provider == "lever" else "ashby:acme"
    coords = {"instance": "global", "site": "acme"} if provider == "lever" else {"board": "acme"}
    registry = build_production_registry(
        universe={"target_records": [{
            "target_identity": target_id, "source": provider, "coordinates": coords, "company_hint": "Acme",
        }]},
        health={"manifest_sha256": "a" * 64, "updated_at": NOW.isoformat(), "results": [{
            "target_identity": target_id, "source": provider, "classification": "active",
            "current_postings": 1, "inventory_exact": True, "manifest_sha256": "a" * 64,
        }]},
        target_universe_git_blob_sha="b" * 40, registry_id=f"{provider}-runtime",
    )
    repo = SQLiteRepository(tmp_path / "runtime.sqlite3")
    checkpoint_path = tmp_path / "checkpoint.json"
    stamp = datetime.now(UTC) - timedelta(minutes=10)
    payload = (
        [lever_job(createdAt=int(stamp.timestamp() * 1000), descriptionBodyPlain="We build software. " * 1000)]
        if provider == "lever" else {
            "apiVersion": "1", "jobs": [
                ashby_job(publishedAt=stamp.isoformat(), descriptionPlain="We build software. " * 1000),
            ],
        }
    )
    requests = []
    tag = '"opaque-board-version-1"'
    invalid_304_body = b""

    def handler(request):
        supplied = request.headers.get("if-none-match")
        headers = {} if tag is None else {"ETag": tag}
        response = (
            httpx.Response(304, headers=headers, content=invalid_304_body)
            if supplied and supplied == tag else httpx.Response(200, json=payload, headers=headers)
        )
        requests.append((supplied, response.status_code, len(response.content)))
        return response

    def factory(source):
        assert source == provider
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return LeverCollector(client, delay=0) if provider == "lever" else AshbyCollector(client)

    monkeypatch.setattr(inventory_refresh, "default_collector_factory", factory)

    def run():
        checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
        states = snapshot_incremental_target_state(repo, registry, checkpoint=checkpoint)
        checkpoint.save_atomic(checkpoint_path)
        plan, subset, manifest = inventory_refresh.build_refresh_plan(
            registry=registry, cohort=0, incremental_target_state=states,
        )
        artifacts = [inventory_refresh.collect_refresh_shard(
            registry=subset, manifest=manifest, plan=plan, shard_id=shard.shard_id,
        ) for shard in manifest.shards]
        return persist_shard_artifacts(
            repository=repo, registry=subset, manifest=manifest, artifacts=artifacts,
            checkpoint_path=checkpoint_path, payload_retention_hours=72,
        )

    cold = run()
    assert cold.metrics.inventory_memberships == 1
    assert requests[-1][:2] == (None, 200)
    warm = run()
    assert warm.metrics.inventory_memberships == 1
    assert warm.metrics.normalized_job_records == 0
    assert requests[-1] == (tag, 304, 0)
    print(f"{provider} HTTP fixture cold={requests[-2][2]} warm={requests[-1][2]} bytes")

    # Same vacancy, provider corrects an inaccurately recent date to a
    # provably stale original publication. Cold and warm membership must
    # agree, even after the stale payload is pruned.
    entry = payload[0] if provider == "lever" else payload["jobs"][0]
    date_field = "createdAt" if provider == "lever" else "publishedAt"
    original = entry[date_field]
    corrected = stamp - timedelta(days=4)
    entry[date_field] = (
        int(corrected.timestamp() * 1000) if provider == "lever" else corrected.isoformat()
    )
    tag = '"opaque-board-corrected"'
    stale_cold = run()
    assert stale_cold.metrics.inventory_memberships == 0
    correction_bytes = requests[-1][2]
    assert correction_bytes > 0
    stale_warm = run()
    assert stale_warm.status == "success"
    assert stale_warm.metrics.inventory_memberships == 0
    assert requests[-1] == (tag, 304, 0)
    assert not InventoryRunStore(repo).job_ids(stale_cold.run_id)
    assert not InventoryRunStore(repo).job_ids(stale_warm.run_id)
    board_id = registry.targets[0].source_target().board_id
    checkpoint_record = next(iter(
        IncrementalCheckpointStore.load(checkpoint_path).get(provider, board_id).postings.values()
    ))
    assert checkpoint_record.status == "active"  # stale is not closure
    assert datetime.fromisoformat(checkpoint_record.pub) < datetime.now(UTC) - timedelta(hours=72)
    pruned = repo.prune_stale_inventory(retention_hours=72)
    assert pruned["deleted_jobs"] == 1 and pruned["compacted_jobs"] == 0
    pruned_warm = run()
    assert pruned_warm.status == "success"
    assert pruned_warm.metrics.inventory_memberships == 0
    assert requests[-1] == (tag, 304, 0)
    print(f"{provider} corrected stale board {correction_bytes} bytes -> 0, exact membership 0")
    # A reversion to the previously seen timestamp remains an ordinary
    # observation, not a genuine newer release.
    entry[date_field] = original
    tag = '"opaque-board-restored"'
    assert run().metrics.inventory_memberships == 1
    # A compact positive board observation cannot reopen a local closure.
    with repo.connect() as c:
        c.execute("UPDATE jobs SET lifecycle='closed'")
    gap = run()
    assert gap.status == "partial"
    assert gap.metrics.inventory_memberships == 0
    recovery = run()
    assert recovery.status == "success"
    assert recovery.metrics.inventory_memberships == 1
    assert requests[-1][:2] == (None, 200)
    invalid_304_body = b"unexpected body"
    assert run().status == "failure"
    with repo.connect() as c:
        assert c.execute("SELECT lifecycle FROM jobs").fetchone()["lifecycle"] != "closed"
    invalid_304_body = b""
    # A validated match is re-fetched in full after our refresh interval.
    checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
    board_id = registry.targets[0].source_target().board_id
    old = checkpoint.get(provider, board_id)
    checkpoint.put(replace(old, last_full_payload_at=(stamp - timedelta(hours=24)).isoformat()))
    checkpoint.save_atomic(checkpoint_path)
    assert run().status == "success"
    assert requests[-1][:2] == (None, 200)
    # Do not re-send an obsolete validator when a new 200 omits it.
    tag = None
    run()
    run()
    assert requests[-1][0] is None


def test_every_registry_provider_routes_success_through_shared_incremental_commit(tmp_path):
    from job_scout.incremental_funnel import IncrementalCheckpointStore
    from job_scout.production_registry import PROVIDERS, ProductionSourceRegistry, ProductionTarget

    routes = {
        "greenhouse": ("example", {"board": "example"}),
        "ashby": ("example", {"board": "example"}),
        "smartrecruiters": ("example", {"board": "example"}),
        "workable": ("flosum", {"board": "flosum"}),
        "lever": ("global:example", {"instance": "global", "site": "example"}),
        "workday": ("example.wd1.myworkdayjobs.com:example:Careers", {
            "host": "example.wd1.myworkdayjobs.com", "tenant": "example", "site": "Careers",
        }),
    }
    # Adding a provider requires a real routing case, not just a contract flag.
    assert set(routes) == set(PROVIDERS)
    registry = ProductionSourceRegistry(
        registry_id="checkpoint-provider-matrix", target_universe_git_blob_sha="b" * 40,
        health_manifest_sha256="a" * 64, health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source=dict.fromkeys(PROVIDERS, 1),
        targets=[ProductionTarget(
            target_identity=f"{s}:{routes[s][0]}", source=s,
            coordinates=routes[s][1], company_hint="Example",
        ) for s in sorted(PROVIDERS)],
    )

    class Collector:
        def __init__(self, source):
            self.source = source

        def collect(self, target):
            job = _job(target).model_copy(update={"source": self.source, "id": f"{self.source}-job"})
            return CollectionResult(
                source=self.source, target=target, status=CollectionStatus.SUCCESS,
                jobs=[job], raw_postings_received=1,
            )

    manifest = build_shard_manifest(registry, shard_counts_by_source=dict.fromkeys(PROVIDERS, 1))
    artifacts = [collect_shard(
        registry=registry, manifest=manifest, shard_id=shard.shard_id, collector_factory=Collector,
    ) for shard in manifest.shards]
    checkpoint_path = tmp_path / "checkpoint-provider-matrix.json"
    report = persist_shard_artifacts(
        repository=SQLiteRepository(tmp_path / "checkpoint-provider-matrix.sqlite3"),
        registry=registry, manifest=manifest, artifacts=artifacts, checkpoint_path=checkpoint_path,
    )
    assert report.metrics.inventory_memberships == len(PROVIDERS)
    committed = IncrementalCheckpointStore.load(checkpoint_path)
    for source, (board, _) in routes.items():
        assert committed.get(source, board).postings[f"job-{board}"].status == "active"


def test_greenhouse_date_less_light_probe_is_not_repeated_after_committed_full_capture(tmp_path, monkeypatch):
    from dataclasses import replace

    import httpx

    from job_scout.collectors.greenhouse import GreenhouseCollector
    from job_scout.incremental_collection import snapshot_incremental_target_state
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    registry = _registry()
    repo = SQLiteRepository(tmp_path / "date-less.sqlite3")
    checkpoint_path = tmp_path / "checkpoint.json"
    initial = datetime.now(UTC) - timedelta(minutes=10)
    fixture = json.loads(Path("tests/fixtures/greenhouse_jobs.json").read_text())
    # Keep the fixture's original job descriptions. Use a recent recorded
    # publication for this replay; the simulated skinny response follows
    # Greenhouse's public List Jobs example, which omits first_published.
    jobs = [
        {**row, "absolute_url": f"https://boards.greenhouse.io/a/jobs/{row['id']}",
         "first_published": initial.isoformat(), "updated_at": initial.isoformat()}
        for row in fixture["jobs"]
    ]
    calls = []
    incomplete = False
    fail_full = False

    def handler(request):
        board = request.url.path.split("/")[3]
        content = request.url.params.get("content")
        assert content in {"true", "false"}, "unexpected posting detail read"
        if board == "a" and content == "true" and fail_full:
            response = httpx.Response(429)
        else:
            rows = jobs if board == "a" else []
            if content == "false":
                rows = [{
                    key: value for key, value in row.items()
                    if key not in {"content", "first_published", "departments", "offices"}
                } for row in rows]
            advertised_total = len(rows) + int(incomplete and board == "a")
            response = httpx.Response(200, json={"jobs": rows, "meta": {"total": advertised_total}})
        if board == "a":
            calls.append((content, len(response.content)))
        return response

    def factory(*args, **kwargs):
        return GreenhouseCollector(httpx.Client(transport=httpx.MockTransport(handler)), **kwargs)

    monkeypatch.setattr(inventory_refresh, "GreenhouseCollector", factory)

    def run():
        checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
        states = snapshot_incremental_target_state(repo, registry, checkpoint=checkpoint)
        checkpoint.save_atomic(checkpoint_path)
        plan, subset, manifest = inventory_refresh.build_refresh_plan(
            registry=registry, cohort=0, incremental_target_state=states,
        )
        artifacts = [inventory_refresh.collect_refresh_shard(
            registry=subset, manifest=manifest, plan=plan, shard_id=shard.shard_id,
        ) for shard in manifest.shards]
        report = persist_shard_artifacts(
            repository=repo, registry=subset, manifest=manifest, artifacts=artifacts,
            checkpoint_path=checkpoint_path,
        )
        return report, artifacts

    run()
    calls.clear()
    # Evidence from the complete but date-less index must not be committed
    # when its authoritative fallback fails.
    fail_full = True
    partial, _ = run()
    assert partial.status == "partial"
    board = IncrementalCheckpointStore.load(checkpoint_path).get("greenhouse", "a")
    assert board.last_lightweight_pub_miss_at is None
    fail_full = False
    calls.clear()
    baseline, baseline_artifacts = run()
    expected_ids = InventoryRunStore(repo).job_ids(baseline.run_id)
    assert len(expected_ids) == 2
    assert [content for content, _ in calls] == ["false", "true"]
    base_bytes = sum(size for _, size in calls)
    board = IncrementalCheckpointStore.load(checkpoint_path).get("greenhouse", "a")
    recorded = board.last_lightweight_pub_miss_at
    assert recorded
    calls.clear()

    warm, warm_artifacts = run()
    assert [content for content, _ in calls] == ["true"]
    assert InventoryRunStore(repo).job_ids(warm.run_id) == expected_ids

    def normalized(artifacts):
        return [
            job.model_dump(mode="json", exclude={"discovered_at", "last_seen_at"})
            for artifact in artifacts for target in artifact.targets for job in target.jobs
        ]

    assert normalized(warm_artifacts) == normalized(baseline_artifacts)
    assert warm.metrics.inventory_memberships == baseline.metrics.inventory_memberships == 2
    assert sum(size for _, size in calls) < base_bytes
    print(f"Greenhouse date-less index replay: 2 requests / {base_bytes} bytes -> 1 / {calls[0][1]}")
    checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
    assert checkpoint.get("greenhouse", "a").last_lightweight_pub_miss_at == recorded
    assert all(posting.pub == initial.isoformat() for posting in checkpoint.get("greenhouse", "a").postings.values())

    # The authoritative representation still captures a genuine publisher
    # timestamp change and does not close a posting from an underfilled 200.
    calls.clear()
    incomplete = True
    missing = jobs.pop()
    reposted = initial + timedelta(minutes=1)
    jobs[0]["first_published"] = reposted.isoformat()
    jobs[0]["updated_at"] = reposted.isoformat()
    run()
    assert [content for content, _ in calls] == ["true"]
    with repo.connect() as connection:
        retained = connection.execute("SELECT lifecycle FROM jobs WHERE source_job_id=?", (str(missing["id"]),)).fetchone()
        changed = connection.execute("SELECT payload_json FROM jobs WHERE source_job_id=?", (str(jobs[0]["id"]),)).fetchone()
    assert retained["lifecycle"] != "closed"
    assert Job.model_validate_json(changed["payload_json"]).posted_at == reposted

    # Backoff never rolls with ordinary full collects, and it expires even
    # when we refresh full payloads often. Failed/partial board observations
    # cannot keep extending it.
    calls.clear()
    board = checkpoint.get("greenhouse", "a")
    checkpoint.put(replace(board, last_lightweight_pub_miss_at=(initial - timedelta(hours=24)).isoformat()))
    checkpoint.save_atomic(checkpoint_path)
    run()
    assert [content for content, _ in calls] == ["false", "true"]
    with repo.connect() as connection:
        state = connection.execute("SELECT lifecycle FROM jobs WHERE source_job_id=?", (str(missing["id"]),)).fetchone()
    assert state["lifecycle"] != "closed"


def test_greenhouse_detail_shape_backoff_requires_committed_full_fallback_and_preserves_membership(tmp_path, monkeypatch):
    """The real planner/collector/fan-in remembers only a proven shape miss."""
    from dataclasses import replace

    import httpx

    from job_scout.collectors.greenhouse import GreenhouseCollector
    from job_scout.incremental_collection import snapshot_incremental_target_state
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    registry = _registry()
    repo = SQLiteRepository(tmp_path / "detail-shape.sqlite3")
    checkpoint_path = tmp_path / "detail-shape-checkpoint.json"
    initial = datetime.now(UTC) - timedelta(minutes=12)
    fixture = json.loads(Path("tests/fixtures/greenhouse_jobs.json").read_text())
    jobs = [
        {**row, "absolute_url": f"https://boards.greenhouse.io/a/jobs/{row['id']}",
         "first_published": initial.isoformat(), "updated_at": initial.isoformat(),
         "departments": row.get("departments", []), "offices": row.get("offices", []),
         "metadata": row.get("metadata", [])}
        for row in fixture["jobs"]
    ]
    assert len(jobs) == 2
    calls = []
    fail_full = False
    underfilled = False
    wrong_detail_id = False

    def handler(request):
        parts = request.url.path.split("/")
        board = parts[3]
        content = request.url.params.get("content")
        if board == "b":
            return httpx.Response(200, json={"jobs": [], "meta": {"total": 0}})
        if len(parts) == 5:
            if content == "true" and fail_full:
                response = httpx.Response(429)
            else:
                assert content in {"true", "false"}
                rows = jobs if content == "true" else [
                    {k: v for k, v in row.items() if k not in {"content", "departments", "offices", "metadata"}}
                    for row in jobs
                ]
                response = httpx.Response(200, json={"jobs": rows, "meta": {"total": len(rows) + int(underfilled)}})
            kind = content
        else:
            row = next(row for row in jobs if str(row["id"]) == parts[-1])
            # The exact response is correlated to the lightweight row but
            # lacks authoritative office/department/metadata evidence.
            payload = {k: v for k, v in row.items() if k not in {"departments", "offices", "metadata"}}
            if wrong_detail_id:
                payload["id"] += 1
            response = httpx.Response(200, json=payload)
            kind = "detail"
        calls.append((kind, len(response.content)))
        return response

    def factory(*args, **kwargs):
        return GreenhouseCollector(httpx.Client(transport=httpx.MockTransport(handler)), **kwargs)

    monkeypatch.setattr(inventory_refresh, "GreenhouseCollector", factory)

    def collect(*, ignore_backoff=False, simulate_delayed_marker=None):
        checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
        states = snapshot_incremental_target_state(repo, registry, checkpoint=checkpoint)
        checkpoint.save_atomic(checkpoint_path)
        a_state = next(state for state in states if state.board_id == "a")
        if ignore_backoff:
            states = [state.model_copy(update={"lightweight_detail_shape_miss_at": None}) for state in states]
        if simulate_delayed_marker is not None:
            states = [
                state.model_copy(update={"lightweight_detail_shape_miss_at": simulate_delayed_marker})
                if state.board_id == "a" else state for state in states
            ]
        plan, subset, manifest = inventory_refresh.build_refresh_plan(
            registry=registry, cohort=0, incremental_target_state=states,
        )
        artifacts = [inventory_refresh.collect_refresh_shard(
            registry=subset, manifest=manifest, plan=plan, shard_id=shard.shard_id,
        ) for shard in manifest.shards]
        a_target = next(target for artifact in artifacts for target in artifact.targets if target.target_identity == "greenhouse:a")
        return a_state, a_target, (subset, manifest, artifacts)

    def persist(values):
        subset, manifest, artifacts = values
        return persist_shard_artifacts(
            repository=repo, registry=subset, manifest=manifest, artifacts=artifacts,
            checkpoint_path=checkpoint_path,
        )

    def board():
        return IncrementalCheckpointStore.load(checkpoint_path).get("greenhouse", "a")

    def kinds():
        return [kind for kind, _ in calls]

    def normalized(target):
        return [
            job.model_dump(mode="json", exclude={"last_seen_at", "discovered_at"})
            for job in target.jobs
        ]

    cold = persist(collect()[2])
    assert cold.metrics.inventory_memberships == 2
    assert kinds() == ["true"]
    assert board().last_lightweight_detail_shape_miss_at is None
    jobs[0]["updated_at"] = (initial + timedelta(minutes=1)).isoformat()
    jobs[0]["content"] += "<p>A real edit with the same publication date.</p>"

    # A contradictory detail object cannot establish the compatibility marker,
    # even when the authoritative full fallback succeeds.
    wrong_detail_id = True
    calls.clear()
    _, wrong, values = collect()
    assert kinds() == ["false", "detail", "true"]
    assert wrong.telemetry.get("lightweight_detail_shape_miss") is None
    # Do not persist this synthetic contradictory reply; observe the same
    # changed job with a correctly bound detail below.
    wrong_detail_id = False

    # A failed full fallback cannot commit an observed exact detail shape miss.
    fail_full = True
    calls.clear()
    _, failed, values = collect()
    assert kinds() == ["false", "detail", "true"]
    assert failed.telemetry.get("lightweight_detail_shape_miss") == 1
    assert persist(values).status == "partial"
    assert board().last_lightweight_detail_shape_miss_at is None

    fail_full = False
    calls.clear()
    _, baseline, values = collect()
    assert kinds() == ["false", "detail", "true"]
    assert baseline.telemetry.get("lightweight_detail_shape_miss") == 1
    assert baseline.telemetry.get("full_board_payload") == 1
    saved_checkpoint = checkpoint_path.read_bytes()
    original_upsert = repo._upsert_job_in_connection

    def fail_storage(*_args, **_kwargs):
        raise RuntimeError("simulated detail-shape fan-in failure")

    monkeypatch.setattr(repo, "_upsert_job_in_connection", fail_storage)
    with pytest.raises(RuntimeError, match="detail-shape fan-in failure"):
        persist(values)
    assert checkpoint_path.read_bytes() == saved_checkpoint
    assert board().last_lightweight_detail_shape_miss_at is None
    monkeypatch.setattr(repo, "_upsert_job_in_connection", original_upsert)
    baseline_report = persist(values)
    assert baseline_report.status == "success" and baseline_report.metrics.inventory_memberships == 2
    marker = board().last_lightweight_detail_shape_miss_at
    assert marker == baseline.completed_at.isoformat()

    # A compatible unchanged lightweight index remains cheap, even when
    # the previous changed-job detail shape was known to be incomplete.
    calls.clear()
    a_state, warm, values = collect()
    assert a_state.lightweight_detail_shape_miss_at == datetime.fromisoformat(marker)
    assert kinds() == ["false"] and warm.telemetry.get("lightweight_index") == 1
    unchanged = persist(values)
    assert unchanged.metrics.inventory_memberships == 2
    assert InventoryRunStore(repo).job_ids(unchanged.run_id) == InventoryRunStore(repo).job_ids(baseline_report.run_id)
    assert board().last_lightweight_detail_shape_miss_at == marker

    # The same changed input through the old path downloads one useless
    # detail. The real checkpoint-enabled run preserves the exact full
    # representation and authoritative closure without that request.
    removed = jobs.pop()
    reposted = initial + timedelta(minutes=2)
    jobs[0]["updated_at"] = reposted.isoformat()
    jobs[0]["first_published"] = reposted.isoformat()
    jobs[0]["content"] += "<p>A genuine publisher date change.</p>"
    calls.clear()
    _, old_path, _ = collect(ignore_backoff=True)
    assert kinds() == ["false", "detail", "true"]
    old_bytes = sum(size for _, size in calls)
    calls.clear()
    _, new_path, values = collect()
    assert kinds() == ["false", "true"]
    new_bytes = sum(size for _, size in calls)
    assert new_bytes < old_bytes
    assert normalized(old_path) == normalized(new_path)
    assert new_path.telemetry.get("full_board_payload") == 1
    assert new_path.telemetry.get("lightweight_detail_shape_backoff") == 1
    assert new_path.telemetry.get("lightweight_detail_shape_miss") is None
    changed = persist(values)
    assert changed.status == "success" and changed.metrics.inventory_memberships == 1
    with repo.connect() as connection:
        current = connection.execute("SELECT lifecycle,payload_json FROM jobs WHERE source_job_id=?", (str(jobs[0]["id"]),)).fetchone()
        absent = connection.execute("SELECT lifecycle FROM jobs WHERE source_job_id=?", (str(removed["id"]),)).fetchone()
    assert Job.model_validate_json(current["payload_json"]).posted_at == reposted
    assert current["lifecycle"] != "closed" and absent["lifecycle"] == "closed"
    assert board().postings[str(jobs[0]["id"])].pub == reposted.isoformat()
    assert board().postings[str(removed["id"])].status == "closed"
    assert board().last_lightweight_detail_shape_miss_at == marker
    print(f"Greenhouse detail shape replay: 3 requests/{old_bytes} bytes -> 2 requests/{new_bytes} bytes")

    # A subsequent underfilled full observation cannot infer closure or
    # keep extending the marker.
    underfilled = True
    last = jobs.pop()
    calls.clear()
    _, incomplete, values = collect()
    assert kinds() == ["false", "true"]
    assert incomplete.telemetry.get("full_board_payload") is None
    persist(values)
    assert board().last_lightweight_detail_shape_miss_at == marker
    with repo.connect() as connection:
        assert connection.execute(
            "SELECT lifecycle FROM jobs WHERE source_job_id=?", (str(last["id"]),),
        ).fetchone()["lifecycle"] != "closed"

    # Neither planning nor worker execution uses a marker past the original
    # 24-hour hold, even if frequent full observations refreshed coverage.
    underfilled = False
    jobs.append(last)
    jobs[0]["updated_at"] = (initial + timedelta(minutes=3)).isoformat()
    checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
    expired = datetime.now(UTC) - timedelta(hours=24)
    checkpoint.put(replace(board(), last_lightweight_detail_shape_miss_at=expired.isoformat()))
    checkpoint.save_atomic(checkpoint_path)
    # The collector checks the age again in case a validly planned task
    # waited long enough that its marker expired before execution.
    calls.clear()
    _, delayed, _ = collect(simulate_delayed_marker=expired)
    assert kinds() == ["false", "detail", "true"]
    assert delayed.telemetry.get("lightweight_detail_shape_miss") == 1
    calls.clear()
    a_state, reconsidered, values = collect()
    assert a_state.lightweight_detail_shape_miss_at is None
    assert kinds() == ["false", "detail", "true"]
    assert reconsidered.telemetry.get("lightweight_detail_shape_miss") == 1
    persist(values)
    assert board().last_lightweight_detail_shape_miss_at == reconsidered.completed_at.isoformat()


def test_runtime_warm_greenhouse_restores_72h_membership_without_rehydrating_retained(tmp_path, monkeypatch):
    import httpx

    from job_scout import shard_collection
    from job_scout.collectors import greenhouse
    from job_scout.collectors.greenhouse import GreenhouseCollector
    from job_scout.incremental_collection import snapshot_incremental_target_state
    from job_scout.incremental_funnel import IncrementalCheckpointStore

    registry = _registry()
    repo = SQLiteRepository(tmp_path / "window.sqlite3")
    checkpoint_path = tmp_path / "window.json"
    current = datetime.now(UTC) + timedelta(seconds=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current if tz is not None else current.replace(tzinfo=None)

    monkeypatch.setattr(greenhouse, "datetime", Clock)
    monkeypatch.setattr(shard_collection, "datetime", Clock)

    def item(pid, age):
        stamp = (current - age).isoformat()
        return {
            "id": pid, "title": "Software Engineer",
            "absolute_url": f"https://boards.greenhouse.io/a/jobs/{pid}",
            "location": {"name": "Remote, United States"},
            "updated_at": stamp, "first_published": stamp,
            "content": "<p>Build reliable software systems.</p>",
            "departments": [{"name": "Engineering"}],
            "offices": [{"name": "Remote", "location": "United States"}],
            "metadata": [{"name": "Employment Type", "value": "Full Time"}],
        }

    items = {pid: item(pid, timedelta(hours=2)) for pid in range(104, 113)}
    # Present at the exact inclusive 72-hour gate during the second round.
    items[105] = item(105, timedelta(hours=71, minutes=59))
    target = registry.targets[0].source_target()
    repo.record_pruned_identities([
        _job(target).model_copy(update={
            "id": f"ledger-{pid}", "source_job_id": str(pid), "posted_at": None,
            "job_url": f"https://boards.greenhouse.io/a/jobs/{pid}",
            "canonical_url": f"https://boards.greenhouse.io/a/jobs/{pid}",
        }) for pid in (101, 102)
    ], pruned_at=current)
    with repo.connect() as connection:
        connection.execute("UPDATE job_identity_ledger SET was_delivered=1 WHERE source_job_id='101'")
    calls = []
    underfilled = False

    def handler(request):
        parts = request.url.path.split("/")
        if parts[3] == "b":
            response = httpx.Response(200, json={"jobs": [], "meta": {"total": 0}})
        elif len(parts) == 5:
            rows = list(items.values())
            if request.url.params["content"] == "false":
                rows = [{k: v for k, v in row.items() if k != "content"} for row in rows]
            response = httpx.Response(200, json={"jobs": rows, "meta": {"total": len(rows) + int(underfilled)}})
        else:
            response = httpx.Response(200, json=items[int(parts[-1])])
        calls.append((request.url.path, request.url.params.get("content"), len(response.content)))
        return response

    def factory(*args, **kwargs):
        return GreenhouseCollector(httpx.Client(transport=httpx.MockTransport(handler)), **kwargs)

    monkeypatch.setattr(inventory_refresh, "GreenhouseCollector", factory)

    def run():
        checkpoint = IncrementalCheckpointStore.load(checkpoint_path)
        states = snapshot_incremental_target_state(repo, registry, checkpoint=checkpoint, observed_at=current - timedelta(seconds=1))
        checkpoint.save_atomic(checkpoint_path)
        plan, subset, manifest = inventory_refresh.build_refresh_plan(
            registry=registry, cohort=0, incremental_target_state=states,
        )
        artifacts = [inventory_refresh.collect_refresh_shard(
            registry=subset, manifest=manifest, plan=plan, shard_id=shard.shard_id,
        ) for shard in manifest.shards]
        report = persist_shard_artifacts(
            repository=repo, registry=subset, manifest=manifest, artifacts=artifacts,
            checkpoint_path=checkpoint_path, now=lambda: current,
        )
        return report

    assert run().metrics.inventory_memberships == 9
    with repo.connect() as connection:
        retained_before = connection.execute(
            "SELECT payload_json FROM jobs WHERE source_job_id='105'"
        ).fetchone()["payload_json"]
    current += timedelta(minutes=1)
    items.update({
        101: item(101, timedelta(hours=48)),
        102: item(102, timedelta(hours=72, seconds=1)),
        103: item(103, timedelta(hours=48)),
    })
    calls.clear()
    ck = IncrementalCheckpointStore.load(checkpoint_path)
    states = snapshot_incremental_target_state(repo, registry, checkpoint=ck, observed_at=current)
    assert states[0].provider_revisions, (states, ck.get("greenhouse", "a"))
    warm = run()
    assert warm.metrics.normalized_job_records == 2, calls
    assert warm.metrics.inventory_memberships == 11
    assert [path for path, _, _ in calls if path.count("/") == 5] == [
        "/v1/boards/a/jobs/101", "/v1/boards/a/jobs/103",
    ]
    with repo.connect() as connection:
        rows = connection.execute("SELECT id,source_job_id,payload_json FROM jobs").fetchall()
        assert connection.execute(
            "SELECT was_delivered FROM job_identity_ledger WHERE source_job_id='101'"
        ).fetchone()["was_delivered"] == 1
    expected = {str(pid) for pid in (101, 103, *range(104, 113))}
    assert {r["source_job_id"] for r in rows if r["id"] in InventoryRunStore(repo).job_ids(warm.run_id)} == expected
    assert next(r["payload_json"] for r in rows if r["source_job_id"] == "105") == retained_before

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        cold = GreenhouseCollector(client).collect(target)
    assert {j.source_job_id for j in cold.jobs if current - j.posted_at <= timedelta(hours=72)} == expected

    # Closure requires complete coverage. Once the old row is absent, the
    # complete warmed observation may close genuinely absent recent postings.
    current += timedelta(minutes=1)
    del items[102], items[105], items[112]
    run()
    with repo.connect() as connection:
        row = connection.execute("SELECT lifecycle FROM jobs WHERE source_job_id='112'").fetchone()
        assert row["lifecycle"] == "closed"
    before = IncrementalCheckpointStore.load(checkpoint_path).get("greenhouse", "a")
    current += timedelta(minutes=1)
    underfilled = True
    del items[111]
    run()
    with repo.connect() as connection:
        assert connection.execute("SELECT lifecycle FROM jobs WHERE source_job_id='111'").fetchone()["lifecycle"] != "closed"
    assert IncrementalCheckpointStore.load(checkpoint_path).get("greenhouse", "a").postings["111"].status == before.postings["111"].status

    # Even against a previously proven warm publication, a new provider
    # offsetless date must not silently become eligible by inheritance.
    current += timedelta(minutes=1)
    items[104]["first_published"] = "2026-12-23T12:00:00"
    underfilled = False
    calls.clear()
    run()
    with repo.connect() as connection:
        payload = connection.execute("SELECT payload_json FROM jobs WHERE source_job_id='104'").fetchone()["payload_json"]
    assert Job.model_validate_json(payload).posted_at is None
    assert ("/v1/boards/a/jobs/104", None) in [call[:2] for call in calls]
