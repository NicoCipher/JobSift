"""Synthetic issuer contract. No JWT, app credential, database or dispatch entrypoint."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Lock
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, StringConstraints

from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.production_registry import sha256_json
from validation.post_cutover_inventory_v1.proof import ApprovedReference, CutoverRequest

Hex = Annotated[str, StringConstraints(pattern=r"\A[0-9a-f]{64}\z")]
SHA = Annotated[str, StringConstraints(pattern=r"\A[0-9a-f]{40}\z")]
GHNumber = Annotated[str, StringConstraints(pattern=r"\A[1-9][0-9]{0,19}\z")]
Opaque = Annotated[str, StringConstraints(pattern=r"\A[A-Za-z0-9_.:-]{1,160}\z")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=280)]
OIDC_ISSUER = "https://token.actions.githubusercontent.com"
MAX_LIFETIME = timedelta(minutes=10)


class Fixed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, revalidate_instances="always")


class ProfileCheckpoint(Fixed):
    client_id: Opaque
    destination_id: Opaque
    control_id: Opaque
    epoch: Hex
    registration_sha256: Hex
    briefing_sha256: Hex
    cutover_id: Opaque
    cutoff: datetime
    request_sha256: Hex


class ExpectedWorkload(Fixed):
    repository: Label
    repository_id: GHNumber
    repository_owner_id: GHNumber
    audience: Label
    subject: Label
    ref: Label
    workflow_ref: Label
    workflow_sha: SHA
    run_id: GHNumber
    run_attempt: GHNumber
    event_name: Literal["workflow_dispatch"]


class NativeEnvelope(Fixed):
    job_issuer: Literal["https://token.actions.githubusercontent.com"]
    workload: ExpectedWorkload
    jti: Opaque
    oidc_issued_at: datetime
    oidc_not_before: datetime
    oidc_expires_at: datetime
    validator_key_id: Opaque
    certified_at: datetime
    expires_at: datetime
    checkpoint: ProfileCheckpoint
    reference_sha256: Hex
    report_sha256: Hex
    artifact_set_sha256: Hex
    native_run_id: Opaque
    native_proof_sha256: Hex
    native_status: Literal["complete"]
    started_at: datetime
    finished_at: datetime
    persisted_at: datetime


class HumanEndorsement(Fixed):
    approval_key_id: Opaque
    owner_issuer: Label
    owner_subject: Label
    approval_id: Opaque
    auth_event_sha256: Hex
    authentication: Literal["independent_owner_step_up"]
    authenticated_at: datetime
    signed_at: datetime
    expires_at: datetime
    decision: Literal["prepare_first_review_only"]
    certified_envelope_sha256: Hex
    checkpoint: ProfileCheckpoint


@dataclass(frozen=True)
class IndependentPins:
    checkpoint: ProfileCheckpoint
    workload: ExpectedWorkload
    native_proof_sha256: str
    owner_issuer: str
    owner_subject: str
    approver_key_id: str
    approver_public: Ed25519PublicKey
    workload_key_id: str
    workload_public: Ed25519PublicKey


@dataclass(frozen=True)
class LockedCheckpoint:
    checkpoint: ProfileCheckpoint
    quarantined: bool
    unresolved: bool


@dataclass(frozen=True)
class FixtureReceipt:
    authorization_sha256: str
    attempt: tuple[str, str, str]
    approved_ref_sha256: str
    intent: Literal["prepare_first_review_only"] = "prepare_first_review_only"


def signing_bytes(domain: Literal["human", "native"], value: Fixed) -> bytes:
    """Detached fixture attestations, explicitly not a JWT codec."""
    digest = sha256_json(value.model_dump(mode="json"))
    return f"jobsift-cutover-issuer-fixture-v1:{domain}:{digest}".encode("ascii")


def certified_sha(value: NativeEnvelope, signature: bytes) -> str:
    return sha256(signing_bytes("native", value) + b"\0" + signature).hexdigest()


def _utc(*instants: datetime) -> None:
    if any(not isinstance(d, datetime) or d.tzinfo is not UTC for d in instants):
        raise ValueError("issuer requires explicit UTC instants")


def validate(
    *,
    pins: IndependentPins | None,
    request: CutoverRequest,
    reference: ApprovedReference,
    envelope: NativeEnvelope,
    envelope_signature: bytes,
    approval: HumanEndorsement,
    approval_signature: bytes,
    now: datetime,
) -> tuple[FixtureReceipt, tuple[tuple[str, str], ...]]:
    """Validate independent, purpose-bound fixture attestations outside the lock."""
    if pins is None or not isinstance(pins, IndependentPins):
        raise ValueError("independent approval and workload pins are required")
    if (
        not isinstance(envelope_signature, bytes) or len(envelope_signature) != 64
        or not isinstance(approval_signature, bytes) or len(approval_signature) != 64
        or pins.approver_public.public_bytes_raw() == pins.workload_public.public_bytes_raw()
        or pins.approver_key_id == pins.workload_key_id
    ):
        raise ValueError("independent signing authorities are required")
    # Revalidate at the boundary: model_copy alone does not validate updates.
    envelope = NativeEnvelope.model_validate(envelope.model_dump())
    approval = HumanEndorsement.model_validate(approval.model_dump())
    checkpoint = ProfileCheckpoint.model_validate(pins.checkpoint.model_dump())
    workload = ExpectedWorkload.model_validate(pins.workload.model_dump())
    if (
        checkpoint.control_id != delivery_profile_control_id(checkpoint.client_id, checkpoint.destination_id)
        or (request.client_id, request.destination_id, request.cutover_id)
            != (checkpoint.client_id, checkpoint.destination_id, checkpoint.cutover_id)
        or request.cutoff != checkpoint.cutoff
        or checkpoint.request_sha256 != request.digest()
        or reference.request_sha256 != checkpoint.request_sha256
        or envelope.checkpoint != checkpoint or approval.checkpoint != checkpoint
        or envelope.reference_sha256 != reference.digest() or envelope.report_sha256 != reference.report_sha256
        or envelope.native_proof_sha256 != pins.native_proof_sha256
        or envelope.workload != workload
        or not workload.workflow_ref.startswith(workload.repository + "/.github/workflows/")
        or not workload.workflow_ref.endswith("@" + workload.ref)
        or not workload.ref.startswith("refs/heads/")
    ):
        raise ValueError("exact cutover, reference, or workload identity did not match")
    if (
        approval.owner_issuer != pins.owner_issuer or approval.owner_subject != pins.owner_subject
        or approval.approval_key_id != pins.approver_key_id or envelope.validator_key_id != pins.workload_key_id
        or approval.certified_envelope_sha256 != certified_sha(envelope, envelope_signature)
    ):
        raise ValueError("authenticated owner did not approve this exact certified envelope")
    _utc(
        now, request.cutoff, request.expires_at, checkpoint.cutoff, envelope.started_at, envelope.finished_at,
        envelope.persisted_at, envelope.oidc_issued_at, envelope.oidc_not_before, envelope.oidc_expires_at,
        envelope.certified_at, envelope.expires_at, approval.authenticated_at, approval.signed_at, approval.expires_at,
    )
    if not (
        checkpoint.cutoff < envelope.started_at <= envelope.finished_at <= envelope.persisted_at
        <= envelope.certified_at <= approval.authenticated_at <= approval.signed_at <= now
        < min(envelope.expires_at, approval.expires_at, request.expires_at)
        and envelope.oidc_issued_at <= envelope.certified_at < envelope.oidc_expires_at
        and envelope.oidc_not_before <= envelope.certified_at
        and envelope.oidc_expires_at - envelope.oidc_issued_at <= MAX_LIFETIME
        and envelope.expires_at - envelope.certified_at <= MAX_LIFETIME
        and approval.expires_at - approval.signed_at <= MAX_LIFETIME
    ):
        raise ValueError("expired, unproved, or pre-cutover authorization")
    try:
        pins.workload_public.verify(envelope_signature, signing_bytes("native", envelope))
        pins.approver_public.verify(approval_signature, signing_bytes("human", approval))
    except InvalidSignature:
        raise ValueError("unverified independent identity") from None

    attempt = (workload.repository_id, workload.run_id, workload.run_attempt)
    receipt = FixtureReceipt(
        sha256(signing_bytes("human", approval) + b"\0" + approval_signature).hexdigest(),
        attempt,
        reference.digest(),
    )
    consumed = (
        ("checkpoint", sha256_json([checkpoint.client_id, checkpoint.destination_id, checkpoint.epoch])),
        ("request", request.request_id),
        ("reference", reference.reference_id),
        ("attempt", ":".join(attempt)),
        ("oidc-jti", envelope.jti),
        ("native-run", envelope.native_run_id),
        ("native-report", envelope.report_sha256),
        ("artifact", envelope.artifact_set_sha256),
        ("approval", approval.approval_id),
        ("owner-auth-event", approval.auth_event_sha256),
    )
    return receipt, consumed


class FixtureClaims:
    """A test mutex, not a durable issuer or production permit store."""

    def __init__(self):
        self._writer_lock = Lock()
        self._consumed: set[tuple[str, str]] = set()

    def take(
        self, *, read_locked: Callable[[], LockedCheckpoint], clock: Callable[[], datetime],
        pins: IndependentPins | None, request: CutoverRequest, reference: ApprovedReference,
        envelope: NativeEnvelope, envelope_signature: bytes,
        approval: HumanEndorsement, approval_signature: bytes,
    ) -> FixtureReceipt:
        receipt, keys = validate(
            pins=pins, request=request, reference=reference, envelope=envelope,
            envelope_signature=envelope_signature, approval=approval,
            approval_signature=approval_signature, now=clock(),
        )
        assert pins is not None  # validate never issues a receipt without independent pins.
        with self._writer_lock:
            state = read_locked()
            now = clock()
            _utc(now)
            if (
                state.checkpoint != pins.checkpoint or state.quarantined is not True
                or state.unresolved is not False
                or not approval.signed_at <= now < min(envelope.expires_at, approval.expires_at, request.expires_at)
            ):
                raise ValueError("cutover checkpoint, quarantine, pending state, or time changed")
            if any(key in self._consumed for key in keys):
                raise ValueError("attempt, approval, artifact, or checkpoint already consumed")
            self._consumed.update(keys)
            return receipt
