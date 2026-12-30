"""Isolated redaction proof; private machine output is never rewritten."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace as NS

import pytest
from test_shard_benchmark import NOW, _all, _job, _registry

from job_scout import inventory_refresh, shard_benchmark
from job_scout.domain.models import CollectionResult, CollectionStatus, RuleIntent, SearchBrief
from job_scout.public_log_summary import (
    benchmark_fan_in_projection,
    plan_projection,
    public_summary,
    shard_projection,
    write_sidecar,
)
from job_scout.shard_collection import collect_shard

ROOT = Path(__file__).resolve().parents[1]
SECRET = "SYNTHETIC_PRIVATE_CANARY"


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def deny(*_a, **_k):
        raise AssertionError("public log test forbids sockets")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)


def test_allowlist_no_dynamic_names_or_nested_values(tmp_path):
    plan = NS(total_targets=10, total_shards=2, target_counts_by_source={"greenhouse": 10, SECRET: 100},
              shard_counts_by_source={"greenhouse": 2}, workday_briefs=[SECRET])
    result = plan_projection(plan)
    assert result == {"total_targets": 10, "total_shards": 2, "target_counts_by_source": {"greenhouse": 10},
                      "shard_counts_by_source": {"greenhouse": 2}}
    sidecar = tmp_path / "summary.json"
    write_sidecar(sidecar, {**result, "private": SECRET, "raw_error": SECRET})
    assert SECRET not in json.dumps(public_summary("inventory_plan", sidecar, 0))
    original = sidecar.read_bytes()
    write_sidecar(sidecar, {"total_targets": 99})
    assert sidecar.read_bytes() == original
    assert public_summary("inventory_plan", sidecar, 2) == {"operation": "inventory_plan", "outcome": "failed"}
    artifact = NS(metrics=NS(targets_attempted=1, targets_succeeded=True, targets_failed=-1, raw_postings_received=4,
                             target_runtime_p50_ms=SECRET), targets=[SECRET])
    assert shard_projection(artifact) == {"targets_attempted": 1, "raw_postings_received": 4}


def test_live_result_never_exposes_private_fields_and_preserves_bytes(tmp_path):
    result = {"action": "manual_exported", "batch_status": "delivered", "selected_count": 1, "shortfall": 0,
              "selected_jobs": [{"title": SECRET, "link": "https://example.invalid/"+SECRET}], "client_id": SECRET,
              "destination_id": SECRET, "error": SECRET, "provider": SECRET}
    path = tmp_path / "run-result.json"
    path.write_text(json.dumps(result))
    original = path.read_bytes()
    summary = public_summary("live_runner", path, 0)
    assert summary["counts"] == {"selected_count": 1, "shortfall": 0, "action": "manual_exported", "batch_status": "delivered"}
    assert SECRET not in json.dumps(summary) and path.read_bytes() == original
    result.update(action=SECRET, batch_status=SECRET)
    path.write_text(json.dumps(result))
    assert SECRET not in json.dumps(public_summary("live_runner", path, 0))


@pytest.mark.parametrize("kind", ["inventory_shard", "benchmark_shard"])
def test_collect_cli_exact_original_artifact_bytes_and_counts(kind, monkeypatch, tmp_path, capsys):
    registry = _registry()
    if kind == "inventory_shard":
        plan, subset, manifest = inventory_refresh.build_refresh_plan(registry=registry, cohort=0, limits=_all(1))
        module, arg = inventory_refresh, "--refresh-plan"
    else:
        plan, subset, manifest = shard_benchmark.build_benchmark_plan(registry, target_limits_by_source=_all(1), shard_counts_by_source=_all(1))
        module, arg = shard_benchmark, "--benchmark-plan"

    class Collector:
        client = None
        def __init__(self, source):
            self.source = source
        def collect(self, target):
            job = _job(self.source, target).model_copy(update={"title": SECRET, "description_text": SECRET,
                                                               "raw_metadata": {"fixture": SECRET}})
            return CollectionResult(source=self.source, target=target, status=CollectionStatus.SUCCESS,
                                    jobs=[job], raw_postings_received=1)

    shard_id = manifest.shards[0].shard_id
    artifact = collect_shard(registry=subset, manifest=manifest, shard_id=shard_id, collector_factory=Collector,
                             now=lambda: NOW, monotonic=lambda: 0.0)
    function = "collect_refresh_shard" if kind == "inventory_shard" else "collect_shard"
    monkeypatch.setattr(module, function, lambda **_: artifact)
    files = {"registry": subset, "manifest": manifest, "plan": plan}
    for name, value in files.items():
        (tmp_path / f"{name}.json").write_text(value.model_dump_json())
    args = ["fixture", "collect", "--registry", str(tmp_path/"registry.json"), "--manifest", str(tmp_path/"manifest.json"),
            arg, str(tmp_path/"plan.json"), "--shard-id", shard_id]
    baseline, protected, sidecar = (tmp_path/name for name in ("base.json", "protected.json", "summary.json"))
    monkeypatch.setattr(sys, "argv", [*args, "--output", str(baseline)])
    module.main()
    assert SECRET in capsys.readouterr().out  # Local legacy CLI deliberately unchanged.
    monkeypatch.setattr(sys, "argv", [*args, "--output", str(protected), "--public-summary-file", str(sidecar)])
    module.main()
    assert SECRET not in capsys.readouterr().out
    assert baseline.read_bytes() == protected.read_bytes() and SECRET.encode() in protected.read_bytes()
    summary = public_summary(kind, sidecar, 0)
    assert summary["counts"] == artifact.metrics.model_dump() and SECRET not in json.dumps(summary)


def test_benchmark_plan_sidecar_keeps_private_plan_bytes(monkeypatch, tmp_path, capsys):
    registry = _registry().model_copy(update={"registry_id": SECRET})
    registry_file = tmp_path / "registry.json"
    registry_file.write_text(registry.model_dump_json())
    base, protected, sidecar = (tmp_path/name for name in ("base", "protected", "summary.json"))
    args = ["fixture", "plan", "--registry", str(registry_file)]
    for source in _all(1):
        args.extend(["--limit", f"{source}=1", "--shards", f"{source}=1"])
    monkeypatch.setattr(sys, "argv", [*args, "--output-dir", str(base)])
    shard_benchmark.main()
    assert SECRET in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [*args, "--output-dir", str(protected), "--public-summary-file", str(sidecar)])
    shard_benchmark.main()
    assert not capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in base.glob("*.json")} == {p.name: p.read_bytes() for p in protected.glob("*.json")}
    assert SECRET.encode() in (protected / "plan.json").read_bytes()
    summary = public_summary("benchmark_plan", sidecar, 0)
    assert summary["counts"]["total_targets"] == 5
    assert summary["counts"]["total_shards"] == 5
    assert SECRET not in json.dumps(summary)


def test_benchmark_fan_in_sidecar_preserves_report_and_persistence(monkeypatch, tmp_path, capsys):
    registry = _registry().model_copy(update={"registry_id": SECRET})
    _, subset, manifest = shard_benchmark.build_benchmark_plan(
        registry, target_limits_by_source=_all(1), shard_counts_by_source=_all(1),
    )

    class Collector:
        client = None

        def __init__(self, source):
            self.source = source

        def collect(self, target):
            return CollectionResult(
                source=self.source, target=target, status=CollectionStatus.SUCCESS,
                jobs=[_job(self.source, target)], raw_postings_received=1,
            )

    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir()
    for shard in manifest.shards:
        artifact = collect_shard(
            registry=subset, manifest=manifest, shard_id=shard.shard_id,
            collector_factory=Collector, now=lambda: NOW, monotonic=lambda: 0.0,
        )
        (artifacts_dir / f"{shard.shard_id}.json").write_text(artifact.model_dump_json())
    registry_file, manifest_file, brief_file = (
        tmp_path / name for name in ("registry.json", "manifest.json", "brief.json")
    )
    registry_file.write_text(subset.model_dump_json())
    manifest_file.write_text(manifest.model_dump_json())
    brief_file.write_text(SearchBrief(
        client_id=SECRET, target_roles=["Software Engineer"], management_roles=RuleIntent.IGNORE,
    ).model_dump_json())
    original_persist = shard_benchmark.persist_shard_artifacts
    monkeypatch.setattr(shard_benchmark, "persist_shard_artifacts",
                        lambda **kwargs: original_persist(**kwargs, now=lambda: NOW))
    original_fan_in = shard_benchmark.run_benchmark_fan_in
    raw_databases = {}

    def capture_real_persistence(**kwargs):
        report = original_fan_in(**kwargs)
        repository = kwargs["repository"]
        with repository.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0
        path = Path(repository.path)
        raw_databases[path] = path.read_bytes()
        return report

    monkeypatch.setattr(shard_benchmark, "run_benchmark_fan_in", capture_real_persistence)
    args = ["fixture", "fan-in", "--registry", str(registry_file), "--manifest", str(manifest_file),
            "--artifacts-dir", str(artifacts_dir), "--brief", str(brief_file)]
    files_before = {p.name: p.read_bytes() for p in artifacts_dir.glob("*.json")}
    base, protected, sidecar = (tmp_path / name for name in ("base.json", "protected.json", "summary.json"))
    legacy_db, protected_db = (tmp_path / name for name in ("legacy.sqlite3", "protected.sqlite3"))
    monkeypatch.setattr(sys, "argv", [*args, "--database", str(legacy_db), "--output", str(base)])
    shard_benchmark.main()
    assert SECRET in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [*args, "--database", str(protected_db), "--output", str(protected),
                                      "--public-summary-file", str(sidecar)])
    shard_benchmark.main()
    assert not capsys.readouterr().out
    assert base.read_bytes() == protected.read_bytes() and SECRET.encode() in protected.read_bytes()
    assert {p.name: p.read_bytes() for p in artifacts_dir.glob("*.json")} == files_before
    # Projection never touches either database after actual persistence.
    assert all(path.read_bytes() == raw for path, raw in raw_databases.items())
    summary = public_summary("benchmark_fan_in", sidecar, 0)
    assert SECRET not in json.dumps(summary)
    assert summary["counts"]["fan_in_status"] == "success"
    assert summary["counts"]["targets_attempted"] == 5
    assert summary["counts"]["freshness_eligible_matches"] == 5
    assert summary["counts"]["active_inventory_jobs"] == 5
    assert summary["counts"]["distinct_matched_delivery_groups"] == 5


def test_benchmark_fan_in_projection_rejects_hostile_values(tmp_path):
    report = NS(active_inventory_jobs=1, distinct_matched_employers=True,
                fan_in=NS(status=SECRET, registry_id=SECRET, run_id=SECRET,
                          metrics=NS(targets_attempted=1, targets_failed=-1, raw_postings_received=SECRET)),
                evaluation=NS(client_id=SECRET, freshness_eligible_matches=2, total_evaluated=[]))
    counts = benchmark_fan_in_projection(report)
    assert counts == {"active_inventory_jobs": 1, "targets_attempted": 1, "freshness_eligible_matches": 2}
    sidecar = tmp_path / "summary.json"
    write_sidecar(sidecar, {**counts, "client_id": SECRET, "fan_in_status": SECRET, "run_id": SECRET})
    assert public_summary("benchmark_fan_in", sidecar, 0)["counts"] == counts
    assert SECRET not in json.dumps(public_summary("benchmark_fan_in", sidecar, 0))


@pytest.mark.parametrize("command", ["plan", "fan-in"])
def test_benchmark_public_mode_error_is_static(monkeypatch, tmp_path, capsys, command):
    def fail(*_args, **_kwargs):
        raise ValueError(SECRET)

    monkeypatch.setattr(shard_benchmark, "load_production_registry", fail)
    extra = (["--output-dir", "unused", "--limit", "greenhouse=1", "--shards", "greenhouse=1"]
             if command == "plan" else ["--manifest", "unused", "--artifacts-dir", "unused",
                                        "--database", "unused", "--output", "unused"])
    args = ["fixture", command, "--registry", "unused", *extra]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as local:
        shard_benchmark.main()
    assert local.value.code == 2 and SECRET in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", [*args, "--public-summary-file", str(tmp_path / "summary.json")])
    with pytest.raises(SystemExit) as hosted:
        shard_benchmark.main()
    assert hosted.value.code == 2
    captured = capsys.readouterr()
    assert SECRET not in captured.err and SECRET not in captured.out
    assert "benchmark failed" in captured.err


def test_inventory_plan_sidecar_keeps_private_plan_bytes(monkeypatch, tmp_path, capsys):
    registry = _registry()
    registry_file = tmp_path/"registry.json"
    registry_file.write_text(registry.model_dump_json())
    plan_dir = tmp_path/"empty-plans"
    plan_dir.mkdir()
    # Disposable local SQLite only. No connected account or actual provider.
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite")
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    args = ["fixture", "plan", "--registry", str(registry_file), "--cohort", "0", "--database", str(tmp_path/"synthetic.db"),
            "--plan-dir", str(plan_dir), "--repo-root", str(tmp_path)]
    base, protected, sidecar = (tmp_path/name for name in ("base", "protected", "summary.json"))
    monkeypatch.setattr(sys, "argv", [*args, "--output-dir", str(base)])
    inventory_refresh.main()
    assert "matrix" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [*args, "--output-dir", str(protected), "--public-summary-file", str(sidecar)])
    inventory_refresh.main()
    assert "matrix" not in capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in base.glob("*.json")} == {p.name: p.read_bytes() for p in protected.glob("*.json")}
    private = json.loads((base/"plan.json").read_text())
    summary = public_summary("inventory_plan", sidecar, 0)
    assert summary["counts"]["total_targets"] == private["total_targets"]
    assert summary["counts"]["total_shards"] == private["total_shards"]


def _step(path, name, end):
    raw = (ROOT/path).read_text().split(f"      - name: {name}",1)[1].split(end,1)[0]
    return dedent(raw.split("run: |",1)[1])


@pytest.mark.parametrize("kind", ["live_runner", "inventory_plan", "inventory_shard", "benchmark_plan", "benchmark_shard", "benchmark_fan_in"])
@pytest.mark.parametrize("code", [0, 2, 7])
@pytest.mark.parametrize("summary_failure", [False, True])
def test_workflow_hosted_shell_hides_child_output_and_preserves_status(kind, code, summary_failure, tmp_path):
    if kind == "live_runner":
        shell = _step(".github/workflows/live-jobs.yml", "Run JobSift", "      - name: Verify manual export")
        shell = shell.replace("/tmp/jobsift-run-result.json", str(tmp_path/"run-result.json"))
        machine = tmp_path/"run-result.json"
    elif kind == "inventory_plan":
        shell = _step(".github/workflows/refresh-live-inventory.yml", "Build rotating refresh cohort", "      - name: Export worker matrix")
        machine = tmp_path/"refresh-plan/plan.json"
    elif kind == "benchmark_plan":
        shell = _step(".github/workflows/bounded-source-benchmark.yml", "Build bounded benchmark plan", "      - name: Export worker matrix")
        machine = tmp_path / "benchmark-plan/plan.json"
    elif kind == "benchmark_fan_in":
        shell = _step(".github/workflows/bounded-source-benchmark.yml", "Validate, persist locally, and evaluate", "      - name: Publish benchmark evidence")
        machine = tmp_path / "benchmark-result/report.json"
    else:
        path = ".github/workflows/refresh-live-inventory.yml" if kind == "inventory_shard" else ".github/workflows/bounded-source-benchmark.yml"
        shell = _step(path, "Collect ${{ matrix.shard_id }}", "      - uses: actions/upload-artifact")
        shell = shell.replace("${{ matrix.shard_id }}", "fixture")
        machine = tmp_path/"shard-output/fixture.json"
    fake = tmp_path/"python"
    fake.write_text('''#!/usr/bin/env bash
set -eu
if [[ "$1" == -c ]]; then
  printf '%s\n' "$PRIVATE_ERROR" >&2
  exit 0
fi
if [[ "$2" == job_scout.public_log_summary ]]; then
  if [[ "$SUMMARY_FAILURE" == true ]]; then printf '%s\\n' "$PRIVATE_ERROR" >&2; exit 99; fi
  exec "$REAL_PYTHON" "$@"
fi
summary=""
while (( $# )); do
  case "$1" in --public-summary-file) summary="$2"; shift;; esac
  shift
done
printf '%s\\n' "$PRIVATE_JSON"
printf '%s\\n' "$PRIVATE_ERROR" >&2
if [[ "$KIND" != live_runner ]]; then
  mkdir -p "$(dirname "$MACHINE")"
  printf '%s\\n' "$PRIVATE_JSON" > "$MACHINE"
  printf '%s\\n' '{"targets_attempted":1,"total_targets":1,"total_shards":1,"raw_postings_received":1}' > "$summary"
fi
exit "$CHILD_STATUS"
''')
    fake.chmod(0o755)
    private = json.dumps({"action": "manual_exported", "batch_status": "delivered", "selected_count": 1,
                          "selected_jobs": [{"title": SECRET}], "destination_id": SECRET})
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "REAL_PYTHON": sys.executable, "PYTHONPATH": str(ROOT),
           "PRIVATE_JSON": private, "PRIVATE_ERROR": SECRET, "KIND": kind, "MACHINE": str(machine), "CHILD_STATUS": str(code),
           "SUMMARY_FAILURE": str(summary_failure).lower(),
           "EVENT_NAME": "push", "REFRESH_MODE": "scheduled", "REPEAT_INVALID_ONCE": "", "CYPHER_RANKED": "false", "GITHUB_REF": "refs/heads/main",
           "WORKDAY_TARGETS": "25", "WORKDAY_DETAIL_CONCURRENCY": "4", "FAST_PROVIDER_COVERAGE_COHORTS": "6",
           "YIELD_EXTRA_BUDGET": "100", "LOGICAL_COHORT": "0", "JOBSIFT_DATABASE": "unused-synthetic"}
    result = subprocess.run(["bash", "-e", "-c", shell], cwd=tmp_path, env=env, capture_output=True, check=False, text=True)
    assert result.returncode == code
    assert SECRET not in result.stdout and SECRET not in result.stderr
    assert machine.read_bytes() == (private+"\n").encode()  # including failed-child bytes: no alteration
    if summary_failure:
        assert not result.stdout
    else:
        assert json.loads(result.stdout)["outcome"] == ("completed" if code == 0 else "failed")


def test_missing_or_malformed_plan_sidecar_is_unavailable_not_zero(tmp_path):
    sidecar = tmp_path / "summary.json"
    write_sidecar(tmp_path / "missing-parent" / "summary.json", {"total_targets": 1, "total_shards": 1})
    assert public_summary("inventory_plan", sidecar, 0) == {"operation": "inventory_plan", "outcome": "completed", "summary": "unavailable"}
    for value in ({}, {"private": SECRET}, {"total_targets": 1}, {"total_targets": True, "total_shards": 1}):
        sidecar.write_text(json.dumps(value))
        assert public_summary("inventory_plan", sidecar, 0)["summary"] == "unavailable"
    sidecar.write_text(json.dumps({"total_targets": 0, "total_shards": 0, "target_counts_by_source": {"greenhouse": 0}}))
    assert public_summary("inventory_plan", sidecar, 0)["counts"]["total_targets"] == 0
