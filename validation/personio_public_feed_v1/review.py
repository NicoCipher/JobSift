"""Inspect an already fetched Personio feed. Never performs I/O or approves delivery."""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta

_TENANT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)
_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
MAX_FEED_BYTES = 1_000_000
_MAX_POSITIONS = 500


def personio_feed_url(board: str, zone: str) -> str | None:
    if not _TENANT.fullmatch(board) or zone not in {"de", "com"}:
        return None
    return f"https://{board}.jobs.personio.{zone}/xml?language=en"


@dataclass(frozen=True)
class PersonioLead:
    position_id: str
    title: str
    listing_url: str
    original_posted_at: None = None


def review_personio_feed(
    *,
    board: str,
    zone: str,
    response_url: str,
    status: int,
    redirected: bool,
    bounded_complete: bool,
    observed_at: datetime,
    now: datetime,
    body: bytes,
) -> tuple[PersonioLead, ...] | None:
    """Return positive leads only; None means invalid/uncertain, not zero openings."""
    feed_url = personio_feed_url(board, zone)
    if (
        feed_url is None
        or type(status) is not int
        or status != 200
        or redirected is not False
        or bounded_complete is not True
        or observed_at.utcoffset() is None
        or now.utcoffset() is None
        or not timedelta(0) <= now - observed_at <= timedelta(minutes=5)
        or not body
        or len(body) > MAX_FEED_BYTES
        or b"\x00" in body
    ):
        return None
    origin = feed_url.removesuffix("/xml?language=en")
    if response_url not in (origin + "/xml", feed_url):
        return None
    try:
        source = body.decode("utf-8-sig")
        if _DECLARATION.search(source):
            return None
        root = ET.fromstring(source)
    except (ET.ParseError, UnicodeError, ValueError):
        return None
    if root.tag != "workzag-jobs" or len(root) > _MAX_POSITIONS:
        return None
    leads: list[PersonioLead] = []
    seen: set[str] = set()
    for row in root:
        if row.tag != "position":
            return None
        ids, names = row.findall("id"), row.findall("name")
        if len(ids) != 1 or len(names) != 1 or len(ids[0]) or len(names[0]):
            return None
        position_id = (ids[0].text or "").strip()
        title = (names[0].text or "").strip()
        if not _ID.fullmatch(position_id) or position_id in seen or not 0 < len(title) <= 300:
            return None
        seen.add(position_id)
        # createdAt is not proof of the first public posting; never pass it to freshness.
        leads.append(PersonioLead(position_id, title, f"{origin}/job/{position_id}"))
    return tuple(leads)
