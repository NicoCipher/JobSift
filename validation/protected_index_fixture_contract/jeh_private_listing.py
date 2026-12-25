"""Recipient-only ciphertext for one retained JEH intermediary listing.

No network, workflow or authority issuer. The opening caller must independently
authenticate the exact hosted producer and obtain the expected envelope digest
from that authenticated artifact. A pin constructed from untrusted input is
not that proof; public-key encryption does not authenticate its sender.
"""
from __future__ import annotations

import binascii
import hashlib
import hmac
import os
import re
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.private_link_report import (
    _b64,
    _canonical_x25519_public,
    _context,
    _derive,
    _json,
    _parse,
    _unb64,
    recipient_public_key,
    validate_private_report_recipient,
)
from validation.protected_index_fixture_contract.jeh_feed_once import _SLUG, FEED

VERSION = "private-jeh-retained-listing-v1"
PURPOSE = "isolated-intermediary-listing-coordinate"
BRANCH = "refs/heads/diagnostic/jeh-feed-once-dec25"
ARTIFACT = "jeh-private-retained-listing.enc"
MAX_PAYLOAD_BYTES = 1024
MAX_ENVELOPE_BYTES = 4096
_HEX = re.compile(r"[0-9a-f]+", re.ASCII)
_ERRORS = (InvalidTag, ValueError, TypeError, OverflowError, UnicodeError, binascii.Error,
           RecursionError)


def _require(condition):
    if not condition:
        raise ValueError("private JEH listing rejected")


def _hex(value, length):
    return type(value) is str and len(value) == length and _HEX.fullmatch(value) is not None


@dataclass(frozen=True)
class HostedListingContext:
    run_id: int
    attempt: int
    branch: str
    head_sha: str


@dataclass(frozen=True)
class IndependentProducerPin:
    """Externally authenticated producer evidence; this class cannot establish trust."""

    context: HostedListingContext
    artifact: str
    envelope_sha256: str


@dataclass(frozen=True)
class RetainedListing:
    job_id: str = field(repr=False)
    page_url: str = field(repr=False)


def _binding(context):
    _require(type(context) is HostedListingContext)
    _require(type(context.attempt) is int and context.attempt == 1
             and type(context.branch) is str and context.branch == BRANCH
             and _hex(context.head_sha, 40) and context.head_sha != "0" * 40)
    return {
        **_context(context.run_id, context.attempt),
        "version": VERSION,
        "purpose": PURPOSE,
        "source": "jobseveryhour",
        "feed": FEED,
        "branch": context.branch,
        "head_sha": context.head_sha,
    }


def _listing(value):
    _require(type(value) is RetainedListing)
    slug, page = value.job_id, value.page_url
    _require(type(slug) is str and 1 <= len(slug) <= 200 and _SLUG.fullmatch(slug)
             and type(page) is str and page == f"https://jobseveryhour.com/job/{slug}/")
    return {"job_id": slug, "page_url": page, "feed": FEED}


def retained_listing_from_bytes(raw: bytes) -> RetainedListing:
    """Read precisely the existing carrier's ASCII retained-file serialization."""
    try:
        # Existing _write_private uses sorted keys and the default spaces.
        # No arbitrary alternative JSON or duplicate field encodings accepted.
        import json

        _require(type(raw) is bytes and 1 <= len(raw) <= MAX_PAYLOAD_BYTES)
        obj = json.loads(raw.decode("ascii"))
        _require(type(obj) is dict and set(obj) == {"job_id", "page_url", "feed"}
                 and obj["feed"] == FEED
                 and json.dumps(obj, sort_keys=True).encode("ascii") == raw)
        item = RetainedListing(obj["job_id"], obj["page_url"])
        _listing(item)
        return item
    except _ERRORS:
        raise ValueError("private JEH listing rejected") from None


def validate_recipient(recipient: str, context: HostedListingContext) -> None:
    """Preflight before any later separately authorized feed operation."""
    try:
        _binding(context)
        validate_private_report_recipient(recipient, run_id=context.run_id,
                                          attempt=context.attempt)
    except _ERRORS:
        raise ValueError("private JEH listing rejected") from None


def seal_listing(recipient: str, listing: RetainedListing, *,
                 context: HostedListingContext) -> bytes:
    try:
        validate_recipient(recipient, context)
        plain = _json(_listing(listing))
        _require(len(plain) <= MAX_PAYLOAD_BYTES)
        public = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
        ephemeral = X25519PrivateKey.generate()
        nonce = os.urandom(12)
        header = {**_binding(context), "recipient": recipient,
                  "ephemeral": recipient_public_key(ephemeral), "nonce": _b64(nonce)}
        aad = _json(header)
        ciphertext = AESGCM(_derive(ephemeral, public, aad)).encrypt(nonce, plain, aad)
        envelope = _json({**header, "ciphertext": _b64(ciphertext)})
        _require(len(envelope) <= MAX_ENVELOPE_BYTES)
        return envelope
    except _ERRORS:
        raise ValueError("private JEH listing rejected") from None


def open_listing(private_key: X25519PrivateKey, envelope: bytes, *,
                 independently_authenticated_pin: IndependentProducerPin) -> RetainedListing:
    """Only an externally pinned exact envelope is eligible for decryption."""
    try:
        pin = independently_authenticated_pin
        _require(type(pin) is IndependentProducerPin and type(pin.artifact) is str
                 and pin.artifact == ARTIFACT and _hex(pin.envelope_sha256, 64)
                 and type(envelope) is bytes and 1 <= len(envelope) <= MAX_ENVELOPE_BYTES)
        expected = _binding(pin.context)
        _require(hmac.compare_digest(hashlib.sha256(envelope).hexdigest(), pin.envelope_sha256))
        body = _parse(envelope, MAX_ENVELOPE_BYTES)
        header_keys = set(expected) | {"recipient", "ephemeral", "nonce"}
        _require(set(body) == header_keys | {"ciphertext"}
                 and all(type(body[k]) is type(v) and body[k] == v for k, v in expected.items()))
        recipient = recipient_public_key(private_key)
        _require(type(body["recipient"]) is str and hmac.compare_digest(body["recipient"], recipient))
        peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
        nonce = _unb64(body["nonce"], minimum=12, maximum=12)
        ciphertext = _unb64(body["ciphertext"], minimum=16, maximum=MAX_PAYLOAD_BYTES + 16)
        aad = _json({name: body[name] for name in header_keys})
        plain = AESGCM(_derive(private_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        decoded = _parse(plain, MAX_PAYLOAD_BYTES)
        _require(set(decoded) == {"job_id", "page_url", "feed"} and decoded["feed"] == FEED)
        item = RetainedListing(decoded["job_id"], decoded["page_url"])
        _require(_json(_listing(item)) == plain)
        return item
    except _ERRORS:
        raise ValueError("private JEH listing rejected") from None
