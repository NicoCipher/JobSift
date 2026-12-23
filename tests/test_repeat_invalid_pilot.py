import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from job_scout import repeat_invalid_pilot as pilot

PIN = "a" * 64
ENV = {
    "GITHUB_EVENT_NAME": "schedule", "GITHUB_REF": "refs/heads/main",
    "GITHUB_RUN_NUMBER": "777", "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_RUN_ID": "999", "GITHUB_SHA": "b" * 40,
}
SPEC = f"777:{ENV['GITHUB_SHA']}:{PIN}"


@pytest.mark.parametrize("change", [
    {"GITHUB_RUN_NUMBER": "778"},
    {"GITHUB_RUN_ATTEMPT": "2"},
    {"GITHUB_EVENT_NAME": "workflow_dispatch"},
    {"GITHUB_EVENT_NAME": "repository_dispatch"},
    {"GITHUB_REF": "refs/heads/draft"},
    {"JOBSIFT_PILOT_WORKABLE_ENABLED": "true"},
    {"GITHUB_RUN_ID": ""},
    {"GITHUB_SHA": "d" * 40},
])
def test_not_a_second_run_or_other_trigger(change):
    assert pilot.binding(SPEC, ENV)
    assert pilot.binding(SPEC, ENV | change) is None


@pytest.mark.parametrize("spec", ["", PIN, "*:" + PIN, "777:wrong", "0777:" + PIN])
def test_default_off_and_bad_spec(spec):
    assert pilot.binding(spec, ENV) is None


def manifest_for_counts(counts):
    return SimpleNamespace(
        manifest_sha256="c" * 64,
        shards=[
            SimpleNamespace(shard_id=f"{src}-000", source=src,
                            target_identities=[f"{src}:{i}" for i in range(n)])
            for src, n in counts.items()
        ],
    )


def test_only_replacement_credit_no_global_cap():
    manifest = manifest_for_counts({"ashby": 172, "greenhouse": 900, "workday": 25})
    routes = ["ashby:0", "ashby:8"]
    assert pilot.allocations(manifest, routes) == {"ashby-000": routes}
    for invalid in (["greenhouse:0"], ["ashby:999"], ["ashby:0", "ashby:0"]):
        with pytest.raises(ValueError):
            pilot.allocations(manifest, invalid)


def test_failure_charged_and_no_second_send(monkeypatch):
    calls = []
    transport_args = []
    def transport(**kwargs):
        transport_args.append(kwargs)
        def fail(request):
            calls.append(request)
            raise httpx.ConnectError("mocked network failure")
        return httpx.MockTransport(fail)
    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    target = SimpleNamespace(target_identity="ashby:test")
    meter = pilot.ReplacementCredits(["ashby:test"])
    collector = meter.collector(target)
    assert transport_args == [{"retries": 0}]
    assert collector.client.follow_redirects is False
    from job_scout.domain.models import SourceTarget
    # Use exact native collector path, no external requests.
    source = SourceTarget(source="ashby", board_id="test", company="Test")
    try:
        assert collector.collect(source).status.value == "network_failure"
        with pytest.raises(RuntimeError, match="exhausted"):
            collector.collect(source)
    finally:
        collector.client.close()
    assert len(calls) == 1 and meter.charged == {"ashby:test"}


def test_redirect_is_not_followed(monkeypatch):
    calls = []
    def transport(**kwargs):
        assert kwargs == {"retries": 0}
        def redirect(request):
            calls.append(request)
            return httpx.Response(307, headers={"Location": "https://example.invalid/other"})
        return httpx.MockTransport(redirect)
    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    meter = pilot.ReplacementCredits(["ashby:test"])
    from job_scout.domain.models import SourceTarget
    source = SourceTarget(source="ashby", board_id="test", company="Test")
    collector = meter.collector(SimpleNamespace(target_identity="ashby:test"))
    try:
        assert collector.collect(source).status.value == "provider_error"
    finally:
        collector.client.close()
    assert len(calls) == 1 and meter.charged == {"ashby:test"}


def test_per_route_credit_race():
    meter = pilot.ReplacementCredits(["ashby:0"])
    def charge(_):
        try:
            meter.reserve("ashby:0", None)
            return True
        except RuntimeError:
            return False
    with ThreadPoolExecutor(max_workers=16) as pool:
        assert sum(pool.map(charge, range(100))) == 1


def test_proof_rejects_rerun_and_checks_exact_receipts(tmp_path):
    manifest = manifest_for_counts({"greenhouse": 2, "ashby": 1})
    proof = {
        "binding": pilot.binding(SPEC, ENV),
        "manifest_sha256": manifest.manifest_sha256,
        "allocations": pilot.allocations(manifest, ["ashby:0"]),
        "displaced_routes": ["ashby:old"],
        "replacement_routes": ["ashby:0"],
    }
    path = tmp_path / "proof.json"
    path.write_text(json.dumps(proof))
    assert pilot.load_proof(path, manifest, ENV) == proof
    for change in ({"GITHUB_RUN_NUMBER": "778"}, {"GITHUB_RUN_ATTEMPT": "2"},
                   {"GITHUB_RUN_ID": "1000"}, {"GITHUB_SHA": "d"*40}):
        with pytest.raises(ValueError, match="different run or attempt"):
            pilot.load_proof(path, manifest, ENV | change)
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    assert pilot.load_proof(tmp_path / "absent.json", manifest, ENV) is None
    meter = pilot.ReplacementCredits(["ashby:0"])
    meter.reserve("ashby:0", None)
    row = meter.receipt(proof, "ashby-000")
    row["completed"] = True
    file = receipts / "ashby-000.json"
    file.write_text(json.dumps(row))
    assert pilot.check_receipts(proof, receipts) == 1
    row["charged_routes"] = ["ashby:other"]
    file.write_text(json.dumps(row))
    with pytest.raises(ValueError):
        pilot.check_receipts(proof, receipts)
    file.unlink()
    with pytest.raises(ValueError, match="missing"):
        pilot.check_receipts(proof, receipts)


def budget_evidence(now, spec):
    from datetime import timedelta
    return {
        "spec": spec, "project_id": "withered-sound-28731894",
        "org_id": "org-bold-cake-51406437", "limit_bytes": 5_000_000_000,
        "data_transfer_bytes": 3_800_000_000, "ordinary_allowance_bytes": 50_000_000,
        "captured_at": now.isoformat(), "metadata_updated_at": now.isoformat(),
        "period_start": (now-timedelta(days=1)).isoformat(),
        "period_end": (now+timedelta(days=1)).isoformat(), "telemetry_confirmed": True,
    }


def test_budget_snapshot_fail_closed():
    from datetime import UTC, datetime, timedelta
    now = datetime.now(UTC)
    data = budget_evidence(now, SPEC)
    assert pilot.budget_ok(json.dumps(data), SPEC, now=now)
    for patch in ({"data_transfer_bytes": 3_993_565_368},
                  {"telemetry_confirmed": False},
                  {"metadata_updated_at": (now-timedelta(hours=2)).isoformat()},
                  {"captured_at": (now-timedelta(minutes=16)).isoformat()},
                  {"ordinary_allowance_bytes": 0}, {"spec": "wrong"}):
        assert not pilot.budget_ok(json.dumps(data | patch), SPEC, now=now)


def test_only_replacement_factory_changes(monkeypatch):
    from pathlib import Path

    from job_scout import inventory_refresh as refresh
    from job_scout.production_registry import load_production_registry
    root = Path(__file__).resolve().parents[1]
    registry = load_production_registry(root / "config/source_registries/production_active_v1.json")
    plan, subset, manifest = refresh.build_refresh_plan(registry=registry, cohort=0)
    selected = next(t for t in subset.targets if t.source == "ashby")
    meter = pilot.ReplacementCredits([selected.target_identity])
    ordinary = object()
    replacement = object()
    monkeypatch.setattr(refresh, "_refresh_collector_factory", lambda *a, **k: ordinary)
    monkeypatch.setattr(meter, "collector", lambda target: replacement)
    def fake_collect(*, target_collector_factory, **kwargs):
        for target in subset.targets:
            assert target_collector_factory(target) is (
                replacement if target.target_identity == selected.target_identity else ordinary)
        return "mocked"
    monkeypatch.setattr(refresh, "collect_shard", fake_collect)
    assert refresh.collect_refresh_shard(
        registry=subset, manifest=manifest, plan=plan, shard_id=manifest.shards[0].shard_id,
        pilot_meter=meter,
    ) == "mocked"
