"""Review a captured Teamtailor RSS feed; never interprets pubDate as first publication."""

import hashlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from uuid import UUID

_MAX_FEED_BYTES = 1_000_000
_MAX_ITEMS = 100
_JOB_PATH = re.compile(r"/jobs/([1-9][0-9]{0,19})-[a-z0-9][a-z0-9-]{0,220}", re.ASCII)
_HOST = re.compile(r"[a-z0-9][a-z0-9.-]{1,200}[a-z0-9]", re.ASCII)
_EXPLICIT_OFFSET = re.compile(r" [+-][0-9]{4}\Z", re.ASCII)


@dataclass(frozen=True)
class FeedLead:
    guid: str
    position_id: str
    listing_url: str
    title: str
    advertised_at: datetime | None
    content_fingerprint: str | None
    remote_status: str


@dataclass(frozen=True)
class SeenLead:
    guid: str
    position_id: str
    content_fingerprint: str | None


@dataclass(frozen=True)
class Review:
    lead: FeedLead
    disposition: str
    first_publication_verified: bool = False


def _field(row: ET.Element, name: str) -> str:
    matches = row.findall(name)
    if len(matches) > 1:
        raise ValueError("Ambiguous feed field")
    return (matches[0].text or "").strip() if matches else ""


def parse_feed(
    *,
    host: str,
    response_url: str,
    status: int,
    redirected: bool,
    complete_body: bool,
    body: bytes,
) -> tuple[FeedLead, ...] | None:
    """Parse a single exact employer's first RSS page. Missing rows never imply closure."""
    if (
        not _HOST.fullmatch(host)
        or any(not part or part.startswith("-") or part.endswith("-") or len(part) > 63
               for part in host.split("."))
        or response_url != f"https://{host}/jobs.rss"
        or type(status) is not int
        or status != 200
        or redirected is not False
        or complete_body is not True
        or not 0 < len(body) <= _MAX_FEED_BYTES
        or b"\x00" in body
    ):
        return None
    try:
        xml = body.decode("utf-8-sig")
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.IGNORECASE):
            return None
        root = ET.fromstring(xml)
        channels = root.findall("channel")
        if root.tag != "rss" or len(channels) != 1:
            return None
        items = channels[0].findall("item")
        if len(items) > _MAX_ITEMS:
            return None
        seen_guids, seen_positions, leads = set(), set(), []
        for row in items:
            raw_guid = _field(row, "guid")
            guid = str(UUID(raw_guid))
            url = urlsplit(_field(row, "link"))
            path = _JOB_PATH.fullmatch(url.path)
            if (
                raw_guid.lower() != guid
                or guid in seen_guids
                or url.scheme != "https"
                or url.netloc != host
                or url.query
                or url.fragment
                or path is None
                or path[1] in seen_positions
            ):
                return None
            title = _field(row, "title")
            if not 0 < len(title) <= 300:
                return None
            date_text = _field(row, "pubDate")
            try:
                advertised = (
                    parsedate_to_datetime(date_text) if _EXPLICIT_OFFSET.search(date_text) else None
                )
                advertised = advertised.astimezone(UTC) if advertised and advertised.tzinfo else None
            except (ValueError, TypeError, OverflowError):
                advertised = None
            description = _field(row, "description")
            fingerprint = None
            if description:
                canonical = " ".join(title.casefold().split()) + "\0" + " ".join(
                    description.casefold().split()
                )
                fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
            leads.append(FeedLead(guid, path[1], url.geturl(), title, advertised, fingerprint,
                                  _field(row, "remoteStatus").casefold()))
            seen_guids.add(guid)
            seen_positions.add(path[1])
        return tuple(leads)
    except (ValueError, UnicodeError, ET.ParseError):
        return None


def review_leads(
    leads: tuple[FeedLead, ...],
    history: tuple[SeenLead, ...],
    *,
    now: datetime,
) -> tuple[Review, ...]:
    """Known identities and exact content copies are held regardless of a refreshed date.

    History must already be scoped to this employer. Even an unmatched item with
    a recent feed date needs separately verified original-publication evidence.
    """
    if now.utcoffset() is None:
        raise ValueError("Use an explicit evaluation timezone.")
    guids = {old.guid for old in history}
    positions = {old.position_id for old in history}
    fingerprints = {old.content_fingerprint for old in history if old.content_fingerprint}
    cutoff = now - timedelta(hours=72)
    out = []
    for lead in leads:
        if lead.guid in guids or lead.position_id in positions:
            disposition = "previously_seen"
        elif lead.content_fingerprint and lead.content_fingerprint in fingerprints:
            disposition = "possible_repost"
        elif lead.advertised_at is None or lead.advertised_at > now:
            disposition = "unknown_advertised_date"
        elif lead.advertised_at < cutoff:
            disposition = "stale_advertised_date"
        else:
            disposition = "needs_original_date_proof"
        out.append(Review(lead, disposition))
    return tuple(out)
