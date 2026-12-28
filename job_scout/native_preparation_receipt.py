"""Distinct recipient-only native prepared receipt, not a permission or signature.

A trusted counted native launcher must call seal only after the exact committed
generation, session and physical relay all close successfully. Opening this
envelope authenticates its contents to the recipient; protected run/artifact
provenance and a separate current release authorization are still mandatory.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.managed_receipt_release import (
    ManagedAutomaticReleaseApproval,
    ManagedReleaseApproval,
)
from job_scout.native_prepared_proof import (
    _NATIVE,
    NativePreparationProjection,
    NativePreparedProof,
    native_target_digest,
)
from job_scout.neon_provider_backed_pilot import MAX_PILOT_BYTES, _digest, _hold
from job_scout.private_link_report import (
    _b64,
    _canonical_x25519_public,
    _derive,
    _json,
    _parse,
    _unb64,
    recipient_public_key,
    validate_private_report_recipient,
)
from job_scout.storage.shared_index_journal import _sha

_MAX_RECEIPT = 8192
_MAX_ENVELOPE = 16384


@dataclass(frozen=True, repr=False)
class NativePreparationReceiptPin:
    run_id: int
    head_sha: str
    attempt: int
    protected_scope_sha256: str
    registry_sha256: str
    reservation_id: str
    reservation_sha256: str
    profile_control_sha256: str
    recipient_sha256: str
    approved_at: datetime
    deadline: datetime
    max_bytes: int


def _utc(at):
    return type(at) is datetime and at.tzinfo is UTC


def _time(raw):
    if type(raw) is not str:
        _hold()
    at = datetime.fromisoformat(raw)
    if not _utc(at) or at.isoformat() != raw:
        _hold()
    return at


def _header(pin, recipient, mode="review"):
    if (
        mode not in ("review", "auto")
        or type(pin) is not NativePreparationReceiptPin or type(pin.run_id) is not int or pin.run_id < 1
        or type(pin.attempt) is not int or pin.attempt != 1 or not _sha(pin.head_sha,40)
        or not all(_sha(x,64) for x in (pin.protected_scope_sha256,pin.registry_sha256,
            pin.reservation_sha256,pin.profile_control_sha256,pin.recipient_sha256))
        or str(UUID(pin.reservation_id,version=4)) != pin.reservation_id
        or type(pin.max_bytes) is not int or not 0 < pin.max_bytes <= MAX_PILOT_BYTES
        or not _utc(pin.approved_at) or not _utc(pin.deadline)
        or not pin.approved_at < pin.deadline <= pin.approved_at+timedelta(minutes=10)
        or type(recipient) is not str or hashlib.sha256(recipient.encode()).hexdigest() != pin.recipient_sha256
    ):
        _hold()
    validate_private_report_recipient(recipient,run_id=pin.run_id,attempt=pin.attempt)
    return {"version":"native-automatic-prepared-receipt-v2" if mode == "auto" else "native-prepared-receipt-v1","purpose":"committed-native-generation-not-release",
        "pin_sha256":_digest(asdict(pin)),"run_id":pin.run_id,"head_sha":pin.head_sha,
        "attempt":pin.attempt,"recipient":recipient}


def _payload(pin, projection, sealed_at, counted_bytes, mode="review"):
    if type(projection) is not NativePreparationProjection:
        _hold()
    target, proof = projection.target, projection.proof
    if (
        mode not in ("review", "auto")
        or type(target) is not (ManagedAutomaticReleaseApproval if mode == "auto" else ManagedReleaseApproval)
        or type(proof) is not NativePreparedProof
        or type(counted_bytes) is not int or not 0 < counted_bytes <= pin.max_bytes
        or not _utc(sealed_at) or not pin.approved_at <= sealed_at < pin.deadline
        or target.action not in ("append_one","append_one_with_date")
        or delivery_profile_control_id(target.client_id,target.destination_id) != target.profile_id
        or type(target.sheet_id) is not int or target.sheet_id < 0
        or not all(type(v) is str and v and len(v)<=512 for v in (
            target.client_id,target.profile_id,target.destination_id,target.spreadsheet_id,
            target.batch_id,target.generation_id,target.evaluation_id,proof.board,proof.provider_posting_id))
        or proof.source not in _NATIVE
        or (proof.source!="recruitee" and proof.earliest_publication_at!=proof.latest_publication_at)
        or not all(_sha(v,64) for v in (target.destination_sha256,projection.brief_sha256,
            projection.target_sha256,proof.proof_sha256,proof.candidate_sha256))
        or type(projection.brief_revision) is not int or projection.brief_revision < 1
        or (projection.registry_sha256,projection.reservation_id,projection.reservation_sha256,
            projection.profile_control_sha256) != (pin.registry_sha256,pin.reservation_id,
                pin.reservation_sha256,pin.profile_control_sha256)
        or not all(_utc(at) for at in (target.expires_at,proof.earliest_publication_at,proof.latest_publication_at,
            proof.verified_at,proof.deadline))
        or not proof.earliest_publication_at <= proof.latest_publication_at <= proof.verified_at <= sealed_at
        < proof.deadline <= min(target.expires_at,proof.verified_at+timedelta(hours=6),
                                proof.earliest_publication_at+timedelta(hours=72))
        or (proof.observation_expires_at is not None and (
            not _utc(proof.observation_expires_at) or proof.deadline > proof.observation_expires_at))
        or projection.target_sha256 != native_target_digest(target)
    ):
        _hold()
    data=asdict(projection)
    data["target"]["expires_at"]=target.expires_at.isoformat()
    for name in ("earliest_publication_at","latest_publication_at","verified_at","observation_expires_at","deadline"):
        value=getattr(proof,name)
        data["proof"][name]=value.isoformat() if value is not None else None
    raw=_json({"projection":data,"sealed_at":sealed_at.isoformat(),"counted_bytes":counted_bytes})
    if len(raw)>_MAX_RECEIPT:
        _hold()
    return raw


def seal_native_preparation(pin, projection, recipient, sealed_at, counted_bytes, *, mode="review"):
    """Trusted post-close caller only; never returns raw private evidence."""
    try:
        header=_header(pin,recipient,mode)
        payload=_payload(pin,projection,sealed_at,counted_bytes,mode)
        public=_canonical_x25519_public(_unb64(recipient,minimum=32,maximum=32))
        ephemeral=X25519PrivateKey.generate()
        nonce=os.urandom(12)
        header.update(ephemeral=recipient_public_key(ephemeral),nonce=_b64(nonce))
        aad=_json(header)
        envelope=_json({**header,"ciphertext":_b64(AESGCM(_derive(ephemeral,public,aad)).encrypt(nonce,payload,aad))})
        if len(envelope)>_MAX_ENVELOPE:
            _hold()
        return envelope
    except Exception:  # noqa: BLE001 -- static hold, no private fields.
        _hold()


def open_native_preparation(pin, recipient_key, envelope, now, *, mode="review"):
    """Exact independently pinned stage artifact only; never grants release."""
    try:
        recipient=recipient_public_key(recipient_key)
        expected=_header(pin,recipient,mode)
        target_type = ManagedAutomaticReleaseApproval if mode == "auto" else ManagedReleaseApproval
        body=_parse(envelope,_MAX_ENVELOPE)
        if set(body)!=set(expected)|{"ephemeral","nonce","ciphertext"} or any(
            type(body[k]) is not type(v) or body[k]!=v for k,v in expected.items()
        ):
            _hold()
        peer=_canonical_x25519_public(_unb64(body["ephemeral"],minimum=32,maximum=32))
        nonce=_unb64(body["nonce"],minimum=12,maximum=12)
        ciphertext=_unb64(body["ciphertext"],minimum=16,maximum=_MAX_RECEIPT+16)
        aad=_json({k:v for k,v in body.items() if k!="ciphertext"})
        raw=AESGCM(_derive(recipient_key,peer,aad)).decrypt(nonce,ciphertext,aad)
        decoded=_parse(raw,_MAX_RECEIPT)
        if set(decoded)!={"projection","sealed_at","counted_bytes"}:
            _hold()
        data=decoded["projection"]
        if type(data) is not dict or set(data)!={f.name for f in fields(NativePreparationProjection)}:
            _hold()
        for name,model in (("target",target_type),("proof",NativePreparedProof)):
            if type(data[name]) is not dict or set(data[name])!={f.name for f in fields(model)}:
                _hold()
        target=data["target"]
        target["expires_at"]=_time(target["expires_at"])
        proof=data["proof"]
        for name in ("earliest_publication_at","latest_publication_at","verified_at","observation_expires_at","deadline"):
            if name!="observation_expires_at" or proof[name] is not None:
                proof[name]=_time(proof[name])
        data["target"]=target_type(**target)
        data["proof"]=NativePreparedProof(**proof)
        projection=NativePreparationProjection(**data)
        sealed_at=_time(decoded["sealed_at"])
        if (_payload(pin,projection,sealed_at,decoded["counted_bytes"],mode)!=raw or not _utc(now)
                or not sealed_at<=now<projection.proof.deadline):
            _hold()
        return projection
    except Exception:  # noqa: BLE001 -- no decrypted private fields in errors.
        _hold()
