"""Offline exact first-review preflight. Never authorize a live run or send."""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_HEX = re.compile(r"[0-9a-f]{64}")
_ROLE_EVIDENCE = (
    "exact_login",
    "no_powerful_membership",
    "no_object_ownership",
    "no_direct_access",
    "may_not_endorse",
    "can_check",
    "read_only_probe",
)
_MAX_AGE = timedelta(minutes=5)


@dataclass(frozen=True)
class Scope:
    review_authorization_sha256: str
    reviewed_reference_sha256: str
    profile_checkpoint_sha256: str
    runtime_route_sha256: str


@dataclass(frozen=True)
class DatabaseReceipt:
    scope: Scope
    observed_at: datetime
    issuer_principal_sha256: str
    preparer_principal_sha256: str
    writer_principal_sha256: str
    role_evidence: tuple[tuple[str, bool], ...]
    legacy_writers_fenced: bool
    pending_or_unknown_after_image: bool


def _is_digest(value: object) -> bool:
    return type(value) is str and _HEX.fullmatch(value) is not None


def signing_bytes(receipt: DatabaseReceipt) -> bytes:
    data = asdict(receipt)
    data["observed_at"] = receipt.observed_at.isoformat()
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = sha256(canonical.encode("ascii")).hexdigest()
    return b"jobsift-review-only-db-preflight-v1:" + digest.encode("ascii")


def evaluate(
    *,
    expected_scope: Scope,
    receipt: DatabaseReceipt | None,
    now: datetime,
    approved_audit_key: Ed25519PublicKey,
    independent_key_pin_sha256: str,
    signature: bytes,
) -> str:
    """Return a readiness label, not a claim, lease, permit, or release command.

    The expected scope must come from existing signed review, checkpoint and
    independently observed route proofs, not the auditor receipt under test.
    The auditor public key pin must be provisioned outside the request.
    """
    if (
        type(expected_scope) is not Scope
        or not all(_is_digest(v) for v in asdict(expected_scope).values())
        or not isinstance(now, datetime)
        or now.tzinfo is not UTC
        or type(receipt) is not DatabaseReceipt
        or receipt.scope != expected_scope
        or not isinstance(receipt.observed_at, datetime)
        or receipt.observed_at.tzinfo is not UTC
        or not timedelta(0) <= now - receipt.observed_at <= _MAX_AGE
    ):
        return "hold_missing_fresh_exact_receipt"
    if (
        not isinstance(approved_audit_key, Ed25519PublicKey)
        or not _is_digest(independent_key_pin_sha256)
        or sha256(approved_audit_key.public_bytes_raw()).hexdigest() != independent_key_pin_sha256
        or type(signature) is not bytes
        or len(signature) != 64
    ):
        return "hold_untrusted_receipt"
    actors = (
        receipt.issuer_principal_sha256,
        receipt.preparer_principal_sha256,
        receipt.writer_principal_sha256,
    )
    if not all(_is_digest(v) for v in actors) or len(set(actors)) != len(actors):
        return "hold_shared_or_unknown_principal"
    if (
        type(receipt.role_evidence) is not tuple
        or len(receipt.role_evidence) != len(_ROLE_EVIDENCE)
        or any(type(row) is not tuple or len(row) != 2 for row in receipt.role_evidence)
        or tuple(name for name, _ in receipt.role_evidence) != _ROLE_EVIDENCE
        or any(passed is not True for _, passed in receipt.role_evidence)
        or receipt.legacy_writers_fenced is not True
        or receipt.pending_or_unknown_after_image is not False
    ):
        return "hold_unsafe_or_incomplete_catalog_evidence"
    try:
        approved_audit_key.verify(signature, signing_bytes(receipt))
    except InvalidSignature:
        return "hold_untrusted_receipt"
    return "ready_for_review_only_not_authorized"
