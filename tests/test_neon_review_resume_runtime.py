"""Exact resume-only owner scope, marker and encrypted active digest, offline."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest

from job_scout import neon_preparation_owner_gate as common
from job_scout import neon_preparation_tag_claim as markers
from job_scout import neon_review_resume_runtime as resume
from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.managed_review_resume import (
    ActivateVerifiedAutomaticApproval,
    ResumeReviewApproval,
    ResumeReviewReceipt,
)
from job_scout.neon_project_meter import FreePlanObservation, ProjectTransferObservation
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _digest
from job_scout.private_link_report import generate_recipient_key, recipient_public_key

NOW = datetime(2026, 12, 28, 10, tzinfo=UTC)


def fixture():
    key = generate_recipient_key()
    recipient = recipient_public_key(key)
    approval = ResumeReviewApproval(
        action="resume_review_one",
        stage_run_id="333",
        stage_head_sha="a" * 40,
        attempt=1,
        grant_id=str(uuid4()),
        reservation_id=str(uuid4()),
        expires_at=NOW + timedelta(minutes=4),
        client_id="fixture-client",
        profile_id=delivery_profile_control_id("fixture-client", "fixture-dest"),
        destination_id="fixture-dest",
        destination_sha256="b" * 64,
        spreadsheet_id="fixture-sheet",
        sheet_id=1,
        sourcing_plan_id="fixture-plan",
        managed_revision=1,
        managed_brief_sha256="c" * 64,
        stable_brief_sha256="d" * 64,
        paused_control_sha256="e" * 64,
    )
    updated = (NOW - timedelta(minutes=2)).isoformat()
    host = common.PreparationHostPin(123, 456, updated, True, True, NOW.isoformat(), "")
    host = replace(host, reviewed_configuration_sha256=common._reviewed_configuration(host))
    marker = resume.ResumeMarkerPin(
        11,
        updated,
        12,
        updated,
        True,
        NOW.isoformat(),
        markers._reviewed_rule(11, updated, True, tag=markers.RESUME_TAG),
        markers._reviewed_rule(12, updated, False, tag=markers.RESUME_TAG),
    )
    scope = resume.ReviewResumeProviderScope(
        "fixture-org",
        "withered-sound-28731894",
        approval.stage_run_id,
        approval.stage_head_sha,
        _digest(asdict(approval)),
        _digest(asdict(host)),
        _digest(asdict(marker)),
        sha256(recipient.encode()).hexdigest(),
        "f" * 64,
        "1" * 64,
        NOW,
        NOW + timedelta(minutes=3),
        1_000_000,
    )
    return scope, approval, host, marker, key, recipient


def activation_fixture(automatic):
    old,approval,host,pin,key,recipient=fixture()
    if not automatic:
        return old,approval,host,pin,key,recipient
    raw=asdict(approval)
    raw["action"]="activate_verified_automatic_one"
    approval=ActivateVerifiedAutomaticApproval(**raw)
    tag=markers.AUTOMATIC_ACTIVATION_TAG
    pin=replace(pin,creation_review_sha256=markers._reviewed_rule(pin.creation_rule_id,pin.creation_updated_at,True,tag=tag),
        immutable_review_sha256=markers._reviewed_rule(pin.immutable_rule_id,pin.immutable_updated_at,False,tag=tag))
    raw=asdict(old)
    raw.pop("upstream_ip_sha256");raw.pop("binding_sha256")
    binding="f"*64
    raw.update(action=approval.action,binding_identity_sha256=binding,
        resolution_policy_sha256=resume._automatic_resolution_policy_sha256(binding),
        approval_sha256=_digest(asdict(approval)),marker_pin_sha256=_digest(asdict(pin)),
        resource_observed_at=NOW,resource_metadata_updated_at=NOW,resource_used_bytes=4_000_000_000,outstanding_reserved_bytes=0,
        resource_reconciliation_sha256="3"*64,outstanding_reconciled=True,sole_project_consumer_confirmed=True,
        resource_telemetry_confirmed=True,resource_account_scope_confirmed=True)
    return resume.AutomaticActivationProviderScope(**raw),approval,host,pin,key,recipient


def test_distinct_automatic_receipt_cannot_be_opened_as_review():
    scope,approval,_,_,key,recipient=activation_fixture(True)
    assert resume._automatic_approval_valid(scope,approval,NOW)
    assert not resume._approval_valid(scope,approval,NOW)
    for bad in (replace(scope,outstanding_reconciled=False),replace(scope,sole_project_consumer_confirmed=False),
            replace(scope,resource_observed_at=NOW-timedelta(minutes=6)),
            replace(scope,outstanding_reserved_bytes=800_000_000)):
        assert not resume._automatic_approval_valid(bad,approval,NOW)
    old,old_approval,*_=fixture()
    assert not resume._automatic_approval_valid(old,old_approval,NOW)
    receipt=ResumeReviewReceipt(scope.approval_sha256,approval.grant_id,approval.paused_control_sha256,
        "2"*64,NOW+timedelta(seconds=2))
    sealed=resume.seal_automatic_activation_receipt(scope,approval,receipt,recipient,NOW+timedelta(seconds=3))
    assert resume.open_automatic_activation_receipt(scope,approval,key,sealed,NOW+timedelta(minutes=1))==receipt
    with pytest.raises(ProviderPilotHeld):
        resume.open_resume_receipt(scope,approval,key,sealed,NOW+timedelta(minutes=1))
    with pytest.raises(ProviderPilotHeld):
        resume.seal_automatic_activation_receipt(scope,approval,replace(receipt,prior_control_sha256="a"*64),
            recipient,NOW+timedelta(seconds=3))


def test_review_host_never_accepts_automatic_intent():
    from job_scout.managed_review_resume import ActivateVerifiedAutomaticApproval, _valid

    scope, approval, *_ = fixture()
    assert resume._approval_valid(scope, approval, NOW)
    fields = asdict(approval)
    fields["action"] = "activate_verified_automatic_one"
    automatic = ActivateVerifiedAutomaticApproval(**fields)
    assert _valid(automatic, NOW)
    exact_wrong_mode = replace(scope, approval_sha256=_digest(asdict(automatic)))
    assert not resume._approval_valid(exact_wrong_mode, automatic, NOW)


def test_encrypted_active_control_is_not_a_release_or_preparation_scope():
    scope, approval, _, _, key, recipient = fixture()
    receipt = ResumeReviewReceipt(
        scope.approval_sha256,
        approval.grant_id,
        approval.paused_control_sha256,
        "2" * 64,
        NOW + timedelta(seconds=2),
    )
    sealed = resume.seal_resume_receipt(
        scope, approval, receipt, recipient, NOW + timedelta(seconds=3)
    )
    assert receipt.active_control_sha256.encode() not in sealed
    assert b"fixture-sheet" not in sealed
    assert (
        resume.open_resume_receipt(scope, approval, key, sealed, NOW + timedelta(minutes=4))
        == receipt
    )
    for wrong_scope, wrong_key, wrong_cipher in (
        (replace(scope, stage_head_sha="f" * 40), key, sealed),
        (scope, generate_recipient_key(), sealed),
        (scope, key, sealed[:-4] + b"xxx}"),
    ):
        with pytest.raises(ProviderPilotHeld):
            resume.open_resume_receipt(wrong_scope, approval, wrong_key, wrong_cipher, NOW)
    with pytest.raises(ProviderPilotHeld):
        resume.seal_resume_receipt(
            scope,
            approval,
            replace(receipt, active_control_sha256=receipt.prior_control_sha256),
            recipient,
            NOW + timedelta(seconds=3),
        )


@pytest.mark.parametrize("automatic",[False,True])
@pytest.mark.parametrize("wrong", ["none", "stage_workflow", "no_approval", "wrong_scope"])
def test_distinct_resume_owner_workflow(monkeypatch, wrong, automatic):
    scope,approval,host,_,_,_=activation_fixture(automatic)
    prefix=resume.AUTOMATIC_PREFIX if automatic else resume.PREFIX
    verify=resume.verify_automatic_owner_run if automatic else resume.verify_resume_owner_run
    owner = {"id": common.OWNER_ID, "login": "NicoCipher"}
    repo = {"id": common._REPO_ID, "full_name": common._REPO, "owner": owner}
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": common._REPO,
        "GITHUB_REPOSITORY_ID": str(common._REPO_ID),
        "GITHUB_REPOSITORY_OWNER_ID": str(common.OWNER_ID),
        "GITHUB_ACTOR_ID": str(common.OWNER_ID),
        "GITHUB_ACTOR": "NicoCipher",
        "GITHUB_TRIGGERING_ACTOR": "NicoCipher",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": scope.stage_run_id,
        "GITHUB_SHA": scope.stage_head_sha,
        "GITHUB_WORKFLOW_SHA": scope.stage_head_sha,
        "GITHUB_WORKFLOW_REF": f"{common._REPO}/{resume.WORKFLOW}@refs/heads/main",
        prefix+"_HOST_PIN_SHA256": scope.host_pin_sha256,
        prefix+"_SCOPE_SHA256": _digest(asdict(scope)),
        prefix+"_APPROVAL_SHA256": scope.approval_sha256,
        "GITHUB_TOKEN": "fixture",
        prefix+"_ENABLED":"true",
    }
    if wrong == "wrong_scope":
        env[prefix+"_SCOPE_SHA256"] = "f" * 64
    target = {
        "id": host.environment_id,
        "name": common._ENVIRONMENT,
        "updated_at": host.environment_updated_at,
    }
    settings = {
        **target,
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        "protection_rules": [
            {"type": "branch_policy"},
            {
                "type": "required_reviewers",
                "prevent_self_review": False,
                "reviewers": [{"type": "User", "reviewer": owner}],
            },
        ],
    }
    run = {
        "id": int(scope.stage_run_id),
        "workflow_id": host.workflow_id,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": scope.stage_head_sha,
        "path": common._WORKFLOW if wrong == "stage_workflow" else resume.WORKFLOW,
        "status": "in_progress",
        "conclusion": None,
        "repository": repo,
        "head_repository": repo,
        "actor": owner,
        "triggering_actor": owner,
    }
    values = {
        f"/actions/runs/{scope.stage_run_id}": run,
        "/git/ref/heads/main": {
            "ref": "refs/heads/main",
            "object": {"type": "commit", "sha": scope.stage_head_sha},
        },
        "/environments/" + common._ENVIRONMENT: settings,
        "/environments/" + common._ENVIRONMENT + "/deployment-branch-policies": {
            "total_count": 1,
            "branch_policies": [{"type": "branch", "name": "main"}],
        },
        f"/actions/runs/{scope.stage_run_id}/approvals": []
        if wrong == "no_approval"
        else [{"state": "approved", "user": owner, "environments": [target]}],
    }

    def api(client, token, method, path, **kwargs):
        assert method == "GET" and kwargs["require_uncached"] is True
        return values[path.removeprefix(common._PREFIX)]

    monkeypatch.setattr(common, "_api", api)

    def deny(*args, **kwargs):
        pytest.fail("network forbidden")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    with httpx.Client(transport=httpx.HTTPTransport(retries=0), trust_env=False) as client:
        if wrong == "none":
            gate = verify(
                client, env, scope=scope, approval=approval, host=host, clock=lambda: NOW
            )
            assert gate(scope, approval) and not gate(scope, replace(approval, sheet_id=2))
        else:
            with pytest.raises(ProviderPilotHeld):
                verify(
                    client, env, scope=scope, approval=approval, host=host, clock=lambda: NOW
                )


@pytest.mark.parametrize("automatic",[False,True])
@pytest.mark.parametrize("wrong", ["none", "wrong_tag", "existing", "wrong_pin"])
def test_resume_marker_cannot_reuse_stage_tag(monkeypatch, wrong,automatic):
    scope,approval,_,pin,_,_=activation_fixture(automatic)
    prefix=resume.AUTOMATIC_PREFIX if automatic else resume.PREFIX
    tag=markers.AUTOMATIC_ACTIVATION_TAG if automatic else markers.RESUME_TAG
    wrong_tag=markers.RESUME_TAG if automatic else markers.STAGE_TAG
    claim_type=resume.OneUseAutomaticActivationTagClaim if automatic else resume.OneUseResumeTagClaim
    receipt_type=resume.ConsumedAutomaticActivation if automatic else resume.ConsumedResume
    env = {
        prefix+"_MARKER_PIN_SHA256": scope.marker_pin_sha256
        if wrong != "wrong_pin"
        else "f" * 64
    }
    plan = FreePlanObservation(scope.org_id, NOW)
    observation = ProjectTransferObservation(
        scope.org_id,
        scope.project_id,
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
        NOW,
        NOW,
        4_700_000_000,
        4_500_000_000,
    )
    created = False
    posts = []

    def token(*args):
        return "fixture"

    def api(client, token, method, path, **kwargs):
        nonlocal created
        if path == "/installation/token":
            assert method == "DELETE"
            return None
        if path == markers._REPO:
            return {
                "id": int(markers.REPOSITORY_ID),
                "full_name": markers.REPOSITORY_NAME,
                "private": False,
                "owner": {"id": markers.OWNER_ID},
            }
        if "/git/commits/" in path:
            return {"sha": markers._ROOT, "parents": []}
        if "/rulesets/" in path:
            rule_id = int(path.rsplit("/", 1)[-1])
            create = rule_id == 11
            return {
                "id": rule_id,
                "source_type": "Repository",
                "source": markers.REPOSITORY_NAME,
                "target": "tag",
                "enforcement": "active",
                "updated_at": pin.creation_updated_at,
                "conditions": {
                    "ref_name": {
                        "include": [
                            wrong_tag if wrong == "wrong_tag" else tag
                        ],
                        "exclude": [],
                    }
                },
                "rules": [{"type": "creation"}]
                if create
                else [{"type": "deletion"}, {"type": "update"}],
                "bypass_actors": [
                    {
                        "actor_id": int(markers.APP_ID),
                        "actor_type": "Integration",
                        "bypass_mode": "always",
                    }
                ]
                if create
                else [],
            }
        marker = {"ref": tag, "object": {"type": "commit", "sha": markers._ROOT}}
        if "/git/matching-refs/" in path:
            return [marker] if wrong == "existing" else []
        if path.endswith("/git/refs"):
            assert method == "POST" and kwargs["body"] == {
                "ref": tag,
                "sha": markers._ROOT,
            }
            posts.append(1)
            created = True
            return marker
        if "/git/ref/" in path:
            assert created
            return marker
        pytest.fail("unexpected marker path")

    monkeypatch.setattr(markers, "_api", api)
    monkeypatch.setattr(markers, "_install_token", token)

    def deny(*args, **kwargs):
        pytest.fail("network forbidden")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    with httpx.Client(transport=httpx.HTTPTransport(retries=0), trust_env=False) as client:
        claim = claim_type(
            client=client,
            env=env,
            pin=pin,
            approval=approval,
            authorize=lambda a, b: a == scope and b == approval,
            clock=lambda: NOW,
        )
        if wrong == "none":
            result = claim(scope, observation, plan, NOW)
            assert (
                type(result) is receipt_type
                and result.reservation_id == approval.reservation_id
                and posts == [1]
            )
        else:
            with pytest.raises(ProviderPilotHeld):
                claim(scope, observation, plan, NOW)
            assert not posts
        with pytest.raises(ProviderPilotHeld):
            claim(scope, observation, plan, NOW)


def test_automatic_queue_window_keeps_fresh_meter_and_old_deadlines():
    scope,approval,*_=activation_fixture(True)
    delayed=NOW+timedelta(minutes=6,seconds=11)
    new_approval=replace(approval,expires_at=NOW+timedelta(minutes=10))
    queued=replace(scope,deadline=NOW+timedelta(minutes=9),approval_sha256=_digest(asdict(new_approval)),
        resolution_policy_sha256=resume._automatic_resolution_policy_sha256(scope.binding_identity_sha256,queue_window=True))
    assert not resume._automatic_approval_valid(scope,approval,delayed)
    assert resume._automatic_approval_valid(queued,new_approval,delayed)
    old_window=replace(queued,resolution_policy_sha256=scope.resolution_policy_sha256)
    assert not resume._automatic_approval_valid(old_window,new_approval,delayed)
    meter=ProjectTransferObservation(queued.org_id,queued.project_id,
        datetime(2026,12,1,tzinfo=UTC),datetime(2027,1,1,tzinfo=UTC),
        delayed,delayed,4_700_000_000,4_500_000_000)
    assert resume._automatic_meter_valid(queued,meter,delayed)
    assert not resume._automatic_meter_valid(queued,replace(meter,captured_at=NOW,metadata_updated_at=NOW),delayed)
    assert not resume._automatic_meter_valid(queued,replace(meter,used_bytes=4_699_999_999),delayed)
    assert not resume._automatic_approval_valid(queued,new_approval,queued.deadline)
