"""Private one-shot JEH engineering feed schema carrier, NOT production sourcing.

The independently granted external one-hour feed claim and exact tool approval
must precede direct execution. A local claim directory/flag cannot grant that
permission, prove prior provider usage, or authorize a later MCP observation.
Default-off; the fixture path never constructs a real transport.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx

from validation.protected_index_fixture_contract.jeh_feed_transport import (
    _STERILE_ENV,
    JEH_MIN_FEED_INTERVAL_SECONDS,
    MAX_RESPONSE_BYTES,
    _read_bounded,
    _ResponseHeld,
    _SingleAttempt,
    _transport_reason,
)

FEED = "https://jobseveryhour.com/api/v1/categories/engineering.json"
CLAIM_FILE = "jeh-feed-claim.json"
CONSUMED_FILE = "jeh-feed-consumed"
RETAINED_FILE = "jeh-retained-listing.json"
_VERSION = "jeh-one-shot-feed-v1"
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
_HEADERS = {"Accept": "application/json", "Accept-Encoding": "identity"}
_MAX_CLAIM_BYTES = 1024
_FIELDS = ("id", "url", "title", "company", "location", "remote", "posted", "posted_at")
_SAFE_REASONS = frozenset({
    "authority_unavailable", "claim_held", "claim_consumed", "retention_held", "transport_setup_held",
    "response_identity", "http_status", "dns_failure", "tls_failure", "connect_failure",
    "transport_timeout", "transport_protocol", "transport_io", "proxy_failure",
    "response_cookie", "response_range", "response_encoding", "response_media",
    "response_length", "response_limit", "duplicate_json", "invalid_json",
    "invalid_shape", "unexpected_failure",
})


def _report(mode, status, *, attempts=0, raw=None, shape=None, canonical=None, retained=0, reason=None, http_status=None):
    report = {
        "source": "jobseveryhour", "mode": mode, "scope": "engineering_feed",
        "status": status, "index_requests": attempts, "mcp_requests": 0, "employer_requests": 0,
        "min_feed_interval_seconds": JEH_MIN_FEED_INTERVAL_SECONDS,
        "response_byte_cap": MAX_RESPONSE_BYTES, "record_cap": None,
        "raw_records": raw, "raw_count_confirmed": raw is not None,
        "partial_shape_counts": shape or {}, "canonical_pairs": canonical,
        "retained_count": retained, "delivery_authorized": False,
        "shared_production_quota_proven": False,
    }
    if reason in _SAFE_REASONS:
        report["held_reason"] = reason
    if type(http_status) is int and 100 <= http_status <= 599:
        report["http_status"] = http_status
    return report


class _LocalClaimHeld(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("JEH local claim held")


def _utc(value):
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise _LocalClaimHeld("claim_held")
    return value


def _signed_time(value):
    if type(value) is not str:
        raise _LocalClaimHeld("claim_held")
    parsed = _utc(datetime.fromisoformat(value))
    if parsed.isoformat() != value:
        raise _LocalClaimHeld("claim_held")
    return parsed


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise _LocalClaimHeld("claim_held")
        value[key] = item
    return value


def _private_dir(path):
    # Caller supplies an owner-only, ephemeral absolute directory, not a
    # repository destination or a path derived from the source response.
    if (not path.is_absolute() or not path.is_relative_to(Path("/tmp"))
            or path == Path("/tmp") or path.resolve(strict=True) != path):
        raise _LocalClaimHeld("claim_held")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if not (stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.getuid()):
        os.close(fd)
        raise _LocalClaimHeld("claim_held")
    return fd


def _read_claim(dir_fd, now):
    fd = os.open(CLAIM_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_uid == os.getuid() and info.st_nlink == 1 and 0 < info.st_size <= _MAX_CLAIM_BYTES):
            raise _LocalClaimHeld("claim_held")
        raw = stream.read(_MAX_CLAIM_BYTES+1)
    if not 1 <= len(raw) <= _MAX_CLAIM_BYTES:
        raise _LocalClaimHeld("claim_held")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    if (type(value) is not dict or set(value) != {"version", "feed", "claim_id", "issued_at", "expires_at"}
            or value["version"] != _VERSION or value["feed"] != FEED):
        raise _LocalClaimHeld("claim_held")
    token = value["claim_id"]
    if type(token) is not str or str(UUID(token)) != token or UUID(token).version != 4:
        raise _LocalClaimHeld("claim_held")
    issued, expires = _signed_time(value["issued_at"]), _signed_time(value["expires_at"])
    if not issued <= _utc(now) < expires <= issued + timedelta(minutes=15):
        raise _LocalClaimHeld("claim_held")


def _write_private(dir_fd, name, payload):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _claim(dir_fd, now):
    _read_claim(dir_fd, now)
    # Never overwrite, resume or reuse an existing retained file.
    try:
        os.stat(RETAINED_FILE, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise _LocalClaimHeld("claim_consumed")
    try:
        # Local exclusive consumption before driver construction. A crash,
        # timeout or uncertain attempt leaves this marker in place. This is
        # not a global hourly ledger; the external claim remains required.
        _write_private(dir_fd, CONSUMED_FILE, b"consumed\n")
        os.fsync(dir_fd)
    except FileExistsError:
        raise _LocalClaimHeld("claim_consumed") from None


def _kind(row, key):
    if key not in row:
        return "missing"
    value = row[key]
    return {type(None): "null", str: "string", int: "integer", bool: "boolean",
            list: "array", dict: "object"}.get(type(value), "other")


def _shape_and_listing(rows):
    shape = Counter()
    valid = {}
    conflicted = set()
    for row in rows:
        if type(row) is not dict:
            shape["non_object"] += 1
            continue
        shape["object"] += 1
        for key in _FIELDS:
            shape[f"{key}_{_kind(row, key)}"] += 1
        slug, url = row.get("id"), row.get("url")
        if type(slug) is not str or not 0 < len(slug) <= 200 or not _SLUG.fullmatch(slug):
            continue
        # Exact pair copied from the retained source row: no URL synthesis
        # for retention, no implied employer destination or vacancy proof.
        if type(url) is str and url == f"https://jobseveryhour.com/job/{slug}/":
            valid.setdefault(slug, url)
        else:
            conflicted.add(slug)
    candidates = [(slug, url) for slug, url in valid.items() if slug not in conflicted]
    return dict(sorted(shape.items())), len(candidates), candidates[0] if candidates else None


def _observe(inner, dir_fd, mode, *, retain=None):
    one = _SingleAttempt(inner, httpx.URL(FEED))
    raw, shape, canonical, retained = None, {}, None, 0

    def result(status, *, reason=None, http_status=None):
        return _report(mode, status, attempts=one.attempts, raw=raw, shape=shape, canonical=canonical,
                       retained=retained, reason=reason, http_status=http_status)

    try:
        with httpx.Client(transport=one, trust_env=False, follow_redirects=False,
                          auth=None, timeout=5.0) as client:
            request = httpx.Request("GET", FEED, headers=_HEADERS, extensions={"timeout": {
                "connect": 5.0, "read": 5.0, "write": 5.0, "pool": 5.0,
            }})
            response = client.send(request, stream=True, follow_redirects=False, auth=None)
            try:
                if response.history or response.request.method != "GET" or response.request.url != httpx.URL(FEED):
                    return result("response_held", reason="response_identity")
                if response.status_code == 429 or (response.status_code == 403 and "retry-after" in response.headers):
                    return result("rate_limited", reason="http_status", http_status=response.status_code)
                if response.status_code != 200:
                    return result("response_held", reason="http_status", http_status=response.status_code)
                payload = _read_bounded(response)
                rows = payload.get("jobs") if type(payload) is dict else None
                if type(rows) is not list:
                    return result("contract_held", reason="invalid_shape")
                # Record confirmed complete count before cleanup can fail.
                raw = len(rows)  # No fictional vendor row cap.
                shape, canonical, listing = _shape_and_listing(rows)
            finally:
                response.close()
        if listing is None:
            return result("no_canonical_listing")
        slug, url = listing
        # Only the one canonical pair and fixed source; no raw job contents.
        private = {"job_id": slug, "page_url": url, "feed": FEED}
        try:
            if retain is None:
                _write_private(dir_fd, RETAINED_FILE, json.dumps(private, sort_keys=True).encode("ascii"))
                os.fsync(dir_fd)
            else:
                retain(private)
        except Exception:  # noqa: BLE001 - no raw path or payload in output.
            return result("retention_held", reason="retention_held")
        retained = 1
        return result("canonical_listing_retained")
    except _ResponseHeld as exc:
        return result("response_held", reason=exc.reason)
    except Exception as exc:  # noqa: BLE001 - static typed reasons only.
        return result("response_held", reason=_transport_reason(exc))


def _run(*, mode, claim_dir, now, inner_factory, retain=None):
    fd = None
    try:
        fd = _private_dir(claim_dir)
        _claim(fd, now)
        try:
            inner = inner_factory()
        except Exception:  # noqa: BLE001 - no driver details.
            return _report(mode, "held", reason="transport_setup_held")
        return _observe(inner, fd, mode, retain=retain)
    except _LocalClaimHeld as exc:
        return _report(mode, "held", reason=exc.reason)
    except Exception:  # noqa: BLE001 - no claim, path or filesystem details.
        return _report(mode, "held", reason="claim_held")
    finally:
        if fd is not None:
            os.close(fd)


def run_fixture(inner, *, claim_dir, now, enabled=False):
    if enabled is not True or type(inner) is not httpx.MockTransport:
        return _report("fixture_only", "held", reason="authority_unavailable")
    return _run(mode="fixture_only", claim_dir=claim_dir, now=now, inner_factory=lambda: inner)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Private JEH one-shot engineering feed observation")
    parser.add_argument("--claim-dir", type=Path, required=True)
    parser.add_argument("--execute-direct-one-shot", action="store_true")
    args = parser.parse_args(argv)
    if not args.execute_direct_one_shot or dict(os.environ) != _STERILE_ENV:
        print(json.dumps(_report("held", "held", reason="authority_unavailable"), sort_keys=True))
        return 2

    # Separate owner/tool approval, privately recorded external rolling
    # one-hour claim with all other consumers paused, and an approved bounded
    # process deadline are mandatory. This flag/file is never approval.
    def direct():
        return httpx.HTTPTransport(verify=True, trust_env=False, retries=0,
                                   limits=httpx.Limits(max_connections=1, max_keepalive_connections=0))

    report = _run(mode="direct_shape_only", claim_dir=args.claim_dir, now=datetime.now(UTC), inner_factory=direct)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "canonical_listing_retained" else 3


if __name__ == "__main__":
    raise SystemExit(main())
