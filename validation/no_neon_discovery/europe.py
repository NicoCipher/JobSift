"""Bounded, review-only access to vendor-documented European ATS samples."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from xml.etree import ElementTree as ET

import httpx

from job_scout.incremental_funnel import validate_adapter_contracts
from validation.no_neon_discovery.review_feed_checkpoint import (
    FeedRow,
    ReviewFeedCheckpoint,
    etag_value,
)
from validation.personio_public_feed_v1.review import review_personio_feed
from validation.teamtailor_rss_v1.review import parse_feed as parse_teamtailor_feed

EUROPE_PROVIDERS = ("personio", "teamtailor", "recruitee")
MAX_BODY_BYTES = 1_000_000
EUROPE_BOARD_URLS = MappingProxyType({
    # https://developer.personio.de/v1.0/reference/get_xml
    "personio": "https://personio.jobs.personio.de/xml?language=en",
    # https://support.teamtailor.com/en/articles/11171756-rss-feed-how-to-guide
    "teamtailor": "https://career.teamtailor.com/jobs.rss",
    # Recruitee vendor Tellent's own public careers board; offers schema verified.
    "recruitee": "https://careers.tellent.com/api/feeds/offers.xml",
})
_XML_TYPES = frozenset({"application/xml", "text/xml", "application/rss+xml"})


def _offer_field(row: ET.Element, name: str) -> str:
    fields = row.findall(name)
    if len(fields) > 1 or (fields and len(fields[0])):
        # A duplicated scalar is an ambiguous feed, not a first-wins identity
        # or date. Preserve the prior private checkpoint on such a response.
        raise ValueError("Ambiguous Recruitee offer field")
    return (fields[0].text or "").strip() if fields else ""


def _tellent_offers(body):
    # The public careers endpoint returns offers, not the syndication jobs feed.
    try:
        raw = body.decode("utf-8-sig")
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.IGNORECASE):
            return None
        root = ET.fromstring(raw)
        if root.tag != "offers" or len(root) > 500:
            return None
        ids, paths, leads = set(), set(), []
        for row in root:
            offer_id = _offer_field(row, "id")
            slug = _offer_field(row, "slug")
            title = _offer_field(row, "title")
            link = _offer_field(row, "careers_url")
            company = _offer_field(row, "company_name")
            # Validate the value we will actually display, not a URL parser's
            # normalized copy (which may silently strip embedded whitespace).
            path = f"/o/{slug}"
            if (
                row.tag != "offer" or company != "Tellent"
                or not re.fullmatch(r"[1-9][0-9]{0,15}", offer_id)
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,149}", slug)
                or not title or len(title) > 300
                or link != f"https://careers.tellent.com{path}"
                or offer_id in ids or path in paths
            ):
                return None
            ids.add(offer_id)
            paths.add(path)
            # A sole invalid date remains unknown; duplicates fail the feed.
            published = _offer_field(row, "published_at")
            try:
                stamp = datetime.strptime(published, "%Y-%m-%d %H:%M:%S UTC")
                stamp = stamp.replace(tzinfo=UTC)
            except ValueError:
                stamp = None
            leads.append(FeedRow(offer_id, title, link, stamp.isoformat() if stamp else None))
        return tuple(leads)
    except (UnicodeError, ValueError, ET.ParseError):
        return None


def _review_report(source, rows, now):
    reason = {
        "personio": "needs_original_date_proof",
        "teamtailor": "advertised_date_only",
        "recruitee": "published_date_not_original_vacancy_proof",
    }[source]
    shown = []
    for row in sorted(rows, key=lambda lead: lead.url):
        if source != "personio":
            if row.posting_signal is None:
                continue
            stamp = datetime.fromisoformat(row.posting_signal)
            if not now - timedelta(hours=72) <= stamp <= now:
                continue
        shown.append({
            "title": row.title, "url": row.url, "posting_signal": row.posting_signal,
            "delivery_disposition": "unverified_review_only", "review_reason": reason,
        })
        if len(shown) == 25:
            break
    return {"status": "reviewed_not_delivery_verified", "raw_rows": len(rows),
            "normalized": len(rows), "review_only": shown}


def collect_europe_review(source, now, *, get: Callable[..., httpx.Response],
                          checkpoint: ReviewFeedCheckpoint | None = None):
    """One scoped feed request; the optional private snapshot is never a delivery source."""
    if source not in EUROPE_PROVIDERS:
        raise ValueError("Unknown European review provider.")
    validate_adapter_contracts((source,))
    if now.utcoffset() is None:
        raise ValueError("Use an explicit evaluation timezone.")
    url = EUROPE_BOARD_URLS.get(source)
    out = {
        "board": (f"{source}:{httpx.URL(url).host}" if url else None),
        "status": "not_reviewed_no_vetted_board",
        "requests": 0,
        "raw_rows": None,
        "normalized": 0,
        "review_only": [],
    }
    if url is None:
        return out
    out["requests"] = 1
    prior = checkpoint.previous(source, url, now) if checkpoint is not None else None
    funnel = checkpoint.funnel(source, url, prior) if checkpoint is not None else None
    condition = funnel.plan_board_request(source, url)["headers"] if funnel else {}
    try:
        response = get(url, headers=condition) if condition else get(url)
        if response.history or str(response.url) != url or response.request.method != "GET":
            return out | {"status": "unexpected_response"}
        if response.status_code == 304:
            if (prior is None or not condition or response.content
                or response.request.headers.get("If-None-Match") != prior.etag
                or ("ETag" in response.headers and etag_value(response.headers["ETag"]) != prior.etag)):
                return out | {"status": "unexpected_response"}
            return out | _review_report(source, prior.rows, now) | {
                "response_bytes": 0, "feed_not_modified": True,
                "feed_delta": {"new": 0, "changed": 0, "unchanged": len(prior.rows)},
            }
        if response.status_code == 429:
            return out | {"status": "rate_limited"}
        if response.status_code != 200:
            return out | {"status": "unexpected_response"}
        media = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        size = response.headers.get("Content-Length")
        if media not in _XML_TYPES or encoding != "identity":
            return out | {"status": "unexpected_response"}
        body = response.content
        out["response_bytes"] = len(body)
        if not 0 < len(body) <= MAX_BODY_BYTES or (
            size is not None and (
                not size.isascii() or not size.isdecimal() or len(size) > 8
                or int(size) != len(body)
            )
        ):
            return out | {"status": "incomplete_or_oversized"}
    except (OSError, httpx.HTTPError, httpx.StreamError, RuntimeError):
        return out | {"status": "transport_failed"}

    if source == "recruitee":
        rows = _tellent_offers(body)
    elif source == "personio":
        leads = review_personio_feed(
            board="personio", zone="de", response_url=url, status=200,
            redirected=False, bounded_complete=True, observed_at=now, now=now, body=body,
        )
        rows = None if leads is None else tuple(
            FeedRow(lead.position_id, lead.title, lead.listing_url, None) for lead in leads
        )
    else:
        leads = parse_teamtailor_feed(
            host="career.teamtailor.com", response_url=url, status=200,
            redirected=False, complete_body=True, body=body,
        )
        rows = None if leads is None else tuple(
            FeedRow(lead.position_id, lead.title, lead.listing_url,
                    lead.advertised_at.isoformat() if lead.advertised_at else None,
                    lead.content_fingerprint) for lead in leads
        )
    if rows is None:
        return out | {"status": "parse_failed"}
    if checkpoint is not None and funnel is not None:
        # A feed representation can omit or filter listings. Never infer closure
        # or republishing from its absence or from its advertised dates.
        delta = funnel.apply_board_observation(
            source, url, snapshots=tuple(row.snapshot() for row in rows),
            complete=False, observed_at=now, bytes_transferred=len(body),
        )
        out["feed_delta"] = {
            "new": len(delta.new_ids), "changed": len(delta.edited_not_repost_ids),
            "unchanged": len(delta.unchanged_ids),
        }
        out["feed_not_modified"] = False
        checkpoint.record(source, url, rows, response.headers.get("ETag"), now)
    return out | _review_report(source, rows, now)
