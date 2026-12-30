import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

WORKFLOW = Path(".github/workflows/live-source-discovery.yml")
NORMAL_ARGV = [
    "-m", "job_scout.source_discovery", "run",
    "--database", "/tmp/jobsift-fixture.sqlite",
    "--base-registry", "config/source_registries/production_active_v1.json",
    "--max-health-checks", "300", "--admission-max-age-hours", "48",
    "--output", "source-discovery-result/report.json",
]


def read_discovery_step():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    step = workflow.split("- name: Discover and health-gate ATS targets\n", 1)[1]
    return step.split("\n      - name: Authorize private publication mode", 1)[0]


def test_workflow_pilot_default_auth_and_existing_concurrency_are_explicit():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert (
        '      reviewed_greenhouse_v1:\n'
        '        description: "Explicitly approved one-time five-board reviewed pilot"\n'
        '        required: false\n'
        '        type: boolean\n'
        '        default: false\n'
    ) in workflow
    assert '    - cron: "43 0,8,16 * * *"\n' in workflow
    assert "  group: jobsift-live-source-discovery\n  cancel-in-progress: false\n" in workflow
    step = read_discovery_step()
    assert (
        "REVIEWED_GREENHOUSE_REQUESTED: ${{ github.event_name == 'workflow_dispatch' "
        "&& inputs.reviewed_greenhouse_v1 == true }}"
    ) in step
    assert (
        "REVIEWED_GREENHOUSE_AUTHORIZED: ${{ github.event_name == 'workflow_dispatch' "
        "&& github.ref == 'refs/heads/main' && github.run_attempt == '1' }}"
    ) in step
    assert "review_is_current(datetime.now(UTC))" in step
    assert "gh workflow run" not in workflow
    assert "gh run rerun" not in workflow
    assert "/dispatches" not in workflow


@pytest.mark.parametrize(
    ("requested", "authorized", "preflight", "expected_code", "expected_argv"),
    [
        ("false", "false", "0", 0, [*NORMAL_ARGV, "--ordinary-runtime-budget-seconds", "1200"]),
        ("false", "true", "0", 0, [*NORMAL_ARGV, "--ordinary-runtime-budget-seconds", "1200"]),
        ("true", "false", "0", 2, None),
        ("true", "true", "1", 1, None),
        ("true", "true", "0", 0, [*NORMAL_ARGV, "--include-reviewed-greenhouse-v1", "--skip-discovery"]),
    ],
)
def test_actual_discovery_step_argv_and_guard(
    tmp_path, requested, authorized, preflight, expected_code, expected_argv
):
    fake_python = tmp_path / "python"
    fake_python.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "-" ]; then cat >/dev/null; exit "$FIXTURE_PREFLIGHT"; fi\n'
        'printf "%s\\n" "$@" > "$FIXTURE_ARGV"\n',
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    receipt = tmp_path / "argv.txt"
    script = dedent(read_discovery_step().split("run: |\n", 1)[1])
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "REVIEWED_GREENHOUSE_REQUESTED": requested,
            "REVIEWED_GREENHOUSE_AUTHORIZED": authorized,
            "JOBSIFT_DATABASE": "/tmp/jobsift-fixture.sqlite",
            "FIXTURE_PREFLIGHT": preflight,
            "FIXTURE_ARGV": str(receipt),
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == expected_code, result.stderr.decode()
    if expected_argv is None:
        assert not receipt.exists()
    else:
        assert receipt.read_text(encoding="utf-8").splitlines() == expected_argv
