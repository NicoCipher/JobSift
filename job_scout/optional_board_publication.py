"""Bounded employer-list hints for permitted optional providers."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from job_scout.gem_identity import _GEM_BOARD, _identity, _us_remote_label, exact_gem_coordinates
from job_scout.headcountlabs import _record_matches_title
from job_scout.pinpoint_identity import _PINPOINT_BOARD, exact_pinpoint_coordinates
from job_scout.teamtailor_board_publication import fetch_board_body
from job_scout.workable_private_review import _region_scope
from validation.gem_job_board_v1.review import _timestamp


@dataclass(frozen=True)
class PinpointBoardLead:
    board: str
    provider_posting_id: str
    private_review_url: str
    title: str
    region: str
    source_platform: str = "pinpoint"


@dataclass(frozen=True)
class GemBoardLead:
    board: str
    provider_posting_id: str
    private_review_url: str
    title: str
    region: str
    advertised_at: datetime
    internal_job_id: str
    requisition_id: str
    source_platform: str = "gem"


def _unique_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("ambiguous employer list")
        value[key] = item
    return value


def collect_pinpoint_board(board, *, brief, now, client):
    del now  # Pinpoint list has no authoritative publication instant.
    scope = _region_scope(brief)
    if scope is None or not _PINPOINT_BOARD.fullmatch(board):
        return "scope_held", ()
    origin = f"https://{board}.pinpointhq.com"
    status, body = fetch_board_body(client, origin + "/postings.json", max_bytes=1_000_000, accept="application/json")
    if status != "observed":
        return status, ()
    try:
        payload = json.loads(body, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError):
        return "invalid_feed", ()
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > 1500:
        return "invalid_feed", ()
    paths = Counter(row.get("path") for row in rows if isinstance(row, dict) and isinstance(row.get("path"), str))
    leads = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            continue
        url = origin + row["path"]
        exact = exact_pinpoint_coordinates(url)
        nested = row.get("job")
        group = nested.get("id") if isinstance(nested, dict) else None
        if (not isinstance(group, str) or not re.fullmatch(r"[0-9]{1,20}", group)
                or exact is None or exact[0] != board or paths[row["path"]] != 1 or row.get("url") != url
                or row.get("workplace_type") != "remote" or not isinstance(row.get("title"), str)
                or not _record_matches_title(row["title"], brief)):
            continue
        leads.append(PinpointBoardLead(board, exact[1], url, row["title"], scope[0]))
    return "observed", tuple(leads)


def collect_gem_board(board, *, brief, now, client):
    scope = _region_scope(brief)
    if scope is None or scope[0] != "us" or not _GEM_BOARD.fullmatch(board):
        return "scope_held", ()
    endpoint = f"https://api.gem.com/job_board/v0/{board}/job_posts/"
    status, body = fetch_board_body(client, endpoint, max_bytes=2_000_000, accept="application/json")
    if status != "observed":
        return status, ()
    try:
        rows = json.loads(body, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError):
        return "invalid_feed", ()
    if not isinstance(rows, list) or len(rows) > 1500:
        return "invalid_feed", ()
    entries, posts = [], Counter()
    internals, requisitions = defaultdict(set), defaultdict(set)
    for row in rows:
        identity = _identity(row, board) if isinstance(row, dict) else None
        if identity is None:
            # Incomplete parent lineage cannot safely promote a sibling row.
            return "invalid_feed", ()
        post, internal, req = identity
        entries.append((row, identity))
        posts[post] += 1
        internals[internal].add((post, req))
        requisitions[req].add((post, internal))
    leads = []
    for row, (post, internal, req) in entries:
        stamp = _timestamp(row.get("first_published_at"), now)
        url = row["absolute_url"]
        if (posts[post] != 1 or len(internals[internal]) != 1 or len(requisitions[req]) != 1
                or exact_gem_coordinates(url) != (board, post) or stamp is None
                or not now - timedelta(hours=72) <= stamp <= now or not _us_remote_label(row)
                or not isinstance(row.get("title"), str) or not _record_matches_title(row["title"], brief)):
            continue
        leads.append(GemBoardLead(board, post, url, row["title"], scope[0], stamp, internal, req))
    return "observed", tuple(leads)
