"""Synthetic exact retained listing codec; no live transport or key setup."""
import hashlib
import json
from dataclasses import replace

import pytest

from job_scout.private_link_report import (
    _b64,
    generate_recipient_key,
    recipient_public_key,
)
from validation.protected_index_fixture_contract import jeh_private_listing as codec

CTX = codec.HostedListingContext(123, 1, codec.BRANCH, "b" * 40)
SLUG = "synthetic-private-canary"
PAGE = f"https://jobseveryhour.com/job/{SLUG}/"
ITEM = codec.RetainedListing(SLUG, PAGE)


def pin(envelope, **changes):
    return replace(codec.IndependentProducerPin(
        CTX, codec.ARTIFACT, hashlib.sha256(envelope).hexdigest()), **changes)


def sealed():
    key = generate_recipient_key()
    envelope = codec.seal_listing(recipient_public_key(key), ITEM, context=CTX)
    return key, envelope


def test_exact_carrier_retained_file_roundtrip_without_public_listing():
    retained = json.dumps({"job_id": SLUG, "page_url": PAGE, "feed": codec.FEED},
                          sort_keys=True).encode("ascii")
    item = codec.retained_listing_from_bytes(retained)
    key, envelope = sealed()
    assert item == ITEM == codec.open_listing(key, envelope, independently_authenticated_pin=pin(envelope))
    assert SLUG not in repr(item) and PAGE not in repr(item)
    assert SLUG.encode() not in envelope and PAGE.encode() not in envelope
    assert len(envelope) < codec.MAX_ENVELOPE_BYTES
    second = codec.seal_listing(recipient_public_key(key), item, context=CTX)
    assert second != envelope
    # Same recipient can be targeted by any sender; exact independently
    # obtained original digest must reject this substitute.
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.open_listing(key, second, independently_authenticated_pin=pin(envelope))


@pytest.mark.parametrize("changes", [
    {"run_id": True}, {"run_id": 0}, {"attempt": True}, {"attempt": 2},
    {"branch": "refs/heads/main"}, {"head_sha": "B"*40}, {"head_sha": "0"*40},
    {"head_sha": None},
])
def test_invalid_preflight_context(changes):
    key = generate_recipient_key()
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.validate_recipient(recipient_public_key(key), replace(CTX, **changes))


@pytest.mark.parametrize("changes", [{"run_id": 124}, {"attempt": 2}, {"head_sha": "a"*40},
                                     {"branch": "refs/heads/main"}])
def test_pinned_context_not_replaced_by_envelope(changes):
    key, envelope = sealed()
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.open_listing(key, envelope, independently_authenticated_pin=pin(
            envelope, context=replace(CTX, **changes)))


@pytest.mark.parametrize("value", [
    codec.RetainedListing("other", PAGE), codec.RetainedListing(SLUG, PAGE+"?x=1"),
    codec.RetainedListing("UPPER", "https://jobseveryhour.com/job/UPPER/"),
    codec.RetainedListing("a"*201, "https://jobseveryhour.com/job/"+"a"*201+"/"),
    codec.RetainedListing(True, PAGE), codec.RetainedListing(SLUG, "https://wrong.invalid/"),
    codec.RetainedListing(SLUG, PAGE.replace(".com", ".com:443")),
])
def test_never_synthesize_or_accept_noncanonical_intermediary(value):
    key = generate_recipient_key()
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.seal_listing(recipient_public_key(key), value, context=CTX)


@pytest.mark.parametrize("raw", [
    b"{}", b"not json", b"x"*1025, b'{"feed":1,"feed":2}',
    json.dumps({"job_id": SLUG, "page_url": PAGE, "feed": codec.FEED,
                "title": "private"}, sort_keys=True).encode(),
    json.dumps({"job_id": SLUG, "page_url": PAGE, "feed": "wrong"}, sort_keys=True).encode(),
])
def test_exact_retained_schema(raw):
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.retained_listing_from_bytes(raw)


def test_wrong_recipient_and_invalid_public_key():
    _key, envelope = sealed()
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.open_listing(generate_recipient_key(), envelope,
                           independently_authenticated_pin=pin(envelope))
    for raw in ("invalid!", _b64(b"\0"*32), _b64(b"\xff"*32)):
        with pytest.raises(ValueError, match="^private JEH listing rejected$"):
            codec.validate_recipient(raw, CTX)


@pytest.mark.parametrize("changes", [
    {"artifact": "wrong"}, {"envelope_sha256": "0"*64},
    {"envelope_sha256": None}, {"context": None},
])
def test_malformed_or_mismatched_producer_pin(changes):
    key, envelope = sealed()
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.open_listing(key, envelope, independently_authenticated_pin=pin(envelope, **changes))


@pytest.mark.parametrize("changes", [
    {"purpose": "wrong"}, {"source": "pegel"}, {"feed": "wrong"},
    {"ciphertext": _b64(b"\0"*32)}, {"nonce": _b64(b"\0"*12)},
    {"unexpected": "private"}, {"ephemeral": _b64(b"\0"*32)},
])
def test_tamper_even_if_digest_recomputed(changes):
    key, envelope = sealed()
    obj = json.loads(envelope)
    obj.update(changes)
    tampered = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises(ValueError, match="^private JEH listing rejected$"):
        codec.open_listing(key, tampered, independently_authenticated_pin=pin(tampered))


def test_missing_pin_and_oversize():
    key, envelope = sealed()
    for value, witness in ((envelope, None), (b"x"*4097, pin(b"x"*4097))):
        with pytest.raises(ValueError, match="^private JEH listing rejected$"):
            codec.open_listing(key, value, independently_authenticated_pin=witness)


def test_existing_one_get_fixture_retains_exact_pair_for_encrypted_handoff(tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    import httpx

    from validation.protected_index_fixture_contract import jeh_feed_once as feed

    now = datetime(2026, 12, 25, 19, tzinfo=UTC)
    tmp_path.chmod(0o700)
    claim = tmp_path / feed.CLAIM_FILE
    claim.write_text(json.dumps({
        "version": "jeh-one-shot-feed-v1", "feed": feed.FEED,
        "claim_id": str(uuid4()), "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
    }))
    claim.chmod(0o600)
    calls = []

    def transport(request):
        calls.append(request)
        assert request.method == "GET" and str(request.url) == feed.FEED
        return httpx.Response(200, json={"jobs": [{"id": SLUG, "url": PAGE,
                                                  "title": "raw-source-private-title"}]})

    result = feed.run_fixture(httpx.MockTransport(transport), claim_dir=tmp_path,
                              now=now, enabled=True)
    assert len(calls) == result["raw_records"] == result["retained_count"] == 1
    assert result["mcp_requests"] == result["employer_requests"] == 0
    assert result["record_cap"] is None
    key = generate_recipient_key()
    item = codec.retained_listing_from_bytes((tmp_path / feed.RETAINED_FILE).read_bytes())
    envelope = codec.seal_listing(recipient_public_key(key), item, context=CTX)
    assert SLUG.encode() not in envelope and b"raw-source-private-title" not in envelope
    assert SLUG not in json.dumps(result)
    assert codec.open_listing(key, envelope, independently_authenticated_pin=pin(envelope)) == ITEM
