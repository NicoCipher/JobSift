import json
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from job_scout import inventory_refresh as refresh
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget, sha256_json
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository


def _target(board):
    return ProductionTarget(
        target_identity=f"greenhouse:{board}",
        source="greenhouse",
        coordinates={"board": board},
        company_hint="Synthetic Board",
    )


def _registry(*targets):
    return ProductionSourceRegistry(
        registry_id="synthetic-static",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at="2026-12-13T00:00:00+00:00",
        target_counts_by_source=dict(Counter(t.source for t in targets)),
        targets=sorted(targets, key=lambda target: target.target_identity),
    )


def test_only_exact_unambiguous_and_unchanged_routes_survive():
    good, removed, renamed, coords, provider, alias, dup, admitted = map(
        _target, ("good", "removed", "renamed", "coords", "provider", "alias", "dup", "admitted")
    )
    pre_alias, admitted_dup = _target("pre-alias"), _target("admitted-dup")
    pinned = _registry(good, removed, renamed, coords, provider, alias, dup, admitted_dup,
                       pre_alias, _target("Pre-Alias"))
    effective = pinned.model_copy(update={"targets": [
        good, _target("Renamed"), coords.model_copy(update={"coordinates": {"board": "other"}}),
        provider.model_copy(update={"source": "ashby"}), alias, _target("Alias"),
        dup, dup, admitted, admitted_dup, pre_alias,
    ]})
    # model_copy simulates a malformed caller; validated registries reject exact duplicates.
    assert refresh._pinned_static_repeat_invalid_scope(
        pinned, effective, [admitted, admitted_dup]
    ) == {good.target_identity}


def _run_cli(monkeypatch, registry_file, database, output, *flags):
    monkeypatch.setattr(sys, "argv", [
        "inventory_refresh", "plan", "--registry", str(registry_file), "--cohort", "0",
        "--output-dir", str(output), "--database", str(database), *flags,
    ])
    refresh.main()


@pytest.mark.parametrize("flags", [
    ("--defer-repeated-invalid-static-only",),
    ("--repeat-invalid-static-registry-sha256", "wrong"),
    ("--defer-repeated-invalid-static-only", "--repeat-invalid-static-registry-sha256", "wrong"),
    ("--defer-repeated-invalid-static-only", "--defer-repeated-invalid-targets"),
    ("--scheduled-repeat-invalid-static-registry-sha256", "wrong", "--cypher-ranked"),
    ("--scheduled-repeat-invalid-static-registry-sha256", "wrong", "--defer-repeated-invalid-targets"),
])
def test_static_trial_fails_before_opening_storage_on_wrong_pin_or_flags(tmp_path, monkeypatch,
                                                                      flags):
    base = tmp_path / "base.json"
    base.write_text(_registry(_target("static")).model_dump_json())
    database = tmp_path / "unused.sqlite"
    output = tmp_path / "unused-output"
    with pytest.raises(SystemExit) as raised:
        _run_cli(monkeypatch, base, database, output, *flags)
    assert raised.value.code == 2
    assert not database.exists() and not output.exists()


def test_static_trial_cli_keeps_overlay_in_planner_but_out_of_deferral(tmp_path, monkeypatch):
    database = tmp_path / "inventory.sqlite"
    repo = SQLiteRepository(database)
    discovery = refresh.SourceDiscoveryStore(repo)
    store = InventoryRunStore(repo)
    initial_now = datetime(2026, 12, 14, 5, tzinfo=UTC)

    class Clock(datetime):
        current = initial_now

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(refresh, "datetime", Clock)
    monkeypatch.setattr(refresh, "create_repository", lambda path: repo)

    static, same, alias, dynamic = map(_target, ("static", "same", "alias", "dynamic"))
    overlay = [same, _target("Alias"), dynamic]
    for target in overlay:
        discovery.observe_candidate(
            target_identity=target.target_identity, source=target.source,
            coordinates=target.coordinates, company_hint="Synthetic Board",
            discovery_source="fixture", crawl_id="fixture", query_id="fixture",
            captured_at="20261214010000", discovered_url="https://example.invalid/synthetic",
            observed_at=initial_now - timedelta(hours=4),
        )
        discovery.record_health(
            target_identity=target.target_identity, checked_at=initial_now - timedelta(hours=4),
            result={
                "classification": "active", "request_count": 1, "http_status": 200,
                "current_postings": 1, "inventory_exact": True, "error": None,
            },
        )

    def record(run_id, status, at, targets):
        start = at - timedelta(seconds=1)
        store.create(run_id=run_id, plan_id="synthetic", started_at=start)
        store.persist_jobs_and_finish(
            run_id=run_id, jobs=[], memberships=[],
            target_observations=[
                (target.target_identity, target.source, status, start, at, 1, 0, 0, 0, 0)
                for target in targets
            ],
            status="success" if status == "success" else "partial", completed_at=at,
        )

    recent = initial_now - timedelta(hours=1)
    for i in range(3):
        record(f"failure-{i}", "invalid_target", recent - timedelta(hours=i),
               [static, same, alias, *overlay[1:]])
    base = _registry(static, same, alias)
    path = tmp_path / "base.json"
    path.write_text(base.model_dump_json())
    pin = sha256_json(base.model_dump(mode="json"))
    flags = ("--defer-repeated-invalid-static-only", "--repeat-invalid-static-registry-sha256", pin)

    native_reader = refresh.recently_persistent_invalid_targets
    reads = []

    def reader(connection, *, now, approved):
        hits = native_reader(connection, now=now, approved=approved)
        reads.append((set(approved), set(hits)))
        return hits

    monkeypatch.setattr(refresh, "recently_persistent_invalid_targets", reader)

    def run(label, *args):
        _run_cli(monkeypatch, path, database, tmp_path / label, *args)

    run("ordinary")
    assert reads == []
    run("legacy-trial", "--defer-repeated-invalid-targets")
    full_scope = {target.target_identity for target in [*base.targets, *overlay]}
    assert reads[-1] == (full_scope, full_scope)
    run("static-trial", *flags)
    exact = {static.target_identity}
    assert reads[-1] == (exact, exact)
    for artifact in ("admission.json", "parent-registry.json"):
        assert (tmp_path / "ordinary" / artifact).read_bytes() == (
            tmp_path / "static-trial" / artifact
        ).read_bytes()

    scheduled = ("--scheduled-repeat-invalid-static-registry-sha256", pin)
    # At a time where the old 6h cooldown was already expired.
    Clock.current = recent + timedelta(hours=8)
    run("scheduled", *scheduled)
    assert reads[-1] == (exact, exact)
    report = json.loads((tmp_path / "scheduled" / "repeat-invalid-backoff.json").read_text())
    assert report["status"] == "pinned-static"
    assert report["cooldown_hours"] == 12
    assert report["hinted_routes"] == 1
    assert report["displaced_other_routes"] == 0
    assert report["ordinary_targets"] == report["selected_targets"]
    prior_reads = len(reads)
    run("stale-pin", "--scheduled-repeat-invalid-static-registry-sha256", "wrong")
    run("no-pin")
    assert len(reads) == prior_reads
    assert not (tmp_path / "no-pin" / "repeat-invalid-backoff.json").exists()
    stale = json.loads((tmp_path / "stale-pin" / "repeat-invalid-backoff.json").read_text())
    assert stale["status"] == "registry-pin-mismatch"
    assert stale["hinted_routes"] == stale["displaced_invalid_routes"] == 0
    for artifact in ("plan.json", "registry.json", "manifest.json", "admission.json"):
        assert (tmp_path / "stale-pin" / artifact).read_bytes() == (
            tmp_path / "no-pin" / artifact
        ).read_bytes()

    Clock.current = recent + timedelta(hours=12)
    run("expired", *flags)
    assert reads[-1] == (exact, set())
    Clock.current = initial_now
    record("recovered", "success", initial_now - timedelta(minutes=1), [static])
    run("recovered", *flags)
    assert reads[-1] == (exact, set())

    # Never let an in-place overlay repoint the route object used as the original pin.
    reads_before = len(reads)
    original_overlay = refresh.overlay_admitted_targets

    def mutating_overlay(baseline, admitted):
        effective, evidence = original_overlay(baseline, admitted)
        current = next(t for t in effective.targets if t.target_identity == static.target_identity)
        current.coordinates["board"] = "repointed"
        current.target_identity = "greenhouse:repointed"
        effective.targets.sort(key=lambda target: target.target_identity)
        return effective, evidence

    monkeypatch.setattr(refresh, "overlay_admitted_targets", mutating_overlay)
    run("mutating-overlay", *flags)
    assert len(reads) == reads_before


def test_one_run_planner_swaps_only_invalid_route_then_returns_to_ordinary(tmp_path, monkeypatch):
    repository = SQLiteRepository(tmp_path / "fixture.sqlite")
    store = InventoryRunStore(repository)
    now = datetime.now(UTC)
    def ashby(name):
        return ProductionTarget(target_identity=f"ashby:{name}", source="ashby",
                                coordinates={"board": name}, company_hint="Synthetic")
    bad = ashby("bad")
    others = [ashby(f"healthy-{i:02}") for i in range(60)]
    # Keep other provider unaffected.
    others.extend(_target(f"other-{i:02}") for i in range(50))
    registry = _registry(bad, *others)
    path = tmp_path / "base.json"
    path.write_text(registry.model_dump_json())
    for i in range(3):
        completed = now - timedelta(hours=5-i)
        started = completed - timedelta(seconds=1)
        run = f"invalid-{i}"
        store.create(run_id=run, plan_id="fixture", started_at=started)
        store.persist_jobs_and_finish(
            run_id=run, jobs=[], memberships=[],
            target_observations=[
                (bad.target_identity, bad.source, "invalid_target", started, completed,
                 1, 0, 0, 0, 0)
            ],
            status="partial", completed_at=completed,
        )
    completed = now - timedelta(minutes=5)
    started = completed - timedelta(seconds=1)
    store.create(run_id="healthy", plan_id="fixture", started_at=started)
    store.persist_jobs_and_finish(
        run_id="healthy", jobs=[], memberships=[],
        target_observations=[
            (t.target_identity, t.source, "success", started, completed, 1, 0, 0, 0, 0)
            for t in others
        ],
        status="success", completed_at=completed,
    )
    pin = sha256_json(registry.model_dump(mode="json"))
    args = ("--repeat-invalid-pilot-spec", f"777:{'b' * 40}:{pin}", "--yield-extra-budget", "0")
    for key, value in {
        "GITHUB_EVENT_NAME": "schedule", "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_NUMBER": "777", "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "999", "GITHUB_SHA": "b"*40,
    }.items():
        monkeypatch.setenv(key, value)
    from test_repeat_invalid_pilot import budget_evidence
    monkeypatch.setenv("JOBSIFT_REPEAT_INVALID_BUDGET",
                       json.dumps(budget_evidence(datetime.now(UTC), args[1])))
    _run_cli(monkeypatch, path, repository.path, tmp_path / "ordinary", "--yield-extra-budget", "0")
    _run_cli(monkeypatch, path, repository.path, tmp_path / "pilot", *args)
    proof = json.loads((tmp_path / "pilot" / "repeat-invalid-pilot.json").read_text())
    assert proof["displaced_routes"] == [bad.target_identity]
    assert len(proof["replacement_routes"]) == 1
    assert sum(map(len, proof["allocations"].values())) == 1
    monkeypatch.delenv("JOBSIFT_REPEAT_INVALID_BUDGET")
    _run_cli(monkeypatch, path, repository.path, tmp_path / "unfunded", *args)
    assert not (tmp_path / "unfunded" / "repeat-invalid-pilot.json").exists()
    assert json.loads((tmp_path / "unfunded" / "repeat-invalid-backoff.json").read_text())[
        "status"] == "pilot-budget-unverified"
    for artifact in ("registry.json", "manifest.json", "plan.json"):
        assert (tmp_path / "ordinary" / artifact).read_bytes() == (
            tmp_path / "unfunded" / artifact
        ).read_bytes()
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "778")
    _run_cli(monkeypatch, path, repository.path, tmp_path / "following", *args)
    assert not (tmp_path / "following" / "repeat-invalid-pilot.json").exists()
    for artifact in ("registry.json", "manifest.json", "plan.json"):
        assert (tmp_path / "ordinary" / artifact).read_bytes() == (
            tmp_path / "following" / artifact
        ).read_bytes()

def test_aliases_cannot_be_added_as_replacements():
    def ashby(name):
        return ProductionTarget(target_identity=f"ashby:{name}", source="ashby",
                                coordinates={"board": name}, company_hint="Synthetic")
    ordinary, alias, admitted = ashby("Alias"), ashby("alias"), ashby("admitted")
    registry = _registry(ordinary, alias, admitted)
    state = {t.target_identity: {} for t in registry.targets}
    refresh.mark_ashby_pilot_replacement_ineligible(registry, _registry(ordinary), state)
    assert refresh.ashby_pilot_replacement_routes(registry) == {admitted.target_identity}
    assert state[ordinary.target_identity] == state[admitted.target_identity] == {}
    assert state[alias.target_identity] == {"pilot_replacement_ineligible": "yes"}
