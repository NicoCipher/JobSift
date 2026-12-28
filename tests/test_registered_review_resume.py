"""Original paused-registration anchor; real SQLite writer and no external I/O."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import test_paused_registration_core as registered_fixture
from test_neon_review_resume_runtime import NOW
from test_neon_review_resume_runtime import fixture as hosted_fixture

from job_scout import neon_review_resume_runtime as runtime
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
from job_scout.managed_review_resume import (
    ManagedReviewResumeHeld,
    RegisteredReviewResumeApproval,
    ResumeReviewReceipt,
    _read_exact,
    _registered_prior,
    _valid,
    resume_review_one,
)
from job_scout.neon_provider_backed_pilot import _digest
from job_scout.operator_clients import OperatorClientStore, provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint


@pytest.fixture
def original():
    f = registered_fixture.PausedRegistrationTests()
    f.setUp()
    try:
        result = f.register()
        dest = f.prepared
        profile = ClientDeliveryProfileStore(f.raw).get(dest.client_id, dest.destination_id)
        managed = OperatorClientStore(f.raw).get_for_profile(dest.client_id, dest.destination_id)
        now = datetime.now(UTC)
        approval = RegisteredReviewResumeApproval(
            action="resume_registered_review_one",
            stage_run_id="123",
            stage_head_sha="a" * 40,
            attempt=1,
            grant_id=str(uuid4()),
            reservation_id=str(uuid4()),
            expires_at=now + timedelta(minutes=4),
            client_id=dest.client_id,
            profile_id=result["profile_id"],
            destination_id=dest.destination_id,
            destination_sha256=dest.config_sha256,
            spreadsheet_id=dest.spreadsheet_id,
            sheet_id=dest.sheet_id,
            sourcing_plan_id=profile.sourcing_plan_id,
            managed_revision=managed.brief_revision,
            managed_brief_sha256=managed.brief_sha256,
            stable_brief_sha256=_stable_brief_fingerprint(managed.brief),
            registration_request_id=f.request_id,
            registration_request_sha256=provisioning_payload_sha256(f.request),
            registration_result_sha256=_digest(result),
            client_name=result["client_name"],
            destination_name=result["destination_name"],
            tab_name=dest.tab_name,
            header_sha256=dest.header_sha256,
        )
        yield f, approval, profile, dest, managed, now
    finally:
        f.doCleanups()


def test_exact_original_registration_reconstructs_complete_control(original):
    f, approval, profile, dest, managed, now = original
    assert _valid(approval, now)
    with f.raw.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        assert _read_exact(c, approval) == (profile, dest, managed)
        assert _registered_prior(c, approval, profile, dest, managed, now) == (
            recurring_profile_control_sha256(profile, dest.config_sha256)
        )
    assert f.counts() == [1, 1, 1, 1, 0, 0, 0]
    with pytest.raises(ManagedReviewResumeHeld):
        resume_review_one(repository=f.repo, approval=approval, authorize=lambda *_: True)


@pytest.mark.parametrize(
    "case",
    [
        "request",
        "result",
        "tab",
        "header",
        "profile_time",
        "managed_time",
        "receipt_result",
        "receipt_time",
        "receipt_state",
        "active",
    ],
)
def test_original_registration_mismatch_fails_closed(original, case):
    f, a, profile, dest, managed, now = original
    if case == "request":
        a = replace(a, registration_request_sha256="f" * 64)
    elif case == "result":
        a = replace(a, registration_result_sha256="f" * 64)
    elif case == "tab":
        a = replace(a, tab_name="Wrong tab")
    elif case == "header":
        a = replace(a, header_sha256="f" * 64)
    elif case == "profile_time":
        profile = profile.model_copy(update={"updated_at": now})
    elif case == "managed_time":
        managed = managed.model_copy(update={"updated_at": now})
    elif case == "active":
        profile = profile.model_copy(update={"status": "active"})
    with f.raw.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if case == "receipt_result":
            c.execute("UPDATE operator_provisioning_requests SET result_json='{}'")
        elif case == "receipt_time":
            c.execute("UPDATE operator_provisioning_requests SET updated_at=?", (now.isoformat(),))
        elif case == "receipt_state":
            c.execute("UPDATE operator_provisioning_requests SET state='failed'")
        with pytest.raises(ManagedReviewResumeHeld):
            _registered_prior(c, a, profile, dest, managed, now)
    assert f.counts() == [1, 1, 1, 1, 0, 0, 0]


def test_registered_receipt_has_distinct_encrypted_context(original):
    _, a, profile, dest, _, _ = original
    scope, old, _, _, key, receiver = hosted_fixture()
    a = replace(
        a,
        stage_run_id=old.stage_run_id,
        stage_head_sha=old.stage_head_sha,
        expires_at=old.expires_at,
    )
    from dataclasses import asdict

    scope = replace(scope, approval_sha256=_digest(asdict(a)))
    prior = recurring_profile_control_sha256(profile, dest.config_sha256)
    r = ResumeReviewReceipt(scope.approval_sha256, a.grant_id, prior, "2" * 64, NOW)
    encrypted = runtime.seal_resume_receipt(scope, a, r, receiver, NOW)
    assert b"review-registered-resume-receipt-v2" in encrypted
    assert prior.encode() not in encrypted
    assert runtime.open_resume_receipt(scope, a, key, encrypted, NOW) == r
