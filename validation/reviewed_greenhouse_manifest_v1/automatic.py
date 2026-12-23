"""One opt-in public employer and Greenhouse check, for private review only."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode

import httpx

from validation.reviewed_greenhouse_manifest_v1 import application as manual
from validation.reviewed_greenhouse_manifest_v1.manifest import (
    _HOSTED_GLOBAL,
    _fields,
    _https,
    _json,
    _OwnerAnchors,
    _sha,
    _utc,
)

_MAX_BODY = 2 * 1024 * 1024
_IO_SECONDS = 4
_TOTAL_SECONDS = 10
_PIN_LIFETIME = timedelta(hours=48)


def _public_address(value: object) -> str:
    if type(value) is not str or not 0 < len(value) <= 45 or "%" in value:
        raise ValueError("invalid pinned public address")
    exact = ip_address(value)
    if (
        exact.version != 4 or not exact.is_global or exact.is_multicast or exact.is_reserved
    ):
        raise ValueError("address is not independently pinned public unicast")
    return exact.compressed


def _approved_scope(raw: bytes, pin: str, now: datetime, schema: str, fields: str) -> dict:
    if (
        not _sha(pin) or type(raw) is not bytes or not 0 < len(raw) <= _MAX_BODY
        or sha256(raw).hexdigest() != pin
    ):
        raise ValueError("independent approval of the exact route is required")
    value = _fields(_json(raw), "schema approved_at expires_at " + fields, "approved route")
    begin = _utc(value["approved_at"], "approval")
    expiry = _utc(value["expires_at"], "expiry")
    if (
        value["schema"] != schema
        or not begin <= now < expiry <= begin + _PIN_LIFETIME
    ):
        raise ValueError("approved route is not current")
    return value


def _approved_route(raw: bytes, pin: str, submitted_url: str, now: datetime) -> dict:
    value = _approved_scope(
        raw, pin, now, "greenhouse-automatic-review-v1",
        "owner_url owner_ip employer_host board job_id observed_iframe application_url application_ip",
    )
    board, job_id = value["board"], value["job_id"]
    if (
        type(board) is not str or not manual._BOARD.fullmatch(board)
        or type(job_id) is not int or not 0 < job_id <= 999999999999
    ):
        raise ValueError("invalid approved board or posting")
    owner, query = manual._route(value["owner_url"], "approved employer")
    if (
        owner.netloc != value["employer_host"]
        or not re.fullmatch(r"(?:/[A-Za-z0-9][A-Za-z0-9_-]*)+/?", owner.path)
        or owner.netloc == "greenhouse.io" or owner.netloc.endswith(".greenhouse.io")
        or query != {"gh_jid": str(job_id)}
        or value["owner_url"].partition("?")[2] != f"gh_jid={job_id}"
        or submitted_url != value["owner_url"]
    ):
        raise ValueError("submitted URL is not the exact approved employer posting")
    manual._application(value["observed_iframe"], board=board, job_id=job_id)
    app = manual._application(value["application_url"], board=board, job_id=job_id)
    canonical = f"https://{app.netloc}{manual._EMBED}?" + urlencode({"for": board, "token": str(job_id)})
    if canonical != value["application_url"]:
        raise ValueError("application URL must be the exact clean allowed route")
    return _pin_addresses(value)


def _approved_employer_job(raw: bytes, pin: str, job_id: str, now: datetime) -> dict:
    if type(job_id) is not str or not re.fullmatch(r"[1-9][0-9]{0,11}", job_id):
        raise ValueError("enter only the numeric Greenhouse job ID")
    value = _approved_scope(
        raw, pin, now, "greenhouse-employer-automatic-review-v1",
        "employer_host employer_path owner_ip board application_host application_ip",
    )
    board = value["board"]
    path = value["employer_path"]
    owner_host = value["employer_host"]
    app_host = value["application_host"]
    if (
        type(board) is not str or not manual._BOARD.fullmatch(board)
        or type(path) is not str or not re.fullmatch(r"(?:/[A-Za-z0-9][A-Za-z0-9_-]*)+/?", path)
        or type(owner_host) is not str or owner_host == "greenhouse.io"
        or owner_host.endswith(".greenhouse.io") or type(app_host) is not str
        or app_host not in _HOSTED_GLOBAL
    ):
        raise ValueError("approved employer path or Greenhouse board is invalid")
    owner_url = f"https://{owner_host}{path}?gh_jid={job_id}"
    owner, query = manual._route(owner_url, "approved employer")
    if owner.netloc != owner_host or owner.path != path or query != {"gh_jid": job_id}:
        raise ValueError("approved employer URL does not match its exact authority and path")
    app_url = (
        f"https://{app_host}{manual._EMBED}?" + urlencode({"for": board, "token": job_id})
    )
    manual._application(app_url, board=board, job_id=int(job_id))
    return _pin_addresses(value | {
        "owner_url": owner_url, "application_url": app_url, "job_id": int(job_id),
    })


def _pin_addresses(value: dict) -> dict:
    for endpoint in (value["owner_url"], value["application_url"]):
        try:
            exact = str(httpx.URL(endpoint)) == endpoint
        except httpx.InvalidURL:
            exact = False
        if not exact:
            raise ValueError("approved endpoint is changed by HTTP URL normalization")
    value["owner_ip"] = _public_address(value["owner_ip"])
    value["application_ip"] = _public_address(value["application_ip"])
    return value


def _make_transport() -> httpx.AsyncBaseTransport:
    """Fixed direct TLS transport. No proxies, cookies, credentials or retries."""
    return httpx.AsyncHTTPTransport(verify=True, retries=0, trust_env=False)


async def _get_exact(url: str, address: str) -> bytes:
    wanted = httpx.URL(url)
    # Connect to the independently pinned address, but authenticate the original named
    # authority in TLS and send it as Host. No DNS resolution, redirects or back-link fetch.
    direct = wanted.copy_with(host=address)
    async with httpx.AsyncClient(
        transport=_make_transport(), timeout=httpx.Timeout(_IO_SECONDS),
        follow_redirects=False, trust_env=False,
    ) as client, client.stream(
        "GET", direct,
        headers={"Host": wanted.host, "Accept": "text/html", "Accept-Encoding": "identity"},
        extensions={"sni_hostname": wanted.host},
    ) as response:
        if (
            response.status_code != 200
            or response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "text/html"
            or response.headers.get("content-encoding", "identity").strip().lower() != "identity"
            or "content-range" in response.headers
        ):
            raise ValueError("approved endpoint did not return complete plain HTML")
        length = response.headers.get("content-length")
        transfer = response.headers.get("transfer-encoding", "").strip().lower()
        if length is not None and transfer:
            raise ValueError("approved endpoint returned ambiguous body framing")
        if length is None:
            if transfer != "chunked":
                raise ValueError("approved endpoint did not frame a complete response")
            expected = None
        elif not length.isascii() or not length.isdecimal() or len(length) > 8:
            raise ValueError("approved endpoint returned an invalid body length")
        else:
            expected = int(length)
            if not 0 < expected <= _MAX_BODY:
                raise ValueError("approved endpoint body is empty or oversized")
        captured = bytearray()
        async for block in response.aiter_raw():
            if len(captured) + len(block) > _MAX_BODY:
                raise ValueError("approved endpoint exceeded the body cap")
            captured.extend(block)
        if not captured or (expected is not None and len(captured) != expected):
            raise ValueError("approved endpoint response was incomplete")
        return bytes(captured)


class _VisibleEmbeds(_OwnerAnchors):
    def __init__(self):
        super().__init__("", tag="iframe", attribute="src")
        self.routes: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        source = values.get("src")
        self.link = source if isinstance(source, str) else ""
        self.found = False
        super().handle_starttag(tag, attrs)
        if not self.found or not source:
            return
        try:
            endpoint = _https(source.partition("?")[0], "application iframe")
        except ValueError:
            return
        if endpoint.netloc in _HOSTED_GLOBAL and endpoint.path == manual._EMBED:
            if "srcdoc" in values:
                raise ValueError("employer iframe does not open its named application")
            self.routes.append(source)
            if len(self.routes) > 1:
                raise ValueError("employer shows more than one Greenhouse application")


def _require_employer_embed(employer: bytes, route: dict) -> None:
    parser = _VisibleEmbeds()
    parser.feed(employer.decode("utf-8"))
    parser.close()
    if not parser.routes:
        raise ValueError("employer page did not show an official Greenhouse application")
    observed = parser.routes[0]
    if route.get("observed_iframe", observed) != observed:
        raise ValueError("employer application differs from the exact approved posting")
    manual._application(observed, board=route["board"], job_id=route["job_id"])


class _ReviewForm(_OwnerAnchors):
    def __init__(self):
        super().__init__("submit", tag="button", attribute="type")

    def handle_starttag(self, tag, attrs):
        already_found = self.found
        form_parent = any(parent == "form" and not hidden for parent, hidden in self.stack)
        super().handle_starttag(tag, attrs)
        attributes = dict(attrs)
        if (
            not form_parent or "disabled" in attributes
            or (attributes.get("aria-disabled") or "").lower() == "true"
        ):
            self.found = already_found


async def check_for_review(raw: bytes, approved_sha256: str, submitted_url: str) -> dict:
    """Check two independently approved URLs once; never approve or publish the resulting job."""
    route = _approved_route(raw, approved_sha256, submitted_url, datetime.now(UTC))
    return await _check_bound_route(route, approved_sha256)


async def check_employer_job_for_review(raw: bytes, approved_sha256: str, job_id: str) -> dict:
    """Check a job ID under one approved employer route, without approving the job."""
    route = _approved_employer_job(raw, approved_sha256, job_id, datetime.now(UTC))
    return await _check_bound_route(route, approved_sha256)


async def _check_bound_route(route: dict, approved_sha256: str) -> dict:
    start = monotonic()
    try:
        async with asyncio.timeout(_TOTAL_SECONDS):
            employer = await _get_exact(route["owner_url"], route["owner_ip"])
            _require_employer_embed(employer, route)
            application = await _get_exact(route["application_url"], route["application_ip"])
            form = _ReviewForm()
            form.feed(application.decode("utf-8"))
            form.close()
            if not form.found:
                raise ValueError("exact application did not contain a visible usable form control")
    except (TimeoutError, httpx.HTTPError, UnicodeError, RecursionError) as error:
        raise ValueError("exact public capture unavailable within the review limits") from error
    if monotonic() - start >= _TOTAL_SECONDS:
        raise ValueError("exact public capture exceeded the total review time")
    checked_at = datetime.now(UTC)
    if checked_at >= _utc(route["expires_at"], "expiry"):
        raise ValueError("route authority expired during capture")
    return {
        "status": "review_candidate",
        "review_key": f'greenhouse:{route["board"]}:{route["job_id"]}',
        "source": "greenhouse",
        "source_board_id": route["board"],
        "source_job_id": str(route["job_id"]),
        "apply_url": route["application_url"],
        "approved_route_sha256": approved_sha256,
        "employer_capture_sha256": sha256(employer).hexdigest(),
        "application_capture_sha256": sha256(application).hexdigest(),
        "checked_at": checked_at.isoformat(),
        "duplicate_check": "not_checked",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-only", required=True, action="store_true")
    parser.add_argument("--approved-route", required=True, type=Path)
    parser.add_argument("--approved-sha256", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--job-id", help="Numeric ID under an approved employer route")
    source.add_argument("--submitted-url", help="Exact submitted URL under a per-job approval")
    args = parser.parse_args()
    try:
        approved = manual._read_private_file(args.approved_route)
        check = (
            check_employer_job_for_review(approved, args.approved_sha256, args.job_id)
            if args.job_id is not None
            else check_for_review(approved, args.approved_sha256, args.submitted_url)
        )
        receipt = asyncio.run(check)
    except OSError:
        parser.exit(2, "Review held: could not read private route approval\n")
    except ValueError as error:
        parser.exit(2, f"Review held: {error}\n")
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
