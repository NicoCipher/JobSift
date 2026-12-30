"""No external calls, credentials or workflow runs."""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_neon_pilot_tag_claim import rule

from job_scout import neon_pilot_tag_claim as tags
from job_scout import neon_provider_backed_pilot as native
from job_scout import scheduled_delivery as schedule
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.neon_project_meter import FreePlanObservation, ProjectTransferObservation
from job_scout.neon_transfer_budget import _month

NOW = datetime(2027, 1, 2, 5, 19, tzinfo=UTC)
RUN = VerifiedRecurringRun(123, "a" * 40, NOW.replace(minute=0), "primary", NOW)


def signed_env(now=NOW, intent=None, **changes):
    if intent is None:
        intent = native.DirectNativePilotApproval(
            "c",
            "p",
            "d",
            "a" * 64,
            "sheet",
            1,
            "b" * 64,
            "plan",
            "rev",
            "c" * 64,
            "d" * 64,
            "fixture",
            now,
            now + timedelta(minutes=5),
        )
    fields = asdict(intent)
    del fields["issued_at"], fields["expires_at"]
    rules = [rule(1), rule(2)]
    for r in rules:
        r["conditions"]["ref_name"]["include"] = [schedule._PATTERN]
    policy = {
        "purpose": "jobsift-scheduled-native-v1",
        "workflow": schedule.WORKFLOW,
        "head": RUN.head,
        "valid_from": now.replace(minute=0, second=0, microsecond=0).isoformat(),
        "expires_at": (now + timedelta(days=20)).isoformat(),
        "exclusive_budget": True,
        "org_id": "fixture-org",
        "project_id": "withered-sound-28731894",
        "binding_sha256": "a" * 64,
        "upstream_ip_sha256": "b" * 64,
        "google_principal_sha256": "c" * 64,
        "other_outstanding_bytes": 100,
        "reconciled_before": now.replace(minute=0,second=0,microsecond=0).isoformat(),
        "reconciled_used_bytes": 42,
        "intent": fields,
        "rules": rules,
    }
    policy.update(changes)
    raw = json.dumps(policy)
    key = Ed25519PrivateKey.generate()
    return {
        schedule._KEY: key.public_key().public_bytes_raw().hex(),
        schedule._SIGNATURE: key.sign(raw.encode()).hex(),
        schedule._POLICY: raw,
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_RUN_ID": "123",
        "GITHUB_SHA": RUN.head,
        "JOBSIFT_DELIVERY_HEAD": RUN.head,
        "JOBSIFT_SCHEDULED_DELIVERY": "true",
        "JOBSIFT_NEON_TRANSFER_GUARD": "true",
        "JOBSIFT_DELIVERY_DB_HOST": "fixture.neon.tech",
        "JOBSIFT_DELIVERY_UPSTREAM_IP": "fixture",
        "JOBSIFT_DELIVERY_METER_KEY": "fixture",
    }


def meter(scope, now):
    return ProjectTransferObservation(
        scope.org_id, scope.project_id, *_month(now), now, now, 4_000_000_000, 42
    )


def test_policy_cannot_be_retargeted_or_reused_as_pilot():
    env = signed_env()
    scope, _, _ = schedule._project(env, RUN, NOW)
    with pytest.raises(native.ProviderPilotHeld):
        native.release_provider_backed_pilot(scope=scope)
    env[schedule._POLICY] += " "
    with pytest.raises(InvalidSignature):
        schedule._project(env, RUN, NOW)
    for policy in (
        {"exclusive_budget": False},
        {"valid_from": (NOW - timedelta(hours=1)).isoformat()},
        {"head": "b" * 40},
        {"expires_at": NOW.isoformat()},
        {"other_outstanding_bytes": -1},
    ):
        with pytest.raises(native.ProviderPilotHeld):
            schedule._project(signed_env(**policy), RUN, NOW)
    with pytest.raises(native.ProviderPilotHeld):
        schedule._project(signed_env(), replace(RUN, mode="manual"), NOW)


def test_ceiling_and_reserve_including_unreported_charges():
    scope, _, _ = schedule._project(signed_env(), RUN, NOW)
    # One new reservation, 50MB margin and 100 outstanding bytes.
    limit = 4_000_000_000 - 1_000_000 - 50_000_000 - 100
    observation = replace(meter(scope, NOW), used_bytes=limit)
    assert native._observation_valid(scope, observation, NOW)
    for delta in (
        {"used_bytes": limit + 1},
        {"used_bytes": True},
        {"provider_cap_bytes": 4_700_000_000},
        {"metadata_updated_at": NOW - timedelta(minutes=31)},
        {"project_id": "other"},
        {"captured_at": NOW - timedelta(seconds=61)},
        {"period_start": NOW},
    ):
        assert not native._observation_valid(scope, replace(observation, **delta), NOW)


@pytest.mark.parametrize("over", [False, True])
def test_same_policy_two_triggers_only_one_claim(monkeypatch, over):
    # First claim fits. Second hour crosses the ceiling by one byte if over.
    env = signed_env(reconciled_used_bytes=4_000_000_000 - 50_000_000 - 100 - 2_000_000 + int(over))
    created = []
    monkeypatch.setattr(tags, "_install_token", lambda *_: "fixture")

    def api(client, token, method, path, **kwargs):
        if path == tags._REPO:
            return {
                "id": int(tags.REPOSITORY_ID),
                "full_name": tags.REPOSITORY_NAME,
                "private": False,
                "owner": {"id": tags.OWNER_ID},
            }
        if "/git/commits/" in path:
            return {"sha": tags._ROOT, "parents": []}
        if "/rulesets/" in path:
            return json.loads(env[schedule._POLICY])["rules"][int(path[-1]) - 1]
        if "/git/matching-refs/" in path:
            return created.copy()
        if method == "POST":
            created.append(
                {"ref": kwargs["body"]["ref"], "object": {"type": "commit", "sha": tags._ROOT}}
            )
            return created[-1]
        if "/git/ref/" in path:
            return created[-1]
        assert method == "DELETE"

    monkeypatch.setattr(tags, "_api", api)

    def consume(now, run_id):
        run = replace(RUN, run_id=run_id, verified_at=now, original_hour=now.replace(minute=0))
        scope, intent, rules = schedule._project(env, run, now)
        with schedule._client() as client:
            claim = schedule._HourClaim(
                client=client,
                env=env,
                rules=rules,
                approval=intent,
                authorize=lambda s, a: s == scope and a == intent,
                clock=lambda: now,
            )
            return claim(scope, meter(scope, now), FreePlanObservation(scope.org_id, now), now)

    assert consume(NOW, 123).scope.run_id == "123"
    with pytest.raises(native.HourAlreadyClaimed):
        consume(NOW + timedelta(minutes=30), 124)
    if over:
        with pytest.raises(native.ProviderPilotHeld):
            consume(NOW + timedelta(hours=1), 125)
        assert len(created) == 1
    else:
        assert consume(NOW + timedelta(hours=1), 125).scope.run_id == "125"
        assert len(created) == 2


@pytest.mark.parametrize("headers", [{"Content-Range": "items 0-2/4"}, {"Link": "<next>"}, {}])
def test_complete_claim_list_rejects_partial_response(headers):
    def respond(request):
        return httpx.Response(200, json=[], headers=headers)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        def read():
            return tags._api(client, "fixture", "GET", "/fixture", array=True, require_complete=True)
        if headers:
            from job_scout.index_journal_genesis import GenesisHeld

            with pytest.raises(GenesisHeld):
                read()
        else:
            assert read() == []


def test_off_or_manual_stops_before_io(monkeypatch):
    monkeypatch.setattr(schedule, "_client", lambda: pytest.fail("unexpected I/O"))
    for key in (
        "JOBSIFT_SCHEDULED_DELIVERY",
        "GITHUB_EVENT_NAME",
        "JOBSIFT_NEON_TRANSFER_GUARD",
        "JOBSIFT_DELIVERY_HEAD",
        schedule._SIGNATURE,
    ):
        with pytest.raises(native.ProviderPilotHeld):
            schedule.run_scheduled(signed_env() | {key: ""})


def test_one_mutually_exclusive_schedule():
    workflow = Path(".github/workflows/refresh-live-inventory.yml").read_text()
    source, delivery = workflow.split("  standing_source:\n")[1].split("  scheduled-delivery:\n")
    assert "vars.JOBSIFT_SCHEDULED_DELIVERY != 'true'" in source
    assert "vars.JOBSIFT_SCHEDULED_DELIVERY == 'true'" in delivery
    assert "github.event_name == 'schedule'" in delivery and "github.run_attempt == 1" in delivery
    assert "group: jobsift-client-delivery-mutation" in delivery
    assert "inputs." not in delivery and "JOBSIFT_NEON_PILOT" not in delivery


def test_actual_claims_reconcile_once_and_exclude_skipped_hours():
    scope, _, _ = schedule._project(signed_env(), RUN, NOW)
    limit = 4_000_000_000 - 50_000_000 - scope.other_outstanding_bytes - scope.max_bytes
    scope = replace(scope, reconciled_before=RUN.original_hour - timedelta(hours=4),
                    reconciled_used_bytes=limit - 2_000_000)

    def marker(hour):
        return {"ref": f"refs/tags/jobsift-neon-hour-20270102T{hour:02d}Z",
                "object": {"type": "commit", "sha": tags._ROOT}}

    records = [marker(0), marker(1), marker(4)]
    reserved = tags._reserved_since_checkpoint(scope, records)
    assert reserved == 2_000_000
    for growth in (0, 500_000, 2_000_000, 2_000_001):
        obs = replace(meter(scope, NOW), used_bytes=scope.reconciled_used_bytes + growth)
        assert native._observation_valid(scope, obs, NOW, prior_reservations=reserved) == (growth <= reserved)
    assert not native._observation_valid(scope, meter(scope, NOW), NOW,
                                         prior_reservations=reserved+1)
    for bad in (records + [marker(4)], [marker(6)], None):
        with pytest.raises(native.ProviderPilotHeld):
            tags._reserved_since_checkpoint(scope, bad)
