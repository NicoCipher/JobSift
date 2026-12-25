"""Prospective YubHub-only encrypted display report. No live issuer or transport.

Reuses the audited private-link JSON, X25519/HKDF, AES-GCM and URL bounds.
Separate version/purpose/source in authenticated context; Headcount's existing
wire schema and receiver are untouched. The typed producer is a trusted local
fixture, not a cryptographic employer witness or permission to deliver.
"""

from __future__ import annotations

import binascii
import hmac
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.private_link_report import (
    MAX_ENVELOPE_BYTES,
    MAX_PAYLOAD_BYTES,
    _b64,
    _canonical_x25519_public,
    _context,
    _derive,
    _json,
    _parse,
    _unb64,
    private_report_url_allowed,
    recipient_public_key,
)
from job_scout.yubhub_isolated_diagnostic import (
    EMPLOYER_CAP,
    Diagnostic,
    YubSelectedFixture,
)
from job_scout.yubhub_isolated_diagnostic import PROOF_CAP as RECORD_CAP

VERSION = "private-yubhub-link-report-v1"
PURPOSE = "isolated-free-index-link-evidence"
SOURCE = "yubhub"
REGION = "us"
ATTRIBUTION = "Data by YubHub"
# Only these core ATSs support the existing exact form probe. One detail
# GET and one form GET per visible row, at minimum.
_FORM_PROVIDERS = frozenset({"smartrecruiters", "lever"})
_MAX_VISIBLE_ROWS = EMPLOYER_CAP // 2
_FIELDS = frozenset(
    {
        "source",
        "provider",
        "region",
        "url",
        "attribution",
        "attribution_url",
        "disposition",
        "application_form_visible",
    }
)
_HEADER = frozenset(
    {
        "version",
        "purpose",
        "source",
        "region",
        "run_id",
        "attempt",
        "recipient",
        "ephemeral",
        "nonce",
    }
)
_REPORT_FIELDS = frozenset(
    {
        "source",
        "mode",
        "scope",
        "status",
        "index_requests",
        "raw_records",
        "raw_record_count_known",
        "schema_version",
        "partial_shape_counts",
        "employer_requests",
        "fixture_strong_matches",
        "fixture_visible_forms",
        "dispositions",
        "delivery_authorized",
        "shared_production_quota_proven",
    }
)
# Known safe negative/limited outcomes do not turn uncertain evidence into
# verified. Unknown/shape/transport/malformed-body failures withhold globally.
_DISPOSITIONS = frozenset(
    {
        "duplicate",
        "filtered_non_software",
        "unmapped_url",
        "expired",
        "non_remote",
        "wrong_region",
        "deferred_remote_hint_unproven",
        "deferred_missing_posting_id",
        "deferred_unproven_source_identity",
        "deferred_unproven_source_surface",
        "deferred_unsupported_provider",
        "deferred_budget_exhausted",
        "deferred_missing_brief",
        "closed_at_employer",
        "stale_over_72h",
        "unknown_posting_age",
        "future_timestamp",
        "brief_reject",
        "brief_possible_match",
        "brief_needs_review",
        "fixture_strong_match",
        "budget_held",
        "exact_form_route_unproven",
        "form_closed_signal",
        "form_redirect_unproven",
        "form_controls_unproven",
        "visible_application_controls",
        "form_rate_limited",
    }
)
# Each original row contributes exactly one detail outcome (including
# prefilters and duplicate drops). Each strong observation subsequently has
# one form disposition, except those after the first form throttle. The
# producer verifies one lead per invocation, so detail successes cannot
# share an employer GET. Form probes can cost zero, one or two GETs.
_FORM_DISPOSITIONS = frozenset(
    {
        "budget_held",
        "exact_form_route_unproven",
        "form_closed_signal",
        "form_redirect_unproven",
        "form_controls_unproven",
        "visible_application_controls",
        "form_rate_limited",
    }
)
_PAID_DETAIL_DISPOSITIONS = frozenset(
    {
        "closed_at_employer",
        "stale_over_72h",
        "unknown_posting_age",
        "future_timestamp",
        "deferred_missing_brief",
        "brief_reject",
        "brief_possible_match",
        "brief_needs_review",
        "fixture_strong_match",
    }
)
_PAID_FORM_DISPOSITIONS = _FORM_DISPOSITIONS - {
    "budget_held",
    "exact_form_route_unproven",
}


def _consistent_counts(report, dispositions):
    detail = sum(dispositions.get(key, 0) for key in _DISPOSITIONS - _FORM_DISPOSITIONS)
    strong = dispositions.get("fixture_strong_match", 0)
    detail_spend = sum(dispositions.get(key, 0) for key in _PAID_DETAIL_DISPOSITIONS)
    form_attempts = sum(dispositions.get(key, 0) for key in _FORM_DISPOSITIONS)
    paid_forms = sum(dispositions.get(key, 0) for key in _PAID_FORM_DISPOSITIONS)
    form_spend = report["employer_requests"] - detail_spend
    visible = dispositions.get("visible_application_controls", 0)
    closed = dispositions.get("form_closed_signal", 0)
    max_form_spend = 2 * paid_forms + dispositions.get("budget_held", 0)
    return (
        detail == report["raw_records"]
        and strong <= detail_spend <= EMPLOYER_CAP - 2
        and paid_forms <= form_spend <= max_form_spend
        and form_attempts == strong
        and not dispositions.get("form_rate_limited", 0)
        # This producer counts strong after subtracting closed forms.
        and report["fixture_strong_matches"] == strong - closed
        and report["fixture_visible_forms"] <= visible
    )


_SHAPE_FIELDS = (
    "id",
    "title",
    "company",
    "location",
    "work_arrangement",
    "source_url",
    "enriched_at",
)
_SHAPE_KINDS = ("missing", "null", "string", "integer", "other")


def _shape_valid(report):
    shape = report["partial_shape_counts"]
    raw = report["raw_records"]
    keys = {"object", "non_object"} | {
        f"{field}_{kind}" for field in _SHAPE_FIELDS for kind in _SHAPE_KINDS
    }
    return (
        type(shape) is dict
        and all(type(k) is str and k in keys and _count(v, raw) for k, v in shape.items())
        and shape.get("object", 0) == raw
        and not shape.get("non_object", 0)
        and all(
            sum(shape.get(f"{field}_{kind}", 0) for kind in _SHAPE_KINDS) == raw
            for field in _SHAPE_FIELDS
        )
    )


_ERRORS = (
    InvalidTag,
    ValueError,
    TypeError,
    OverflowError,
    UnicodeError,
    binascii.Error,
    RecursionError,
)


@dataclass(frozen=True)
class PrivateYubHubRow:
    source: str
    provider: str
    region: str
    url: str = field(repr=False)
    attribution: str
    attribution_url: str = field(repr=False)
    disposition: str
    application_form_visible: bool


def _require(condition):
    if not condition:
        raise ValueError("private YubHub report rejected")


def _count(value, maximum, minimum=0):
    return type(value) is int and minimum <= value <= maximum


def _binding(run_id, attempt):
    _require(type(attempt) is int and attempt == 1)
    return {
        **_context(run_id, attempt),
        "version": VERSION,
        "purpose": PURPOSE,
        "source": SOURCE,
        "region": REGION,
    }


def _credit_url(value):
    # Required approved CC BY source credit, not a guessed per-job page.
    return type(value) is str and value == "https://yubhub.co"


def _form_route_allowed(provider, url):
    # This is a syntactic screen, not a substitute for the original trusted
    # employer/form observation. The legacy display guard accepts additional
    # routes which cannot pass this diagnostic's actual exact form probe.
    if provider not in _FORM_PROVIDERS or not private_report_url_allowed(provider, url):
        return False
    parts = urlsplit(url).path.removeprefix("/").removesuffix("/").split("/")
    return all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", part) for part in parts[:2])


def _row(value):
    _require(
        type(value) is PrivateYubHubRow
        and type(value.source) is str
        and value.source == SOURCE
        and type(value.region) is str
        and value.region == REGION
        and type(value.attribution) is str
        and value.attribution == ATTRIBUTION
        and type(value.provider) is str
        and _form_route_allowed(value.provider, value.url)
        and _credit_url(value.attribution_url)
        and value.application_form_visible is True
        and type(value.disposition) is str
        and value.disposition == "employer_verified"
    )
    return {name: getattr(value, name) for name in _FIELDS}


def _payload(rows):
    _require(type(rows) is tuple and 1 <= len(rows) <= _MAX_VISIBLE_ROWS)
    items = [_row(row) for row in rows]
    _require(len({(row["provider"], row["url"]) for row in items}) == len(items))
    raw = _json({"rows": items})
    _require(len(raw) <= MAX_PAYLOAD_BYTES)
    return raw


def _selected_diagnostic(diagnostic):
    _require(type(diagnostic) is Diagnostic and type(diagnostic.selected) is tuple)
    report = diagnostic.report
    _require(type(report) is dict)
    _require(set(report) == _REPORT_FIELDS and all(type(key) is str for key in report))
    dispositions = report["dispositions"]
    _require(
        type(report["source"]) is str
        and report["source"] == SOURCE
        and type(report["scope"]) is str
        and report["scope"] == "US"
        and type(report["mode"]) is str
        and report["mode"] == "proof"
        and type(report["status"]) is str
        and report["status"] == "fixture_complete"
        and type(report["schema_version"]) is str
        and report["schema_version"] == "not_documented"
        and report["raw_record_count_known"] is True
        and report["delivery_authorized"] is False
        and report["shared_production_quota_proven"] is False
        and _count(report["index_requests"], 1, 1)
        and _count(report["raw_records"], RECORD_CAP, 1)
        and _count(report["employer_requests"], EMPLOYER_CAP, 1)
        and _count(report["fixture_strong_matches"], RECORD_CAP, 1)
        and _count(report["fixture_visible_forms"], _MAX_VISIBLE_ROWS, 1)
        and len(diagnostic.selected)
        == report["fixture_visible_forms"]
        <= report["fixture_strong_matches"]
        <= report["raw_records"]
        and type(dispositions) is dict
        and all(
            type(key) is str and key in _DISPOSITIONS and _count(number, RECORD_CAP)
            for key, number in dispositions.items()
        )
        and _shape_valid(report)
        and dispositions.get("fixture_strong_match", 0)
        <= min(
            report["partial_shape_counts"].get("id_string", 0),
            report["partial_shape_counts"].get("source_url_string", 0),
        )
        and _consistent_counts(report, dispositions)
    )
    rows = []
    for row in diagnostic.selected:
        _require(type(row) is YubSelectedFixture and row.form_visible is True)
        rows.append(
            PrivateYubHubRow(
                row.source,
                row.provider,
                row.region,
                row.url,
                row.attribution,
                row.attribution_url,
                "employer_verified",
                row.form_visible,
            )
        )
    _require(sum(row.application_form_visible for row in rows) == report["fixture_visible_forms"])
    return tuple(rows)


def seal_yubhub_fixture_report(recipient, diagnostic, *, run_id, attempt):
    """Return ciphertext or None; the caller may retain the aggregate only."""
    try:
        context = _binding(run_id, attempt)
        raw = _payload(_selected_diagnostic(diagnostic))
        public = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
        ephemeral = X25519PrivateKey.generate()
        nonce = os.urandom(12)
        header = {
            **context,
            "recipient": recipient,
            "ephemeral": recipient_public_key(ephemeral),
            "nonce": _b64(nonce),
        }
        aad = _json(header)
        ciphertext = AESGCM(_derive(ephemeral, public, aad)).encrypt(nonce, raw, aad)
        envelope = _json({**header, "ciphertext": _b64(ciphertext)})
        _require(len(envelope) <= MAX_ENVELOPE_BYTES)
        return envelope
    except _ERRORS:
        return None


def open_yubhub_private_report(private_key, envelope, *, run_id, attempt):
    """Explicit YubHub receiver, requiring independently established run provenance.

    This is never authority to fetch, follow, apply, promote or deliver any
    row. Receiver must first verify exact authorized artifact provenance.
    """
    try:
        expected = _binding(run_id, attempt)
        body = _parse(envelope, MAX_ENVELOPE_BYTES)
        _require(
            set(body) == _HEADER | {"ciphertext"}
            and all(
                type(body[name]) is type(value) and body[name] == value
                for name, value in expected.items()
            )
        )
        local_public = recipient_public_key(private_key)
        _require(
            type(body["recipient"]) is str and hmac.compare_digest(body["recipient"], local_public)
        )
        peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
        nonce = _unb64(body["nonce"], minimum=12, maximum=12)
        ciphertext = _unb64(body["ciphertext"], minimum=16, maximum=MAX_PAYLOAD_BYTES + 16)
        aad = _json({name: body[name] for name in _HEADER})
        plain = AESGCM(_derive(private_key, peer, aad)).decrypt(nonce, ciphertext, aad)
        decoded = _parse(plain, MAX_PAYLOAD_BYTES)
        _require(
            set(decoded) == {"rows"}
            and type(decoded["rows"]) is list
            and 1 <= len(decoded["rows"]) <= _MAX_VISIBLE_ROWS
        )
        _require(all(type(row) is dict and set(row) == _FIELDS for row in decoded["rows"]))
        rows = tuple(PrivateYubHubRow(**row) for row in decoded["rows"])
        _require(_payload(rows) == plain)
        return rows
    except _ERRORS:
        raise ValueError("private YubHub report rejected") from None
