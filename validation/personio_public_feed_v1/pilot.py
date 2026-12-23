"""Bounded Personio feed-to-date review. Never marks a job eligible for delivery."""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser

from .publication import PublicationReview, assess_date_posted
from .review import PersonioLead, personio_feed_url

MAX_DETAIL_BYTES = 500_000
MAX_REQUESTS = 6
MAX_DETAILS_PER_BOARD = 2


@dataclass(frozen=True)
class BoardReview:
    board: str
    zone: str
    shortlist: tuple[str, ...]
    known_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DetailSnapshot:
    url: str
    body: bytes
    observed_at: datetime


class _PostingSchema(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.blocks: list[list[str]] = []
        self.in_block = False

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self.blocks.append([])
            self.in_block = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_block = False

    def handle_data(self, data):
        if self.in_block:
            self.blocks[-1].append(data)


def _candidate_schema(value, depth=0):
    if depth > 4:
        return
    if isinstance(value, list):
        for item in value:
            yield from _candidate_schema(item, depth + 1)
    elif isinstance(value, dict):
        kind = value.get("@type")
        if kind == "JobPosting" or isinstance(kind, list) and "JobPosting" in kind:
            yield value
        yield from _candidate_schema(value.get("@graph"), depth + 1)


def _date_from_listing(lead: PersonioLead, body: bytes) -> str | None:
    """Return the ad date, not the parent vacancy's first publication date."""
    if not 0 < len(body) <= MAX_DETAIL_BYTES:
        return None
    feed = _PostingSchema()
    try:
        feed.feed(body.decode("utf-8-sig"))
        feed.close()
        if len(feed.blocks) > 12:
            return None
        jobs = [
            entry for block in feed.blocks for entry in _candidate_schema(json.loads("".join(block)))
        ]
    except (ValueError, UnicodeError, RecursionError):
        return None
    if len(jobs) != 1:
        return None
    job = jobs[0]
    identifier = job.get("identifier")
    value = identifier.get("value") if isinstance(identifier, dict) else None
    if not isinstance(value, str) or not re.fullmatch(
        re.escape(lead.position_id) + r"(?:-[0-9]{1,20})?", value, flags=re.ASCII
    ):
        return None
    title = job.get("title")
    if not isinstance(title, str) or " ".join(title.split()) != " ".join(lead.title.split()):
        return None
    job_url = job.get("url")
    if job_url is not None and job_url != lead.listing_url:
        return None
    date_posted = job.get("datePosted")
    return date_posted if isinstance(date_posted, str) else None


def review_pilot(
    boards: Sequence[BoardReview],
    *,
    fetch_feed: Callable[[str, str], tuple[PersonioLead, ...] | None],
    fetch_detail: Callable[[str], DetailSnapshot | None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    request_budget: int = MAX_REQUESTS,
) -> dict:
    """Connect feed → shortlist → official posting date, bounded to reserved requests.

    The injected readers must each consume at most one GET and never retry/follow redirects.
    The pilot does not own the schedule, determine remote eligibility, write, or publish.
    """
    keys = [(b.board, b.zone) for b in boards]
    if (
        not 1 <= len(boards) <= 2
        or len(set(keys)) != len(keys)
        or type(request_budget) is not int
        or not len(boards) <= request_budget <= MAX_REQUESTS
        or clock().utcoffset() is None
        or any(
            personio_feed_url(b.board, b.zone) is None
            or len(b.shortlist) != len(set(b.shortlist))
            or len(b.shortlist) > MAX_DETAILS_PER_BOARD
            or any(re.fullmatch(r"[1-9][0-9]{0,19}", i, re.ASCII) is None for i in b.shortlist)
            for b in boards
        )
    ):
        raise ValueError("Review needs one or two exact employers and a bounded shortlist.")

    feed_results = [fetch_feed(b.board, b.zone) for b in boards]
    requests = len(boards)
    results = []
    for board, leads in zip(boards, feed_results, strict=True):
        found = {} if leads is None else {lead.position_id: lead for lead in leads}
        origin = personio_feed_url(board.board, board.zone).split("/xml", 1)[0]
        for position_id in board.shortlist:
            lead = found.get(position_id)
            expected = f"{origin}/job/{position_id}"
            evidence = PublicationReview("unknown")
            if position_id in board.known_ids:
                status = "previously_seen"
            elif leads is None:
                status = "feed_unverified"
            elif lead is None or lead.listing_url != expected:
                status = "not_in_feed"
            elif requests >= request_budget:
                status = "budget_held"
            else:
                requests += 1
                snapshot = fetch_detail(expected)
                if snapshot is not None and snapshot.url == expected:
                    evidence = assess_date_posted(
                        lead=lead, official_url=snapshot.url, position_id=position_id,
                        date_posted=_date_from_listing(lead, snapshot.body),
                        observed_open_at=snapshot.observed_at, now=clock(),
                    )
                status = evidence.disposition
            results.append({
                "board": board.board,
                "position_id": position_id,
                "status": status,
                "original_date_verified": False,
            })
    return {"requests_used": requests, "request_budget": request_budget,
            "delivery_allowed": False, "results": results}
