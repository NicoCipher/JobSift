"""Bounded direct-employer RSS leads, never publication proof by themselves."""

from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from job_scout.teamtailor_identity import exact_teamtailor_coordinates, valid_teamtailor_identity
from validation.teamtailor_rss_v1.review import _MAX_FEED_BYTES, parse_feed


@dataclass(frozen=True)
class TeamtailorBoardLead:
    board: str
    provider_posting_id: str
    private_review_url: str
    title: str
    region: str
    advertised_at: datetime
    source_platform: str = "teamtailor"


def fetch_board_body(client, url, *, max_bytes, accept, required_content_type=None):
    """Bound a single employer GET, with no redirect or decoding expansion."""
    try:
        with client.stream("GET", url, follow_redirects=False, headers={
            "Accept": accept, "Accept-Encoding": "identity",
        }) as response:
            if response.status_code in (403, 429) or "retry-after" in response.headers:
                return "rate_limited", b""
            if (response.status_code != 200 or str(response.url) != url
                    or response.headers.get("Content-Encoding", "identity").strip().lower() != "identity"
                    or required_content_type is not None and response.headers.get("Content-Type", "").split(";")[0].strip().lower() != required_content_type):
                return "upstream_held", b""
            length = response.headers.get("content-length")
            if length is not None and (not length.isascii() or not length.isdigit() or int(length) > max_bytes):
                return "incomplete_feed", b""
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                body.extend(chunk)
                if len(body) > max_bytes:
                    return "incomplete_feed", b""
            if length is not None and len(body) != int(length):
                return "incomplete_feed", b""
    except (httpx.HTTPError, ValueError, OverflowError):
        return "upstream_held", b""
    return "observed", bytes(body)


def collect_teamtailor_board(board, *, brief, now, client):
    """One exact GET; official feed hints only. Never infer closure or a form."""
    from job_scout.headcountlabs import _record_matches_title
    from job_scout.workable_private_review import _region_scope

    scope = _region_scope(brief)
    if scope is None or not valid_teamtailor_identity(board, "1"):
        return "scope_held", ()
    url = f"https://{board}.teamtailor.com/jobs.rss"
    status, body = fetch_board_body(client, url, max_bytes=_MAX_FEED_BYTES,
                                    accept="application/rss+xml, application/xml, text/xml")
    if status != "observed":
        return status, ()
    parsed = parse_feed(host=f"{board}.teamtailor.com", response_url=url, status=200,
                        redirected=False, complete_body=True, body=bytes(body))
    if parsed is None:
        return "invalid_feed", ()
    return "observed", tuple(TeamtailorBoardLead(
        board, lead.position_id, lead.listing_url, lead.title, scope[0], lead.advertised_at,
    ) for lead in parsed if (
        lead.remote_status == "fully" and lead.advertised_at is not None
        and now - timedelta(hours=72) <= lead.advertised_at <= now
        and exact_teamtailor_coordinates(lead.listing_url) == (board, lead.position_id)
        and _record_matches_title(lead.title, brief)
    ))
