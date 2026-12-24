"""Exact Breezy hosted vacancy identity; friendly slug is not the stable ID."""

import re

_BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_POST = re.compile(r"[a-f0-9]{10,32}")
_URL = re.compile(
    r"https://(" + _BOARD.pattern + r")\.breezy\.hr/p/(" + _POST.pattern
    + r")(?:-[a-z0-9][a-z0-9-]{0,159})?(?P<application>/apply)?"
)


def valid_breezy_identity(board: str, post: str) -> bool:
    return bool(_BOARD.fullmatch(board) and _POST.fullmatch(post))


def exact_breezy_coordinates(url: object, *, allow_application: bool = False) -> tuple[str, str] | None:
    if not isinstance(url, str) or len(url) > 220:
        return None
    match = _URL.fullmatch(url)
    if match is None or (match.group("application") and not allow_application):
        return None
    return match.group(1, 2)


def breezy_canonical_url(url: object) -> str | None:
    if exact_breezy_coordinates(url, allow_application=True) is None:
        return None
    return url.removesuffix("/apply")
