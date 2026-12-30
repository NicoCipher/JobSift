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
                "BACKUP_REQUESTED": "false",
            },
            0,
            "scheduled",
        ),
        (
            {
                "BACKUP_REQUESTED": "false",
                "BACKUP_SLOT": "",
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
    expected = f"mode={mode}\n" if mode else ""
    trigger = BASE | override
    if mode == "scheduled" and trigger["EVENT_NAME"] == "workflow_dispatch":
        expected += f"backup_slot={trigger['BACKUP_SLOT']}\n"
    assert result.stdout == expected


def test_workflow_keeps_mode_in_data_not_executable_inputs():
    workflow = (ROOT / ".github/workflows/refresh-live-inventory.yml").read_text()
    legacy, standing = workflow.split("  standing_source:\n", 1)
    slot = "BACKUP_SLOT: ${{ inputs.timer_slot }}"
    assert legacy.count("inputs.timer_slot") == 2  # title and environment only
    assert f"          {slot}" in legacy
    # The protected source-only job receives the same timer slot as data.
    # Any second reference or executable interpolation must fail this test.
    assert standing.count("inputs.timer_slot") == 1
    assert "          JOBSIFT_INDEX_BACKUP_SLOT: ${{ inputs.timer_slot || '' }}" in standing
    assert "run: python -I -m job_scout.headcount_standing_runtime_runner" in standing
    assert 'run: bash scripts/resolve-inventory-refresh-trigger.sh >> "$GITHUB_OUTPUT"' in workflow
    assert workflow.index("id: trigger") < workflow.index("actions/setup-python@v5")
    assert workflow.count("group: jobsift-live-inventory-refresh") == 1
    assert "REFRESH_MODE: ${{ needs.plan.outputs.mode }}" in workflow
    assert "backup_slot: ${{ steps.trigger.outputs.backup_slot }}" in workflow
    assert "BACKUP_SLOT: ${{ needs.plan.outputs.backup_slot }}" in workflow
    assert "${{ inputs.timer_slot }}" not in legacy.split("      - name: Persist shared inventory", 1)[1]


@pytest.mark.parametrize(("mode", "pin", "cypher", "expected"), [
    ("scheduled", "", "false", ["--defer-recent-hpe-failure", "--scheduled-priority-greenhouse"]),
    ("scheduled", "test-pin", "false", [
        "--defer-recent-hpe-failure", "--repeat-invalid-pilot-spec", "test-pin",
    ]),
    ("manual", "test-pin", "false", [
        "--defer-recent-hpe-failure", "--scheduled-priority-greenhouse",
    ]),
    ("scheduled", "", "true", ["--defer-recent-hpe-failure", "--scheduled-priority-greenhouse"]),
    ("manual", "", "true", ["--defer-recent-hpe-failure", "--cypher-ranked"]),
])
def test_static_backoff_workflow_transport_default_off(mode, pin, cypher, expected):
    workflow = (ROOT / ".github/workflows/refresh-live-inventory.yml").read_text()
    step = workflow.split("      - name: Build rotating refresh cohort", 1)[1]
    step = step.split("      - name: Export worker matrix", 1)[0]
    shell = step.split("        run: |\n", 1)[1].split(
        '          python -m job_scout.inventory_refresh plan', 1
    )[0]
    result = subprocess.run(
        ["/bin/bash", "-eu", "-c", shell + '\nfor arg in "${defer_args[@]}"; do echo "$arg"; done'],
        env={
            "REFRESH_MODE": mode,
            "REPEAT_INVALID_ONCE": pin,
            "CYPHER_RANKED": cypher,
            "GITHUB_REF": "refs/heads/main",
        },
        check=True, text=True, capture_output=True,
    )
    assert result.stdout.splitlines() == expected


def _workflow_input_defaults(workflow_text: str) -> dict[str, str]:
    import re

    block = workflow_text.split("    inputs:\n", 1)[1].split("  schedule:\n", 1)[0]
    defaults: dict[str, str] = {}
    current: str | None = None
    for line in block.splitlines():
        if match := re.fullmatch(r"      ([a-z_]+):", line):
            current = match[1]
        elif current is not None and (match := re.fullmatch(r'        default: "?([^"]+)"?', line)):
            defaults[current] = match[1]
    return defaults


def test_manual_default_and_schedule_produce_identical_plan(tmp_path):
    import json
    import sys

    workflow_text = (ROOT / ".github/workflows/refresh-live-inventory.yml").read_text()
    defaults = _workflow_input_defaults(workflow_text)
    assert {
        key: defaults[key]
        for key in (
            "workday_targets",
            "workday_detail_concurrency",
            "fast_provider_coverage_cohorts",
            "yield_extra_budget",
            "cypher_ranked",
        )
    } == {
        "workday_targets": "25",
        "workday_detail_concurrency": "4",
        "fast_provider_coverage_cohorts": "6",
        "yield_extra_budget": "100",
        "cypher_ranked": "false",
    }

    step = workflow_text.split("      - name: Build rotating refresh cohort", 1)[1]
    step = step.split("      - name: Export worker matrix", 1)[0]
    shell = step.split("        run: |\n", 1)[1].split(
        "          python -m job_scout.inventory_refresh plan", 1
    )[0]

    def run_for_trigger(name: str, trigger_env: dict[str, str]) -> dict[str, object]:
        trigger = subprocess.run(
            ["/bin/bash", str(ROOT / "scripts/resolve-inventory-refresh-trigger.sh")],
            env={**BASE, **trigger_env, "PATH": "/usr/bin:/bin"},
            check=True, text=True, capture_output=True,
        )
        mode = trigger.stdout.strip().removeprefix("mode=")
        resolved = {
            "WORKDAY_TARGETS": defaults["workday_targets"] if mode == "manual" else "25",
            "WORKDAY_DETAIL_CONCURRENCY": (
                defaults["workday_detail_concurrency"] if mode == "manual" else "4"
            ),
            "FAST_PROVIDER_COVERAGE_COHORTS": (
                defaults["fast_provider_coverage_cohorts"] if mode == "manual" else "6"
            ),
            "YIELD_EXTRA_BUDGET": defaults["yield_extra_budget"] if mode == "manual" else "100",
            "REFRESH_MODE": mode,
            "CYPHER_RANKED": defaults["cypher_ranked"],
            "REPEAT_INVALID_ONCE": "",
            "GITHUB_REF": "refs/heads/main",
        }
        flags = subprocess.run(
            ["/bin/bash", "-eu", "-c", shell + '\nfor arg in "${defer_args[@]}"; do echo "$arg"; done'],
            env=resolved, check=True, text=True, capture_output=True,
        ).stdout.splitlines()

        out_dir = tmp_path / name
        db_path = tmp_path / f"{name}.sqlite3"
        subprocess.run(
            [
                sys.executable, "-m", "job_scout.inventory_refresh", "plan",
                *flags,
                "--registry", str(ROOT / "config/source_registries/production_active_v1.json"),
                "--database", str(db_path),
                "--plan-dir", str(ROOT / "config/sourcing_plans"),
                "--repo-root", str(ROOT),
                "--cohort", "499390",
                "--workday-limit", resolved["WORKDAY_TARGETS"],
                "--workday-detail-concurrency", resolved["WORKDAY_DETAIL_CONCURRENCY"],
                "--fast-provider-coverage-cohorts", resolved["FAST_PROVIDER_COVERAGE_COHORTS"],
                "--yield-extra-budget", resolved["YIELD_EXTRA_BUDGET"],
                "--output-dir", str(out_dir),
            ],
            env={
                "PATH": "/usr/bin:/bin",
                "JOBSIFT_PERSISTENCE_BACKEND": "sqlite",
            },
            cwd=str(ROOT),
            check=True,
            text=True,
            capture_output=True,
        )
        return {
            "mode": mode,
            "flags": flags,
            "resolved": resolved,
            "plan": json.loads((out_dir / "plan.json").read_text(encoding="utf-8")),
            "matrix": json.loads((out_dir / "matrix.json").read_text(encoding="utf-8")),
        }

    scheduled = run_for_trigger(
        "scheduled",
        {"EVENT_NAME": "schedule", "BACKUP_ENABLED": "", "BACKUP_SLOT": "", "BACKUP_REQUESTED": "false"},
    )
    manual = run_for_trigger(
        "manual",
        {"EVENT_NAME": "workflow_dispatch", "BACKUP_ENABLED": "", "BACKUP_SLOT": "", "BACKUP_REQUESTED": "false"},
    )
    assert scheduled["mode"] == "scheduled"
    assert manual["mode"] == "manual"
    assert manual["flags"] == scheduled["flags"] == [
        "--defer-recent-hpe-failure",
        "--scheduled-priority-greenhouse",
    ]
    for key in (
        "WORKDAY_TARGETS",
        "WORKDAY_DETAIL_CONCURRENCY",
        "FAST_PROVIDER_COVERAGE_COHORTS",
        "YIELD_EXTRA_BUDGET",
    ):
        assert manual["resolved"][key] == scheduled["resolved"][key]
    assert manual["plan"] == scheduled["plan"]
    assert manual["matrix"] == scheduled["matrix"]
    assert manual["plan"]["target_limits_by_source"]["workday"] == 25
    assert manual["plan"]["target_counts_by_source"]["workday"] == 25
    assert manual["plan"]["workday_detail_concurrency"] == 4
    assert '          - "1"\n' in workflow_text
    assert '          - "25"\n' in workflow_text
    assert '          - "50"\n' not in workflow_text.split("      workday_detail_concurrency:", 1)[0]


def test_control_request_labels_preserve_existing_trigger_and_snapshot_guards():
    inventory = (ROOT / ".github/workflows/refresh-live-inventory.yml").read_text()
    delivery = (ROOT / ".github/workflows/client-delivery-control.yml").read_text()
    title = next(line for line in inventory.splitlines() if line.startswith("run-name:"))
    assert title.index("inputs.timer_backup") < title.index("inputs.control_request_id")
    assert "github.event_name == 'workflow_dispatch' && !inputs.timer_backup && inputs.control_request_id" in title
    assert "JobSift inventory control · {0}" in title
    assert title.endswith("|| 'Refresh Live Job Inventory' }}")
    assert '- cron: "19,49 * * * *"' in inventory
    assert "always() && needs.plan.result == 'success' && needs.plan.outputs.should_run == 'true'" in inventory
    assert "JOBSIFT_CONTROL_REQUEST_ID: ${{ needs.plan.outputs.mode == 'manual' && inputs.control_request_id || '' }}" in inventory
    assert "run-name: ${{ inputs.control_request_id && format('JobSift client control · {0}', inputs.control_request_id) || 'Client Delivery Control' }}" in delivery
    assert "JOBSIFT_CONTROL_REQUEST_ID: ${{ inputs.control_request_id }}" in delivery
    assert ("name: Emit authoritative operator state" + chr(10) + "        if: ${{ always() && steps.legacy_neon_admission.outcome == 'success' }}") in delivery
