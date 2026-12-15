"""Positive-only Breezy shortlist proof for an inactive, verified capture adapter."""

import re
from collections.abc import Sequence
from datetime import datetime, timedelta

_BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62})", re.ASCII)
_ID = re.compile(r"[a-f0-9]{10,32}", re.ASCII)
_PATH = re.compile(r"/p/([a-f0-9]{10,32})(?:-[a-z0-9][a-z0-9-]{0,159})?", re.ASCII)


def reviewed_public_ids(
    *,
    board: str,
    shortlisted: Sequence[str],
    observed_at: datetime,
    now: datetime,
    response_url: str,
    status: int,
    redirected: bool,
    bounded_complete: bool,
    visible_openings: Sequence[str],
) -> frozenset[str]:
    """Only exact positives. No permission to publish, infer closure, or make requests.

    visible_openings must already be verified by a trusted adapter to come from
    visible job rows, not page navigation, a detail page, or arbitrary HTML.
    That adapter must establish original response origin, status, and completeness.
    """
    if (
        not _BOARD.fullmatch(board)
        or board.endswith("-")
        or now.utcoffset() is None
        or observed_at.utcoffset() is None
        or not timedelta(0) <= now - observed_at <= timedelta(minutes=5)
        or type(status) is not int
        or status != 200
        or redirected is not False
        or bounded_complete is not True
        or len(shortlisted) > 8
        or len(visible_openings) > 1500
    ):
        return frozenset()
    origin = f"https://{board}.breezy.hr"
    if response_url != origin + "/":
        return frozenset()
    expected = {code for code in shortlisted if isinstance(code, str) and _ID.fullmatch(code)}
    accepted = set()
    for href in visible_openings:
        if not isinstance(href, str) or len(href) > 270:
            continue
        path = href.removeprefix(origin)
        match = _PATH.fullmatch(path)
        if match and match[1] in expected:
            accepted.add(match[1])
    return frozenset(accepted)
