from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from validation.sealed_review_acl_v1.activation_preflight import (
    DatabaseReceipt,
    Scope,
    evaluate,
    signing_bytes,
)

NOW = datetime(2026, 12, 15, tzinfo=UTC)
SCOPE = Scope("a" * 64, "b" * 64, "c" * 64, "d" * 64)
ROLE_EVIDENCE = tuple((name, True) for name in (
    "exact_login", "no_powerful_membership", "no_object_ownership", "no_direct_access",
    "may_not_endorse", "can_check", "read_only_probe",
))
RECEIPT = DatabaseReceipt(SCOPE, NOW, "1" * 64, "2" * 64, "3" * 64, ROLE_EVIDENCE, True, False)


def assess(receipt=RECEIPT, **override):
    key = Ed25519PrivateKey.generate()
    public = key.public_key()
    return evaluate(**({
        "expected_scope": SCOPE,
        "receipt": receipt,
        "now": NOW,
        "approved_audit_key": public,
        "independent_key_pin_sha256": sha256(public.public_bytes_raw()).hexdigest(),
        "signature": key.sign(signing_bytes(receipt)) if receipt else b"",
    } | override))


def test_correct_evidence_remains_review_only_and_never_a_send_permit():
    assert assess() == "ready_for_review_only_not_authorized"


@pytest.mark.parametrize("receipt", (
    None,
    replace(RECEIPT, observed_at=NOW - timedelta(minutes=5, seconds=1)),
    replace(RECEIPT, observed_at=NOW + timedelta(seconds=1)),
    replace(RECEIPT, scope=replace(SCOPE, runtime_route_sha256="e" * 64)),
    replace(RECEIPT, scope=replace(SCOPE, reviewed_reference_sha256="e" * 64)),
    replace(RECEIPT, scope=replace(SCOPE, profile_checkpoint_sha256="e" * 64)),
    replace(RECEIPT, scope=replace(SCOPE, review_authorization_sha256="e" * 64)),
))
def test_wrong_or_stale_receipt_cannot_cross_scope(receipt):
    assert assess(receipt) == "hold_missing_fresh_exact_receipt"


def test_key_must_be_independently_pinned_and_sign_the_exact_receipt():
    assert assess(signature=b"0" * 64) == "hold_untrusted_receipt"
    assert assess(independent_key_pin_sha256="f" * 64) == "hold_untrusted_receipt"
    other_key = Ed25519PrivateKey.generate()
    assert assess(signature=other_key.sign(signing_bytes(RECEIPT))) == "hold_untrusted_receipt"


@pytest.mark.parametrize("receipt", (
    replace(RECEIPT, role_evidence=ROLE_EVIDENCE[:-1]),
    replace(RECEIPT, role_evidence=ROLE_EVIDENCE[:-1] + (("read_only_probe", False),)),
    replace(RECEIPT, role_evidence=ROLE_EVIDENCE[:-1] + (("read_only_probe", 1),)),
    replace(RECEIPT, legacy_writers_fenced=False),
    replace(RECEIPT, pending_or_unknown_after_image=True),
))
def test_no_missing_privilege_or_writer_evidence_is_a_success(receipt):
    assert assess(receipt) == "hold_unsafe_or_incomplete_catalog_evidence"


def test_same_actual_role_cannot_represent_independent_operations():
    assert assess(replace(RECEIPT, preparer_principal_sha256="1" * 64)) == (
        "hold_shared_or_unknown_principal"
    )
