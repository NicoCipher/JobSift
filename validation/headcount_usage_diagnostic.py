"""One explicitly requested hosted usage check; category-only, no storage.

This is a diagnostic, not shared quota/account authority or settlement.
It never constructs a job request, durable permit or protected attestation.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from datetime import UTC, datetime
from enum import StrEnum

import httpx

from job_scout.headcount_usage_fields import (
    _MAX_NUMBER,
    ANALYTICS_BODY_CAP,
    DAILY_REQUEST_CAP,
    FREE_TIER_RECORD_ALLOWANCE,
    _analytics_records,
    _canonical_utc,
    _check_response_freshness,
    _header,
    _month_reset,
    _triad,
    _uint,
    _unique_json,
    _utc,
    usage_window,
)

URL = "https://api.headcountlabs.com/v1/usage/analytics"
DEADLINE_SECONDS = 10
READ_TIMEOUT_SECONDS = 2
_DAILY_HEADERS = tuple(f"X-Data-Requests-{name}" for name in ("Window", "Used", "Limit", "Remaining"))
_MONTH_HEADERS = tuple(f"X-Data-Records-{name}" for name in ("Used", "Limit", "Remaining", "Reset"))
_PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_FORBIDDEN_ENV = ("DATABASE_URL", "NEON_DATABASE_URL", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "GOOGLE_SERVICE_ACCOUNT_JSON")


class Proof(StrEnum):
    NOT_CHECKED = "not_checked"
    VERIFIED = "verified"
    MISSING = "missing"
    HELD = "held"
    INVALID_OR_UNSUPPORTED = "invalid_or_unsupported"
    EXPLICIT_ZERO = "explicit_zero"
    DOCUMENTED_ZERO = "documented_zero"
    OBSERVED_OVERRUN = "observed_overrun"


class Result(StrEnum):
    VERIFIED_SHAPE = "verified_response_shape"
    HELD = "held"


class Attempt(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    ATTEMPTED = "attempted"


def _report():
    return {
        "result": Result.HELD,
        "request": Attempt.NOT_ATTEMPTED,
        "transport": Proof.NOT_CHECKED,
        "daily_quota": Proof.NOT_CHECKED,
        "monthly_quota": Proof.NOT_CHECKED,
        "analytics_period": Proof.NOT_CHECKED,
        "control_charge": Proof.NOT_CHECKED,
    }


def _hosted_scope():
    return (
        os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.getenv("GITHUB_REPOSITORY") == "NicoCipher/JobSift" and os.getenv("GITHUB_REPOSITORY_ID") == "1356268330"
        and os.getenv("GITHUB_REPOSITORY_OWNER") == "NicoCipher" and os.getenv("GITHUB_WORKFLOW") == "Review source search"
        and os.getenv("GITHUB_WORKFLOW_REF") == "NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main"
        and re.fullmatch(r"[0-9a-f]{40}", os.getenv("GITHUB_SHA", "")) is not None
        and os.getenv("GITHUB_SHA") != "0" * 40 and os.getenv("GITHUB_WORKFLOW_SHA") == os.getenv("GITHUB_SHA")
        and os.getenv("GITHUB_REF") == "refs/heads/main" and os.getenv("GITHUB_RUN_ATTEMPT") == "1"
        and os.getenv("USAGE_DIAGNOSTIC") == "true"
        and not any(os.getenv(name) for name in (*_PROXIES, *_FORBIDDEN_ENV))
    )


def _key_valid(key):
    return (isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,512}", key) is not None
            and key.casefold() not in {"your_api_key", "api_key", "placeholder", "changeme", "example", "test", "secret", "none", "null"})


def _categories(response, sent, received, report):
    """Reuse exact strict parser without claiming account/slot/restore authority."""
    daily, monthly = None, None
    if any(not response.headers.get_list(name) for name in _DAILY_HEADERS):
        report["daily_quota"] = Proof.MISSING
    else:
        try:
            if _header(response, "X-Data-Requests-Window") != "day":
                raise ValueError("daily period unproved")
            daily = _triad(response, "X-Data-Requests", DAILY_REQUEST_CAP)
            report["daily_quota"] = Proof.VERIFIED
        except (ValueError, TypeError):
            report["daily_quota"] = Proof.INVALID_OR_UNSUPPORTED
    if any(not response.headers.get_list(name) for name in _MONTH_HEADERS):
        report["monthly_quota"] = Proof.MISSING
    else:
        try:
            monthly = _triad(response, "X-Data-Records", FREE_TIER_RECORD_ALLOWANCE)
            if _canonical_utc(_header(response, "X-Data-Records-Reset")) != _month_reset(sent):
                raise ValueError("monthly period unproved")
            report["monthly_quota"] = Proof.VERIFIED
        except (ValueError, TypeError, OverflowError):
            monthly = None
            report["monthly_quota"] = Proof.INVALID_OR_UNSUPPORTED
    try:
        body = _unique_json(response)
        if daily is None or not isinstance(body, dict):
            raise ValueError("analytics proof incomplete")
        analytics = _analytics_records(body, response.request, sent, received, daily)
        if analytics > _MAX_NUMBER:
            raise ValueError("analytics bounds exceeded")
        report["analytics_period"] = Proof.VERIFIED
    except (ValueError, TypeError, RecursionError, OverflowError):
        analytics = None
        report["analytics_period"] = Proof.INVALID_OR_UNSUPPORTED
    try:
        raw = _header(response, "X-Data-Records-Charged", optional=True)
        charged = 0 if raw is None else _uint(raw)
        if charged:
            # Observed positive header is a diagnostic warning, not trusted
            # settlement or actual account authority, even with other gaps.
            report["control_charge"] = Proof.OBSERVED_OVERRUN
        elif daily is None or monthly is None or analytics is None:
            report["control_charge"] = Proof.HELD
        else:
            report["control_charge"] = Proof.DOCUMENTED_ZERO if raw is None else Proof.EXPLICIT_ZERO
            report["result"] = Result.VERIFIED_SHAPE
    except (ValueError, TypeError):
        report["control_charge"] = Proof.INVALID_OR_UNSUPPORTED


def diagnose(api_key, *, transport=None, clock=lambda: datetime.now(UTC), monotonic=time.monotonic,
             capture_floor=None):
    """One fixed direct hosted GET or explicit socket-free test transport.

    No retry after any attempted stream, including uncertain send. No caller
    supplied URL, params, provider model, per-run cap or request headers.
    """
    report = _report()
    if not _key_valid(api_key):
        return report
    if transport is not None:
        if type(transport) is not httpx.MockTransport:
            return report
    elif capture_floor is not None:
        from validation.headcount_usage_baseline import hosted_baseline_scope
        if not hosted_baseline_scope(os.environ):
            return report
    elif not _hosted_scope():
        return report
    try:
        # A real action uses the direct verified HTTPS transport, not system
        # proxies or arbitrary hooks. MockTransport is synthetic only.
        selected = transport if transport is not None else httpx.HTTPTransport(
            verify=True, trust_env=False, retries=0, http1=True, http2=False,
        )
        with httpx.Client(
            transport=selected, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(READ_TIMEOUT_SECONDS, connect=READ_TIMEOUT_SECONDS),
        ) as client:
            sent = _utc(clock())
            params = dict(zip(("from", "to"), usage_window(sent), strict=True))
            expected = httpx.URL(URL, params=params)
            started = monotonic()
            deadline = started + DEADLINE_SECONDS
            report["request"] = Attempt.ATTEMPTED
            report["transport"] = Proof.HELD
            with client.stream("GET", URL, params=params, headers={
                "Authorization": f"Bearer {api_key}", "Accept": "application/json",
                "Accept-Encoding": "identity", "Cache-Control": "no-cache, no-store", "Pragma": "no-cache",
            }, follow_redirects=False) as response:
                if (response.status_code != 200 or response.history or response.request.method != "GET"
                        or response.request.url != expected or response.request.headers.get_list("Authorization") != [f"Bearer {api_key}"]
                        or monotonic() >= deadline):
                    return report
                media = _header(response, "Content-Type")
                if not re.fullmatch(r"application/json(?:;[ ]*charset=utf-8)?", media, flags=re.IGNORECASE):
                    return report
                encoding = _header(response, "Content-Encoding", optional=True)
                if encoding not in (None, "identity"):
                    return report
                length = _header(response, "Content-Length", optional=True)
                if length is not None and _uint(length) > ANALYTICS_BODY_CAP:
                    return report
                body = bytearray()
                for chunk in response.iter_raw(chunk_size=8192):
                    if monotonic() >= deadline or len(body) + len(chunk) > ANALYTICS_BODY_CAP:
                        return report
                    body.extend(chunk)
                if monotonic() >= deadline or length is not None and len(body) != _uint(length):
                    return report
                received = _utc(clock())
                if sent > received or sent.date() != received.date():
                    return report
                _check_response_freshness(response, sent, received)
                # Reconstruct from bounded bytes for the exact shared parser.
                bounded = httpx.Response(200, request=response.request, headers=response.headers, content=bytes(body))
                report["transport"] = Proof.VERIFIED
                _categories(bounded, sent, received, report)
                if capture_floor is not None and report["result"] == Result.VERIFIED_SHAPE:
                    from validation.headcount_usage_baseline import verified_floor_receipt
                    receipt = verified_floor_receipt(bounded, sent, received)
                    capture_floor(receipt)
                return report
    except Exception:  # noqa: BLE001 - provider exception text must never escape this boundary
        # Preserve only the attempt category. Unknown data/transport is held.
        return {**_report(), "request": report["request"], "transport": Proof.HELD}


def main():
    # No CLI arguments, no raw exception or HTTP logging; summary is enum-only.
    logging.disable(logging.CRITICAL)
    report = _report()
    try:
        if len(sys.argv) == 1 and _hosted_scope():
            report = diagnose(os.getenv("HEADCOUNTLABS_API_KEY"))
    except Exception:  # noqa: BLE001
        report = _report()
    print(json.dumps(report, sort_keys=True))
    return 0 if report["result"] == Result.VERIFIED_SHAPE else 2


if __name__ == "__main__":
    raise SystemExit(main())
