"""Conservative evidence from two official Greenhouse job-detail responses.

Read-only diagnostic; no group changes. Callers must fetch each response from
the same verified employer board and bind it to the requested public post ID.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit


def compare_greenhouse_requisitions(
    board: str, requested_ids: tuple[int, int], details: tuple[Mapping, Mapping]
) -> Literal["same", "distinct", "unresolved"]:
    if not isinstance(board, str) or not board.strip():
        return "unresolved"
    if len(requested_ids) != 2 or len(details) != 2 or requested_ids[0] == requested_ids[1]:
        return "unresolved"
    hosts = {"boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
    facts = []
    for expected, detail in zip(requested_ids, details, strict=True):
        if not isinstance(detail, Mapping):
            return "unresolved"
        if (type(expected) is not int or expected < 1 or type(detail.get("id")) is not int
                or detail.get("id") != expected):
            return "unresolved"
        absolute_url = detail.get("absolute_url")
        if not isinstance(absolute_url, str):
            return "unresolved"
        try:
            url = urlsplit(absolute_url)
        except ValueError:
            return "unresolved"
        if (url.scheme != "https" or url.netloc not in hosts
                or url.path.rstrip("/") != f"/{board}/jobs/{expected}"):
            return "unresolved"
        internal_id, requisition = detail.get("internal_job_id"), detail.get("requisition_id")
        if type(internal_id) is not int or internal_id < 1 or not isinstance(requisition, str):
            return "unresolved"
        clean = requisition.strip()
        if not clean:
            return "unresolved"
        facts.append((internal_id, clean))
    same_job = facts[0][0] == facts[1][0]
    same_requisition = facts[0][1] == facts[1][1]
    if same_job != same_requisition:
        return "unresolved"
    return "same" if same_job else "distinct"


def classify_greenhouse_history_peers(
    *,
    board: str,
    candidate_id: int,
    peer_ids: tuple[int, ...],
    official_details: Mapping[int, Mapping],
    original_publications: Mapping[int, datetime],
    assembled_at: datetime,
    direct_history: bool,
    delivered_group: bool,
    history_complete: bool,
) -> Literal["protected", "possible_template_collision", "unresolved"]:
    """Classify a bounded, already-scoped historical block without releasing it.

    Original publications must be independently verified for the exact public
    IDs. Candidate and peers must come from the same saved group and scope;
    history_complete is false on group drift, unknown identity, or missing
    historical evidence. This helper is not a selection or publishing gate.
    """
    if direct_history or delivered_group:
        return "protected"
    if not history_complete or not 1 <= len(peer_ids) <= 100:
        return "unresolved"
    ids = (candidate_id, *peer_ids)
    if any(type(post) is not int or post < 1 for post in ids) or len(set(ids)) != len(ids):
        return "unresolved"
    if not isinstance(assembled_at, datetime) or assembled_at.utcoffset() is None:
        return "unresolved"

    unresolved = False
    candidate = official_details.get(candidate_id, {})
    for peer in peer_ids:
        status = compare_greenhouse_requisitions(
            board, (candidate_id, peer), (candidate, official_details.get(peer, {}))
        )
        if status == "same":
            return "protected"
        if status != "distinct":
            unresolved = True

    for post in ids:
        published = original_publications.get(post)
        if not isinstance(published, datetime) or published.utcoffset() is None or published > assembled_at:
            unresolved = True
    if unresolved:
        return "unresolved"
    return "possible_template_collision"
