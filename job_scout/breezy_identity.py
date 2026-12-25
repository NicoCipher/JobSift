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


# Breezy documents position URL + ?source=<name> as attribution only:
# https://help.breezy.hr/en/articles/5351114-adding-a-custom-source-code
# Accept a deliberately narrow subset, without interpreting or rewriting any URL.
_TRACKING_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)


def is_documented_breezy_tracking_url(value: object, url: str) -> bool:
    if not isinstance(value, str) or exact_breezy_coordinates(url) is None:
        return False
    prefix = url + "?source="
    return value.startswith(prefix) and _TRACKING_TOKEN.fullmatch(value[len(prefix):]) is not None


def breezy_structured_identity_matches(identifier, structured_url, canonical, *, url, has_base=False):
    """Literal identity, or independently corroborated documented attribution only."""
    coordinates = exact_breezy_coordinates(url)
    if coordinates is None:
        return False
    exact_identifier = isinstance(identifier, dict) and identifier.get("value") == coordinates[1]
    if is_documented_breezy_tracking_url(structured_url, url):
        return exact_identifier and canonical == [url] and not has_base
    return (
        (identifier is None or exact_identifier)
        and structured_url in (None, url)
        and (identifier is not None or structured_url is not None)
        and canonical in ([], [url])
    )
