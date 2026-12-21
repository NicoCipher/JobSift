"""Bounded, review-only access to vendor-documented European ATS samples."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import httpx

from validation.personio_public_feed_v1.review import review_personio_feed
from validation.recruitee_xml_v1.review import parse_feed as parse_recruitee_feed
from validation.teamtailor_rss_v1.review import parse_feed as parse_teamtailor_feed
from validation.teamtailor_rss_v1.review import review_leads as review_teamtailor_leads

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
_PERSONIO_FEED = re.compile(
    r"^https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.jobs\.personio\.(de|com)/xml\?language=en$"
)
_TEAMTAILOR_FEED = re.compile(
    r"^https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.teamtailor\.com)/jobs\.rss$"
)
_RECRUITEE_FEED = re.compile(
    r"^https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.recruitee\.com/api/feeds/offers\.xml$"
)


def _tellent_offers(body, now):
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
            offer_id, slug = row.findtext("id", "").strip(), row.findtext("slug", "").strip()
            title = row.findtext("title", "").strip()
            link = row.findtext("careers_url", "").strip()
            origin = urlsplit(link)
            if (
                row.tag != "offer" or row.findtext("company_name", "").strip() != "Tellent"
                or not re.fullmatch(r"[1-9][0-9]{0,15}", offer_id)
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,149}", slug)
                or not title or len(title) > 300 or origin.scheme != "https"
                or origin.netloc != "careers.tellent.com" or origin.path != f"/o/{slug}"
                or origin.query or origin.fragment or offer_id in ids or origin.path in paths
            ):
                return None
            ids.add(offer_id)
            paths.add(origin.path)
            try:
                stamp = datetime.strptime(row.findtext("published_at", ""), "%Y-%m-%d %H:%M:%S UTC")
                stamp = stamp.replace(tzinfo=UTC)
            except ValueError:
                continue
            if now - timedelta(hours=72) <= stamp <= now:
                leads.append({"title": title, "url": link, "posting_signal": stamp.isoformat(),
                              "delivery_disposition": "unverified_review_only",
                              "review_reason": "published_date_not_original_vacancy_proof"})
        return len(ids), leads
    except (UnicodeError, ValueError, ET.ParseError):
        return None


def _validated_europe_url(source, board_url):
    if source == "personio":
        match = _PERSONIO_FEED.fullmatch(board_url)
        return (match[1], match[2]) if match else None
    if source == "teamtailor":
        match = _TEAMTAILOR_FEED.fullmatch(board_url)
        return (match[1],) if match else None
    if board_url == EUROPE_BOARD_URLS["recruitee"]:
        return ("tellent",)
    match = _RECRUITEE_FEED.fullmatch(board_url)
    return (match[1],) if match else None


def collect_europe_review(
    source,
    now,
    *,
    get: Callable[[str], httpx.Response],
    board_url: str | None = None,
    recruitee_company_id: str | None = None,
):
    """Request one exact URL only; `get` must bound the stream and reject redirects/retries."""
    if source not in EUROPE_PROVIDERS:
        raise ValueError("Unknown European review provider.")
    if now.utcoffset() is None:
        raise ValueError("Use an explicit evaluation timezone.")
    url = EUROPE_BOARD_URLS.get(source) if board_url is None else board_url
    parsed = _validated_europe_url(source, url) if url else None
    if url is not None and parsed is None:
        raise ValueError("Invalid European review board URL.")
    out = {
        "board": (f"{source}:{httpx.URL(url).host}" if url else None),
        "status": "not_reviewed_no_vetted_board",
        "requests": 0,
        "raw_rows": None,
        "normalized": 0,
        "review_only": [],
    }
    if url is None or parsed is None:
        return out
    if source == "recruitee" and url != EUROPE_BOARD_URLS["recruitee"] and not recruitee_company_id:
        return out | {"status": "recruitee_company_id_required"}
    out["requests"] = 1
    try:
        response = get(url)
        if response.history or str(response.url) != url or response.request.method != "GET":
            return out | {"status": "unexpected_response"}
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
        if url == EUROPE_BOARD_URLS["recruitee"]:
            observed = _tellent_offers(body, now)
            if observed is None:
                return out | {"status": "parse_failed"}
            count, rows = observed
        else:
            leads = parse_recruitee_feed(
                tenant=parsed[0], company_id=recruitee_company_id or "",
                response_url=url, status=200, redirected=False,
                complete_body=True, observed_at=now, body=body,
            )
            if leads is None:
                return out | {"status": "parse_failed"}
            count = len(leads)
            rows = [
                {"title": lead.title, "url": lead.listing_url,
                 "posting_signal": (lead.feed_added_at.isoformat() if lead.feed_added_at else None),
                 "delivery_disposition": "unverified_review_only",
                 "review_reason": "needs_original_date_proof"}
                for lead in leads
                if lead.feed_added_at is None or now - timedelta(hours=72) <= lead.feed_added_at <= now
            ]
        return out | {"status": "reviewed_not_delivery_verified", "raw_rows": count,
                      "normalized": count, "review_only": sorted(rows, key=lambda row: row["url"])[:100]}

    if source == "personio":
        board, zone = parsed
        leads = review_personio_feed(
            board=board, zone=zone, response_url=url, status=200,
            redirected=False, bounded_complete=True, observed_at=now, now=now, body=body,
        )
        if leads is None:
            return out | {"status": "parse_failed"}
        rows = [
            {"title": lead.title, "url": lead.listing_url, "posting_signal": None,
             "delivery_disposition": "unverified_review_only",
             "review_reason": "needs_original_date_proof"}
            for lead in leads
        ]
    else:
        leads = parse_teamtailor_feed(
            host=parsed[0], response_url=url, status=200,
            redirected=False, complete_body=True, body=body,
        )
        if leads is None:
            return out | {"status": "parse_failed"}
        rows = [
            {"title": review.lead.title, "url": review.lead.listing_url,
             "posting_signal": review.lead.advertised_at.isoformat(),
             "delivery_disposition": "unverified_review_only",
             "review_reason": "advertised_date_only"}
            for review in review_teamtailor_leads(leads, (), now=now)
            if review.lead.advertised_at is not None
            and now - timedelta(hours=72) <= review.lead.advertised_at <= now
        ]
    return out | {
        "status": "reviewed_not_delivery_verified", "raw_rows": len(leads),
        "normalized": len(leads), "review_only": sorted(rows, key=lambda row: row["url"])[:100],
    }
