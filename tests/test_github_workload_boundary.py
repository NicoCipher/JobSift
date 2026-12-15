from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
import test_cutover_attempt_issuer_contract as issuer_fixture
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from test_cutover_attempt_issuer_contract import signed_inputs

from job_scout.shard_fanin import FanInMetrics, FanInReport
from validation.cutover_attempt_issuer_v1.contract import OIDC_ISSUER, signing_bytes
from validation.github_workload_boundary_v1.verifier import (
    KeySnapshot,
    PublicKeyPin,
    WorkloadTrust,
    verify_review_issuer_boundary,
)
from validation.post_cutover_inventory_v1.proof import report_digest

__all__ = ["signed_inputs"]
KEY_ID = "synthetic-only-key"


@pytest.fixture
def asserted(request, monkeypatch):
    google_auth = pytest.importorskip("google.auth.jwt")
    from google.auth import crypt

    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(issuer_fixture, "AT", now - timedelta(seconds=50))
    signed, workload_key, owner_key = request.getfixturevalue("signed_inputs")
    base_envelope = signed["envelope"]
    report = FanInReport(
        run_id=base_envelope.native_run_id, inventory_plan_id="fixture", registry_id="fixture",
        registry_sha256=signed["request"].registry_sha256,
        shard_manifest_sha256=signed["request"].manifest_sha256,
        artifact_set_sha256=base_envelope.artifact_set_sha256,
        collection_started_at=base_envelope.started_at, collection_completed_at=base_envelope.finished_at,
        persisted_at=base_envelope.persisted_at, status="success", replayed=False,
        metrics=FanInMetrics(
            targets_attempted=1, targets_succeeded=1, targets_partial=0, targets_failed=0,
            raw_postings_received=1, normalized_job_records=1, unique_normalized_jobs=1,
            duplicate_job_records_suppressed=0, postings_with_trustworthy_timestamps=1,
            postings_at_most_24h_old_at_collection=1, inventory_memberships=1,
            target_runtime_p50_ms=1, target_runtime_p95_ms=1,
        ),
    )
    reference = replace(signed["reference"], report_sha256=report_digest(report))
    envelope = base_envelope.model_copy(update={
        "reference_sha256": reference.digest(), "report_sha256": report_digest(report),
    })
    signed = issuer_fixture._resign(signed, workload_key, owner_key, envelope=envelope)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key()
    pin = PublicKeyPin(
        KEY_ID,
        sha256(public.public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
        )).hexdigest(),
        public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo),
    )
    signer = crypt.RSASigner.from_string(private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    payload = envelope.workload.model_dump()
    payload["sub"] = payload.pop("subject")
    payload["aud"] = payload.pop("audience")
    payload |= {
        "iss": OIDC_ISSUER, "jti": envelope.jti, "iat": int(envelope.oidc_issued_at.timestamp()),
        "nbf": int(envelope.oidc_not_before.timestamp()), "exp": int(envelope.oidc_expires_at.timestamp()),
    }
    snapshot = KeySnapshot(OIDC_ISSUER, now - timedelta(minutes=1), now + timedelta(minutes=1), (pin,))

    def token(*, claims=None, header=None, key_id=KEY_ID, other_signer=None):
        return google_auth.encode(
            other_signer or signer, payload | (claims or {}), header=header, key_id=key_id,
        )

    values = {
        "assertion": token(), "workload_trust": WorkloadTrust(envelope.workload, snapshot.digest()),
        "key_snapshot": snapshot, "owner_pins": signed["pins"], "request": signed["request"],
        "reference": reference, "envelope": envelope, "envelope_signature": signed["envelope_signature"],
        "native_report": report,
        "approval": signed["approval"], "approval_signature": signed["approval_signature"], "now": now,
    }
    return values, token, workload_key, owner_key


def test_valid_signature_and_existing_independent_owner_approval_are_both_required(asserted):
    values, _, workload_key, _ = asserted
    receipt, _ = verify_review_issuer_boundary(**values)
    assert receipt.intent == "prepare_first_review_only" and receipt.attempt == ("800001", "800003", "1")
    with pytest.raises(ValueError, match="independent signing"):
        verify_review_issuer_boundary(**(values | {"approval_signature": b""}))
    with pytest.raises(ValueError, match="unverified independent"):
        verify_review_issuer_boundary(**(values | {
            "approval_signature": workload_key.sign(signing_bytes("human", values["approval"])),
        }))


@pytest.mark.parametrize(("name", "value"), [
    ("iss", "https://attacker.invalid"), ("aud", ["urn:fixture:cutover-review"]),
    ("repository_id", "800010"), ("repository_owner_id", "800011"), ("repository", "different/fixture"),
    ("sub", "repo:synthetic/fixture:pull_request"), ("ref", "refs/heads/alternate"),
    ("workflow_ref", "synthetic/fixture/.github/workflows/alternate.yml@refs/heads/main"),
    ("workflow_sha", "b" * 40), ("run_id", "800702"), ("run_attempt", "2"),
    ("event_name", "pull_request"), ("job_workflow_ref", "unapproved/reuse"), ("nbf", 2**32),
    ("exp", 1), ("iat", True), ("jti", ""),
])
def test_validly_signed_wrong_claims_never_reach_approval(asserted, name, value):
    values, token, _, _ = asserted
    unknown = token(claims={name: value})
    with pytest.raises(ValueError, match="workload assertion refused"):
        verify_review_issuer_boundary(**(values | {"assertion": unknown}))


def test_a_verified_but_different_assertion_cannot_borrow_existing_signed_approval(asserted):
    values, token, _, _ = asserted
    rebound = token(claims={"jti": "different-valid-token-for-same-attempt"})
    with pytest.raises(ValueError, match="does not bind"):
        verify_review_issuer_boundary(**(values | {"assertion": rebound}))


def test_header_key_path_and_bootstrap_must_be_pinned(asserted):
    from google.auth import crypt

    values, token, _, _ = asserted
    for unexpected in (
        token(key_id="alternate-signed-key"),
        token(header={"alg": "none"}),
        token(header={"jku": "https://must-not-fetch.invalid/jwks"}),
        token(header={"jwk": {"kid": KEY_ID}}),
        token(header={"crit": ["fake-extension"]}),
    ):
        with pytest.raises(ValueError, match="workload assertion refused"):
            verify_review_issuer_boundary(**(values | {"assertion": unexpected}))

    other_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_signer = crypt.RSASigner.from_string(other_private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    with pytest.raises(ValueError, match="workload assertion refused"):
        verify_review_issuer_boundary(**(values | {"assertion": token(other_signer=other_signer)}))

    snapshot = values["key_snapshot"]
    changed = replace(snapshot.keys[0], public_pem=other_private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    for unproved in (
        replace(snapshot, keys=(changed,)), replace(snapshot, expires_at=values["now"]),
        replace(snapshot, issuer="https://tampered.invalid"), replace(snapshot, keys=snapshot.keys * 2),
    ):
        with pytest.raises(ValueError, match="key provenance"):
            verify_review_issuer_boundary(**(values | {"key_snapshot": unproved}))

    with pytest.raises(ValueError, match="key provenance"):
        verify_review_issuer_boundary(**(values | {
            "workload_trust": replace(values["workload_trust"], approved_key_snapshot_sha256="0" * 64),
        }))


def test_locally_held_native_report_cannot_obtain_review_even_when_both_signatures_match(asserted):
    values, _, workflow_key, owner_key = asserted
    held_report = FanInReport.model_validate(values["native_report"].model_dump() | {
        "status": "partial", "local_authorization_holds": 1,
    })
    assert held_report.local_authorization_holds == 1
    reference = replace(values["reference"], report_sha256=report_digest(held_report))
    envelope = values["envelope"].model_copy(update={
        "reference_sha256": reference.digest(), "report_sha256": report_digest(held_report),
    })
    crossed = issuer_fixture._resign(values, workflow_key, owner_key, envelope=envelope) | {
        "native_report": held_report, "reference": reference,
    }
    with pytest.raises(ValueError, match="complete native fan-in report required"):
        verify_review_issuer_boundary(**crossed)
