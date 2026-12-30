"""Public logs hide private board coordinates without changing machine receipts."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[1]
CANARY = "SYNTHETIC_PRIVATE_BOARD_COORDINATE"


def _step(name: str, workflow: str) -> str:
    text = (ROOT / ".github" / "workflows" / workflow).read_text()
    block = text.split(f"- name: {name}\n", 1)[1].split("\n      - ", 1)[0]
    if "run: |\n" in block:
        return dedent(block.split("run: |\n", 1)[1])
    return block.split("run: ", 1)[1].splitlines()[0]


@pytest.fixture
def fake_python(tmp_path):
    program = tmp_path / "python"
    program.write_text(
        '#!/bin/bash\n'
        'if [[ "$1" == "-" ]]; then cat >/dev/null; exit 0; fi\n'
        'printf "%s\\n" "$@" > "$FIXTURE_ARGV"\n'
        'if [[ "$2" == "job_scout.source_discovery" ]]; then\n'
        '  printf "%s\\n" "$FIXTURE_REPORT" > source-discovery-result/report.json\n'
        'fi\n'
        'printf "%s\\n" "$FIXTURE_CANARY"\n'
        'printf "%s\\n" "$FIXTURE_CANARY" >&2\n'
        'exit "$FIXTURE_CODE"\n'
    )
    program.chmod(0o755)
    return program


@pytest.mark.parametrize("reviewed", ["false", "true"])
@pytest.mark.parametrize("code", [0, 1, 37])
def test_source_discovery_public_log_and_private_report(tmp_path, fake_python, reviewed, code):
    report = json.dumps({"runtime_overlay": {"health_evidence": [{"target_identity": CANARY}]}})
    argv = tmp_path / "argv"
    env = {
        **os.environ,
        "PATH": f"{fake_python.parent}:{os.environ['PATH']}",
        "REVIEWED_GREENHOUSE_REQUESTED": reviewed,
        "REVIEWED_GREENHOUSE_AUTHORIZED": "true",
        "JOBSIFT_DATABASE": "unused-synthetic",
        "FIXTURE_ARGV": str(argv),
        "FIXTURE_REPORT": report,
        "FIXTURE_CANARY": CANARY,
        "FIXTURE_CODE": str(code),
    }
    result = subprocess.run(
        ["bash", "-e", "-c", _step("Discover and health-gate ATS targets", "live-source-discovery.yml")],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == code
    assert CANARY not in result.stdout + result.stderr
    assert (tmp_path / "source-discovery-result/report.json").read_text() == report + "\n"
    args = argv.read_text().splitlines()
    assert args == [
        "-m", "job_scout.source_discovery", "run", "--database", "unused-synthetic",
        "--base-registry", "config/source_registries/production_active_v1.json",
        "--max-health-checks", "300", "--admission-max-age-hours", "48",
        "--output", "source-discovery-result/report.json",
        *(["--include-reviewed-greenhouse-v1", "--skip-discovery"] if reviewed == "true" else ["--ordinary-runtime-budget-seconds", "1200"]),
    ]
    assert result.stderr.strip() == ("Source discovery command failed." if code else "")


@pytest.mark.parametrize("code", [0, 1, 37])
def test_pilot_receipt_validation_private_coordinates(tmp_path, fake_python, code):
    argv = tmp_path / "argv"
    env = {
        **os.environ,
        "PATH": f"{fake_python.parent}:{os.environ['PATH']}",
        "FIXTURE_ARGV": str(argv),
        "FIXTURE_CANARY": CANARY,
        "FIXTURE_CODE": str(code),
    }
    result = subprocess.run(
        ["bash", "-e", "-c", _step("Validate single-run request receipts", "refresh-live-inventory.yml")],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == code
    assert CANARY not in result.stdout + result.stderr
    assert argv.read_text().splitlines() == [
        "-m", "job_scout.repeat_invalid_pilot", "--plan-dir", "refresh-plan",
        "--receipts", "pilot-budget", "--shards", "shard-artifacts",
    ]
    assert result.stderr.strip() == ("Single-run request receipt validation failed." if code else "")
