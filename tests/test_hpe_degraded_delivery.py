"""Replay the #153 failure shape: complete manifests, partial HPE, healthy peer."""

from datetime import UTC, datetime, timedelta

import pytest
from test_client_sheet_destinations import CLIENT, FakeClientSheet, register
from test_shard_fanin import _job, _registry

from job_scout import inventory_refresh, live_runner
from job_scout.collectors.workday import HPE_BOARD_ID
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.models import CollectionResult, CollectionStatus, SearchBrief
from job_scout.operator_clients import brief_sha256
from job_scout.orchestration import daily_batch
from job_scout.production_registry import ProductionTarget, build_shard_manifest
from job_scout.shard_collection import collect_shard
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.storage.inventory_runs import HPE_TARGET_ID, InventoryRunStore
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


def _input(cohort, *, at, failed=CollectionStatus.PARTIAL, bad_greenhouse=False):
    registry = _registry()
    host, tenant, site = HPE_BOARD_ID.split(":")
    hpe = ProductionTarget(
        target_identity=HPE_TARGET_ID, source="workday", company_hint="HPE",
        coordinates={"host": host, "tenant": tenant, "site": site},
    )
    registry = type(registry).model_validate({
        **registry.model_dump(mode="json"),
        "registry_id": f"test-registry-refresh-{cohort}-aaaaaaaaaaaaaaaa",
        "targets": [*registry.targets, hpe],
        "target_counts_by_source": {"greenhouse": 2, "workday": 1},
    })
    manifest = build_shard_manifest(
        registry=registry, shard_counts_by_source={"greenhouse": 1, "workday": 1},
    )
    emitted = {}

    class Collector:
        client = None

        def __init__(self, source):
            self.source = source

        def collect(self, target):
            status = failed if self.source == "workday" else CollectionStatus.SUCCESS
            if bad_greenhouse and target.board_id == "a":
                status = CollectionStatus.PARTIAL
            row = _job(target, suffix=f"-{cohort}").model_copy(update={
                "source": self.source,
                "posted_at": at - timedelta(minutes=10),
                "discovered_at": at,
                "last_seen_at": at,
            })
            emitted[target.board_id] = row
            jobs = [row] if status in (CollectionStatus.SUCCESS, CollectionStatus.PARTIAL) else []
            return CollectionResult(
                source=self.source, target=target, status=status, jobs=jobs,
                raw_postings_received=max(len(jobs), 1647 if self.source == "workday" else 0),
                errors=[] if status is CollectionStatus.SUCCESS else ["incomplete index"],
            )

    artifacts = [
        collect_shard(
            registry=registry, manifest=manifest, shard_id=shard.shard_id,
            collector_factory=Collector, now=lambda: at,
        )
        for shard in manifest.shards
    ]
    return registry, manifest, artifacts, emitted


@pytest.mark.parametrize("failed", [CollectionStatus.PARTIAL, CollectionStatus.RATE_LIMITED])
def test_two_incomplete_hpe_refreshes_deliver_healthy_source_without_replay(
    tmp_path, monkeypatch, failed,
):
    at = datetime.now(UTC) - timedelta(minutes=5)
    current = InventoryRefreshScheduleStore.cohort_for(at)
    repo = SQLiteRepository(tmp_path / "jobs.db")
    scheduler = InventoryRefreshScheduleStore(repo)
    SourceDiscoveryStore(repo)
    # Bring an older due cohort into the test without wall-clock waiting.
    scheduler.recover_stale_backlog(now=at - timedelta(hours=1))
    gateway = FakeClientSheet()
    destination = register(repo, gateway)
    ClientDeliveryProfileStore(repo).upsert(
        client_id=CLIENT, destination_id=destination.destination_id,
        sourcing_plan_id="degraded-test", daily_quota=20, status="active",
        delivery_mode="auto", timezone="UTC",
    )
    for module in (live_runner, daily_batch):
        monkeypatch.setattr(module, "GoogleSheetsGateway", lambda: gateway)

    retained = None
    for offset, cohort in enumerate((current - 1, current)):
        assert scheduler.next_due(now=at).cohort == cohort
        moment = at + timedelta(seconds=offset)
        registry, manifest, artifacts, rows = _input(cohort, at=moment, failed=failed)
        if offset == 0:
            retained = rows[HPE_BOARD_ID].model_copy(update={
                "id": "retained-hpe", "source_job_id": "retained-hpe",
            })
            repo.upsert_job(retained)
        identity = ("workday", HPE_BOARD_ID, retained.source_job_id)
        report = persist_shard_artifacts(
            repository=repo, registry=registry, manifest=manifest, artifacts=artifacts,
            invalidated_identities=[identity], now=lambda moment=moment: moment,
            allow_hpe_deferral=True,
        )
        assert report.status == "partial" and report.hpe_deferred
        assert set(InventoryRunStore(repo).job_ids(report.run_id)) == {rows["a"].id, rows["b"].id}
        with repo.connect() as connection:
            assert connection.execute(
                "SELECT lifecycle FROM jobs WHERE id=?", (retained.id,)
            ).fetchone()[0] != "closed"
            assert connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE id=?", (rows[HPE_BOARD_ID].id,)
            ).fetchone()[0] == 0
        result_file = tmp_path / "report.json"
        inventory_refresh._write_json(result_file, {"fan_in": report.model_dump(mode="json")})
        completion = inventory_refresh.complete_scheduled_cohort(
            repository=repo, cohort=cohort, fan_in_report=result_file,
        )
        assert completion["marked_completed"] and completion["hpe_deferred"]
        state = inventory_refresh.load_target_selection_state(
            repo, registry, defer_recent_hpe_failure=True, now=moment,
        )
        assert state[HPE_TARGET_ID]["retry_deferred"] == "yes"
        after_cooldown = inventory_refresh.load_target_selection_state(
            repo, registry, defer_recent_hpe_failure=True, now=moment + timedelta(hours=1),
        )
        assert "retry_deferred" not in after_cooldown[HPE_TARGET_ID]
        config = live_runner.LiveRunnerConfig(
            plan_path=tmp_path / "unused.json", database_path=tmp_path / "jobs.db",
            csv_path=tmp_path / "unused.csv", reports_dir=tmp_path,
            spreadsheet_id=None, sheet_tab=None, quota=20, interval_seconds=86400,
            timezone="UTC", auto_release=False, allow_partial=False, run_once=True,
            destination_id=destination.destination_id, profile_managed=True,
            source_before_delivery=False, degraded_refresh=report,
        )
        brief = SearchBrief(client_id=CLIENT, target_roles=["Software Engineer"])
        kwargs = {
            "repository": repo, "brief_override": brief, "plan_id_override": "degraded-test",
            "brief_revision_id_override": "test-v1", "brief_sha256_override": brief_sha256(brief),
        }
        assert live_runner.run_once(config, **kwargs)["action"] == "released"
        assert live_runner.run_once(config, **kwargs)["action"] == "already_ran_inventory_scope"
        assert gateway.append_calls == offset + 1
        assert all(HPE_BOARD_ID not in row[2] for row in gateway.values[1:])
    assert not scheduler.next_due(now=at).should_run


@pytest.mark.parametrize("mode", ["missing", "other_partial", "hpe_auth"])
def test_deferral_keeps_structural_and_nonrecoverable_failures_closed(tmp_path, mode):
    status = CollectionStatus.AUTHENTICATION_FAILURE if mode == "hpe_auth" else CollectionStatus.PARTIAL
    repo = SQLiteRepository(tmp_path / "jobs.db")
    registry, manifest, artifacts, _ = _input(
        12, at=datetime.now(UTC), failed=status, bad_greenhouse=mode == "other_partial",
    )
    if mode == "missing":
        artifacts.pop()
    with pytest.raises(ValueError):
        persist_shard_artifacts(
            repository=repo, registry=registry, manifest=manifest, artifacts=artifacts,
            allow_hpe_deferral=True,
        )
    with repo.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_recent_hpe_failure_gives_its_slot_to_another_due_workday_target():
    registry, _, _, _ = _input(12, at=datetime.now(UTC))
    other = ProductionTarget(
        target_identity="workday:peer.wd5.myworkdayjobs.com:peer:careers",
        source="workday",
        company_hint="Peer",
        coordinates={"host": "peer.wd5.myworkdayjobs.com", "tenant": "peer", "site": "careers"},
    )
    registry = type(registry).model_validate({
        **registry.model_dump(mode="json"),
        "targets": [*registry.targets, other],
        "target_counts_by_source": {"greenhouse": 2, "workday": 2},
    })
    state = {t.target_identity: {} for t in registry.targets}
    state[HPE_TARGET_ID] = {"retry_deferred": "yes"}
    selected = inventory_refresh.history_aware_registry(
        registry, cohort=12, limits={"greenhouse": 1, "workday": 1}, selection_state=state,
    )
    assert other in selected.targets
    assert not any(t.target_identity == HPE_TARGET_ID for t in selected.targets)
