"""Conservative evidence from two official Greenhouse job-detail responses.

Read-only diagnostic; no group changes. Callers must fetch each response from
the same verified employer board and bind it to the requested public post ID.
"""

from collections.abc import Mapping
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
