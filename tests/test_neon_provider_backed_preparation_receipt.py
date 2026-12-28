"""Synthetic exact committed-receipt format controls; no live network or database."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from job_scout.managed_candidate_preparation import (
    ManagedCandidateApproval,
    ManagedCandidateReceipt,
    _target_digest,
)
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _digest
from job_scout.neon_provider_backed_preparation import (
    ProviderPreparationScope,
    _expected_batch_id,
    _seal_committed_receipt,
    _source_deadline,
    open_committed_preparation,
)
from job_scout.private_delivery_evidence import (
    PrivateDeliveryEvidence,
    PrivateJobProjection,
    seal_private_delivery_evidence,
)
from job_scout.private_link_report import generate_recipient_key, recipient_public_key

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)


def fixture(action):
    source_key = generate_recipient_key()
    receipt_key = generate_recipient_key()
    recipient = recipient_public_key(receipt_key)
    approval = ManagedCandidateApproval(
        run_id=111,
        attempt=1,
        head_sha="a" * 40,
        artifact_sha256="b" * 64,
        grant_id=str(uuid4()),
        expires_at=(NOW + timedelta(minutes=10)).isoformat(),
        max_employer_requests=3,
        client_id="fictional-client",
        profile_id="fictional-profile",
        destination_id="fictional-destination",
        destination_sha256="d" * 64,
        spreadsheet_id="fictional-sheet",
        sheet_id=1,
        brief_sha256="e" * 64,
        provider="lever",
        board="global:fictional",
        company="Fictional",
        allow_compact_prepare=True,
        managed_revision=1,
        managed_brief_sha256="f" * 64,
        action="prepare_one",
        profile_control_sha256="1" * 64,
        reservation_id=str(uuid4()),
    )
    scope = ProviderPreparationScope(
        org_id="fictional-org",
        project_id="withered-sound-28731894",
        stage_run_id="222",
        stage_head_sha="c" * 40,
        approval_sha256=_digest(asdict(approval)),
        source_artifact_sha256=approval.artifact_sha256,
        source_artifact_pin_sha256="8" * 64,
        host_pin_sha256="9" * 64,
        marker_pin_sha256="7" * 64,
        source_recipient_sha256=sha256(recipient_public_key(source_key).encode()).hexdigest(),
        receipt_recipient_sha256=sha256(recipient.encode()).hexdigest(),
        binding_sha256="2" * 64,
        upstream_ip_sha256="3" * 64,
        approved_at=NOW,
        deadline=NOW + timedelta(minutes=8),
        max_bytes=1_000_000,
        client_age_hours=72,
    )
    receipt = ManagedCandidateReceipt(
        1,
        2,
        1,
        _expected_batch_id(approval),
        str(uuid4()),
        approval.grant_id,
        target_sha256=_target_digest(approval, action),
        candidate_sha256="4" * 64,
        source=approval.provider,
        brief_revision_id="operator-r1",
        brief_sha256=approval.managed_brief_sha256,
        published_at=NOW - timedelta(hours=12),
        verified_at=NOW + timedelta(seconds=10),
        proof_expires_at=NOW + timedelta(minutes=10),
        observation_expires_at=NOW + timedelta(minutes=10),
        request_age_hours=72,
        client_age_hours=72,
    )
    return scope, approval, receipt, receipt_key, recipient


@pytest.mark.parametrize("action", ["append_one", "append_one_with_date"])
def test_exact_receipt_roundtrip(action):
    scope, approval, receipt, key, recipient = fixture(action)
    envelope = _seal_committed_receipt(
        scope, approval, receipt, recipient, NOW + timedelta(seconds=20)
    )
    assert receipt.batch_id.encode() not in envelope
    assert receipt.candidate_sha256.encode() not in envelope
    assert b"fictional-sheet" not in envelope
    assert (
        open_committed_preparation(scope, approval, key, envelope, NOW + timedelta(minutes=9))
        == receipt
    )
    with pytest.raises(ProviderPilotHeld):
        open_committed_preparation(scope, approval, key, envelope, NOW + timedelta(minutes=10))


@pytest.mark.parametrize(
    "case",
    [
        "target",
        "grant",
        "wrong_brief",
        "truthy",
        "expired",
        "proof_mismatch",
        "batch",
        "generation",
    ],
)
def test_invalid_result_never_sealed(case):
    scope, approval, receipt, _, recipient = fixture("append_one")
    changes = {
        "target": {"target_sha256": "5" * 64},
        "batch": {"batch_id": str(uuid4())},
        "generation": {"generation_id": _expected_batch_id(approval)},
        "grant": {"evaluation_id": str(uuid4())},
        "wrong_brief": {"brief_sha256": "6" * 64},
        "truthy": {"prepared": True},
        "expired": {"proof_expires_at": NOW, "observation_expires_at": NOW},
        "proof_mismatch": {"observation_expires_at": NOW + timedelta(minutes=11)},
    }
    with pytest.raises(ProviderPilotHeld):
        _seal_committed_receipt(
            scope,
            approval,
            replace(receipt, **changes[case]),
            recipient,
            NOW + timedelta(seconds=20),
        )


def test_wrong_context_or_ciphertext_held():
    scope, approval, receipt, key, recipient = fixture("append_one")
    envelope = _seal_committed_receipt(
        scope, approval, receipt, recipient, NOW + timedelta(seconds=20)
    )
    now = NOW + timedelta(minutes=1)
    for wrong_scope, wrong_approval, wrong_key, wrong_envelope in (
        (replace(scope, stage_run_id="333"), approval, key, envelope),
        (scope, replace(approval, spreadsheet_id="different-sheet"), key, envelope),
        (scope, approval, generate_recipient_key(), envelope),
        (scope, approval, key, envelope[:-3] + b"XX}"),
    ):
        with pytest.raises(ProviderPilotHeld):
            open_committed_preparation(wrong_scope, wrong_approval, wrong_key, wrong_envelope, now)


@pytest.mark.parametrize("age,allowed", [(72, True), (12, False), (2, False), (True, False)])
def test_authenticated_client_age_holds_before_marker(age, allowed):
    scope, approval, _, _, recipient = fixture("append_one")
    source_key = generate_recipient_key()
    posted = NOW - timedelta(hours=12)
    detail = NOW - timedelta(minutes=3)
    form = NOW - timedelta(minutes=1)
    post_id = "22222222-2222-2222-2222-222222222222"
    url = f"https://jobs.lever.co/fictional/{post_id}"
    job = PrivateJobProjection(
        id="fictional-job",
        source="lever",
        source_job_id=post_id,
        source_board_id=approval.board,
        title="Software Engineer",
        company=approval.company,
        employer_id=None,
        job_url=url,
        canonical_url=url,
        apply_url=url + "/apply",
        location_text="Remote, US",
        country="United States",
        eligible_countries=("United States",),
        region="us",
        remote_status="remote",
        employment_type=None,
        seniority=None,
        posted_at=posted.isoformat(),
        discovered_at=detail.isoformat(),
        last_seen_at=detail.isoformat(),
        content_fingerprint="1" * 64,
        discovered_via="headcountlabs",
        lever_recurring_attendance=False,
    )
    evidence = PrivateDeliveryEvidence(
        job=job,
        source="headcountlabs",
        source_record_id="fictional-record",
        region="us",
        client_id=approval.client_id,
        brief_sha256=approval.brief_sha256,
        matcher_version="fixture",
        decision="strong_match",
        match_evaluated_at=detail.isoformat(),
        detail_observed_at=detail.isoformat(),
        form_observed_at=form.isoformat(),
        form_url=url + "/apply",
        form_requests=1,
        form_body_sha256="2" * 64,
        requires_employer_recheck=True,
    )
    source_public = recipient_public_key(source_key)
    envelope = seal_private_delivery_evidence(
        source_public, evidence, run_id=approval.run_id, attempt=1, head_sha=approval.head_sha
    )
    approval = replace(approval, artifact_sha256=sha256(envelope).hexdigest())
    scope = replace(
        scope,
        approval_sha256=_digest(asdict(approval)),
        source_artifact_sha256=approval.artifact_sha256,
        source_recipient_sha256=sha256(source_public.encode()).hexdigest(),
        client_age_hours=age,
    )
    if allowed:
        assert (
            _source_deadline(scope, approval, envelope, source_key, recipient, NOW) > scope.deadline
        )
    else:
        with pytest.raises(ProviderPilotHeld):
            _source_deadline(scope, approval, envelope, source_key, recipient, NOW)
