"""Verify the exact current-main blocks on an exclusive optional ATS slot."""

import json
from urllib.parse import urlsplit

import httpx
import pytest
import test_postgres_integration as postgres_fixtures
from pydantic import ValidationError
from test_shard_fanin import PERSISTED, _artifact, _registry
from test_workable import NOW, ROW

from job_scout.collectors.workable import WorkableCollector
from job_scout.inventory_refresh import build_refresh_plan, complete_scheduled_cohort
from job_scout.production_registry import ProductionTarget
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.workable_canary_runner import collect_workable_canary, core_cohort_completed

# Reuse the established create/drop fixture only in the guarded loopback test.
disposable_postgres = postgres_fixtures.migration_database


@pytest.fixture
def local_repository(tmp_path, monkeypatch):
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    return SQLiteRepository(tmp_path / "optional-slot-fixture.sqlite")


@pytest.mark.skipif(
    urlsplit(postgres_fixtures.POSTGRES_URL).hostname not in {"localhost", "127.0.0.1", "::1"},
    reason="requires the existing disposable loopback Postgres service",
)
def test_native_postgres_bootstrap_has_core_but_not_durable_shared_reservation(
    disposable_postgres,
):
    repo = PostgresRepository(disposable_postgres, initialized_only=True)
    with repo.connect() as connection:
        row = connection.execute(
            "SELECT to_regclass('public.inventory_runs') AS inventory,"
            "to_regclass('public.inventory_refresh_schedule_state') AS core_schedule,"
            "to_regclass('public.optional_ats_attempts') AS reservation,"
            "to_regprocedure('public.reserve_optional_ats_attempt(bigint,jsonb,boolean,boolean)')"
            " AS reserve_rpc,"
            "to_regprocedure('public.complete_optional_ats_attempt(bigint,text)') AS complete_rpc"
        ).fetchone()
    assert row["inventory"] is not None
    assert row["core_schedule"] is not None
    assert row["reservation"] is row["reserve_rpc"] is row["complete_rpc"] is None


def test_native_core_completion_marker_cannot_identify_its_committed_run(
    local_repository, tmp_path,
):
    schedule = InventoryRefreshScheduleStore(local_repository)
    cohort = schedule.next_due(now=PERSISTED).cohort
    _, registry, manifest = build_refresh_plan(
        registry=_registry(), cohort=cohort, shards={"greenhouse": 2},
    )
    report = persist_shard_artifacts(
        repository=local_repository,
        registry=registry,
        manifest=manifest,
        artifacts=[_artifact(registry, manifest, shard.shard_id) for shard in manifest.shards],
        now=lambda: PERSISTED,
    )
    durable = InventoryRunStore(local_repository).get(report.run_id)
    assert durable is not None and durable.status == "success"
    fan_in_report = tmp_path / "core-fan-in.json"
    fan_in_report.write_text(json.dumps({"fan_in": report.model_dump(mode="json")}))
    marker = complete_scheduled_cohort(
        repository=local_repository, cohort=cohort, fan_in_report=fan_in_report,
    )
    assert core_cohort_completed(marker, cohort)
    assert "run_id" not in marker
    assert "artifact_set_sha256" not in marker
    assert "shard_manifest_sha256" not in marker


def test_standalone_workable_rotation_is_not_an_exact_reserved_board_entrypoint(
    local_repository,
):
    cohort = 5
    separately_reserved_board = "methods"
    requested_paths = []

    def serve(request):
        requested_paths.append(request.url.path)
        # This public timestamp alone cannot establish original publication.
        return httpx.Response(200, json={"jobs": [{**ROW, "created_at": None}]})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        report = collect_workable_canary(
            logical_cohort=cohort,
            board_policy_blob_sha="a" * 40,
            clock=lambda: NOW,
            collector=WorkableCollector(client, clock=lambda: NOW),
            open_repository=lambda: local_repository,
        )

    assert requested_paths == ["/api/v1/widget/accounts/lawnstarter"]
    assert report["source"] == "workable"
    assert report["board"] != separately_reserved_board
    assert report["board"] == "lawnstarter"
    assert "cohort" not in report
    assert report["persisted"] is True and report["known_publication"] == 0
    inventory = InventoryRunStore(local_repository)
    run = inventory.get(report["inventory_run_id"])
    assert run is not None and run.status == "success"
    assert len(inventory.target_job_ids(run.run_id, "workable:lawnstarter")) == 1
    assert not inventory.target_job_ids(run.run_id, "workable:methods")


def test_current_native_fan_in_registry_cannot_construct_breezy_target():
    with pytest.raises(ValidationError, match="source"):
        ProductionTarget(
            target_identity="breezy:synthetic-board",
            source="breezy",
            coordinates={"board": "synthetic-board"},
        )
