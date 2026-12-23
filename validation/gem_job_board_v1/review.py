"""Gem public Job Board API review collector; never registers or exports jobs.

Provider docs distinguish first publication of a post from record creation
and updates. Multiple post IDs may belong to one internal requisition. An
unseen requisition is not proof of its age; keep these results review-only.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx

from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    Job,
    RemoteStatus,
    SourceTarget,
)
from job_scout.incremental_funnel import validate_adapter_contracts
from job_scout.normalization.core import html_to_text

_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_ORIGIN = "https://api.gem.com/job_board/v0"
_MAX_BYTES = 2_000_000
_US_REMOTE_LABELS = {"United States", "United States - Remote"}
_SOFTWARE_TITLE = re.compile(
    r"\b(?:software|backend|back[ -]end|frontend|front[ -]end|full[ -]stack|"
    r"mobile|ios|android|web)\s+(?:software\s+)?(?:engineer|developer)\b",
    re.IGNORECASE,
)


def _us_remote_label(row):
    location = row.get("location")
    name = location.get("name") if isinstance(location, dict) else None
    return (
        name if row.get("location_type") == "remote"
        and isinstance(name, str) and name in _US_REMOTE_LABELS else None
    )


def _timestamp(value, now):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.utcoffset() is not None and stamp <= now else None
    except (TypeError, ValueError, OverflowError):
        return None


def _identity(row, board):
    post, internal, req = (row.get(k) for k in ("id", "internal_job_id", "requisition_id"))
    if not isinstance(post, str) or not _ID.fullmatch(post):
        return None
    if not isinstance(internal, str) or not _ID.fullmatch(internal):
        return None
    if not isinstance(req, str) or not req.strip() or len(req) > 200:
        return None
    url = row.get("absolute_url")
    if not isinstance(url, str):
        return None
    if any(ord(ch) <= 32 for ch in url):
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if (u.scheme, u.netloc, u.path.rstrip("/"), u.query, u.fragment) != (
            "https", "jobs.gem.com", f"/{board}/{post}", "", ""):
        return None
    return post, internal, req.strip()


class GemReviewCollector:
    source = "gem"

    def __init__(self, client, *, clock=lambda: datetime.now(UTC), details=8, skip_stale_details=False):
        if type(details) is not int or not 0 <= details <= 8:
            raise ValueError("Gem detail cap is 0 to 8")
        self.client, self.clock, self.details = client, clock, details
        self.skip_stale_details = skip_stale_details
        self.stale_detail_skips = 0

    def _get(self, url):
        with self.client.stream("GET", url, follow_redirects=False) as r:
            if r.status_code != 200 or str(r.url) != url:
                raise ValueError("Gem response is not an exact active read")
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf.extend(chunk)
                if len(buf) > _MAX_BYTES:
                    raise ValueError("Gem response limit")
            return json.loads(buf)

    def collect(self, target: SourceTarget, *, prior=None):
        validate_adapter_contracts((self.source,))
        self.stale_detail_skips = 0
        board = target.board_id
        prior = prior or {}  # explicit saved map: (board, internal ID, requisition) -> earliest
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("Gem review clock must have an explicit timezone")

        def result(status, jobs=(), errors=()):
            return CollectionResult(source=self.source, target=target, status=status,
                                    jobs=list(jobs), errors=list(errors))

        if not _SLUG.fullmatch(board):
            return result(CollectionStatus.INVALID_TARGET, errors=("invalid Gem board",))
        base = f"{_ORIGIN}/{board}/job_posts"
        try:
            rows = self._get(base + "/")
            if not isinstance(rows, list):
                raise TypeError("Gem list must be a complete array")
        except (httpx.HTTPError, TypeError, ValueError):
            return result(CollectionStatus.PROVIDER_ERROR, errors=("Gem list unavailable",))
        jobs, incomplete = [], False
        earliest = {}
        for key, seen_at in prior.items():
            if not isinstance(key, tuple) or len(key) != 3 or key[0] != board:
                continue
            if (
                not isinstance(seen_at, datetime) or seen_at.utcoffset() is None
                or seen_at > now
            ):
                incomplete = True
                continue
            earliest[key] = seen_at.astimezone(UTC)
        entries = []
        posts = Counter()
        internal_to_req = defaultdict(set)
        req_to_internal = defaultdict(set)
        # Review exact parent identity and timestamps for every list member
        # before using any current listing as a freshness signal.
        for row in rows:
            if not isinstance(row, dict) or not (identity := _identity(row, board)):
                incomplete = True
                continue
            post, internal, req = identity
            posts[post] += 1
            internal_to_req[internal].add(req)
            req_to_internal[req].add(internal)
            entries.append((row, identity))
        validated = []
        for row, identity in entries:
            post, internal, req = identity
            if posts[post] != 1 or len(internal_to_req[internal]) != 1 or len(req_to_internal[req]) != 1:
                incomplete = True
                continue
            key = (board, internal, req)
            stamp = _timestamp(row.get("first_published_at"), now)
            if stamp is not None:
                earliest[key] = min(earliest.get(key, stamp), stamp)
            validated.append((row, identity, key, stamp))
        cutoff = now - timedelta(hours=72)
        if self.skip_stale_details:
            # Exact list/detail first_published_at agreement is required below.
            # An unambiguously stale list timestamp therefore cannot pass the
            # review window, regardless of what detail says. Unknown dates
            # and newer repost/alias evidence must still take the existing path.
            before = len(validated)
            validated = [entry for entry in validated if entry[3] is None or entry[3] >= cutoff]
            self.stale_detail_skips = before - len(validated)
        if len(validated) > self.details:
            incomplete = True

        def priority(candidate):
            row, _, key, stamp = candidate
            title = row.get("title")
            # Prioritize only; this is not a substitute for the delivery match
            # rules. Check the earliest known parent date from the *full* list.
            likely = (_us_remote_label(row) and isinstance(title, str)
                      and _SOFTWARE_TITLE.search(title))
            return not (likely and stamp is not None and earliest[key] >= cutoff)

        selected = (
            sorted(validated, key=priority)[:self.details]
            if len(validated) > self.details else validated
        )
        for row, (post, internal, req), key, stamp in selected:
            try:
                detail = self._get(f"{base}/{post}")
                if not isinstance(detail, dict) or _identity(detail, board) != (post, internal, req):
                    raise ValueError("different Gem detail identity")
                if stamp is None or _timestamp(detail.get("first_published_at"), now) != stamp:
                    raise ValueError("unverified first publication")
                if detail.get("title") != row.get("title") or not isinstance(detail.get("title"), str):
                    raise ValueError("Gem title mismatch")
                location = detail.get("location")
                name = location.get("name") if isinstance(location, dict) else None
                remote = detail.get("location_type") == row.get("location_type") == "remote"
                # Exact, matching list/detail evidence only; no office or
                # worldwide label inference.
                region = _us_remote_label(row)
                country = region is not None and region == _us_remote_label(detail)
                description = detail.get("content")
                if not isinstance(description, str):
                    raise TypeError("Gem description unavailable")
                url = detail["absolute_url"]
                jobs.append(Job(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"gem:{board}:{post}")),
                    source=self.source, source_job_id=post, source_board_id=board,
                    title=detail["title"], company=target.company, employer_id=target.employer_id,
                    job_url=url, canonical_url=url, apply_url=url, posted_at=None,
                    remote_status=RemoteStatus.REMOTE if remote else RemoteStatus.UNKNOWN,
                    eligible_countries={"United States"} if country else set(),
                    description_html=description, description_text=html_to_text(description),
                    content_fingerprint=hashlib.sha256(json.dumps(
                        [detail["title"], description, name, remote],
                        separators=(",", ":"),
                    ).encode()).hexdigest(),
                    raw_metadata={
                        "first_post_published_at": stamp.isoformat(),
                        "earliest_known_vacancy_at": earliest[key].isoformat(),
                        "internal_job_id": internal, "requisition_id": req,
                        "review_only": True,
                    },
                ))
            except (httpx.HTTPError, TypeError, ValueError):
                incomplete = True
                # No retry or fallback after uncertain detail.
                break
        return result(CollectionStatus.PARTIAL if incomplete else CollectionStatus.SUCCESS,
                      jobs, ("incomplete evidence",) if incomplete else ())
