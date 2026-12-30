"""Hosted opt-in is private and fail-closed; no real dispatch."""
import base64
import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from textwrap import dedent
from uuid import uuid4

import pytest

from job_scout import scoped_publication_workflow as workflow

WORKFLOW = Path(".github/workflows/live-source-discovery.yml")


def test_scope_dispatch_default_off_and_no_public_policy_input():
    text = WORKFLOW.read_text()
    assert (
        "      publication_preparation_v1:\n"
        '        description: "Explicitly authorized private single-use publication preparation"\n'
        "        required: false\n"
        "        type: boolean\n"
        "        default: false\n"
    ) in text
    ordinary, scoped = text.split("- name: Prepare explicitly authorized publication", 1)
    assert ("if: ${{ !(github.event_name == 'workflow_dispatch' && inputs.publication_preparation_v1 == true) "
            "&& !(github.event_name == 'schedule' && vars.JOBSIFT_SCHEDULED_PUBLICATION_ENABLED == 'true') }}") in ordinary
    assert ("if: ${{ github.event_name == 'workflow_dispatch' && inputs.publication_preparation_v1 == true "
            "&& github.ref == 'refs/heads/main' && github.run_attempt == '1' && inputs.reviewed_greenhouse_v1 != true }}") in scoped
    for secret in ("JOBSIFT_PUBLICATION_POLICY_B64", "JOBSIFT_PUBLICATION_POLICY_SHA256"):
        assert secret not in ordinary
        assert f"${{{{ secrets.{secret} }}}}" in scoped
    assert "run: python -m job_scout.scoped_publication_workflow" in scoped
    assert '    - cron: "43 0,8,16 * * *"' in text
    assert "  group: jobsift-live-source-discovery\n  cancel-in-progress: false" in text
    assert "path: source-discovery-result/" in text


@pytest.fixture()
def hosted_env(monkeypatch, tmp_path):
    encoded_key = base64.urlsafe_b64encode(b"x" * 32).decode().rstrip("=")
    raw = json.dumps({"client_id": "PRIVATE-FIXTURE", "profile_id": "PRIVATE-PROFILE"}).encode()
    for key, value in {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "JOBSIFT_PUBLICATION_REQUESTED": "true",
        "JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED": "false",
        "JOBSIFT_HEADCOUNTLABS_ENABLED": "true",
        "HEADCOUNTLABS_API_KEY": "fixture-key",
        "JOBSIFT_PROVISIONING_KEY": encoded_key,
        "JOBSIFT_PERSISTENCE_BACKEND": "postgres",
        "NEON_DATABASE_URL": "postgresql://fixture.invalid/never",
        "JOBSIFT_DATABASE": str(tmp_path / "never.sqlite"),
        "RUNNER_TEMP": str(tmp_path),
        "JOBSIFT_PUBLICATION_POLICY_B64": base64.b64encode(raw).decode(),
        "JOBSIFT_PUBLICATION_POLICY_SHA256": hashlib.sha256(raw).hexdigest(),
    }.items():
        monkeypatch.setenv(key, value)
    return raw


@pytest.mark.parametrize(("key", "value"), [
    ("GITHUB_EVENT_NAME", "schedule"), ("GITHUB_REF", "refs/heads/not-main"),
    ("GITHUB_RUN_ATTEMPT", "2"), ("JOBSIFT_PUBLICATION_REQUESTED", "false"),
    ("JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED", "true"),
    ("JOBSIFT_HEADCOUNTLABS_ENABLED", "false"), ("HEADCOUNTLABS_API_KEY", ""),
    ("JOBSIFT_PROVISIONING_KEY", ""), ("JOBSIFT_PERSISTENCE_BACKEND", "sqlite"),
    ("NEON_DATABASE_URL", ""), ("RUNNER_TEMP", ""),
    ("JOBSIFT_PUBLICATION_POLICY_B64", ""), ("JOBSIFT_PUBLICATION_POLICY_B64", "invalid!!"),
    ("JOBSIFT_PUBLICATION_POLICY_SHA256", "0" * 64),
    ("JOBSIFT_PUBLICATION_POLICY_SHA256", ""),
    # Even matching digest alone cannot authorize a malformed policy.
    ("GITHUB_EVENT_NAME", "workflow_dispatch"),
])
def test_denied_before_cli_and_redacted(monkeypatch, tmp_path, hosted_env, key, value, capsys):
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(workflow.source_discovery, "main", lambda: pytest.fail("CLI must not be invoked"))
    with pytest.raises(SystemExit, match="rejected or failed; no fallback run") as error:
        workflow.main()
    assert "PRIVATE" not in str(error.value)
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    assert not list(tmp_path.glob("jobsift-publication-*"))


@pytest.mark.parametrize(("event", "ref", "attempt", "conflict", "enabled", "code"), [
    ("workflow_dispatch", "refs/heads/main", "1", "false", "true", 0),
    ("schedule", "refs/heads/main", "1", "false", "true", 2),
    ("workflow_dispatch", "refs/heads/feature", "1", "false", "true", 2),
    ("workflow_dispatch", "refs/heads/main", "2", "false", "true", 2),
    ("workflow_dispatch", "refs/heads/main", "1", "true", "true", 2),
    ("workflow_dispatch", "refs/heads/main", "1", "false", "false", 2),
])
def test_secret_free_workflow_authorization_step(event, ref, attempt, conflict, enabled, code):
    step = WORKFLOW.read_text().split("- name: Authorize private publication mode", 1)[1]
    step = step.split("- name: Prepare explicitly authorized publication", 1)[0]
    assert "secrets." not in step
    script = dedent(step.split("run: |", 1)[1])
    result = subprocess.run(["bash", "-e", "-c", script], env={
        **os.environ, "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref,
        "GITHUB_RUN_ATTEMPT": attempt, "JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED": conflict,
        "JOBSIFT_HEADCOUNTLABS_ENABLED": enabled,
    }, capture_output=True, check=False)
    assert result.returncode == code


def test_expired_valid_policy_denied_before_cli(monkeypatch, tmp_path, hosted_env):
    policy = {
        "version": "publication-preparation-v1", "grant_id": str(uuid4()),
        "client_id": "PRIVATE-FIXTURE", "profile_id": "PRIVATE-PROFILE",
        "destination_id": "PRIVATE-DESTINATION", "brief_sha256": "a"*64,
        "destination_sha256": "b"*64, "provider_boards": [["teamtailor", ["private-board"]]],
        "expires_at": (datetime.now(UTC)-timedelta(minutes=1)).isoformat(), "max_requests": 15,
    }
    raw = json.dumps(policy).encode()
    monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_B64", base64.b64encode(raw).decode())
    monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_SHA256", hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(workflow.source_discovery, "main", lambda: pytest.fail("CLI must not be invoked"))
    with pytest.raises(SystemExit, match="rejected or failed; no fallback run"):
        workflow.main()
    assert not list(tmp_path.glob("jobsift-publication-*"))


@pytest.fixture()
def recurring_policy():
    return {
        "version": "publication-preparation-recurring-v1",
        "client_id": "PRIVATE-FIXTURE", "profile_id": "PRIVATE-PROFILE",
        "destination_id": "PRIVATE-DESTINATION", "brief_sha256": "a" * 64,
        "destination_sha256": "b" * 64, "provider_boards": [["teamtailor", ["private-board"]]],
        "valid_from": "2026-12-24T00:00:00+00:00", "valid_until": "2026-12-25T00:00:00+00:00",
        "max_requests": 15,
    }


def test_recurring_scope_is_stable_per_existing_slot_and_not_per_policy(recurring_policy):
    from job_scout.publication_grant_policy import scheduled_slot_policy

    now = datetime(2026, 12, 24, 8, 50, tzinfo=UTC)
    def policy(p, t):
        return json.loads(scheduled_slot_policy(json.dumps(p).encode(), now=t))
    first = policy(recurring_policy, now)
    second = policy({**recurring_policy, "profile_id": "OTHER", "max_requests": 2}, now+timedelta(minutes=40))
    third = policy(recurring_policy, now+timedelta(hours=8))
    assert first["grant_id"] == second["grant_id"] != third["grant_id"]
    assert first["expires_at"] == "2026-12-24T10:43:00+00:00"
    assert first["max_requests"] == 15
    assert third["expires_at"] == "2026-12-24T18:43:00+00:00"


@pytest.mark.parametrize("now", [
    datetime(2026,12,23,16,50,tzinfo=UTC), datetime(2026,12,24,8,42,tzinfo=UTC),
    datetime(2026,12,24,10,43,tzinfo=UTC), datetime(2026,12,24,12,0,tzinfo=UTC),
    datetime(2026,12,25,0,50,tzinfo=UTC),
])
def test_recurring_policy_holds_outside_authority_or_existing_slot(recurring_policy, now):
    from job_scout.publication_grant_policy import scheduled_slot_policy

    with pytest.raises(ValueError):
        scheduled_slot_policy(json.dumps(recurring_policy).encode(), now=now)


@pytest.mark.parametrize("attempt", ["2", "3"])
def test_scheduled_retry_rejected_before_cli(monkeypatch, hosted_env, recurring_policy, attempt):
    raw = json.dumps(recurring_policy).encode()
    for key, val in {
        "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ATTEMPT": attempt,
        "JOBSIFT_SCHEDULED_PUBLICATION_ENABLED": "true", "JOBSIFT_PUBLICATION_REQUESTED": "false",
        "JOBSIFT_DISCOVERY_CRON": "43 0,8,16 * * *",
        "JOBSIFT_PUBLICATION_POLICY_B64": base64.b64encode(raw).decode(),
        "JOBSIFT_PUBLICATION_POLICY_SHA256": hashlib.sha256(raw).hexdigest(),
    }.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr(workflow.source_discovery, "main", lambda: pytest.fail("CLI must not run"))
    with pytest.raises(SystemExit, match="rejected or failed"):
        workflow.main()


def test_opted_in_schedule_uses_same_private_cli_and_existing_one_use_validator(
    monkeypatch, tmp_path, hosted_env, recurring_policy,
):
    raw = json.dumps(recurring_policy).encode()
    now = datetime(2026,12,24,8,50,tzinfo=UTC)
    for key, val in {
        "GITHUB_EVENT_NAME": "schedule", "JOBSIFT_SCHEDULED_PUBLICATION_ENABLED": "true",
        "JOBSIFT_PUBLICATION_REQUESTED": "false", "JOBSIFT_DISCOVERY_CRON": "43 0,8,16 * * *",
        "JOBSIFT_PUBLICATION_POLICY_B64": base64.b64encode(raw).decode(),
        "JOBSIFT_PUBLICATION_POLICY_SHA256": hashlib.sha256(raw).hexdigest(),
    }.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr(workflow.source_discovery, "utc_now", lambda: now)
    seen = []
    def cli():
        argv = workflow.sys.argv
        path = Path(argv[argv.index("--publication-preparation-policy") + 1])
        digest = argv[argv.index("--publication-preparation-sha256") + 1]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        assert (path.stat().st_mode & 0o777) == 0o600
        policy = json.loads(path.read_text())
        assert policy["version"] == "publication-preparation-v1"
        assert policy["expires_at"] == "2026-12-24T10:43:00+00:00"
        seen.append(policy["grant_id"])
    monkeypatch.setattr(workflow.source_discovery, "main", cli)
    workflow.main()
    assert len(seen) == 1
    assert not list(tmp_path.glob("jobsift-publication-*"))


def test_scheduled_mode_reuses_exact_cron_and_private_authority_only():
    text = WORKFLOW.read_text()
    assert text.count('    - cron: "43 0,8,16 * * *"') == 1
    assert "vars.JOBSIFT_SCHEDULED_PUBLICATION_ENABLED == 'true'" in text
    ordinary, rest = text.split("- name: Authorize scheduled private publication mode", 1)
    guard, step = rest.split("- name: Prepare scheduled authorized publication", 1)
    assert "JOBSIFT_SCHEDULED_PUBLICATION_POLICY_B64" not in ordinary + guard
    assert "secrets." not in guard
    assert "github.event_name == 'schedule'" in step
    assert "github.run_attempt == '1'" in step
    assert "${{ secrets.JOBSIFT_SCHEDULED_PUBLICATION_POLICY_B64 }}" in step
    assert "${{ secrets.JOBSIFT_SCHEDULED_PUBLICATION_POLICY_SHA256 }}" in step
    assert "run: python -m job_scout.scoped_publication_workflow" in step
    assert "group: jobsift-live-source-discovery" in text


def _paired_policy(legacy):
    common={key:legacy[key] for key in ("valid_from","valid_until","max_requests")}
    us={key:value for key,value in legacy.items() if key not in common and key!="version"}
    eu={**us,"client_id":"PRIVATE-EU-CLIENT","profile_id":"PRIVATE-EU-PROFILE",
        "destination_id":"PRIVATE-EU-DEST","brief_sha256":"c"*64,"destination_sha256":"d"*64}
    return {"version":"publication-preparation-recurring-v2",**common,
            "scopes":[{**us,"region":"us"},{**eu,"region":"eu"}]}


def test_paired_recurring_policy_alternates_registered_scope_without_extra_slot(recurring_policy,tmp_path):
    from job_scout.publication_grant_policy import load_publication_grant, scheduled_slot_policy

    paired=_paired_policy(recurring_policy)
    now=datetime(2026,12,24,0,50,tzinfo=UTC)
    legacy_id=json.loads(scheduled_slot_policy(json.dumps(recurring_policy).encode(),now=now))["grant_id"]
    selections=[]
    for index in range(3):
        at=now+timedelta(hours=8*index)
        raw=scheduled_slot_policy(json.dumps(paired).encode(),now=at)
        policy=json.loads(raw)
        path=tmp_path/"policy.json"; path.write_bytes(raw)
        grant=load_publication_grant(path,hashlib.sha256(raw).hexdigest(),database=tmp_path/"fixture.sqlite",
            output=tmp_path/"report.json",client_id=policy["client_id"],profile_id=policy["profile_id"],now=at)
        assert grant.rotation_stride==2 and grant.max_requests==15
        assert grant.expected_region==policy["expected_region"]
        assert json.loads(scheduled_slot_policy(json.dumps({**paired,"scopes":list(reversed(paired["scopes"]))}).encode(),now=at))["grant_id"]==grant.reservation_id
        selections.append((grant.expected_region,grant.profile_id,grant.reservation_id))
    assert selections[0][2]==legacy_id
    assert selections[0][:2]==selections[2][:2] and selections[0][0]!=selections[1][0]
    assert len({item[2] for item in selections})==3


@pytest.mark.parametrize("change",["same_region","same_client","same_profile","same_destination","extra_budget","bad_digest"])
def test_paired_recurring_policy_rejects_ambiguous_or_malformed_peer(recurring_policy,change):
    from job_scout.publication_grant_policy import scheduled_slot_policy
    paired=_paired_policy(recurring_policy)
    left,right=paired["scopes"]
    if change=="same_region":right["region"]=left["region"]
    if change=="same_client":right["client_id"]=left["client_id"]
    if change=="same_profile":right["profile_id"]=left["profile_id"]
    if change=="same_destination":right["destination_id"]=left["destination_id"]
    if change=="extra_budget":right["max_requests"]=15
    if change=="bad_digest":right["brief_sha256"]="invalid"
    with pytest.raises(ValueError):
        scheduled_slot_policy(json.dumps(paired).encode(),now=datetime(2026,12,24,0,50,tzinfo=UTC))
