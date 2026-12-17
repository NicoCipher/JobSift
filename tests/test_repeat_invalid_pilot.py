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


def test_budget_hard_ceiling_and_board_cap():
    manifest = manifest_for_counts({"ashby": 172, "greenhouse": 130, "lever": 40,
                                    "smartrecruiters": 67, "workday": 25})
    quotas = pilot.allocations(manifest)
    assert sum(quotas.values()) == 1200
    assert all(quotas[s.shard_id] >= len(s.target_identities) for s in manifest.shards)
    assert pilot.allocations(manifest) == quotas
    with pytest.raises(ValueError, match="board budget"):
        pilot.allocations(manifest_for_counts({"ashby": 454}))


def test_meter_tracks_redirects_and_blocks_before_network():
    called = []

    def transport(request):
        called.append(request.url.path)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "/final"})
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(transport), follow_redirects=True) as client:
        meter = pilot.RequestMeter(2)
        meter.attach(client)
        assert client.get("https://example.invalid/redirect").status_code == 200
        with pytest.raises(RuntimeError, match="exhausted"):
            client.get("https://example.invalid/blocked")
    assert called == ["/redirect", "/final"]
    assert meter.sent == 2 and meter.exhausted


def test_concurrent_budget_does_not_overshoot():
    meter = pilot.RequestMeter(50)

    def charge(_):
        try:
            meter.reserve(None)
            return True
        except RuntimeError:
            return False

    with ThreadPoolExecutor(max_workers=16) as pool:
        assert sum(pool.map(charge, range(100))) == 50
    assert meter.sent == 50 and meter.exhausted


def test_proof_rejects_reused_artifacts_and_requires_all_receipts(tmp_path):
    manifest = manifest_for_counts({"greenhouse": 2, "ashby": 1})
    proof = {
        "binding": pilot.binding(SPEC, ENV),
        "manifest_sha256": manifest.manifest_sha256,
        "allocations": pilot.allocations(manifest),
        "displaced_routes": ["greenhouse:old"],
        "replacement_routes": ["greenhouse:0"],
    }
    path = tmp_path / "proof.json"
    path.write_text(json.dumps(proof))
    assert pilot.load_proof(path, manifest, ENV) == proof
    for changed in ({"GITHUB_RUN_NUMBER": "778"}, {"GITHUB_RUN_ATTEMPT": "2"},
                    {"GITHUB_RUN_ID": "1000"}, {"GITHUB_SHA": "d"*40}):
        with pytest.raises(ValueError, match="different run or attempt"):
            pilot.load_proof(path, manifest, ENV | changed)
    assert pilot.load_proof(tmp_path / "absent.json", manifest, ENV) is None
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    for shard, limit in proof["allocations"].items():
        meter = pilot.RequestMeter(limit)
        meter.reserve(None)
        receipt = meter.receipt(proof, shard)
        receipt["completed"] = True
        (receipts / f"{shard}.json").write_text(json.dumps(receipt))
    assert pilot.check_receipts(proof, receipts) == 2
    last = receipts / f"{shard}.json"
    receipt["exhausted"] = True
    last.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="exhausted"):
        pilot.check_receipts(proof, receipts)
    last.unlink()
    with pytest.raises(ValueError, match="missing"):
        pilot.check_receipts(proof, receipts)



def test_all_native_collector_clients_are_metered_before_transport(monkeypatch):
    from pathlib import Path

    from job_scout import inventory_refresh as refresh
    from job_scout.production_registry import load_production_registry
    from job_scout.workday_production import IndexFirstWorkdayCollector
    root = Path(__file__).resolve().parents[1]
    registry = load_production_registry(root / "config/source_registries/production_active_v1.json")
    ordinary, subset, manifest = refresh.build_refresh_plan(registry=registry, cohort=0)
    sent = []

    def client():
        def transport(request):
            sent.append(request.url.path)
            return httpx.Response(200)
        return httpx.Client(transport=httpx.MockTransport(transport))

    def fake_factory(source, **_kwargs):
        if source == "workday":
            return IndexFirstWorkdayCollector(
                registry=subset, briefs=[], detail_concurrency=1,
                scanner_factory=lambda: SimpleNamespace(client=client()),
                hydration_factory=lambda _: SimpleNamespace(client=client()),
            )
        return SimpleNamespace(client=client())

    def fake_collect(*, collector_factory, **_kwargs):
        for source in ("greenhouse", "ashby", "lever", "smartrecruiters", "workable", "workday"):
            collector = collector_factory(source)
            if source == "workday":
                clients = [collector.scanner_factory().client, collector.hydration_factory(1).client]
            else:
                clients = [collector.client]
            for instance in clients:
                with instance:
                    instance.get("https://example.invalid/one")
        return "mocked-shard"

    monkeypatch.setattr(refresh, "_refresh_collector_factory", fake_factory)
    monkeypatch.setattr(refresh, "collect_shard", fake_collect)
    meter = pilot.RequestMeter(7)
    assert refresh.collect_refresh_shard(
        registry=subset, manifest=manifest, plan=ordinary, shard_id=manifest.shards[0].shard_id,
        pilot_meter=meter,
    ) == "mocked-shard"
    assert meter.sent == len(sent) == 7
