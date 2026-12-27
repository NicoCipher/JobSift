"""Bounded recipient-only encryption for an isolated link report.

No workflow, storage, network, delivery or candidate selection lives here. The
caller must supply independently established dispositions and authenticate the
artifact provenance (public-key encryption is not a sender signature).
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from job_scout.breezy_identity import exact_breezy_coordinates
from job_scout.gem_identity import exact_gem_coordinates
from job_scout.greenhouse_identity import greenhouse_embed_identity
from job_scout.greenhouse_request import _HOSTED as GREENHOUSE_HOSTS
from job_scout.history import source_identity
from job_scout.personio_identity import exact_personio_coordinates
from job_scout.pinpoint_identity import pinpoint_history_coordinates
from job_scout.recruitee_identity import exact_recruitee_coordinates
from job_scout.teamtailor_identity import exact_teamtailor_coordinates
from job_scout.workable_identity import exact_workable_coordinates

VERSION = "private-link-report-v1"
PURPOSE = "isolated-job-link-evidence"
MAX_ROWS = 60
MAX_URL = 1024
MAX_PAYLOAD_BYTES = 80 * 1024
MAX_ENVELOPE_BYTES = 112 * 1024
_FIELDS = {"provider", "region", "url", "disposition", "application_form_visible"}
_CONTEXT_FIELDS = {"version", "purpose", "run_id", "attempt", "recipient", "ephemeral", "nonce"}
_KEY_LENGTH = 32
_PRIVATE_FORBIDDEN_ENV = (
    "DATABASE_URL", "NEON_DATABASE_URL", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN",
    "GOOGLE_SERVICE_ACCOUNT_JSON", "JOBSIFT_CLIENT_SHEET_REGISTRATION_JSON", "JOBSIFT_EUROPE_SHEET_REGISTRATION_JSON",
    "JOBSIFT_SHEET_ID", "JOBSIFT_SHEET_TAB", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
)
_B64 = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_BOARD = r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}"
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,255}", re.ASCII)


@dataclass(frozen=True)
class PrivateLinkRow:
    """Minimal private link and independent evidence labels; no Sheet status.

    A visible exact application form does not mean submission succeeded; a
    Review row can have that evidence yet lack other required proof. The URL
    is display data only, never permission to fetch, follow, apply or deliver.
    """

    provider: str
    region: str
    url: str = field(repr=False)
    disposition: str
    application_form_visible: bool


def _fail() -> None:
    raise ValueError("private link report rejected")


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _fail()
        obj[key] = value
    return obj


def _parse(raw: bytes, maximum: int) -> dict:
    if type(raw) is not bytes or not 1 <= len(raw) <= maximum:
        _fail()
    body = json.loads(raw, object_pairs_hook=_unique)
    if type(body) is not dict or _json(body) != raw:
        _fail()
    return body


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(value: object, *, minimum: int, maximum: int) -> bytes:
    if (type(value) is not str or not 1 <= len(value) <= (maximum * 4 + 2) // 3
            or _B64.fullmatch(value) is None):
        _fail()
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if not minimum <= len(raw) <= maximum or _b64(raw) != value:
        _fail()
    return raw


def _canonical_x25519_public(raw: bytes) -> X25519PublicKey:
    # Reject alternate noncanonical encodings of the same u-coordinate. The
    # actual exchange additionally rejects every low-order/null-secret point.
    if len(raw) != _KEY_LENGTH or int.from_bytes(raw, "little") >= 2**255 - 19:
        _fail()
    return X25519PublicKey.from_public_bytes(raw)


def generate_recipient_key() -> X25519PrivateKey:
    """Generate only locally. Never serialize/upload/log this private object."""
    return X25519PrivateKey.generate()


def recipient_public_key(private_key: X25519PrivateKey) -> str:
    """Only this canonical public input may be sent to the report producer."""
    if not isinstance(private_key, X25519PrivateKey):
        _fail()
    return _b64(private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def _context(run_id: int, attempt: int) -> dict:
    if type(run_id) is not int or not 1 <= run_id < 10**19 or type(attempt) is not int or not 1 <= attempt <= 10**4:
        _fail()
    return {"version": VERSION, "purpose": PURPOSE, "run_id": run_id, "attempt": attempt}


def _safe_url(provider: str, url: str) -> bool:
    # Be deliberately narrower than URL normalization/history. No redirects,
    # secrets in generic query parameters, Unicode/encoded delimiters, arbitrary
    # custom employer domains or path traversal. Known application routes alone
    # are accepted as display coordinates, not as authority to make a request.
    if (type(url) is not str or not 1 <= len(url) <= MAX_URL or not url.isascii()
            or any(ord(c) < 33 or ord(c) == 127 for c in url) or any(c in url for c in "\\%#")):
        return False
    p = urlsplit(url)
    if (p.scheme != "https" or not p.hostname or p.netloc != p.hostname
            or p.fragment or p.path.startswith("//") or "//" in p.path or ("?" in url and not p.query)):
        return False
    if provider in {"workable", "pinpoint", "personio", "teamtailor", "recruitee", "breezy", "gem"}:
        parser = {
            "workable": exact_workable_coordinates, "pinpoint": pinpoint_history_coordinates,
            "personio": lambda value: exact_personio_coordinates(value, allow_application=True),
            "teamtailor": lambda value: exact_teamtailor_coordinates(value, allow_application=True),
            "recruitee": lambda value: exact_recruitee_coordinates(value, allow_application=True),
            "breezy": lambda value: exact_breezy_coordinates(value, allow_application=True),
            "gem": exact_gem_coordinates,
        }[provider]
        return parser(url) is not None
    parts = p.path.removeprefix("/").removesuffix("/").split("/")
    if any(_SEGMENT.fullmatch(part) is None for part in parts):
        return False
    if provider == "greenhouse" and p.hostname in GREENHOUSE_HOSTS:
        if p.path.removesuffix("/") == "/embed/job_app":
            pairs = parse_qsl(p.query, strict_parsing=True, keep_blank_values=True)
            keys = {key for key, _ in pairs}
            return (len(keys) == len(pairs) and keys in ({"for", "token"}, {"for", "token", "gh_jid"})
                    and greenhouse_embed_identity(url) is not None)
        return bool(re.fullmatch(rf"/{_BOARD}/jobs/([1-9][0-9]{{0,19}})/?", p.path)
                    and p.query in ("", f"gh_jid={parts[-1]}"))
    if provider in {"ashby", "lever"}:
        hosts = {"jobs.ashbyhq.com"} if provider == "ashby" else {"jobs.lever.co", "jobs.eu.lever.co"}
        suffix = "application" if provider == "ashby" else "apply"
        return bool(p.hostname in hosts and not p.query and len(parts) in (2, 3)
                    and (len(parts) == 2 or parts[2] == suffix) and re.fullmatch(_BOARD, parts[0])
                    and str(uuid.UUID(parts[1])) == parts[1])
    if provider == "smartrecruiters":
        return bool(p.hostname == "jobs.smartrecruiters.com" and p.query in ("", "oga=true")
                    and len(parts) in (2, 3) and (len(parts) == 2 or parts[2] == "apply")
                    and re.fullmatch(_BOARD, parts[0]) and re.fullmatch(r"[1-9][0-9]{0,29}(?:-[A-Za-z0-9_-]+)?", parts[1]))
    if provider == "workday":
        source, board, posting = source_identity(url)
        # Workday's exact public site/job route carries a requisition suffix.
        # Keep its existing identity parser, with stricter URL envelope above.
        offset = 1 if parts and re.fullmatch(r"[a-z]{2}(?:-[A-Za-z]{2})?", parts[0]) else 0
        exact_length = offset + 4 + int(parts[-1] == "apply")
        return (source == "workday" and bool(board and posting) and not p.query
                and len(parts) == exact_length and parts[offset + 1] == "job")
    return False


def private_report_url_allowed(provider: str, url: str) -> bool:
    """Conservative display eligibility; never permission to fetch a URL."""
    try:
        return type(provider) is str and _safe_url(provider, url)
    except (ValueError, TypeError, UnicodeError):
        return False


def private_report_workflow_context(env: Mapping[str, str], *, us_once: bool = False) -> tuple[int, int]:
    """First manual main attempt only; identifiers come from runner context."""
    run = env.get("GITHUB_RUN_ID", "")
    attempt = env.get("GITHUB_RUN_ATTEMPT", "")
    sha = env.get("GITHUB_SHA", "")
    ref = "refs/heads/diagnostic/headcount-us-wide-proof-once-dec27" if us_once else "refs/heads/main"
    if us_once and (env.get("HCL_US_APPROVED_RUN_ID") != run or env.get("HCL_US_EXPECTED_SHA") != sha
                    or env.get("GITHUB_REPOSITORY_OWNER_ID") != "155632225"
                    or env.get("GITHUB_ACTOR_ID") != "155632225"
                    or env.get("GITHUB_ACTOR", "").casefold() != "nicocipher"
                    or env.get("HCL_US_TRIGGER_ACTOR", "").casefold() != "nicocipher"):
        _fail()
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or env.get("GITHUB_REPOSITORY") != "NicoCipher/JobSift" or env.get("GITHUB_REPOSITORY_ID") != "1356268330"
            or env.get("GITHUB_REPOSITORY_OWNER") != "NicoCipher" or env.get("GITHUB_WORKFLOW") != "Review source search"
            or env.get("GITHUB_WORKFLOW_REF") != f"NicoCipher/JobSift/.github/workflows/review-source-search.yml@{ref}"
            or env.get("GITHUB_REF") != ref or type(sha) is not str
            or re.fullmatch(r"[0-9a-f]{40}", sha) is None or sha == "0" * 40 or env.get("GITHUB_WORKFLOW_SHA") != sha
            or type(run) is not str or re.fullmatch(r"[1-9][0-9]{0,18}", run) is None or attempt != "1"
            or env.get("JOBSIFT_PERSISTENCE_BACKEND", "sqlite") != "sqlite"
            or any(env.get(name) for name in _PRIVATE_FORBIDDEN_ENV)):
        _fail()
    return int(run), 1


PRIVATE_US_RECORD_CAP = 50
PRIVATE_US_PREFILTER_KEYS = (
    "malformed_row", "outside_private_provider_scope", "index_prefilter_rejected",
    "coordinate_unproved", "identity_ambiguous", "eligible", "unprocessed",
)
PRIVATE_US_DETAIL_KEYS = (
    "closed", "stale", "unknown_age", "role_rejected", "region_rejected",
    "work_mode_rejected", "other_brief_rejected", "selected_for_review",
    "batch_suppressed", "provider_or_transport_held", "other_unconfirmed",
)
PRIVATE_US_FORM_KEYS = ("visible", "closed", "unproved", "held_unknown")


def _validate_partition(value: object, keys: tuple[str, ...], total: int) -> None:
    if (type(value) is not dict or set(value) != set(keys)
            or any(type(n) is not int or not 0 <= n <= total for n in value.values())
            or sum(value.values()) != total):
        _fail()


def validate_private_us_summary(report: object) -> None:
    """Exact enum/count-only summary, independently bound to the physical ceiling."""
    fields = {"mode", "status", "production_writes", "api_requests_sent", "api_records_consumed",
              "raw_indexed_records", "provider_records_charged", "list_attempted", "employer_requests_sent",
              "private_report_rows", "private_report_status", "detail_requests_sent",
              "form_requests_sent", "form_capable_leads", "prefilter_counts", "detail_counts", "form_outcomes"}
    if (type(report) is not dict or set(report) != fields or report["mode"] != "headcountlabs_private_us_form_once"
            or report["status"] not in {"complete", "held"} or report["production_writes"] is not False
            or type(report["list_attempted"]) is not bool):
        _fail()
    for name, maximum in (("api_requests_sent", 3), ("employer_requests_sent", 5),
                          ("detail_requests_sent", 3), ("form_requests_sent", 2),
                          ("form_capable_leads", PRIVATE_US_RECORD_CAP), ("private_report_rows", 1)):
        if type(report[name]) is not int or not 0 <= report[name] <= maximum:
            _fail()
    for name in ("api_records_consumed", "raw_indexed_records", "provider_records_charged"):
        if report[name] is not None and (type(report[name]) is not int or not 0 <= report[name] <= PRIVATE_US_RECORD_CAP):
            _fail()
    if (report["employer_requests_sent"] != report["detail_requests_sent"] + report["form_requests_sent"]
            or report["detail_requests_sent"] > report["form_capable_leads"]
            or (report["form_requests_sent"] and not report["detail_requests_sent"])
            or (report["private_report_rows"] and not report["form_requests_sent"])
            or report["form_capable_leads"] > (report["raw_indexed_records"] or 0)):
        _fail()
    sent, raw, charged = report["api_requests_sent"], report["raw_indexed_records"], report["provider_records_charged"]
    if raw is None:
        if report["prefilter_counts"] is not None or report["form_capable_leads"]:
            _fail()
    else:
        _validate_partition(report["prefilter_counts"], PRIVATE_US_PREFILTER_KEYS, raw)
        if (report["prefilter_counts"]["eligible"] != report["form_capable_leads"]
                or (report["status"] == "complete" and report["prefilter_counts"]["unprocessed"])):
            _fail()
    _validate_partition(report["detail_counts"], PRIVATE_US_DETAIL_KEYS, report["detail_requests_sent"])
    _validate_partition(report["form_outcomes"], PRIVATE_US_FORM_KEYS, int(report["form_requests_sent"] > 0))
    if (report["form_outcomes"]["visible"] < report["private_report_rows"]
            or (report["form_requests_sent"] and not report["detail_counts"]["selected_for_review"])):
        _fail()

    spent, rows = report["employer_requests_sent"], report["private_report_rows"]
    if report["list_attempted"]:
        if sent != 3 or report["api_records_consumed"] != (max(raw, charged) if raw is not None and charged is not None else None):
            _fail()
    elif sent > 2 or raw != 0 or charged != 0 or report["api_records_consumed"] != 0 or spent or rows:
        _fail()
    if report["status"] == "complete" and (sent < 2 or raw is None or charged is None or raw != charged):
        _fail()
    if spent and (not report["list_attempted"] or raw is None or raw == 0 or raw != charged):
        _fail()
    if rows and (report["status"] != "complete" or not report["list_attempted"] or spent < 2 or not raw):
        _fail()
    if report["private_report_status"] != ("sealed" if rows else "withheld"):
        _fail()


def validate_private_report_recipient(recipient: str, *, run_id: int, attempt: int) -> None:
    """Preflight public key and exact context, including low-order exchange."""
    try:
        _context(run_id, attempt)
        key = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
        # No private recipient key or network; reject low-order peer before
        # provider credentials, not only at final encryption.
        X25519PrivateKey.generate().exchange(key)
    except (ValueError, TypeError, OverflowError, UnicodeError, binascii.Error):
        raise ValueError("private link report rejected") from None


def validate_private_report_envelope(envelope: bytes, recipient: str, *, run_id: int, attempt: int) -> None:
    """Producer-side structural/context check only; no private key or AEAD claim."""
    try:
        expected = _context(run_id, attempt)
        validate_private_report_recipient(recipient, run_id=run_id, attempt=attempt)
        body = _parse(envelope, MAX_ENVELOPE_BYTES)
        if (set(body) != _CONTEXT_FIELDS | {"ciphertext"}
                or any(type(body[k]) is not type(v) or body[k] != v for k, v in expected.items())
                or type(body["recipient"]) is not str or not hmac.compare_digest(body["recipient"], recipient)):
            _fail()
        peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
        X25519PrivateKey.generate().exchange(peer)
        _unb64(body["nonce"], minimum=12, maximum=12)
        _unb64(body["ciphertext"], minimum=16, maximum=MAX_PAYLOAD_BYTES + 16)
    except (ValueError, TypeError, OverflowError, UnicodeError, binascii.Error, RecursionError):
        raise ValueError("private link report rejected") from None


def _row(value: PrivateLinkRow) -> dict:
    if (type(value) is not PrivateLinkRow or type(value.provider) is not str
            or type(value.region) is not str or value.region not in {"us", "eu"}
            or type(value.disposition) is not str or value.disposition not in {"review", "employer_verified"}
            or type(value.application_form_visible) is not bool or not _safe_url(value.provider, value.url)):
        _fail()
    return {"provider": value.provider, "region": value.region, "url": value.url,
            "disposition": value.disposition, "application_form_visible": value.application_form_visible}


def _plaintext(rows: tuple[PrivateLinkRow, ...]) -> bytes:
    if type(rows) is not tuple or len(rows) > MAX_ROWS:
        _fail()
    items = [_row(value) for value in rows]
    # Exact repeated rows (including conflicting labels) are input errors; this
    # is not the actual history/delivery dedupe policy.
    if len({(item["provider"], item["region"], item["url"]) for item in items}) != len(items):
        _fail()
    raw = _json({"rows": items})
    if len(raw) > MAX_PAYLOAD_BYTES:
        _fail()
    return raw


def _derive(private_key: X25519PrivateKey, peer: X25519PublicKey, aad: bytes) -> bytes:
    shared = private_key.exchange(peer)
    if len(shared) != _KEY_LENGTH or hmac.compare_digest(shared, b"\0" * _KEY_LENGTH):
        _fail()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"JobSift/private-link-report/v1\0" + aad).derive(shared)


def seal_private_link_report(recipient: str, rows: tuple[PrivateLinkRow, ...], *, run_id: int, attempt: int) -> bytes:
    """Producer: accepts only a public key; returns ciphertext envelope bytes."""
    try:
        context = _context(run_id, attempt)
        raw = _plaintext(rows)
        public = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
        ephemeral = X25519PrivateKey.generate()
        nonce = os.urandom(12)
        header = {**context, "recipient": recipient, "ephemeral": recipient_public_key(ephemeral), "nonce": _b64(nonce)}
        aad = _json(header)
        ciphertext = AESGCM(_derive(ephemeral, public, aad)).encrypt(nonce, raw, aad)
        envelope = _json({**header, "ciphertext": _b64(ciphertext)})
        if len(envelope) > MAX_ENVELOPE_BYTES:
            _fail()
        return envelope
    except (ValueError, TypeError, OverflowError, UnicodeError, binascii.Error, RecursionError):
        raise ValueError("private link report rejected") from None


def open_private_link_report(private_key: X25519PrivateKey, envelope: bytes, *, run_id: int, attempt: int) -> tuple[PrivateLinkRow, ...]:
    """Recipient: locally decrypt exact expected run/attempt; never log plaintext."""
    try:
        expected = _context(run_id, attempt)
        body = _parse(envelope, MAX_ENVELOPE_BYTES)
        if set(body) != _CONTEXT_FIELDS | {"ciphertext"} or any(type(body[k]) is not type(v) or body[k] != v for k, v in expected.items()):
            _fail()
        local_public = recipient_public_key(private_key)
        if type(body["recipient"]) is not str or not hmac.compare_digest(body["recipient"], local_public):
            _fail()
        peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
        nonce = _unb64(body["nonce"], minimum=12, maximum=12)
        ciphertext = _unb64(body["ciphertext"], minimum=16, maximum=MAX_PAYLOAD_BYTES + 16)
        aad = _json({name: body[name] for name in _CONTEXT_FIELDS})
        plain = AESGCM(_derive(private_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        decoded = _parse(plain, MAX_PAYLOAD_BYTES)
        if set(decoded) != {"rows"} or type(decoded["rows"]) is not list or len(decoded["rows"]) > MAX_ROWS:
            _fail()
        if any(type(value) is not dict or set(value) != _FIELDS for value in decoded["rows"]):
            _fail()
        rows = tuple(PrivateLinkRow(**value) for value in decoded["rows"])
        if _plaintext(rows) != plain:
            _fail()
        return rows
    except (InvalidTag, ValueError, TypeError, OverflowError, UnicodeError, binascii.Error, RecursionError):
        raise ValueError("private link report rejected") from None
