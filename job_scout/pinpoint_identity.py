"""Pure exact Pinpoint variant identity; not a parent requisition identity."""

import re
from uuid import UUID

_PINPOINT_BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PINPOINT_UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}")
_PINPOINT_URL = re.compile(
    r"https://(" + _PINPOINT_BOARD.pattern + r")\.pinpointhq\.com/en/postings/("
    + _PINPOINT_UUID.pattern + r")(?P<application>/applications/new)?"
)


def exact_pinpoint_coordinates(url: object, *, allow_application: bool = False) -> tuple[str, str] | None:
    """Do not normalize arbitrary URLs, redirects, query strings or foreign tenants."""
    if not isinstance(url, str) or len(url) > 220:
        return None
    match = _PINPOINT_URL.fullmatch(url)
    if match is None or (match.group("application") and not allow_application):
        return None
    board, post = match.group(1, 2)
    if str(UUID(post)) != post:
        return None
    return board, post


def pinpoint_url(board: str, post: str) -> str:
    return f"https://{board}.pinpointhq.com/en/postings/{post}"
