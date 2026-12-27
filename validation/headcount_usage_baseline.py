"""One owner-pinned free usage GET; only encrypted account quota counters leave runner.

No sourcing or authority grant. An independently verified exact run establishes
receipt provenance; public-key encryption is not sender authentication.
"""
from __future__ import annotations

import hmac
import json
import os
import re
from datetime import timedelta
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.headcount_usage_fields import (
    DAILY_REQUEST_CAP, FREE_TIER_RECORD_ALLOWANCE, _analytics_records, _canonical_utc,
    _check_response_freshness, _header, _month_reset, _triad, _uint, _unique_json,
)
from job_scout.private_link_report import (
    _b64, _canonical_x25519_public, _derive, _json, _parse, _unb64,
    recipient_public_key, validate_private_report_recipient,
)

REF = "refs/heads/diagnostic/headcount-usage-baseline-once-dec27"
WORKFLOW_REF = "NicoCipher/JobSift/.github/workflows/review-source-search.yml@" + REF
PURPOSE = "headcount-account-usage-floor-v1"
_FORBIDDEN_ENV = ("DATABASE_URL", "NEON_DATABASE_URL", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN",
                  "GOOGLE_SERVICE_ACCOUNT_JSON", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                  "http_proxy", "https_proxy", "all_proxy")
_FIELDS = {"sent_at", "received_at", "query_timestamp", "month_reset", "monthly_header_records",
           "monthly_analytics_records", "monthly_record_floor", "daily_requests", "daily_request_limit",
           "monthly_record_limit", "analytics_pending_returned_rows", "control_charge", "control_charge_proof"}


def _held():
    raise ValueError("private usage floor held") from None


def hosted_baseline_scope(env):
    sha, run = env.get("GITHUB_SHA", ""), env.get("GITHUB_RUN_ID", "")
    return (env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and env.get("GITHUB_REPOSITORY") == "NicoCipher/JobSift" and env.get("GITHUB_REPOSITORY_ID") == "1356268330"
            and env.get("GITHUB_REPOSITORY_OWNER_ID") == "155632225" and env.get("GITHUB_ACTOR_ID") == "155632225"
            and env.get("GITHUB_ACTOR") == env.get("GITHUB_TRIGGERING_ACTOR") == "NicoCipher"
            and env.get("GITHUB_WORKFLOW") == "Review source search" and env.get("GITHUB_WORKFLOW_REF") == WORKFLOW_REF
            and env.get("GITHUB_REF") == REF and env.get("GITHUB_RUN_ATTEMPT") == "1"
            and re.fullmatch(r"[0-9a-f]{40}", sha) is not None and sha != "0" * 40
            and sha == env.get("GITHUB_WORKFLOW_SHA") == env.get("HCL_USAGE_EXPECTED_SHA")
            and re.fullmatch(r"[1-9][0-9]{0,18}", run) is not None and run == env.get("HCL_US_APPROVED_RUN_ID")
            and not any(env.get(name) for name in _FORBIDDEN_ENV))


def _validate(payload):
    if type(payload) is not dict or set(payload) != _FIELDS:
        _held()
    sent, received, sampled, reset = (_canonical_utc(payload[x]) for x in
                                    ("sent_at", "received_at", "query_timestamp", "month_reset"))
    if not (sent <= sampled <= received and sent.date() == received.date()
            and received - sent <= timedelta(seconds=10) and reset == _month_reset(sent)):
        _held()
    counters = ("monthly_header_records", "monthly_analytics_records", "monthly_record_floor",
                "daily_requests", "daily_request_limit", "monthly_record_limit", "analytics_pending_returned_rows", "control_charge")
    if (any(type(payload[x]) is not int or payload[x] < 0 for x in counters)
            or payload["daily_request_limit"] != DAILY_REQUEST_CAP or payload["monthly_record_limit"] != FREE_TIER_RECORD_ALLOWANCE
            or payload["daily_requests"] > DAILY_REQUEST_CAP or payload["monthly_record_floor"] > FREE_TIER_RECORD_ALLOWANCE
            or payload["monthly_record_floor"] != max(payload["monthly_header_records"], payload["monthly_analytics_records"])
            or payload["analytics_pending_returned_rows"] or payload["control_charge"]
            or payload["control_charge_proof"] not in {"documented_zero", "explicit_zero"}):
        _held()
    return payload


def verified_floor_receipt(response: httpx.Response, sent: datetime, received: datetime):
    _check_response_freshness(response, sent, received)
    if response.status_code != 200 or _header(response, "X-Data-Requests-Window") != "day":
        _held()
    daily = _triad(response, "X-Data-Requests", DAILY_REQUEST_CAP)
    monthly = _triad(response, "X-Data-Records", FREE_TIER_RECORD_ALLOWANCE)
    reset = _canonical_utc(_header(response, "X-Data-Records-Reset"))
    body = _unique_json(response)
    analytics = _analytics_records(body, response.request, sent, received, daily)
    if not any(row.get("day") == sent.date().isoformat() for row in body["data"]):
        _held()
    raw_charge = _header(response, "X-Data-Records-Charged", optional=True)
    return _validate({"sent_at": sent.isoformat(), "received_at": received.isoformat(),
        "query_timestamp": _canonical_utc(body["query_timestamp"]).isoformat(), "month_reset": reset.isoformat(),
        "monthly_header_records": monthly, "monthly_analytics_records": analytics,
        "monthly_record_floor": max(monthly, analytics), "daily_requests": daily,
        "daily_request_limit": DAILY_REQUEST_CAP, "monthly_record_limit": FREE_TIER_RECORD_ALLOWANCE,
        "analytics_pending_returned_rows": 0, "control_charge": 0 if raw_charge is None else _uint(raw_charge),
        "control_charge_proof": "documented_zero" if raw_charge is None else "explicit_zero"})


def _context(run, head):
    if type(run) is not int or not 0 < run < 10**19 or type(head) is not str or not re.fullmatch(r"[0-9a-f]{40}", head) or head == "0" * 40:
        _held()
    return {"version": 1, "purpose": PURPOSE, "run_id": run, "attempt": 1, "head_sha": head}


def seal_receipt(payload, recipient, *, run, head):
    _validate(payload)
    validate_private_report_recipient(recipient, run_id=run, attempt=1)
    peer = _canonical_x25519_public(_unb64(recipient, minimum=32, maximum=32))
    ephemeral = X25519PrivateKey.generate()
    nonce = os.urandom(12)
    header = {**_context(run, head), "recipient": recipient,
              "ephemeral": recipient_public_key(ephemeral), "nonce": _b64(nonce)}
    aad = _json(header)
    encrypted = AESGCM(_derive(ephemeral, peer, aad)).encrypt(nonce, _json(payload), aad)
    return _json({**header, "ciphertext": _b64(encrypted)})


def open_receipt(private_key, envelope, *, run, head):
    body = _parse(envelope, 6144)
    context = _context(run, head)
    names = set(context) | {"recipient", "ephemeral", "nonce"}
    if (set(body) != names | {"ciphertext"} or any(type(body[k]) is not type(v) or body[k] != v for k, v in context.items())
            or type(body["recipient"]) is not str or not hmac.compare_digest(body["recipient"], recipient_public_key(private_key))):
        _held()
    peer = _canonical_x25519_public(_unb64(body["ephemeral"], minimum=32, maximum=32))
    nonce = _unb64(body["nonce"], minimum=12, maximum=12)
    aad = _json({k: body[k] for k in names})
    data = AESGCM(_derive(private_key, peer, aad)).decrypt(nonce, _unb64(body["ciphertext"], minimum=16, maximum=4112), aad)
    return _validate(_parse(data, 4096))


def main():
    from validation.headcount_usage_diagnostic import Result, diagnose
    if not hosted_baseline_scope(os.environ):
        _held()
    run, head = int(os.environ["GITHUB_RUN_ID"]), os.environ["GITHUB_SHA"]
    recipient = os.environ.get("HCL_USAGE_RECIPIENT", "")
    validate_private_report_recipient(recipient, run_id=run, attempt=1)
    output = Path(os.environ["RUNNER_TEMP"]) / "private-usage-floor.enc"
    if output.exists() or output.is_symlink():
        _held()

    def capture(receipt):
        encrypted = seal_receipt(receipt, recipient, run=run, head=head)
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encrypted)

    result = diagnose(os.getenv("HEADCOUNTLABS_API_KEY"), capture_floor=capture)
    print(json.dumps(result, sort_keys=True))
    if result["result"] != Result.VERIFIED_SHAPE or not output.is_file():
        _held()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("private usage floor held; no retry") from None
