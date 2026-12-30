"""Exact scoped Recruitee XML hints, corroborated by the employer page."""

import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from job_scout.headcountlabs import _record_matches_title
from job_scout.recruitee_identity import _BOARD, exact_recruitee_coordinates, numeric_id
from job_scout.teamtailor_board_publication import fetch_board_body
from job_scout.workable_private_review import _region_scope
from validation.recruitee_xml_v1.review import _MAX_BYTES, _MAX_OFFERS, _field, parse_feed


@dataclass(frozen=True)
class RecruiteeBoardLead:
    board: str
    provider_posting_id: str
    private_review_url: str
    title: str
    region: str
    company_id: str
    feed_added_at: datetime | None
    source_platform: str = "recruitee"


def collect_recruitee_board(board, *, brief, now, client):
    """One known public XML endpoint; feed dates are never freshness authority."""
    scope = _region_scope(brief)
    if scope is None or not _BOARD.fullmatch(board):
        return "scope_held", ()
    url = f"https://{board}.recruitee.com/api/feeds/offers.xml"
    status, body = fetch_board_body(client, url, max_bytes=_MAX_BYTES, accept="application/xml, text/xml")
    if status != "observed":
        return status, ()
    try:
        raw = body.decode("utf-8-sig")
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.IGNORECASE):
            return "invalid_feed", ()
        root = ET.fromstring(raw)
        if root.tag != "jobs" or len(root) > _MAX_OFFERS or any(row.tag != "job" for row in root):
            return "invalid_feed", ()
        if not len(root):
            return "observed", ()
        companies = {_field(row, "company_id") for row in root}
        if len(companies) != 1:
            return "invalid_feed", ()
        company_id = next(iter(companies))
        # Treat company ID as a claim only, never proof or authorization. The
        # exact employer page must independently corroborate it before form GET.
        parsed = parse_feed(tenant=board, company_id=company_id, response_url=url, status=200,
                            redirected=False, complete_body=True, observed_at=now, body=body)
        if parsed is None:
            return "invalid_feed", ()
        hints = {_field(row, "reference"): (_field(row, "remote"), _field(row, "hybrid")) for row in root}
    except (ET.ParseError, UnicodeError, ValueError):
        return "invalid_feed", ()
    counts = Counter(numeric_id(lead.reference.rsplit(":", 1)[-1]) for lead in parsed)
    leads = []
    for lead in parsed:
        supplied = numeric_id(lead.reference.rsplit(":", 1)[-1])
        coordinates = exact_recruitee_coordinates(lead.listing_url)
        if (supplied is None or counts[supplied] != 1 or coordinates is None or coordinates[0] != board
                or hints[lead.reference] != ("true", "false") or not _record_matches_title(lead.title, brief)):
            continue
        leads.append(RecruiteeBoardLead(board, supplied, lead.listing_url, lead.title, scope[0],
                                       company_id, lead.feed_added_at))
    return "observed", tuple(leads)
