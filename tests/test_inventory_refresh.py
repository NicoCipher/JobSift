from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from job_scout import inventory_refresh
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository

REGISTRY = Path("config/source_registries/production_active_v1.json")


def test_rotating_refresh_plan_is_bounded_and_changes_cohort():
    registry = inventory_refresh.load_production_registry(REGISTRY)

    plan0, subset0, manifest0 = inventory_refresh.build_refresh_plan(
        registry=registry, cohort=0
    )
    _plan1, subset1, manifest1 = inventory_refresh.build_refresh_plan(
        registry=registry, cohort=1
    )

    limits = inventory_refresh.default_refresh_limits(registry)
    assert limits["greenhouse"] == 111
    assert limits["ashby"] == 102
    assert limits["lever"] == 40
    assert limits["workday"] == 1
    assert len(subset0.targets) == sum(limits.values())
    assert subset0.target_counts_by_source == limits
    assert plan0.total_targets == sum(limits.values())
    assert len(manifest0.shards) == plan0.total_shards
    assert [target.target_identity for target in subset0.targets] == sorted(
        target.target_identity for target in subset0.targets
    )

    first = {target.target_identity for target in subset0.targets}
    second = {target.target_identity for target in subset1.targets}
    assert first != second
    assert subset1.target_counts_by_source == limits
    assert manifest1.registry_id == subset1.registry_id


def test_smartrecruiters_budget_does_not_make_small_greenhouse_limit_nonpositive():
    from job_scout.production_registry import ProductionTarget

    targets = [
        *[
            ProductionTarget(
                source="greenhouse",
                target_identity=f"greenhouse:green-{index}",
                coordinates={"board": f"green-{index}"},
                company_hint=f"Green {index}",
            )
            for index in range(5)
        ],
        *[
            ProductionTarget(
                source="smartrecruiters",
                target_identity=f"smartrecruiters:smart-{index}",
                coordinates={"board": f"smart-{index}"},
                company_hint=f"Smart {index}",
            )
            for index in range(7)
        ],
    ]
    base = inventory_refresh.load_production_registry(REGISTRY)
    registry = base.model_copy(
        update={
            "registry_id": "small-greenhouse-smartrecruiters",
            "targets": sorted(targets, key=lambda target: target.target_identity),
            "target_counts_by_source": {"greenhouse": 5, "smartrecruiters": 7},
        }
    )

    limits = inventory_refresh.default_refresh_limits(registry)

    assert limits == {"greenhouse": 5, "smartrecruiters": 7}
    plan, subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=0,
        limits=limits,
    )
    assert plan.total_targets == 12
    assert subset.target_counts_by_source == limits


def test_dynamic_smartrecruiters_rotation_stays_inside_24_hour_window():
    from job_scout.production_registry import ProductionTarget

    registry = inventory_refresh.load_production_registry(REGISTRY)
    payload = registry.model_dump(mode="json")
    payload["targets"].extend(
        ProductionTarget(
            source="smartrecruiters",
            target_identity=f"smartrecruiters:dynamic-{index}",
            coordinates={"board": f"dynamic-{index}"},
            company_hint=f"Dynamic {index}",
        ).model_dump(mode="json")
        for index in range(164)
    )
    payload["targets"].sort(key=lambda target: target["target_identity"])
    payload["target_counts_by_source"]["smartrecruiters"] = 164
    expanded = type(registry).model_validate(payload)

    limits = inventory_refresh.default_refresh_limits(expanded, workday_limit=25)
    assert limits["greenhouse"] == 111
    assert limits["ashby"] == 102
    assert limits["lever"] == 40
    assert limits["smartrecruiters"] == 28
    assert limits["workday"] == 25
    assert sum(limits.values()) == 306

    proof = inventory_refresh.build_coverage_proof(expanded, limits=limits)
    smartrecruiters = next(
        item for item in proof.providers if item.source == "smartrecruiters"
    )
    assert smartrecruiters.targets_per_cohort == 28
    assert (
        smartrecruiters.worst_case_full_coverage_cohorts
        <= inventory_refresh.FAST_PROVIDER_COVERAGE_COHORTS
    )

def test_fast_provider_rotation_covers_every_target_within_six_cohorts():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    limits = inventory_refresh.default_refresh_limits(registry, workday_limit=25)
    proof = inventory_refresh.build_coverage_proof(registry, limits=limits)

    for provider in proof.providers:
        if provider.source == "workday":
            continue
        assert (
            provider.worst_case_full_coverage_cohorts
            <= inventory_refresh.FAST_PROVIDER_COVERAGE_COHORTS
        )


def test_fast_provider_capacity_canary_expands_only_approved_fast_board_coverage():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    baseline = inventory_refresh.default_refresh_limits(registry, workday_limit=25)
    canary = inventory_refresh.default_refresh_limits(
        registry, workday_limit=25, fast_provider_coverage_cohorts=5
    )
    assert baseline == {"greenhouse": 111, "ashby": 102, "workday": 25, "lever": 40}
    assert canary == {"greenhouse": 133, "ashby": 122, "workday": 25, "lever": 48}
    proof = inventory_refresh.build_coverage_proof(registry, limits=canary)
    assert all(
        p.worst_case_full_coverage_cohorts <= 5 for p in proof.providers
        if p.source != "workday"
    )

    selection_state = {t.target_identity: {} for t in registry.targets}
    canary_plan, subset, manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=0,
        limits=canary,
        selection_state=selection_state,
        yield_state={},
    )
    baseline_plan, baseline_subset, _ = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=0,
        limits=baseline,
        selection_state=selection_state,
        yield_state={},
    )
    assert {t.target_identity for t in baseline_subset.targets} <= {
        t.target_identity for t in subset.targets
    } <= {t.target_identity for t in registry.targets}
    assert canary_plan.total_targets == baseline_plan.total_targets + 50
    assert canary_plan.total_shards <= inventory_refresh.MAX_REFRESH_SHARDS
    assert len(manifest.shards) == canary_plan.total_shards
    assert canary_plan.workday_detail_concurrency == baseline_plan.workday_detail_concurrency


@pytest.mark.parametrize("invalid", [0, 4, 7, True, 5.0])
def test_fast_provider_coverage_rejects_non_canary_overrides(invalid):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    with pytest.raises(ValueError, match="coverage must be 5 or 6"):
        inventory_refresh.default_refresh_limits(
            registry, fast_provider_coverage_cohorts=invalid
        )


def test_failed_target_does_not_advance_oldest_due_fairness(tmp_path):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    target = next(target for target in registry.targets if target.source == "greenhouse")
    scoped = registry.model_copy(
        update={
            "registry_id": "failed-target-fairness",
            "targets": [target],
            "target_counts_by_source": {"greenhouse": 1},
        }
    )
    repo = SQLiteRepository(tmp_path / "failed-fairness.sqlite3")
    inventory_refresh.SourceDiscoveryStore(repo)
    store = InventoryRunStore(repo)
    attempted_at = datetime(2026, 10, 5, 8, 0, tzinfo=UTC)

    store.create(run_id="failed-run", plan_id="plan", started_at=attempted_at)
    store.persist_jobs_and_finish(
        run_id="failed-run",
        jobs=[],
        memberships=[],
        target_observations=[
            (
                target.target_identity,
                target.source,
                "network_failure",
                attempted_at,
                attempted_at,
                100,
                0,
                0,
                0,
                0,
            )
        ],
        status="partial",
        completed_at=attempted_at,
    )

    failed_state = inventory_refresh.load_target_selection_state(repo, scoped)
    assert failed_state[target.target_identity]["last_observed_at"] is None

    succeeded_at = attempted_at + timedelta(minutes=5)
    store.create(run_id="success-run", plan_id="plan", started_at=succeeded_at)
    store.persist_jobs_and_finish(
        run_id="success-run",
        jobs=[],
        memberships=[],
        target_observations=[
            (
                target.target_identity,
                target.source,
                "success",
                succeeded_at,
                succeeded_at,
                100,
                0,
                0,
                0,
                0,
            )
        ],
        status="success",
        completed_at=succeeded_at,
    )

    success_state = inventory_refresh.load_target_selection_state(repo, scoped)
    assert success_state[target.target_identity]["last_observed_at"] == (
        succeeded_at.isoformat()
    )



@pytest.mark.parametrize("source", ["ashby", "greenhouse", "lever"])
def test_repeat_invalid_backoff_only_ranks_route_lower_for_twelve_hours(tmp_path, source):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    targets = (target for target in registry.targets if target.source == source)
    invalid, healthy = next(targets), next(targets)
    scoped = registry.model_copy(update={
        "registry_id": "invalid-target-backoff",
        "targets": [invalid, healthy],
        "target_counts_by_source": {source: 2},
    })
    repo = SQLiteRepository(tmp_path / "repeat-invalid.sqlite3")
    inventory_refresh.SourceDiscoveryStore(repo)
    store = InventoryRunStore(repo)
    now = datetime(2026, 12, 14, 5, 0, tzinfo=UTC)

    def record(run_id, status, completed_at, target=invalid):
        started = completed_at - timedelta(seconds=1)
        store.create(run_id=run_id, plan_id="plan", started_at=started)
        store.persist_jobs_and_finish(
            run_id=run_id, jobs=[], memberships=[],
            target_observations=[
                (target.target_identity, source, status, started, completed_at, 100,
                 0, 0, 0, 0)
            ],
            status="success" if status == "success" else "partial",
            completed_at=completed_at,
        )

    record("good", "success", now - timedelta(hours=3), healthy)
    record("invalid1", "invalid_target", now - timedelta(days=2))
    record("invalid2", "invalid_target", now - timedelta(days=1))

    def selected(time, *, opt_in=True, limit=1):
        state = inventory_refresh.load_target_selection_state(
            repo, scoped, defer_repeated_invalid_targets=opt_in, now=time
        )
        assert state[invalid.target_identity]["last_observed_at"] is None
        result = inventory_refresh.history_aware_registry(
            scoped, cohort=1, limits={source: limit}, selection_state=state
        )
        return {target.target_identity for target in result.targets}

    assert selected(now) == {invalid.target_identity}
    last_failure = now - timedelta(hours=1)
    record("invalid3", "invalid_target", last_failure)
    assert selected(now, opt_in=False) == {invalid.target_identity}
    assert selected(now) == {healthy.target_identity}
    assert selected(now, limit=2) == {invalid.target_identity, healthy.target_identity}
    assert selected(last_failure + timedelta(hours=6)) == {healthy.target_identity}
    assert selected(last_failure + timedelta(hours=12) - timedelta(microseconds=1)) == {
        healthy.target_identity
    }
    assert selected(last_failure + timedelta(hours=12)) == {invalid.target_identity}
    record("rate_limit", "rate_limited", now - timedelta(minutes=1))
    assert selected(now) == {invalid.target_identity}


@pytest.mark.parametrize("newest_status", ["success", "partial", "invalid_target"])
def test_repeat_invalid_backoff_rejects_interrupted_or_replayed_evidence(tmp_path, newest_status):
    repo = SQLiteRepository(tmp_path / "invalid-evidence.sqlite3")
    store = InventoryRunStore(repo)
    now = datetime(2026, 12, 14, 5, 0, tzinfo=UTC)
    times = [now - timedelta(hours=2), now - timedelta(hours=1)]
    # If the newest observation was invalid_target, replay the previous attempt
    # rather than recording a third distinct one.
    times.append(now if newest_status != "invalid_target" else times[-1])
    for index, (status, observed) in enumerate(zip(
        ["invalid_target", "invalid_target", newest_status], times
    )):
        store.create(run_id=str(index), plan_id="plan", started_at=observed)
        store.persist_jobs_and_finish(
            run_id=str(index), jobs=[], memberships=[],
            target_observations=[
                ("greenhouse:test", "greenhouse", status, observed, observed, 0, 0, 0, 0, 0)
            ],
            status="success" if status == "success" else "partial",
            completed_at=observed,
        )
    with repo.connect() as connection:
        assert inventory_refresh.recently_persistent_invalid_targets(connection, now=now) == {}



@pytest.mark.parametrize("timestamp_column", ["started_at", "completed_at"])
def test_repeat_invalid_backoff_ignores_one_route_with_a_malformed_timestamp(
    tmp_path, timestamp_column
):
    repo = SQLiteRepository(tmp_path / "invalid-timestamp.sqlite3")
    store = InventoryRunStore(repo)
    now = datetime(2026, 12, 14, 5, tzinfo=UTC)
    corrupt, good = "greenhouse:malformed", "greenhouse:well-formed"
    for index in range(1, 4):
        at = now - timedelta(hours=index)
        store.create(run_id=str(index), plan_id="plan", started_at=at)
        store.persist_jobs_and_finish(
            run_id=str(index), jobs=[], memberships=[],
            target_observations=[
                (identity, "greenhouse", "invalid_target", at, at, 0, 0, 0, 0, 0)
                for identity in (corrupt, good)
            ],
            status="partial",
            completed_at=at,
        )
    with repo.connect() as connection:
        connection.execute(
            f"UPDATE inventory_target_observations SET {timestamp_column}=? "
            "WHERE run_id=? AND target_identity=?",
            ("not-a-timestamp", "1", corrupt),
        )
        assert inventory_refresh.recently_persistent_invalid_targets(
            connection, now=now
        ) == {good: "greenhouse"}


def test_oldest_due_selection_does_not_reset_when_registry_grows():
    from job_scout.production_registry import ProductionTarget

    base = inventory_refresh.load_production_registry(REGISTRY)
    targets = [
        ProductionTarget(
            source="greenhouse",
            target_identity=f"greenhouse:board-{index}",
            coordinates={"board": f"board-{index}"},
            company_hint=f"Board {index}",
        )
        for index in range(12)
    ]
    registry = base.model_copy(
        update={
            "registry_id": "history-aware-small",
            "targets": sorted(targets, key=lambda target: target.target_identity),
            "target_counts_by_source": {"greenhouse": 12},
        }
    )
    epoch = datetime(2026, 10, 1, tzinfo=UTC)
    state = {
        target.target_identity: {
            "last_observed_at": None,
            "first_discovered_at": epoch.isoformat(),
        }
        for target in registry.targets
    }

    first = inventory_refresh.history_aware_registry(
        registry,
        cohort=1,
        limits={"greenhouse": 2},
        selection_state=state,
    )
    first_ids = {target.target_identity for target in first.targets}
    for target_identity in first_ids:
        state[target_identity]["last_observed_at"] = datetime(
            2026, 10, 4, 10, tzinfo=UTC
        ).isoformat()

    # Admit two newer boards. Their discovery time is later than every existing
    # unobserved board, so registry growth must not reset the fairness window.
    grown_targets = [
        *registry.targets,
        *[
            ProductionTarget(
                source="greenhouse",
                target_identity=f"greenhouse:new-{index}",
                coordinates={"board": f"new-{index}"},
                company_hint=f"New {index}",
            )
            for index in range(2)
        ],
    ]
    grown = registry.model_copy(
        update={
            "registry_id": "history-aware-grown",
            "targets": sorted(grown_targets, key=lambda target: target.target_identity),
            "target_counts_by_source": {"greenhouse": 14},
        }
    )
    for index in range(2):
        state[f"greenhouse:new-{index}"] = {
            "last_observed_at": None,
            "first_discovered_at": datetime(
                2026, 10, 4, 11, tzinfo=UTC
            ).isoformat(),
        }

    second = inventory_refresh.history_aware_registry(
        grown,
        cohort=2,
        limits={"greenhouse": 2},
        selection_state=state,
    )
    second_ids = {target.target_identity for target in second.targets}

    assert first_ids.isdisjoint(second_ids)
    assert not any(target_identity.startswith("greenhouse:new-") for target_identity in second_ids)


def test_scaled_shards_bound_serial_targets_per_worker():
    from job_scout.production_registry import ProductionTarget

    base = inventory_refresh.load_production_registry(REGISTRY)
    smart = [
        ProductionTarget(
            source="smartrecruiters",
            target_identity=f"smartrecruiters:smart{index}",
            coordinates={"board": f"smart{index}"},
            company_hint=f"Smart {index}",
        )
        for index in range(445)
    ]
    registry = base.model_copy(
        update={
            "registry_id": "smartrecruiters-shard-scale",
            "targets": sorted(smart, key=lambda target: target.target_identity),
            "target_counts_by_source": {"smartrecruiters": 445},
        }
    )
    limits = inventory_refresh.default_refresh_limits(registry)
    plan, _subset, manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=3,
        limits=limits,
    )

    assert limits["smartrecruiters"] == 75
    assert plan.shard_counts_by_source["smartrecruiters"] == 8
    smart_shards = [
        shard for shard in manifest.shards if shard.source == "smartrecruiters"
    ]
    assert len(smart_shards) == 8
    assert max(len(shard.target_identities) for shard in smart_shards) <= 10
    assert max(len(shard.target_identities) for shard in smart_shards) <= (
        inventory_refresh.MAX_TARGETS_PER_SHARD["smartrecruiters"]
    )


def test_default_rotation_proves_full_registry_coverage():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    limits = inventory_refresh.default_refresh_limits(registry)

    proof = inventory_refresh.build_coverage_proof(registry, limits=limits)

    assert proof.all_targets_reached is True
    assert {item.source for item in proof.providers} == set(limits)
    for item in proof.providers:
        assert item.all_targets_reached is True
        assert item.deterministic_wraparound is True
        assert item.worst_case_full_coverage_cohorts <= item.max_revisit_gap_cohorts
        assert item.visits_per_target_min >= 1
        assert item.visits_per_target_max >= item.visits_per_target_min

    workday = next(item for item in proof.providers if item.source == "workday")
    assert workday.targets_per_cohort == 1
    assert workday.selection_period_cohorts == registry.target_counts_by_source["workday"]
    assert workday.max_revisit_gap_cohorts == registry.target_counts_by_source["workday"]
    assert workday.worst_case_full_coverage_cohorts == registry.target_counts_by_source["workday"]


def test_coverage_math_handles_non_coprime_rotation():
    proof = inventory_refresh._provider_coverage_proof(
        source="example",
        registry_targets=12,
        targets_per_cohort=4,
    )

    assert proof.selection_period_cohorts == 3
    assert proof.visits_per_target_min == 1
    assert proof.visits_per_target_max == 1
    assert proof.max_revisit_gap_cohorts == 3
    assert proof.worst_case_full_coverage_cohorts == 3
    assert proof.all_targets_reached is True
    assert proof.deterministic_wraparound is True


def test_observed_coverage_report_tracks_revisits_and_registry_scope(tmp_path):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    limits = inventory_refresh.default_refresh_limits(registry)
    _plan, subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=0,
        limits=limits,
    )
    repo = SQLiteRepository(tmp_path / "coverage.sqlite3")
    store = InventoryRunStore(repo)
    first_at = datetime(2026, 10, 3, 0, 0, tzinfo=UTC)

    def persist(run_id: str, observed_at: datetime) -> None:
        store.create(run_id=run_id, plan_id=subset.registry_id, started_at=observed_at)
        store.persist_jobs_and_finish(
            run_id=run_id,
            jobs=[],
            memberships=[],
            target_observations=[
                (
                    target.target_identity,
                    target.source,
                    "success",
                    observed_at,
                    observed_at,
                    100,
                    3,
                    2,
                    1,
                    1,
                )
                for target in subset.targets
            ],
            status="success",
            completed_at=observed_at,
        )

    persist("run-1", first_at)
    first = inventory_refresh.build_observed_coverage_report(
        repository=repo,
        run_id="run-1",
        parent_registry=registry,
        selected_registry=subset,
        generated_at=first_at,
    )

    assert len(first.targets) == len(subset.targets)
    assert all(target.revisit_hours is None for target in first.targets)
    for provider in first.providers:
        assert provider.current_targets_attempted == limits[provider.source]
        assert provider.approved_targets_observed_ever == limits[provider.source]
        assert provider.approved_targets_never_observed == (
            registry.target_counts_by_source[provider.source] - limits[provider.source]
        )
        assert provider.revisit_samples == 0

    second_at = first_at + timedelta(hours=2)
    persist("run-2", second_at)
    second = inventory_refresh.build_observed_coverage_report(
        repository=repo,
        run_id="run-2",
        parent_registry=registry,
        selected_registry=subset,
        generated_at=second_at,
    )

    assert all(target.revisit_hours == 2.0 for target in second.targets)
    for provider in second.providers:
        assert provider.revisit_samples == limits[provider.source]
        assert provider.max_observed_revisit_hours == 2.0
        assert provider.p95_observed_revisit_hours == 2.0
        assert provider.timestamp_known_rate == 0.5


def test_observed_coverage_replay_ignores_future_target_state(tmp_path):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    limits = inventory_refresh.default_refresh_limits(registry)
    _plan0, subset0, _manifest0 = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=0,
        limits=limits,
    )
    _plan1, subset1, _manifest1 = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=1,
        limits=limits,
    )
    repo = SQLiteRepository(tmp_path / "coverage-replay.sqlite3")
    store = InventoryRunStore(repo)
    first_at = datetime(2026, 10, 3, 0, 0, tzinfo=UTC)
    second_at = first_at + timedelta(hours=2)

    def persist(run_id: str, observed_at: datetime, subset) -> None:
        store.create(run_id=run_id, plan_id=subset.registry_id, started_at=observed_at)
        store.persist_jobs_and_finish(
            run_id=run_id,
            jobs=[],
            memberships=[],
            target_observations=[
                (
                    target.target_identity,
                    target.source,
                    "success",
                    observed_at,
                    observed_at,
                    100,
                    3,
                    2,
                    1,
                    1,
                )
                for target in subset.targets
            ],
            status="success",
            completed_at=observed_at,
        )

    persist("run-old", first_at, subset0)
    persist("run-new", second_at, subset1)

    replay = inventory_refresh.build_observed_coverage_report(
        repository=repo,
        run_id="run-old",
        parent_registry=registry,
        selected_registry=subset0,
        generated_at=first_at,
    )

    for provider in replay.providers:
        assert provider.max_hours_since_last_observation == 0.0
        assert provider.approved_targets_observed_ever == limits[provider.source]
        assert provider.approved_targets_never_observed == (
            registry.target_counts_by_source[provider.source] - limits[provider.source]
        )


def test_refresh_includes_approved_smartrecruiters_targets():
    from job_scout.production_registry import ProductionTarget

    registry = inventory_refresh.load_production_registry(REGISTRY)
    payload = registry.model_dump(mode="json")
    payload["targets"].append(ProductionTarget(
        source="smartrecruiters", target_identity="smartrecruiters:acme",
        coordinates={"board": "acme"}, company_hint="Acme",
    ).model_dump(mode="json"))
    payload["targets"].sort(key=lambda target: target["target_identity"])
    payload["target_counts_by_source"]["smartrecruiters"] = 1
    registry = type(registry).model_validate(payload)
    plan, subset, manifest = inventory_refresh.build_refresh_plan(registry=registry, cohort=0)
    assert subset.target_counts_by_source["smartrecruiters"] == 1
    assert plan.target_limits_by_source["smartrecruiters"] == 1
    assert any(shard.source == "smartrecruiters" for shard in manifest.shards)


def test_workday_ramp_is_explicit_and_bounded():
    registry = inventory_refresh.load_production_registry(REGISTRY)

    for workday_limit in inventory_refresh.WORKDAY_RAMP_LEVELS:
        limits = inventory_refresh.default_refresh_limits(
            registry,
            workday_limit=workday_limit,
        )
        plan, subset, manifest = inventory_refresh.build_refresh_plan(
            registry=registry,
            cohort=17,
            limits=limits,
        )
        assert subset.target_counts_by_source["workday"] == workday_limit
        assert plan.target_limits_by_source["workday"] == workday_limit
        assert plan.total_targets <= inventory_refresh.MAX_REFRESH_TARGETS
        workday_shards = [
            shard for shard in manifest.shards if shard.source == "workday"
        ]
        assert len(workday_shards) == workday_limit
        assert all(len(shard.target_identities) == 1 for shard in workday_shards)


def test_workday_ramp_does_not_auto_escalate_with_cohort():
    registry = inventory_refresh.load_production_registry(REGISTRY)

    _plan0, subset0, _manifest0 = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=0,
    )
    _plan_late, subset_late, _manifest_late = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=24 * 30,
    )

    assert subset0.target_counts_by_source["workday"] == 1
    assert subset_late.target_counts_by_source["workday"] == 1


def test_workday_ramp_rejects_unapproved_level():
    registry = inventory_refresh.load_production_registry(REGISTRY)

    try:
        inventory_refresh.default_refresh_limits(registry, workday_limit=24)
    except ValueError as exc:
        assert "Workday refresh limit must be one of" in str(exc)
    else:
        raise AssertionError("unapproved Workday ramp level was accepted")


def test_refresh_plan_records_guarded_workday_detail_concurrency():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    limits = inventory_refresh.default_refresh_limits(registry, workday_limit=10)

    plan, _subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        limits=limits,
        workday_detail_concurrency=6,
    )

    assert plan.workday_detail_concurrency == 6


def test_refresh_plan_freezes_workday_brief_bindings():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    binding = inventory_refresh.WorkdayBriefBinding(
        path="config/search_briefs/example.json",
        sha256="a" * 64,
    )

    plan, _subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        workday_briefs=[binding],
    )

    assert plan.workday_briefs == [binding]


def test_production_refresh_ceiling_is_independent_from_benchmark_ceiling():
    from job_scout.shard_benchmark import MAX_BOUNDED_TARGETS, select_registry_subset

    registry = inventory_refresh.load_production_registry(REGISTRY)
    limits = inventory_refresh.default_refresh_limits(registry, workday_limit=25)
    plan, subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        limits=limits,
    )

    assert MAX_BOUNDED_TARGETS == 100
    assert plan.total_targets == sum(limits.values())
    assert plan.total_targets > MAX_BOUNDED_TARGETS
    assert len(subset.targets) == sum(limits.values())
    try:
        select_registry_subset(registry, target_limits_by_source=limits)
    except ValueError as exc:
        assert "bounded benchmark is limited to 100 total targets" in str(exc)
    else:
        raise AssertionError("benchmark ceiling was silently widened")


def test_refresh_collector_consumes_refresh_plan_without_benchmark_schema(monkeypatch):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    limits = inventory_refresh.default_refresh_limits(registry, workday_limit=25)
    plan, subset, manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        limits=limits,
    )
    captured = {}
    sentinel = object()

    def fake_collect_shard(**kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(inventory_refresh, "collect_shard", fake_collect_shard)
    result = inventory_refresh.collect_refresh_shard(
        registry=subset,
        manifest=manifest,
        plan=plan,
        shard_id=manifest.shards[0].shard_id,
    )

    assert result is sentinel
    assert captured["registry"] is subset
    assert captured["manifest"] is manifest
    assert captured["shard_id"] == manifest.shards[0].shard_id


def test_refresh_collector_rejects_plan_from_different_registry(monkeypatch):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    plan, subset, manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
    )
    payload = plan.model_dump(mode="json")
    payload["refresh_registry_sha256"] = "0" * 64
    bad_plan = inventory_refresh.RefreshPlan.model_validate(payload)
    monkeypatch.setattr(
        inventory_refresh,
        "collect_shard",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("collector must not run")),
    )

    try:
        inventory_refresh.collect_refresh_shard(
            registry=subset,
            manifest=manifest,
            plan=bad_plan,
            shard_id=manifest.shards[0].shard_id,
        )
    except ValueError as exc:
        assert "refresh plan does not match registry/manifest" in str(exc)
    else:
        raise AssertionError("mismatched refresh plan was accepted")


def test_live_refresh_workflow_uses_refresh_collector_contract():
    workflow = Path(".github/workflows/refresh-live-inventory.yml").read_text(
        encoding="utf-8"
    )

    assert "python -m job_scout.inventory_refresh collect" in workflow
    assert "--refresh-plan refresh-plan/plan.json" in workflow
    assert "--repo-root ." in workflow
    assert "--workday-detail-concurrency" in workflow
    assert "inputs.workday_detail_concurrency" in workflow
    assert "--yield-extra-budget" in workflow
    assert "inputs.yield_extra_budget" in workflow
    assert "YIELD_EXTRA_BUDGET" in workflow
    assert "steps.trigger.outputs.mode == 'manual' && inputs.fast_provider_coverage_cohorts || '6'" in workflow
    assert '--fast-provider-coverage-cohorts "$FAST_PROVIDER_COVERAGE_COHORTS"' in workflow
    assert '--database "$JOBSIFT_DATABASE"' in workflow
    assert "--plan-dir config/sourcing_plans" in workflow
    assert "JOBSIFT_PERSISTENCE_BACKEND: postgres" in workflow
    assert "NEON_DATABASE_URL" in workflow
    assert "TURSO_DATABASE_URL" not in workflow
    # All five DB-bearing jobs share the existing mutation lock.
    # Idle proof recovery is not permitted to run the inventory producer.
    assert workflow.count("group: jobsift-client-delivery-mutation") == 5
    ordinary = workflow.split("  persist-and-deliver:", 1)[1].split("  consume-prepared-auto-proof:", 1)[0]
    idle = workflow.split("  consume-prepared-auto-proof:", 1)[1].split("  operator-snapshot:", 1)[0]
    assert "group: jobsift-client-delivery-mutation" in ordinary and "needs.plan.outputs.should_run == 'true'" in ordinary
    assert "group: jobsift-client-delivery-mutation" in idle and "needs.plan.outputs.should_run == 'false'" in idle
    assert "needs.plan.outputs.proof_receipt_due == 'true'" in idle
    assert workflow.count("queue: max") == 6
    assert "queue: max" in ordinary and "queue: max" in idle
    assert "group: jobsift-live-inventory-refresh" in workflow
    persist_job = workflow.index("persist-and-deliver:")
    mutation_lock = workflow.index("group: jobsift-client-delivery-mutation", persist_job)
    verify_snapshot = workflow.index("Verify active profile snapshot")
    fan_in = workflow.index("python -m job_scout.inventory_refresh fan-in")
    deliver = workflow.index("Deliver to active client profiles")
    assert "profile_mutation_lock" not in workflow
    assert persist_job < mutation_lock < verify_snapshot < fan_in < deliver
    assert "verify-profile-snapshot" in workflow
    assert "--parent-registry refresh-plan/parent-registry.json" in workflow
    assert "--refresh-plan refresh-plan/plan.json" in workflow[fan_in:deliver]
    assert "job_scout.shard_benchmark collect" not in workflow
    assert "--benchmark-plan refresh-plan/plan.json" not in workflow


def test_live_refresh_delivers_before_retention_cleanup():
    workflow = Path(".github/workflows/refresh-live-inventory.yml").read_text(
        encoding="utf-8"
    )

    fan_in = workflow.index("python -m job_scout.inventory_refresh fan-in")
    deliver = workflow.index("Deliver to active client profiles")
    complete = workflow.index("--schedule-completion-output refresh-result/schedule-complete.json")
    prune_step = workflow.index("Prune stale inventory")
    prune = workflow.index("python -m job_scout.inventory_refresh prune")

    assert "--skip-retention" in workflow[fan_in:deliver]
    assert complete < fan_in < deliver < prune
    assert "if: ${{ always() && steps.legacy_neon_admission.outcome == 'success' }}" in workflow[prune_step:prune]


def test_live_refresh_workflow_enforces_logical_scheduler_contract():
    workflow = Path(".github/workflows/refresh-live-inventory.yml").read_text(
        encoding="utf-8"
    )

    resolver = workflow.index("Resolve logical refresh cohort")
    build = workflow.index("Build rotating refresh cohort")
    collect = workflow.index("  collect:")
    persist = workflow.index("  persist-and-deliver:")
    complete = workflow.index("--schedule-completion-output refresh-result/schedule-complete.json")
    prune = workflow.index("Prune stale inventory")

    scheduler_block = workflow[resolver:build]
    completion_block = workflow[workflow.index("- name: Persist shared inventory"):workflow.index("Configure Google credentials")]

    assert '- cron: "19,49 * * * *"' in workflow
    assert "2,17,32,47" not in workflow
    assert workflow.count("group: jobsift-live-inventory-refresh") == 1
    assert "python -m job_scout.inventory_refresh schedule-prepare" in scheduler_block
    assert "--max-lag-hours 24" in scheduler_block
    assert "--recovery-output refresh-plan/schedule-recovery.json" in scheduler_block
    assert "mkdir -p refresh-plan" in scheduler_block
    assert "--output refresh-plan/schedule.json" in scheduler_block
    assert 'trigger": "workflow_dispatch"' in scheduler_block
    assert "cohort=$(( $(date -u +%s) / 3600 ))" in scheduler_block
    assert "should_run: ${{ steps.matrix.outputs.should_run }}" in workflow
    assert "cohort: ${{ steps.schedule.outputs.cohort }}" in workflow
    assert "matrix='{\"include\":[]}'" in workflow
    assert "name: jobsift-refresh-plan-${{ github.run_id }}" in workflow
    assert "path: refresh-plan/" in workflow
    assert "if-no-files-found: error" in workflow
    plan_artifact = workflow.index("name: jobsift-refresh-plan-${{ github.run_id }}")
    artifact_step = workflow.rfind(
        "- uses: actions/upload-artifact@v4", 0, plan_artifact
    )
    assert artifact_step >= 0
    assert "steps.schedule.outputs.should_run == 'true'" in workflow[
        artifact_step:plan_artifact
    ]
    assert "if: ${{ needs.plan.outputs.should_run == 'true' }}" in workflow[collect:persist]
    assert "needs.plan.outputs.should_run == 'true'" in workflow[persist:complete]
    assert 'if [ "$REFRESH_MODE" = scheduled ]; then' in completion_block
    assert '--scheduled-cohort "$LOGICAL_COHORT"' in completion_block
    assert "--schedule-completion-output refresh-result/schedule-complete.json" in completion_block
    assert "inventory_refresh schedule-complete" not in completion_block
    assert "schedule-complete" not in scheduler_block
    assert complete < workflow.index("Configure Google credentials") < prune


def test_profile_mutation_workflows_queue_all_pending_changes():
    # Ordinary controls still hold the delivery queue at workflow level.
    control = Path(".github/workflows/client-delivery-control.yml").read_text(
        encoding="utf-8"
    )
    assert (
        "inputs.operation == 'run-now' && 'jobsift-live-inventory-refresh' "
        "|| 'jobsift-client-delivery-mutation'"
    ) in control
    assert (
        "inputs.operation == 'run-now' && 'jobsift-client-delivery-mutation' "
        "|| format('jobsift-control-job-{0}', github.run_id)"
    ) in control
    assert control.count("queue: max") == 2
    assert control.count("cancel-in-progress: false") == 2

    config = Path(".github/workflows/configure-client-delivery-profile.yml").read_text(
        encoding="utf-8"
    )
    assert "group: jobsift-client-delivery-mutation" in config
    assert "queue: max" in config
    assert "cancel-in-progress: false" in config


def test_production_snapshot_consumers_hold_inventory_then_delivery_locks():
    refresh = Path(".github/workflows/refresh-live-inventory.yml").read_text(
        encoding="utf-8"
    )
    live = Path(".github/workflows/live-jobs.yml").read_text(encoding="utf-8")
    control = Path(".github/workflows/client-delivery-control.yml").read_text(
        encoding="utf-8"
    )
    assert "group: jobsift-live-inventory-refresh" in refresh
    assert "group: jobsift-client-delivery-mutation" in refresh
    assert "'jobsift-live-inventory-refresh'" in live
    assert "'jobsift-client-delivery-mutation'" in live
    assert "'jobsift-live-inventory-refresh'" in control
    assert "'jobsift-client-delivery-mutation'" in control
    # Read-only SQLite validation must not queue behind production.
    assert "inputs.validate && 'jobsift-live-validation'" in live
    assert "inputs.validate && format('jobsift-validation-job-{0}'" in live
    assert "queue: max" in live


def test_delivery_profile_cli_restricts_remote_mutations_to_queued_workflows():
    cli = Path("job_scout/cli.py").read_text(encoding="utf-8")
    assert "_require_serialized_profile_mutation" in cli
    assert "SERIALIZED_PROFILE_MUTATION_WORKFLOWS" in cli
    assert "Client Delivery Control" in cli
    assert "Configure Client Delivery Profile" in cli
    assert "profile_mutation_guard" not in cli


def test_legacy_refresh_plan_without_workday_snapshot_uses_full_collector(monkeypatch):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    plan, subset, manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        workday_briefs=None,
    )
    assert plan.workday_briefs is None

    captured = {}
    sentinel = object()

    def fake_collect_shard(**kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(inventory_refresh, "collect_shard", fake_collect_shard)
    result = inventory_refresh.collect_refresh_shard(
        registry=subset,
        manifest=manifest,
        plan=plan,
        shard_id=next(
            shard.shard_id for shard in manifest.shards if shard.source == "workday"
        ),
    )
    assert result is sentinel
    collector = captured["collector_factory"]("workday")
    assert collector.__class__.__name__ == "WorkdayCollector"
    collector.client.close()


def test_explicit_empty_workday_snapshot_remains_distinct_from_legacy():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    plan, _subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        workday_briefs=[],
    )
    assert plan.workday_briefs == []

    payload = plan.model_dump(mode="json")
    payload.pop("workday_briefs")
    legacy = inventory_refresh.RefreshPlan.model_validate(payload)
    assert legacy.workday_briefs is None


def test_refresh_plan_carries_retained_workday_candidate_snapshot():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    _legacy, subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
    )
    board_id = next(
        target.source_target().board_id
        for target in subset.targets
        if target.source == "workday"
    )
    retained = inventory_refresh.WorkdayRetainedCandidateBinding(
        board_id=board_id,
        source_job_ids=["R123"],
    )

    plan, _subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        workday_briefs=[],
        workday_retained_candidates=[retained],
    )

    assert plan.workday_retained_candidates == [retained]


def test_index_first_plan_without_retained_snapshot_falls_back_to_full_workday(monkeypatch):
    registry = inventory_refresh.load_production_registry(REGISTRY)
    plan, subset, manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=17,
        workday_briefs=[],
        workday_retained_candidates=None,
    )
    captured = {}
    sentinel = object()

    def fake_collect_shard(**kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(inventory_refresh, "collect_shard", fake_collect_shard)
    result = inventory_refresh.collect_refresh_shard(
        registry=subset,
        manifest=manifest,
        plan=plan,
        shard_id=next(
            shard.shard_id for shard in manifest.shards if shard.source == "workday"
        ),
    )

    assert result is sentinel
    collector = captured["collector_factory"]("workday")
    assert collector.__class__.__name__ == "WorkdayCollector"
    collector.client.close()


def test_retained_workday_invalidation_identities_are_authoritative_db_keys():
    plan = inventory_refresh.RefreshPlan(
        parent_registry_id="parent",
        parent_registry_sha256="a" * 64,
        refresh_registry_id="refresh",
        refresh_registry_sha256="b" * 64,
        shard_manifest_sha256="c" * 64,
        target_limits_by_source={"workday": 1},
        shard_counts_by_source={"workday": 1},
        target_counts_by_source={"workday": 1},
        total_targets=1,
        total_shards=1,
        workday_detail_concurrency=4,
        workday_briefs=[],
        workday_retained_candidates=[
            inventory_refresh.WorkdayRetainedCandidateBinding(
                board_id="host:tenant:site",
                source_job_ids=["REQ-2", "REQ-1", "REQ-1"],
            )
        ],
        matrix={"include": [{"shard_id": "workday-000", "source": "workday"}]},
    )

    assert inventory_refresh._retained_workday_invalidation_identities(plan) == [
        ("workday", "host:tenant:site", "REQ-1"),
        ("workday", "host:tenant:site", "REQ-2"),
    ]


def test_fan_in_parent_registry_snapshot_mismatch_fails_closed():
    registry = inventory_refresh.load_production_registry(REGISTRY)
    plan, _subset, _manifest = inventory_refresh.build_refresh_plan(
        registry=registry,
        cohort=0,
    )
    mismatched = registry.model_copy(
        update={"registry_id": f"{registry.registry_id}-mismatch"}
    )

    try:
        inventory_refresh.validate_parent_registry_snapshot(
            parent_registry=mismatched,
            refresh_plan=plan,
        )
    except ValueError as exc:
        assert "parent registry does not match refresh-plan snapshot" in str(exc)
    else:
        raise AssertionError("mismatched parent registry was accepted")


def _workday_funnel_artifact(rows, *, source="workday"):
    from job_scout.domain.models import CollectionStatus
    from job_scout.shard_collection import ShardTargetResult, _build_artifact

    registry = inventory_refresh.load_production_registry(REGISTRY)
    manifest = inventory_refresh.build_shard_manifest(
        registry, shard_counts_by_source={key: 1 for key in registry.target_counts_by_source}
    )
    now = datetime(2026, 12, 31, tzinfo=UTC)
    targets = []
    identities = [t.target_identity for t in registry.targets if t.source == source]
    for identity, (status, count, telemetry) in zip(identities, rows, strict=False):
        targets.append(
            ShardTargetResult(
                target_identity=identity,
                source=source,
                status=status,
                started_at=now,
                completed_at=now,
                runtime_ms=0,
                raw_postings_received=count,
                telemetry=telemetry,
                errors=[] if status == CollectionStatus.SUCCESS else ["fixture failure"],
            )
        )
    return _build_artifact(
        registry=registry, manifest=manifest, shard_id="funnel-fixture", source=source,
        started_at=now, completed_at=now, targets=targets,
    )


def _index_counters(**changes):
    return {
        "collection_mode": "index_first",
        "fallback_full_collection": False,
        "index_unique_postings": 10,
        "index_stale_skipped": 4,
        "index_title_skipped": 3,
        "candidate_paths": 3,
        "detail_attempts": 2,
        **changes,
    }


def test_workday_funnel_aggregates_exact_counters_even_when_detail_collection_is_partial():
    ordinary = _workday_funnel_artifact([
        ("partial", 10, _index_counters()),
        ("success", 5, _index_counters(
            index_unique_postings=5, index_stale_skipped=2, index_title_skipped=3,
            candidate_paths=0, detail_attempts=0,
        )),
    ])
    unrelated = _workday_funnel_artifact(
        [("success", 10, _index_counters())], source="greenhouse"
    )
    assert inventory_refresh.summarize_workday_index_funnel([ordinary, unrelated]) == {
        "workday_targets": 2,
        "targets_with_index_counters": 2,
        "counter_coverage_complete": True,
        "index_unique_postings": 15,
        "index_stale_skipped": 6,
        "index_title_skipped": 6,
        "candidate_paths": 3,
        "detail_attempts": 2,
        "partial_index_detail_deferred": 0,
    }


@pytest.mark.parametrize("telemetry,count", [
    ({}, 10),
    ({"collection_mode": "index_first", "fallback_full_collection": False,
      "index_deferred": True}, 10),
    (_index_counters(fallback_full_collection=True), 10),
    (_index_counters(index_stale_skipped=True), 10),
    (_index_counters(index_stale_skipped=-1), 10),
    (_index_counters(candidate_paths=5), 10),
    (_index_counters(candidate_paths=2), 10),
    (_index_counters(detail_attempts=4), 10),
    (_index_counters(), 11),
    (_index_counters(candidate_paths=2, partial_index_detail_deferred=1), 10),
])
def test_workday_funnel_unknown_without_valid_index_evidence(telemetry, count):
    artifact = _workday_funnel_artifact([("partial", count, telemetry)])
    result = inventory_refresh.summarize_workday_index_funnel([artifact])
    assert result["workday_targets"] == 1
    assert result["targets_with_index_counters"] == 0
    assert result["counter_coverage_complete"] is False
    for key in (
        "index_unique_postings", "index_stale_skipped", "index_title_skipped",
        "candidate_paths", "detail_attempts", "partial_index_detail_deferred",
    ):
        assert result[key] is None


def test_workday_funnel_sample_coverage_is_distinct_from_provider_completion():
    artifact = _workday_funnel_artifact([
        ("partial", 10, _index_counters(
            candidate_paths=2, partial_index_detail_deferred=1,
            partial_index_positive_only=True, detail_attempts=1,
        )),
        ("rate_limited", 0, {}),
    ])
    result = inventory_refresh.summarize_workday_index_funnel([artifact])
    assert result == {
        "workday_targets": 2,
        "targets_with_index_counters": 1,
        "counter_coverage_complete": False,
        "index_unique_postings": 10,
        "index_stale_skipped": 4,
        "index_title_skipped": 3,
        "candidate_paths": 2,
        "detail_attempts": 1,
        "partial_index_detail_deferred": 1,
    }
    empty = inventory_refresh.summarize_workday_index_funnel([])
    assert empty["workday_targets"] == 0
    assert empty["counter_coverage_complete"] is False
    assert empty["candidate_paths"] is None
