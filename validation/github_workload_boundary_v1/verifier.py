"""Inactive GitHub assertion boundary. No discovery, I/O or signing entrypoint."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from job_scout.production_registry import sha256_json
from job_scout.shard_fanin import FanInReport
from validation.cutover_attempt_issuer_v1.contract import (
    MAX_LIFETIME,
    OIDC_ISSUER,
    ExpectedWorkload,
    HumanEndorsement,
    IndependentPins,
    NativeEnvelope,
    validate,
)
from validation.post_cutover_inventory_v1.proof import (
    ApprovedReference,
    CutoverRequest,
    report_digest,
)

_KID = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
_HASH = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class PublicKeyPin:
    kid: str
    spki_sha256: str
    public_pem: bytes


@dataclass(frozen=True)
class KeySnapshot:
    """Privately provisioned key snapshot, never read from a request."""

    issuer: str
    not_before: datetime
    expires_at: datetime
    keys: tuple[PublicKeyPin, ...]

    def digest(self) -> str:
        return sha256_json({
            "version": "github-workload-key-pins-v1",
            "issuer": self.issuer,
            "not_before": self.not_before.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "keys": sorted((key.kid, key.spki_sha256) for key in self.keys),
        })


@dataclass(frozen=True)
class WorkloadTrust:
    """Both policy and bootstrap hash come from an independent private authority."""

    workload: ExpectedWorkload
    approved_key_snapshot_sha256: str


@dataclass(frozen=True)
class VerifiedWorkload:
    identity: ExpectedWorkload
    jti: str
    issued_at: datetime
    not_before: datetime
    expires_at: datetime


def _verify_keys(snapshot, trust, now) -> dict[str, bytes]:
    if (
        type(snapshot) is not KeySnapshot or type(trust) is not WorkloadTrust
        or snapshot.issuer != OIDC_ISSUER or type(snapshot.keys) is not tuple
        or not 1 <= len(snapshot.keys) <= 8
        or any(
            type(key) is not PublicKeyPin
            or not isinstance(key.kid, str) or not _KID.fullmatch(key.kid)
            or not isinstance(key.spki_sha256, str) or not _HASH.fullmatch(key.spki_sha256)
            or type(key.public_pem) is not bytes or len(key.public_pem) > 4096
            for key in snapshot.keys
        )
        or len({key.kid for key in snapshot.keys}) != len(snapshot.keys)
        or any(
            not isinstance(value, datetime) or value.tzinfo is not UTC
            for value in (snapshot.not_before, snapshot.expires_at, now)
        )
        or not snapshot.not_before <= now < snapshot.expires_at
        or snapshot.digest() != trust.approved_key_snapshot_sha256
    ):
        raise ValueError("github workload key provenance is unproved")
    certs = {}
    for pin in snapshot.keys:
        try:
            key = serialization.load_pem_public_key(pin.public_pem)
        except (TypeError, ValueError):
            raise ValueError("github workload key provenance is unproved") from None
        if (
            not isinstance(key, RSAPublicKey) or not 2048 <= key.key_size <= 4096
            or key.public_numbers().e != 65537
            or sha256(key.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
            )).hexdigest() != pin.spki_sha256
        ):
            raise ValueError("github workload key provenance is unproved")
        # Normalize the canonical pinned public key. The verifier never sees
        # a private key, alternate PEM wrapper, key URL, or token-supplied JWK.
        certs[pin.kid] = key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    return certs


def verify_workload(
    assertion: bytes, *, pins: WorkloadTrust, snapshot: KeySnapshot, now: datetime,
) -> VerifiedWorkload:
    """Verify with Google Auth already installed by JobSift's existing sheets extra."""
    try:
        from google.auth import exceptions, jwt
    except ImportError:
        raise ValueError("review issuer requires the existing Google Auth verifier") from None
    certs = _verify_keys(snapshot, pins, now)
    if type(assertion) is not bytes or not 1 <= len(assertion) <= 8192 or not assertion.isascii():
        raise ValueError("github workload assertion refused")
    try:
        header = jwt.decode_header(assertion)
        if (
            type(header) is not dict or not set(header) <= {"alg", "kid", "typ"}
            or header.get("alg") != "RS256" or header.get("typ", "JWT") != "JWT"
            or type(header.get("kid")) is not str or header["kid"] not in certs
        ):
            raise ValueError
        # Maintained JOSE implementation handles JWT decoding and signature,
        # iat/exp, and audience validation; no custom token codec or fetch.
        payload = jwt.decode(
            assertion, certs=certs, verify=True, audience=pins.workload.audience,
            clock_skew_in_seconds=0,
        )
        if (
            type(payload) is not dict or payload.get("iss") != OIDC_ISSUER
            or type(payload.get("aud")) is not str
            or any(key in payload for key in ("job_workflow_ref", "job_workflow_sha"))
        ):
            raise ValueError
        expected = pins.workload.model_dump()
        # OIDC uses 'sub' and 'aud'; the reviewed contract uses typed names.
        expected["sub"] = expected.pop("subject")
        expected["aud"] = expected.pop("audience")
        if any(type(payload.get(name)) is not str or payload[name] != value for name, value in expected.items()):
            raise ValueError
        jti = payload.get("jti")
        times = tuple(payload.get(key) for key in ("iat", "nbf", "exp"))
        if type(jti) is not str or not _KID.fullmatch(jti) or any(type(ts) is not int for ts in times):
            raise ValueError
        issued, not_before, expires = tuple(datetime.fromtimestamp(ts, tz=UTC) for ts in times)
        if not (
            issued <= now < expires and not_before <= now
            and expires - issued <= MAX_LIFETIME
        ):
            raise ValueError
    except (exceptions.GoogleAuthError, KeyError, TypeError, ValueError, OSError, OverflowError):
        # Do not leak token, claims, key metadata, or third-party error strings.
        raise ValueError("github workload assertion refused") from None
    return VerifiedWorkload(pins.workload, jti, issued, not_before, expires)


def verify_review_issuer_boundary(
    *, assertion: bytes, workload_trust: WorkloadTrust, key_snapshot: KeySnapshot,
    owner_pins: IndependentPins, request: CutoverRequest, reference: ApprovedReference,
    envelope: NativeEnvelope, envelope_signature: bytes, native_report: FanInReport,
    approval: HumanEndorsement, approval_signature: bytes, now: datetime,
):
    """Check an exact authenticated workload alongside existing review-only approval.

    Returns #181's verified tuple, not a durable authorization, prepared row
    or send. The production caller and trusted issuer are intentionally absent.
    """
    if not isinstance(native_report, FanInReport):
        raise TypeError("complete native fan-in report required")
    report = FanInReport.model_validate(native_report.model_dump())
    if report.status != "success" or report.local_authorization_holds or report.hpe_deferred or report.replayed:
        raise ValueError("complete native fan-in report required")
    if (
        report_digest(report) != envelope.report_sha256
        or report.run_id != envelope.native_run_id
        or report.artifact_set_sha256 != envelope.artifact_set_sha256
        or report.collection_started_at != envelope.started_at
        or report.collection_completed_at != envelope.finished_at
        or report.persisted_at != envelope.persisted_at
    ):
        raise ValueError("native fan-in report does not match the certified envelope")
    observed = verify_workload(assertion, pins=workload_trust, snapshot=key_snapshot, now=now)
    if owner_pins.workload != observed.identity or (
        envelope.workload, envelope.jti, envelope.oidc_issued_at,
        envelope.oidc_not_before, envelope.oidc_expires_at,
    ) != (
        observed.identity, observed.jti, observed.issued_at, observed.not_before, observed.expires_at,
    ):
        raise ValueError("workload assertion does not bind this native envelope")
    return validate(
        pins=owner_pins, request=request, reference=reference, envelope=envelope,
        envelope_signature=envelope_signature, approval=approval,
        approval_signature=approval_signature, now=now,
    )
