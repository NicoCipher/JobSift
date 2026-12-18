"""Offline guard checks: never dispatch a workflow or use production credentials."""

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASE = {
    "EVENT_NAME": "workflow_dispatch",
    "REF": "refs/heads/main",
    "DEFAULT_BRANCH": "main",
    "BACKUP_REQUESTED": "true",
    "BACKUP_SLOT": "timer-20261211T0125Z",
    "BACKUP_REQUEST_ID": "a" * 32,
    "BACKUP_EXPECTED_HEAD_SHA": "b" * 40,
    "EVENT_HEAD_SHA": "b" * 40,
    "BACKUP_ENABLED": "true",
    "BACKUP_ACTOR_ID": "123",
    "ACTOR_ID": "123",
    "RUN_ATTEMPT": "1",
    "ORIGINAL_ACTOR": "timer[bot]",
    "TRIGGERING_ACTOR": "timer[bot]",
}
SLOT_EPOCH = int(datetime(2026, 12, 11, 1, 25, tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("override", "offset", "mode"),
    [
        ({}, 0, "scheduled"),
        ({}, 1199, "scheduled"),
        ({}, -1, None),
        ({}, 1200, None),
        ({"BACKUP_ENABLED": ""}, 0, None),
        ({"BACKUP_ENABLED": "false"}, 0, None),
        ({"BACKUP_ENABLED": "TRUE"}, 0, None),
        ({"BACKUP_ACTOR_ID": ""}, 0, None),
        ({"ACTOR_ID": "124"}, 0, None),
        ({"RUN_ATTEMPT": "2"}, 0, None),
        ({"BACKUP_REQUEST_ID": ""}, 0, None),
        ({"BACKUP_EXPECTED_HEAD_SHA": ""}, 0, None),
        ({"EVENT_HEAD_SHA": ""}, 0, None),
        ({"EVENT_HEAD_SHA": "c" * 40}, 0, None),
        ({"BACKUP_EXPECTED_HEAD_SHA": "b" * 40 + "\nmode=manual"}, 0, None),
        ({"BACKUP_REQUEST_ID": "f" * 31}, 0, None),
        ({"BACKUP_REQUEST_ID": "f" * 33}, 0, None),
        ({"BACKUP_REQUEST_ID": "A" * 32}, 0, None),
        ({"BACKUP_REQUEST_ID": "a" * 32 + "\nmode=manual"}, 0, None),
        ({"BACKUP_REQUESTED": "false", "BACKUP_SLOT": ""}, 0, None),
        ({"TRIGGERING_ACTOR": "human"}, 0, None),
        ({"REF": "refs/tags/main"}, 0, None),
        ({"BACKUP_SLOT": "timer-20261211T0155Z"}, 0, None),
        ({"BACKUP_SLOT": "timer-20260229T0125Z"}, 0, None),
        ({"BACKUP_SLOT": "timer-20261211T0125Z\nmode=manual"}, 0, None),
        ({"BACKUP_SLOT": "timer-２０２６1211T0125Z"}, 0, None),
        ({"BACKUP_REQUESTED": "false"}, 0, None),
        (
            {
                "EVENT_NAME": "schedule",
                "BACKUP_ENABLED": "",
                "BACKUP_SLOT": "",
                "BACKUP_REQUEST_ID": "",
                "BACKUP_EXPECTED_HEAD_SHA": "",
                "BACKUP_REQUESTED": "false",
            },
            0,
            "scheduled",
        ),
        (
            {
                "BACKUP_REQUESTED": "false",
                "BACKUP_SLOT": "",
                "BACKUP_REQUEST_ID": "",
                "BACKUP_EXPECTED_HEAD_SHA": "",
                "BACKUP_ENABLED": "",
                "ACTOR_ID": "987",
                "REF": "refs/heads/dev",
            },
            0,
            "manual",
        ),
    ],
)
def test_workflow_trigger_mode(tmp_path, override, offset, mode):
    fake_date = tmp_path / "date"
    fake_date.write_text(
        '#!/bin/bash\nif [[ "$*" == "-u +%s" ]]; then printf "%s\\n" "$TEST_NOW";'
        ' else exec /usr/bin/date "$@"; fi\n'
    )
    fake_date.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts/resolve-inventory-refresh-trigger.sh")],
        env={
            **BASE,
            **override,
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "TEST_NOW": str(SLOT_EPOCH + offset),
        },
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode == (0 if mode else 3)
    assert result.stdout == (f"mode={mode}\n" if mode else "")


def test_workflow_keeps_mode_in_data_not_executable_inputs():
    workflow = (ROOT / ".github/workflows/refresh-live-inventory.yml").read_text()
    slot = "BACKUP_SLOT: ${{ inputs.timer_slot }}"
    assert workflow.count("inputs.timer_slot") == 2  # title and environment only
    assert f"          {slot}" in workflow
    assert workflow.count("inputs.timer_request_id") == 2  # title and environment only
    assert "format('JobSift backup timer {0} [{1}]', inputs.timer_slot, inputs.timer_request_id)" in workflow
    assert "BACKUP_REQUEST_ID: ${{ inputs.timer_request_id }}" in workflow
    assert workflow.count("inputs.timer_expected_head_sha") == 1
    assert "BACKUP_EXPECTED_HEAD_SHA: ${{ inputs.timer_expected_head_sha }}" in workflow
    assert "EVENT_HEAD_SHA: ${{ github.sha }}" in workflow
    assert 'run: bash scripts/resolve-inventory-refresh-trigger.sh >> "$GITHUB_OUTPUT"' in workflow
    assert workflow.index("id: trigger") < workflow.index("actions/setup-python@v5")
    assert workflow.count("group: jobsift-live-inventory-refresh") == 1
    assert "REFRESH_MODE: ${{ needs.plan.outputs.mode }}" in workflow


@pytest.mark.parametrize(("mode", "pin", "expected"), [
    ("scheduled", "", ["--defer-recent-hpe-failure", "--scheduled-priority-greenhouse"]),
    ("scheduled", "test-pin", [
        "--defer-recent-hpe-failure", "--repeat-invalid-pilot-spec", "test-pin",
    ]),
    ("manual", "test-pin", []),
])
def test_static_backoff_workflow_transport_default_off(mode, pin, expected):
    workflow = (ROOT / ".github/workflows/refresh-live-inventory.yml").read_text()
    step = workflow.split("      - name: Build rotating refresh cohort", 1)[1]
    step = step.split("      - name: Export worker matrix", 1)[0]
    shell = step.split("        run: |\n", 1)[1].split(
        '          python -m job_scout.inventory_refresh plan', 1
    )[0]
    result = subprocess.run(
        ["/bin/bash", "-eu", "-c", shell + '\nfor arg in "${defer_args[@]}"; do echo "$arg"; done'],
        env={"REFRESH_MODE": mode, "REPEAT_INVALID_ONCE": pin, "CYPHER_RANKED": "false"},
        check=True, text=True, capture_output=True,
    )
    assert result.stdout.splitlines() == expected
