"""Exact Teamtailor hosted single-posting coordinates only."""

import re

# US/North American hosted boards have a distinct .na namespace.
# Keep it as part of the exact board identity, never alias a global host.
_BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.na)?")
_POST = re.compile(r"[1-9][0-9]{0,19}")
_URL = re.compile(
    r"https://(" + _BOARD.pattern + r")\.teamtailor\.com/jobs/(" + _POST.pattern
    + r")-[a-z0-9]+(?:-[a-z0-9]+)*(?P<application>/applications/new)?"
)


def valid_teamtailor_identity(board: str, post: str) -> bool:
    return bool(_BOARD.fullmatch(board) and _POST.fullmatch(post))


def exact_teamtailor_coordinates(url: object, *, allow_application: bool = False) -> tuple[str, str] | None:
    if not isinstance(url, str) or len(url) > 220:
        return None
    match = _URL.fullmatch(url)
    if match is None or (match.group("application") and not allow_application):
        return None
    return match.group(1, 2)


def teamtailor_canonical_url(url: object) -> str | None:
    if exact_teamtailor_coordinates(url, allow_application=True) is None:
        return None
    return url.removesuffix("/applications/new")
