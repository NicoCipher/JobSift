"""Local prototype: recipient-only JEH coordinate schema evidence, no transport.

A future producer must independently preflight its public recipient and exact
run, then call this only after the bounded MCP sequence and any cleanup pass.
No field names, candidate value, or plaintext artifact go to a public log.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.private_link_report import (
    _b64, _canonical_x25519_public, _context, _derive, _json, _parse,
    _unb64, recipient_public_key, validate_private_report_recipient,
)
from validation.protected_index_fixture_contract import jeh_combined_schema as schema
from validation.protected_index_fixture_contract import jeh_feed_once as feed

VERSION = "private-jeh-coordinate-schema-v1"
PURPOSE = "isolated-jeh-structured-coordinate-observation"
BRANCH = "refs/heads/diagnostic/jeh-feed-mcp-once-dec25"
ARTIFACT = "jeh-private-coordinate-schema.enc"
MAX_PAYLOAD = 2048
MAX_ENVELOPE = 6144
_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z", re.ASCII)
_HEX = re.compile(r"[0-9a-f]+\Z", re.ASCII)


def require(condition):
    if not condition:
        raise ValueError("private JEH coordinate schema held")


def valid_hex(value, length):
    return type(value) is str and len(value) == length and _HEX.fullmatch(value) is not None


@dataclass(frozen=True)
class Context:
    run_id: int
    attempt: int
    branch: str
    head_sha: str
    operation: str = "schema_and_get_job"


@dataclass(frozen=True)
class IndependentPin:
    """External authenticated producer/artifact evidence, not self-attestation."""
    context: Context
    artifact: str
    envelope_sha256: str


@dataclass(frozen=True)
class Observation:
    # Exact observed top-level keys for the only literal candidate and echo.
    candidate_field: str = field(repr=False)
    listing_echo_field: str = field(repr=False)
    candidate_url: str = field(repr=False)
    provider: str


def _binding(context):
    require(type(context) is Context and type(context.attempt) is int and context.attempt == 1
            and context.branch == BRANCH and valid_hex(context.head_sha, 40)
            and context.head_sha != "0" * 40
            and type(context.operation) is str and context.operation in {"schema_and_get_job", "standalone_search_get_job"})
    return {**_context(context.run_id, context.attempt), "version": VERSION,
            "purpose": PURPOSE, "source": "jobseveryhour", "operation": context.operation,
            **({"feed":feed.FEED} if context.operation == "schema_and_get_job" else {"origin":schema.SEARCH_ORIGIN}), "branch": context.branch, "head_sha": context.head_sha}


def _payload(value):
    require(type(value) is Observation and type(value.candidate_field) is str
            and type(value.listing_echo_field) is str and _FIELD.fullmatch(value.candidate_field)
            and _FIELD.fullmatch(value.listing_echo_field)
            and value.candidate_field != value.listing_echo_field
            and type(value.provider) is str and value.provider in {"greenhouse", "lever", "smartrecruiters"}
            and schema._candidate_provider(value.candidate_url) == value.provider)
    return {"candidate_field": {"path": [value.candidate_field], "type": "string"},
            "listing_echo_field": {"path": [value.listing_echo_field], "type": "string"},
            "candidate_url": value.candidate_url, "provider": value.provider,
            "listing_echo_observed": True, "employer_verified": False,
            "delivery_authorized": False}


def observe_fields(structured, retained, *, operation="schema_and_get_job"):
    """Return only the two actual field coordinates, no other job data.

    The original listing's raw ID/URL is discarded after literal echo comparison.
    An observed echo is not an authoritative output identity or an employer check.
    """
    require(type(structured) is dict and type(retained) is dict
            and ((operation == "schema_and_get_job" and set(retained) == {"job_id", "page_url", "feed"} and retained["feed"] == feed.FEED)
                 or (operation == "standalone_search_get_job" and set(retained) == {"job_id", "page_url", "origin"} and retained["origin"] == schema.SEARCH_ORIGIN))
            and type(retained["job_id"]) is str and len(retained["job_id"]) <= 200
            and feed._SLUG.fullmatch(retained["job_id"])
            and retained["page_url"] == f"https://jobseveryhour.com/job/{retained['job_id']}/")
    status, _ = schema.coordinate_shape(structured, retained)
    if status != "one_literal_candidate_and_listing_echo":
        return None
    candidates = [(key, value) for key, value in structured.items()
                  if schema._candidate_provider(value) is not None]
    echoes = [key for key, value in structured.items() if value == retained["page_url"]]
    require(len(candidates) == 1 and len(echoes) == 1)
    key, url = candidates[0]
    # Even selected metadata must be ordinary top-level schema names, not an
    # arbitrary path, URL, control sequence, raw listing identifier or title.
    require(type(key) is str and type(echoes[0]) is str and _FIELD.fullmatch(key)
            and _FIELD.fullmatch(echoes[0]) and retained["job_id"] not in {key, echoes[0]})
    item = Observation(key, echoes[0], url, schema._candidate_provider(url))
    _payload(item)
    return item


def validate_recipient(recipient, context):
    _binding(context)
    validate_private_report_recipient(recipient, run_id=context.run_id, attempt=context.attempt)


def seal_observation(recipient, observation, *, context):
    try:
        validate_recipient(recipient, context)
        plain = _json(_payload(observation))
        require(len(plain) <= MAX_PAYLOAD)
        peer = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
        ephemeral = X25519PrivateKey.generate()
        nonce = os.urandom(12)
        header = {**_binding(context), "recipient": recipient,
                  "ephemeral": recipient_public_key(ephemeral), "nonce": _b64(nonce)}
        aad = _json(header)
        body = AESGCM(_derive(ephemeral, peer, aad)).encrypt(nonce, plain, aad)
        envelope = _json({**header, "ciphertext": _b64(body)})
        require(len(envelope) <= MAX_ENVELOPE)
        return envelope
    except (InvalidTag, ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        raise ValueError("private JEH coordinate schema held") from None


def open_observation(private_key, envelope, *, independently_authenticated_pin):
    try:
        pin = independently_authenticated_pin
        require(type(pin) is IndependentPin and pin.artifact == ARTIFACT
                and valid_hex(pin.envelope_sha256, 64) and type(envelope) is bytes
                and 1 <= len(envelope) <= MAX_ENVELOPE)
        expected = _binding(pin.context)
        require(hmac.compare_digest(hashlib.sha256(envelope).hexdigest(), pin.envelope_sha256))
        body = _parse(envelope, MAX_ENVELOPE)
        header_fields = set(expected) | {"recipient", "ephemeral", "nonce"}
        require(set(body) == header_fields | {"ciphertext"}
                and all(type(body[k]) is type(v) and body[k] == v for k, v in expected.items()))
        recipient = recipient_public_key(private_key)
        require(type(body["recipient"]) is str and hmac.compare_digest(body["recipient"], recipient))
        peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
        nonce = _unb64(body["nonce"], minimum=12, maximum=12)
        ciphertext = _unb64(body["ciphertext"], minimum=16, maximum=MAX_PAYLOAD + 16)
        aad = _json({k: body[k] for k in header_fields})
        plain = AESGCM(_derive(private_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        value = _parse(plain, MAX_PAYLOAD)
        fields = []
        for name in ("candidate_field", "listing_echo_field"):
            item = value[name]
            require(type(item) is dict and set(item) == {"path", "type"}
                    and type(item["path"]) is list and len(item["path"]) == 1 and item["type"] == "string")
            fields.append(item["path"][0])
        observation = Observation(*fields, value["candidate_url"], value["provider"])
        require(_json(_payload(observation)) == plain)
        return observation
    except (InvalidTag, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
        raise ValueError("private JEH coordinate schema held") from None
