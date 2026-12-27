"""Recipient-only, one-candidate evidence. Never a sender signature or delivery grant.

The projection intentionally omits the description and raw provider payload; it
must not be reconstructed as an inventory Job or used to bypass a fresh full
employer observation and matching. Authenticate artifact provenance separately.
"""
from __future__ import annotations

import binascii
import hmac
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from job_scout.private_link_report import (
    _b64,
    _canonical_x25519_public,
    _derive,
    _json,
    _parse,
    _unb64,
    private_report_url_allowed,
    recipient_public_key,
    validate_private_report_recipient,
)

MAX_DELIVERY_PAYLOAD_BYTES = 12 * 1024
MAX_DELIVERY_ENVELOPE_BYTES = 18 * 1024
_CONTEXT = {"version", "purpose", "run_id", "attempt", "head_sha", "recipient", "ephemeral", "nonce"}


def _fail():
    raise ValueError("private delivery evidence rejected")


def utc_text(value: datetime) -> str:
    if value.utcoffset() is None:
        _fail()
    return value.astimezone(UTC).isoformat()


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if utc_text(parsed) != value:
        _fail()
    return parsed


def _text(value: str | None, maximum: int = 512) -> None:
    if value is not None and (not 1 <= len(value) <= maximum or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        _fail()


class PrivateJobProjection(BaseModel):
    """Exact small normalized observation; never a complete Job."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: str
    source: Literal["lever", "smartrecruiters"]
    source_job_id: str
    source_board_id: str
    title: str
    company: str
    employer_id: str | None
    job_url: str
    canonical_url: str
    apply_url: str
    location_text: str | None
    country: str | None
    eligible_countries: tuple[str, ...]
    region: str | None
    remote_status: Literal["remote"]
    employment_type: str | None
    seniority: str | None
    posted_at: str
    discovered_at: str
    last_seen_at: str
    content_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    discovered_via: str
    lever_recurring_attendance: bool

    def matches_url(self, url: str) -> bool:
        if not private_report_url_allowed(self.source, url):
            return False
        parsed = urlsplit(url)
        parts = parsed.path.strip("/").split("/")
        if self.source == "lever":
            instance, _, site = self.source_board_id.partition(":")
            return (parsed.hostname == {"global": "jobs.lever.co", "eu": "jobs.eu.lever.co"}.get(instance)
                    and parts[0] == site and parts[1] == self.source_job_id)
        return (parts[0].casefold() == self.source_board_id.casefold()
                and parts[1].split("-", 1)[0] == self.source_job_id)

    @model_validator(mode="after")
    def validate_projection(self):
        for value in (self.id, self.source_job_id, self.source_board_id, self.title, self.company,
                      self.employer_id, self.location_text, self.country, self.region,
                      self.employment_type, self.seniority, self.discovered_via):
            _text(value)
        if (self.job_url != self.canonical_url or not all(
                self.matches_url(url) for url in (self.job_url, self.canonical_url, self.apply_url))
                or not 1 <= len(self.eligible_countries) <= 40
                or tuple(sorted(set(self.eligible_countries))) != self.eligible_countries
                or "United States" not in self.eligible_countries
                or (self.country is not None and self.country not in self.eligible_countries)
                or (self.source != "lever" and self.lever_recurring_attendance)):
            _fail()
        for country in self.eligible_countries:
            _text(country, 100)
        for value in (self.posted_at, self.discovered_at, self.last_seen_at):
            _time(value)
        return self


class PrivateDeliveryEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    job: PrivateJobProjection = Field(repr=False)
    source: Literal["headcountlabs"]
    source_record_id: str = Field(repr=False)
    region: Literal["us"]
    client_id: str
    brief_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    matcher_version: str
    decision: Literal["strong_match"]
    match_evaluated_at: str
    detail_observed_at: str
    form_observed_at: str
    form_url: str = Field(repr=False)
    form_requests: int = Field(ge=1, le=2)
    form_body_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    requires_employer_recheck: Literal[True]

    @model_validator(mode="after")
    def validate_observation(self):
        for value in (self.source_record_id, self.client_id, self.matcher_version):
            _text(value, 256)
        detail, form, match = (_time(self.detail_observed_at), _time(self.form_observed_at),
                               _time(self.match_evaluated_at))
        posted = _time(self.job.posted_at)
        if (not posted <= detail <= match <= form <= posted + timedelta(hours=72)
                or not self.job.matches_url(self.form_url)
                or self.requires_employer_recheck is not True):
            _fail()
        return self


class PrivateTargetedBoardEvidence(PrivateDeliveryEvidence):
    """Separate offline targeted-board witness, never accepted by HCL delivery."""
    source: Literal["targeted_lever_board"]

    @model_validator(mode="after")
    def validate_targeted_board(self):
        if (self.job.source != "lever" or self.job.source_board_id != "global:aledade"
                or self.source_record_id != f"lever:global:aledade:{self.job.source_job_id}"):
            _fail()
        return self


def _context(run_id: int, attempt: int, head_sha: str) -> dict:
    if (type(run_id) is not int or not 1 <= run_id < 10**19 or type(attempt) is not int or attempt != 1
            or type(head_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", head_sha) is None
            or head_sha == "0" * 40):
        _fail()
    return {"version": "private-delivery-evidence-v1", "purpose": "single-us-employer-observation",
            "run_id": run_id, "attempt": attempt, "head_sha": head_sha}


def _typed_context(model, run_id, attempt, head_sha):
    context = _context(run_id, attempt, head_sha)
    if model is PrivateTargetedBoardEvidence:
        context["purpose"] = "single-us-targeted-board-observation"
    elif model is not PrivateDeliveryEvidence:
        _fail()
    return context


def _validate_header(body, *, recipient, run_id, attempt, head_sha, model=PrivateDeliveryEvidence):
    expected = _typed_context(model, run_id, attempt, head_sha)
    if (set(body) != _CONTEXT | {"ciphertext"}
            or any(type(body[k]) is not type(v) or body[k] != v for k, v in expected.items())
            or type(body["recipient"]) is not str or not hmac.compare_digest(body["recipient"], recipient)):
        _fail()
    peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
    nonce = _unb64(body["nonce"], minimum=12, maximum=12)
    ciphertext = _unb64(body["ciphertext"], minimum=16, maximum=MAX_DELIVERY_PAYLOAD_BYTES + 16)
    return peer, nonce, ciphertext


def validate_private_delivery_envelope(envelope: bytes, recipient: str, *, run_id: int, attempt: int, head_sha: str) -> None:
    """Producer structural validation only; not sender authentication or delivery."""
    _validate_envelope(PrivateDeliveryEvidence, envelope, recipient, run_id=run_id, attempt=attempt, head_sha=head_sha)


def validate_private_targeted_board_envelope(envelope: bytes, recipient: str, *, run_id: int, attempt: int, head_sha: str) -> None:
    _validate_envelope(PrivateTargetedBoardEvidence, envelope, recipient, run_id=run_id, attempt=attempt, head_sha=head_sha)


def _validate_envelope(model, envelope, recipient, *, run_id, attempt, head_sha):
    try:
        validate_private_report_recipient(recipient, run_id=run_id, attempt=attempt)
        body = _parse(envelope, MAX_DELIVERY_ENVELOPE_BYTES)
        peer, _, _ = _validate_header(body, recipient=recipient, run_id=run_id, attempt=attempt, head_sha=head_sha, model=model)
        X25519PrivateKey.generate().exchange(peer)
    except (ValueError, TypeError, OverflowError, UnicodeError, binascii.Error, RecursionError):
        _fail()


def seal_private_delivery_evidence(recipient: str, evidence: PrivateDeliveryEvidence, *, run_id: int, attempt: int, head_sha: str) -> bytes:
    return _seal_evidence(PrivateDeliveryEvidence, recipient, evidence, run_id=run_id, attempt=attempt, head_sha=head_sha)


def seal_private_targeted_board_evidence(recipient: str, evidence: PrivateTargetedBoardEvidence, *, run_id: int, attempt: int, head_sha: str) -> bytes:
    return _seal_evidence(PrivateTargetedBoardEvidence, recipient, evidence, run_id=run_id, attempt=attempt, head_sha=head_sha)


def _seal_evidence(model, recipient, evidence, *, run_id, attempt, head_sha):
    try:
        if type(evidence) is not model:
            _fail()
        raw = _json(evidence.model_dump(mode="json"))
        if len(raw) > MAX_DELIVERY_PAYLOAD_BYTES:
            _fail()
        # Revalidate canonical JSON to reject model_construct bypasses.
        checked = model.model_validate_json(raw)
        if _json(checked.model_dump(mode="json")) != raw:
            _fail()
        public = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
        ephemeral = X25519PrivateKey.generate()
        nonce = os.urandom(12)
        header = {**_typed_context(model, run_id, attempt, head_sha), "recipient": recipient,
                  "ephemeral": recipient_public_key(ephemeral), "nonce": _b64(nonce)}
        aad = _json(header)
        encrypted = AESGCM(_derive(ephemeral, public, aad)).encrypt(nonce, raw, aad)
        envelope = _json({**header, "ciphertext": _b64(encrypted)})
        if len(envelope) > MAX_DELIVERY_ENVELOPE_BYTES:
            _fail()
        return envelope
    except (ValueError, TypeError, OverflowError, UnicodeError, binascii.Error, RecursionError, ValidationError):
        _fail()


def open_private_delivery_evidence(private_key: X25519PrivateKey, envelope: bytes, *, run_id: int, attempt: int, head_sha: str) -> PrivateDeliveryEvidence:
    """Recipient decrypts only independently authenticated exact run/head/attempt."""
    return _open_evidence(PrivateDeliveryEvidence, private_key, envelope, run_id=run_id, attempt=attempt, head_sha=head_sha)


def open_private_targeted_board_evidence(private_key: X25519PrivateKey, envelope: bytes, *, run_id: int, attempt: int, head_sha: str) -> PrivateTargetedBoardEvidence:
    return _open_evidence(PrivateTargetedBoardEvidence, private_key, envelope, run_id=run_id, attempt=attempt, head_sha=head_sha)


def _open_evidence(model, private_key, envelope, *, run_id, attempt, head_sha):
    try:
        body = _parse(envelope, MAX_DELIVERY_ENVELOPE_BYTES)
        peer, nonce, ciphertext = _validate_header(
            body, recipient=recipient_public_key(private_key), run_id=run_id, attempt=attempt, head_sha=head_sha, model=model,
        )
        aad = _json({name: body[name] for name in _CONTEXT})
        raw = AESGCM(_derive(private_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        _parse(raw, MAX_DELIVERY_PAYLOAD_BYTES)
        evidence = model.model_validate_json(raw)
        if _json(evidence.model_dump(mode="json")) != raw:
            _fail()
        return evidence
    except (InvalidTag, ValueError, TypeError, OverflowError, UnicodeError, binascii.Error, RecursionError, ValidationError):
        _fail()
