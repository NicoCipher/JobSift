"""One-time recipient envelope for the exact private display pin only.

Uses existing private-report crypto; recipient encryption is not a sender
signature. The opener must independently authenticate the protected run/job
and single output, then match the expected profile and prepared pin digest.
No provisioning key, worksheet IDs or additional state leaves the worker.
"""
import hashlib
import hmac
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.private_link_report import (
    _b64,
    _canonical_x25519_public,
    _derive,
    _json,
    _parse,
    _unb64,
    recipient_public_key,
)

PIN_MARKER = "JOBSIFT_CANONICAL_DISPLAY_PIN_CIPHERTEXT="
_VERSION = "canonical-display-pin-v1"
_PURPOSE = "one-read-only-profile-display-pin"
_FIELDS = {"runId", "headSha", "profileId", "pinSha256", "clientName", "destinationName"}
_HEADER = {"version", "purpose", "run_id", "head_sha", "attempt", "recipient", "ephemeral", "nonce"}


def _hold():
    raise ValueError("canonical display pin held") from None


def validate_recipient(recipient, digest):
    """Verify canonical public key/digest and reject low-order before any I/O."""
    try:
        if (
            type(recipient) is not str
            or type(digest) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not hmac.compare_digest(hashlib.sha256(recipient.encode("ascii")).hexdigest(), digest)
        ):
            _hold()
        public = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
        # The exchange helper rejects low-order/null shared secret inputs.
        _derive(X25519PrivateKey.generate(), public, b"canonical-display-pin-preflight-v1")
        return public
    except (ValueError, TypeError, UnicodeError, OverflowError):
        _hold()


def _binding(run_id, head_sha, attempt):
    if (
        type(run_id) is not str or not re.fullmatch(r"[1-9][0-9]{0,15}", run_id)
        or type(head_sha) is not str or not re.fullmatch(r"[0-9a-f]{40}", head_sha)
        or type(attempt) is not int or attempt != 1
    ):
        _hold()
    return {"version": _VERSION, "purpose": _PURPOSE, "run_id": run_id,
            "head_sha": head_sha, "attempt": attempt}


def _payload(value, *, run_id, head_sha, profile_id, pin_sha256):
    if (
        type(value) is not dict or set(value) != _FIELDS
        or value["runId"] != run_id or value["headSha"] != head_sha
        or type(profile_id) is not str or not re.fullmatch(r"[0-9a-f]{16}", profile_id)
        or type(pin_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", pin_sha256)
        or value["profileId"] != profile_id or value["pinSha256"] != pin_sha256
    ):
        _hold()
    for name, maximum in (("clientName", 120), ("destinationName", 160)):
        label = value[name]
        if (type(label) is not str or not 1 <= len(label) <= maximum
                or label != label.strip() or any(ord(char) < 32 or ord(char) == 127 for char in label)):
            _hold()
    raw = _json(value)
    if len(raw) > 4096:
        _hold()
    return raw


def seal_display_pin(recipient, digest, value, *, run_id, head_sha, attempt, profile_id, pin_sha256):
    try:
        binding = _binding(run_id, head_sha, attempt)
        public = validate_recipient(recipient, digest)
        raw = _payload(value, run_id=run_id, head_sha=head_sha, profile_id=profile_id, pin_sha256=pin_sha256)
        ephemeral = X25519PrivateKey.generate()
        nonce = os.urandom(12)
        header = {**binding, "recipient": recipient, "ephemeral": recipient_public_key(ephemeral),
                  "nonce": _b64(nonce)}
        aad = _json(header)
        ciphertext = AESGCM(_derive(ephemeral, public, aad)).encrypt(nonce, raw, aad)
        envelope = _json({**header, "ciphertext": _b64(ciphertext)})
        marker = PIN_MARKER + _b64(envelope)
        if len(envelope) > 6000 or len(marker) > 8192:
            _hold()
        return marker
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        _hold()


def open_display_pin(private_key, marker, *, run_id, head_sha, attempt, profile_id, pin_sha256):
    try:
        binding = _binding(run_id, head_sha, attempt)
        if type(marker) is not str or not marker.startswith(PIN_MARKER) or len(marker) > 8192:
            _hold()
        envelope = _parse(_unb64(marker[len(PIN_MARKER):], minimum=1, maximum=6000), 6000)
        if (
            set(envelope) != _HEADER | {"ciphertext"}
            or any(type(envelope[name]) is not type(value) or envelope[name] != value
                   for name, value in binding.items())
            or type(envelope["recipient"]) is not str
            or not hmac.compare_digest(envelope["recipient"], recipient_public_key(private_key))
        ):
            _hold()
        peer = _canonical_x25519_public(_unb64(envelope["ephemeral"], minimum=32, maximum=32))
        nonce = _unb64(envelope["nonce"], minimum=12, maximum=12)
        aad = _json({name: envelope[name] for name in _HEADER})
        ciphertext = _unb64(envelope["ciphertext"], minimum=16, maximum=4096)
        raw = AESGCM(_derive(private_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        value = _parse(raw, 4096)
        if _payload(value, run_id=run_id, head_sha=head_sha, profile_id=profile_id, pin_sha256=pin_sha256) != raw:
            _hold()
        return value
    except (InvalidTag, ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        _hold()
