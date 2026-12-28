"""Distinct stage owner gate, synthetic only."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import timedelta

import httpx
import pytest
from test_neon_provider_backed_preparation_receipt import NOW, fixture

from job_scout import neon_preparation_owner_gate as gate
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _digest

OWNER = {"id": gate.OWNER_ID, "login": "NicoCipher"}
REPO = {"id": gate._REPO_ID, "full_name": gate._REPO, "owner": OWNER}


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "release_environment",
        "wrong_head",
        "wrong_actor",
        "no_approval",
        "admin_bypass",
        "missing_witness",
        "changed_environment",
        "wrong_branch",
        "wrong_workflow",
        "wrong_scope",
        "stale_witness",
    ],
)
def test_stage_run_independent_owner_approval(monkeypatch, case):
    scope, approval, _, _, _ = fixture("append_one")
    pin = gate.PreparationHostPin(
        1111,
        5555,
        (NOW - timedelta(minutes=5)).isoformat(),
        case != "missing_witness",
        True,
        (NOW - timedelta(minutes=1)).isoformat(),
        "",
    )
    if case == "release_environment":
        pin = replace(pin, environment_id=32329363592)
    if case == "stale_witness":
        pin = replace(pin, captured_at=(NOW - timedelta(minutes=6)).isoformat())
    pin = replace(pin, reviewed_configuration_sha256=gate._reviewed_configuration(pin))
    scope = replace(scope, deadline=NOW + timedelta(minutes=3))
    scope = replace(scope, host_pin_sha256=_digest(asdict(pin)))
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": gate._REPO,
        "GITHUB_REPOSITORY_ID": str(gate._REPO_ID),
        "GITHUB_REPOSITORY_OWNER_ID": str(gate.OWNER_ID),
        "GITHUB_ACTOR_ID": str(gate.OWNER_ID),
        "GITHUB_ACTOR": "NicoCipher",
        "GITHUB_TRIGGERING_ACTOR": "NicoCipher",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": scope.stage_run_id,
        "GITHUB_SHA": scope.stage_head_sha,
        "GITHUB_WORKFLOW_SHA": scope.stage_head_sha,
        "GITHUB_WORKFLOW_REF": f"{gate._REPO}/{gate._WORKFLOW}@refs/heads/main",
        "JOBSIFT_NEON_PREP_HOST_PIN_SHA256": scope.host_pin_sha256,
        "JOBSIFT_NEON_PREP_SCOPE_SHA256": _digest(asdict(scope)),
        "JOBSIFT_NEON_PREP_APPROVAL_SHA256": scope.approval_sha256,
        "GITHUB_TOKEN": "fixture",
    }
    if case == "wrong_scope":
        env["JOBSIFT_NEON_PREP_SCOPE_SHA256"] = "a" * 64
    record = {
        "id": int(scope.stage_run_id),
        "workflow_id": pin.workflow_id,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": scope.stage_head_sha,
        "path": gate._WORKFLOW,
        "status": "in_progress",
        "conclusion": None,
        "repository": REPO,
        "head_repository": REPO,
        "actor": OWNER,
        "triggering_actor": OWNER,
    }
    target = {
        "id": pin.environment_id,
        "name": gate._ENVIRONMENT,
        "updated_at": pin.environment_updated_at,
    }
    settings = {
        **target,
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        "protection_rules": [
            {"type": "branch_policy"},
            {
                "type": "required_reviewers",
                "prevent_self_review": False,
                "reviewers": [{"type": "User", "reviewer": OWNER}],
            },
        ],
    }
    if case == "admin_bypass":
        settings["can_admins_bypass"] = True
    if case == "changed_environment":
        settings["updated_at"] = NOW.isoformat()
    if case == "wrong_actor":
        record["triggering_actor"] = {"id": 1, "login": "other"}
    if case == "wrong_workflow":
        record["path"] = ".github/workflows/neon-provider-backed-pilot.yml"
    data = {
        f"/actions/runs/{scope.stage_run_id}": record,
        "/git/ref/heads/main": {
            "ref": "refs/heads/main",
            "object": {
                "type": "commit",
                "sha": "f" * 40 if case == "wrong_head" else scope.stage_head_sha,
            },
        },
        "/environments/" + gate._ENVIRONMENT: settings,
        "/environments/" + gate._ENVIRONMENT + "/deployment-branch-policies": {
            "total_count": 1,
            "branch_policies": [
                {"type": "branch", "name": "other" if case == "wrong_branch" else "main"}
            ],
        },
        f"/actions/runs/{scope.stage_run_id}/approvals": []
        if case == "no_approval"
        else [{"state": "approved", "user": OWNER, "environments": [target]}],
    }
    calls = []

    def api(client, token, method, path, **kwargs):
        assert token == "fixture" and method == "GET" and kwargs["require_uncached"] is True
        calls.append(path)
        return data[path.removeprefix(gate._PREFIX)]

    monkeypatch.setattr(gate, "_api", api)

    def deny(*args, **kwargs):
        pytest.fail("network forbidden")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    now = [NOW]
    with httpx.Client(transport=httpx.HTTPTransport(retries=0), trust_env=False) as client:
        if case == "valid":
            authorize = gate.verify_preparation_owner_run(
                client, env, scope=scope, approval=approval, host=pin, clock=lambda: now[0]
            )
            assert authorize(scope, approval)
            assert not authorize(scope, replace(approval, sheet_id=2))
            assert not authorize(replace(scope, stage_head_sha="f" * 40), approval)
            now[0] = scope.deadline
            assert not authorize(scope, approval)
            assert len(calls) == 5
        else:
            with pytest.raises(ProviderPilotHeld):
                gate.verify_preparation_owner_run(
                    client, env, scope=scope, approval=approval, host=pin, clock=lambda: now[0]
                )
            if case in {"release_environment", "missing_witness", "wrong_scope", "stale_witness"}:
                assert not calls
