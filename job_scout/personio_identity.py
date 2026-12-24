"""Exact public Personio page/form aliases; origin never crosses DE/COM."""

import re

_ORIGIN = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.jobs\.personio\.(?:de|com)"
_ROUTE = re.compile(r"https://(" + _ORIGIN + r")/job/([1-9][0-9]{0,19})(/apply)?(?:\?language=(en|de))?", re.ASCII)


def exact_personio_coordinates(url: object, *, allow_application: bool = False) -> tuple[str, str] | None:
    if not isinstance(url, str) or len(url) > 220:
        return None
    match = _ROUTE.fullmatch(url)
    if match is None or match[3] and (not allow_application or not match[4]):
        return None
    return match[1], match[2]


def personio_page_url(url: object) -> str | None:
    if exact_personio_coordinates(url, allow_application=True) is None:
        return None
    match = _ROUTE.fullmatch(url)
    return f"https://{match[1]}/job/{match[2]}" + (f"?language={match[4]}" if match[4] else "")


def valid_personio_identity(board: str, token: str) -> bool:
    return exact_personio_coordinates(f"https://{board}/job/{token}") == (board, token)
