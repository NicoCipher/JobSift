"""One bounded, unauthenticated Workday list read for manual review only."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import unquote

import httpx

from job_scout.domain.models import CollectionResult, CollectionStatus, Job, SourceTarget

_LIMIT = 20
_MAX_BODY = 262_144
_HOST = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.wd[0-9]+\.myworkdayjobs\.com", re.IGNORECASE | re.ASCII)
_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}", re.ASCII)
_SEGMENT = re.compile(r"(?:[A-Za-z0-9_~.()-]|%[0-9A-Fa-f]{2})+", re.ASCII)


def _safe_path(path: object) -> bool:
    if not isinstance(path, str) or not path.startswith("/job/") or len(path) > 1000:
        return False
    for part in path[len("/job/"):].split("/"):
        if not _SEGMENT.fullmatch(part):
            return False
        decoded = unquote(part, errors="strict")
        if decoded in {".", ".."} or any(
            c in "/\\?#%" or ord(c) < 32 or ord(c) == 127 for c in decoded
        ):
            return False
    return True


def workday_defer_until(hint: str | None, observed_at: datetime) -> datetime:
    """Keep the one-hour floor, and never shorten a valid server cooldown."""
    if observed_at.utcoffset() is None:
        raise ValueError("Workday cooldown requires a timezone")
    ceiling = datetime.max.replace(tzinfo=UTC)
    try:
        observed_at = observed_at.astimezone(UTC)
        default = observed_at + timedelta(hours=1)
    except OverflowError:
        return ceiling
    value = (hint or "").strip()
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        if len(digits) > 8:
            return ceiling
        try:
            return max(default, observed_at + timedelta(seconds=int(digits)))
        except OverflowError:
            return ceiling
    try:
        defer = parsedate_to_datetime(value)
        return max(default, defer.astimezone(UTC)) if defer.utcoffset() is not None else default
    except (TypeError, ValueError, OverflowError):
        return default


def collect_workday_list_only(
    target: SourceTarget, client: httpx.Client, *, observed_at: datetime,
    on_defer: Callable[[datetime], None] | None = None,
) -> CollectionResult:
    """Return a first-page observation, not active, eligible or fresh-vacancy proof."""
    def result(status, *, message, jobs=(), raw=None):
        return CollectionResult(
            source="workday", target=target, status=status, jobs=list(jobs),
            errors=[message], raw_postings_received=raw,
        )

    config = target.workday
    if (
        config is None or target.board_id != config.board_id
        or not _HOST.fullmatch(config.host) or not _TOKEN.fullmatch(config.tenant)
        or not _TOKEN.fullmatch(config.site) or observed_at.utcoffset() is None
    ):
        return result(CollectionStatus.INVALID_TARGET, message="unverified Workday coordinates")
    origin = f"https://{config.host.lower()}"
    url = f"{origin}/wday/cxs/{config.tenant}/{config.site}/jobs"
    try:
        with client.stream(
            "POST", url, follow_redirects=False,
            json={"appliedFacets": {}, "limit": _LIMIT, "offset": 0, "searchText": ""},
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        ) as reply:
            if reply.status_code == 429 or "retry-after" in reply.headers:
                if on_defer is not None:
                    on_defer(workday_defer_until(reply.headers.get("Retry-After"), observed_at))
                return result(CollectionStatus.RATE_LIMITED, message="Workday deferred; no retry")
            if reply.status_code != 200 or str(reply.url) != url:
                return result(CollectionStatus.PROVIDER_ERROR, message="unexpected Workday reply")
            if reply.headers.get("content-encoding", "identity").lower().strip() != "identity":
                return result(CollectionStatus.PARSE_FAILURE, message="unexpected Workday encoding")
            body = bytearray()
            for chunk in reply.iter_bytes(chunk_size=65_536):
                body.extend(chunk)
                if len(body) > _MAX_BODY:
                    return result(CollectionStatus.PARSE_FAILURE, message="Workday reply too large")
            payload = json.loads(body)
    except httpx.RequestError:
        return result(CollectionStatus.NETWORK_FAILURE, message="Workday request failed; no retry")
    except (UnicodeError, ValueError, RecursionError):
        return result(CollectionStatus.PARSE_FAILURE, message="invalid Workday JSON")

    total = payload.get("total") if isinstance(payload, dict) else None
    rows = payload.get("jobPostings") if isinstance(payload, dict) else None
    if (
        type(total) is not int or not isinstance(rows, list)
        or not 0 <= len(rows) <= _LIMIT or total < len(rows)
    ):
        return result(CollectionStatus.PARSE_FAILURE, message="invalid Workday first page")
    parsed = []
    seen = set()
    repeated = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        path, title = row.get("externalPath"), row.get("title")
        try:
            if not _safe_path(path):
                continue
        except UnicodeError:
            continue
        if path in seen:
            repeated.add(path)
        seen.add(path)
        if not isinstance(title, str) or not 0 < len(title.strip()) <= 300:
            continue
        location = row.get("locationsText")
        posted = row.get("postedOn")
        parsed.append((path, title.strip(), location, posted))

    jobs = []
    for path, title, location, posted in parsed:
        if path in repeated:
            continue
        location = location if isinstance(location, str) and len(location) <= 500 else None
        posted = posted if isinstance(posted, str) and len(posted) <= 120 else None
        digest = hashlib.sha256(f"{target.board_id}\0{path}".encode()).hexdigest()
        listing = f"{origin}/{config.site}{path}"
        jobs.append(Job(
            id=f"workday-list:{digest}", source="workday",
            source_job_id=path, source_board_id=target.board_id, title=title,
            company=target.company, employer_id=target.employer_id,
            job_url=listing, canonical_url=listing, location_text=location,
            discovered_at=observed_at, last_seen_at=observed_at, content_fingerprint=digest,
            raw_metadata={"review_only": True, "first_publication_verified": False,
                          "list_advertised_posted": posted},
            discovered_via="public_cxs_first_page",
        ))
    return result(
        CollectionStatus.PARTIAL,
        message="Workday first page only; no verified vacancy identity, freshness or direct apply",
        jobs=jobs, raw=len(rows),
    )
