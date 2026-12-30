"""Inspect a saved, documented Recruitee XML shape without fetching or delivering."""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import parse_qsl, urlsplit, urlunsplit

_MAX_BYTES = 1_000_000
_MAX_OFFERS = 500
_TENANT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_COMPANY_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)
_REFERENCE = re.compile(r"offer-[a-z0-9]{1,80}:[1-9][0-9]{0,19}", re.ASCII)
_LISTING_PATH = re.compile(r"(?:/l/[a-z]{2}(?:-[a-zA-Z]{2})?)?/o/[a-z0-9][a-z0-9-]{0,249}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
    re.ASCII,
)


@dataclass(frozen=True)
class FeedLead:
    tenant: str
    company_id: str
    reference: str
    listing_url: str
    title: str
    feed_added_at: datetime | None


@dataclass(frozen=True)
class Review:
    lead: FeedLead
    disposition: Literal["previously_seen", "feed_date_unknown", "needs_original_date_proof"]
    original_posted_at: None = None
    delivery_allowed: Literal[False] = False


def _field(row: ET.Element, name: str) -> str:
    fields = row.findall(name)
    if len(fields) > 1 or fields and len(fields[0]):
        raise ValueError("Ambiguous feed field")
    return (fields[0].text or "").strip() if fields else ""


def _feed_date(value: str, observed_at: datetime) -> datetime | None:
    if not _TIMESTAMP.fullmatch(value):
        return None
    try:
        date = datetime.fromisoformat(value)
        offset = date.utcoffset()
        if offset is None or not timedelta(hours=-12) <= offset <= timedelta(hours=14):
            return None
        date = date.astimezone(UTC)
        return date if date <= observed_at else None
    except (ValueError, OverflowError):
        return None


def _listing_url(tenant: str, value: str) -> str:
    if not value.isascii() or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("Invalid listing URL")
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or url.netloc not in {f"{tenant}.recruitee.com", f"{tenant}.s.recruitee.com"}
        or url.fragment
        or not _LISTING_PATH.fullmatch(url.path)
        or url.query
        and (
            len(url.query) > 220
            or len(query := parse_qsl(url.query, strict_parsing=True, max_num_fields=1)) != 1
            or query[0][0] != "source"
            or not query[0][1]
        )
    ):
        raise ValueError("Listing outside the selected employer careers board")
    return urlunsplit((url.scheme, url.netloc, url.path, "", ""))


def parse_feed(
    *,
    tenant: str,
    company_id: str,
    response_url: str,
    status: int,
    redirected: bool,
    complete_body: bool,
    observed_at: datetime,
    body: bytes,
) -> tuple[FeedLead, ...] | None:
    """Exact, single-board capture only; None means unverified, not zero openings.

    XML format follows the vendor's job-board feed schema. A future capture using
    the documented tenant endpoint must still prove it emits this shape.
    """
    if (
        not _TENANT.fullmatch(tenant)
        or not _COMPANY_ID.fullmatch(company_id)
        or response_url != f"https://{tenant}.recruitee.com/api/feeds/offers.xml"
        or type(status) is not int
        or status != 200
        or redirected is not False
        or complete_body is not True
        or observed_at.utcoffset() is None
        or not 0 < len(body) <= _MAX_BYTES
        or b"\x00" in body
    ):
        return None
    try:
        raw = body.decode("utf-8-sig")
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.IGNORECASE):
            return None
        root = ET.fromstring(raw)
        if root.tag != "jobs" or len(root) > _MAX_OFFERS:
            return None
        out: list[FeedLead] = []
        references: set[str] = set()
        links: set[str] = set()
        for row in root:
            if row.tag != "job" or _field(row, "company_id") != company_id:
                return None
            reference, title = _field(row, "reference"), _field(row, "title")
            link = _listing_url(tenant, _field(row, "url"))
            if (
                not _REFERENCE.fullmatch(reference)
                or not 0 < len(title) <= 300
                or reference in references
                or link in links
            ):
                return None
            references.add(reference)
            links.add(link)
            # posted is when the offer was added to this feed; updated is never freshness.
            feed_added_at = _feed_date(_field(row, "posted"), observed_at)
            out.append(FeedLead(tenant, company_id, reference, link, title, feed_added_at))
        return tuple(out)
    except (ET.ParseError, UnicodeError, ValueError):
        return None


def review_leads(
    leads: tuple[FeedLead, ...],
    history: tuple[FeedLead, ...] = (),
) -> tuple[Review, ...]:
    """Use same-board historical matches to hold, never to approve a new vacancy."""
    refs = {(lead.tenant, lead.company_id, lead.reference) for lead in history}
    urls = {(lead.tenant, lead.company_id, lead.listing_url) for lead in history}
    return tuple(
        Review(
            lead,
            (
                "previously_seen"
                if (lead.tenant, lead.company_id, lead.reference) in refs
                or (lead.tenant, lead.company_id, lead.listing_url) in urls
                else "feed_date_unknown"
                if lead.feed_added_at is None
                else "needs_original_date_proof"
            ),
        )
        for lead in leads
    )
