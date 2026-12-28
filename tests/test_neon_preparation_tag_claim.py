"""Synthetic stage marker; the separate release claim is never accepted."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_neon_provider_backed_preparation_receipt import NOW, fixture

from job_scout import neon_preparation_tag_claim as gate
from job_scout.neon_project_meter import FreePlanObservation, ProjectTransferObservation
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _digest, _observation_digest
from job_scout.neon_provider_backed_preparation import ConsumedProviderPreparation


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "existing",
        "wrong_rule",
        "wrong_bypass",
        "lost_post",
        "wrong_ref",
        "changed_after",
        "no_owner",
        "wrong_pin",
        "over_cap",
        "token_revoke",
        "stale_witness",
    ],
)
def test_stage_only_claim_once(monkeypatch, case):
    scope, approval, _, _, _ = fixture("append_one")
    updated = (NOW - timedelta(minutes=5)).isoformat()
    captured = NOW - timedelta(minutes=6 if case == "stale_witness" else 1)
    pin = gate.PreparationMarkerPin(
        11,
        updated,
        12,
        updated,
        True,
        captured.isoformat(),
        gate._reviewed_rule(11, updated, True),
        gate._reviewed_rule(12, updated, False),
    )
    scope = replace(scope, deadline=NOW + timedelta(minutes=3))
    scope = replace(scope, marker_pin_sha256=_digest(asdict(pin)))
    env = {
        "JOBSIFT_NEON_PREP_MARKER_PIN_SHA256": scope.marker_pin_sha256
        if case != "wrong_pin"
        else "c" * 64
    }
    observed = ProjectTransferObservation(
        scope.org_id,
        scope.project_id,
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
        NOW,
        NOW,
        4_700_000_000,
        4_690_000_000 if case == "over_cap" else 4_500_000_000,
    )
    plan = FreePlanObservation(scope.org_id, NOW)
    calls = []
    created = False

    def token(*args):
        calls.append(("mint", ""))
        return "fixture-only"

    def rule(which):
        create = which == 11
        return {
            "id": which,
            "source_type": "Repository",
            "source": gate.REPOSITORY_NAME,
            "target": "tag",
            "enforcement": "active",
            "conditions": {"ref_name": {"include": [gate.STAGE_TAG], "exclude": []}},
            "updated_at": (NOW.isoformat() if case == "changed_after" and created else updated),
            "rules": [{"type": "creation"}]
            if create
            else [{"type": "deletion"}, {"type": "update"}],
            "bypass_actors": [
                {"actor_id": int(gate.APP_ID), "actor_type": "Integration", "bypass_mode": "always"}
            ]
            if create
            else [],
        }

    def marker():
        return {"ref": gate.STAGE_TAG, "object": {"type": "commit", "sha": gate._ROOT}}

    def api(client, token, method, path, **kwargs):
        nonlocal created
        assert token == "fixture-only"
        calls.append((method, path))
        if path == "/installation/token":
            assert method == "DELETE"
            if case == "token_revoke":
                raise ValueError
            return None
        if path == gate._REPO:
            return {
                "id": int(gate.REPOSITORY_ID),
                "full_name": gate.REPOSITORY_NAME,
                "private": False,
                "owner": {"id": gate.OWNER_ID},
            }
        if "/git/commits/" in path:
            return {"sha": gate._ROOT, "parents": []}
        if "/rulesets/" in path:
            data = rule(int(path.rsplit("/", 1)[-1]))
            if case == "wrong_rule":
                data["conditions"]["ref_name"]["include"] = [gate.PILOT_TAG]
            if case == "wrong_bypass":
                data["bypass_actors"] = []
                if data["id"] == 12:
                    data["bypass_actors"] = rule(11)["bypass_actors"]
            return data
        if "/git/matching-refs/" in path:
            return [marker()] if case == "existing" else []
        if path.endswith("/git/refs"):
            assert method == "POST" and kwargs["body"] == {"ref": gate.STAGE_TAG, "sha": gate._ROOT}
            created = True
            if case == "lost_post":
                raise ValueError
            if case == "wrong_ref":
                return {"ref": gate.PILOT_TAG, "object": {"type": "commit", "sha": gate._ROOT}}
            return marker()
        if "/git/ref/" in path:
            assert created
            return marker()
        pytest.fail("unexpected path")

    monkeypatch.setattr(gate, "_install_token", token)
    monkeypatch.setattr(gate, "_api", api)

    def deny(*args, **kwargs):
        pytest.fail("network forbidden")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    with httpx.Client(transport=httpx.HTTPTransport(retries=0), trust_env=False) as client:
        claim = gate.OneUsePreparationTagClaim(
            client=client,
            env=env,
            pin=pin,
            approval=approval,
            authorize=lambda a, b: case != "no_owner" and a == scope and b == approval,
            clock=lambda: NOW,
        )
        if case == "valid":
            out = claim(scope, observed, plan, NOW)
            assert out == ConsumedProviderPreparation(
                scope, _observation_digest(observed, plan), NOW, approval.reservation_id
            )
            assert created
        else:
            with pytest.raises(ProviderPilotHeld):
                claim(scope, observed, plan, NOW)
            if case in {
                "existing",
                "wrong_rule",
                "wrong_bypass",
                "no_owner",
                "wrong_pin",
                "over_cap",
            }:
                assert not created
        count = len(calls)
        with pytest.raises(ProviderPilotHeld):
            claim(scope, observed, plan, NOW)
        assert len(calls) == count
