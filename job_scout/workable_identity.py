"""Exact Workable hosted-posting identity shared by private Review paths."""

import re

_ROUTE = re.compile(
    r"https://apply\.workable\.com/([a-z0-9][a-z0-9-]{0,62})/j/([A-Z0-9]{8,24})(?:/apply)?/?"
)

_SHORTLINK = re.compile(r"https://apply\.workable\.com/j/([A-Z0-9]{8,24})(?:/apply)?/?")


def exact_workable_shortlink_code(url: object) -> str | None:
    """Return a boardless public shortcode; never infer an employer from it."""
    if not isinstance(url, str) or len(url) > 220:
        return None
    match = _SHORTLINK.fullmatch(url)
    return match[1] if match else None


def exact_workable_coordinates(url: object) -> tuple[str, str] | None:
    if not isinstance(url, str) or not 1 <= len(url) <= 220:
        return None
    route = _ROUTE.fullmatch(url)
    if route is None or route[1].endswith("-"):
        return None
    return route[1], route[2]


def workable_canonical_url(url: object) -> str | None:
    identity = exact_workable_coordinates(url)
    return f"https://apply.workable.com/{identity[0]}/j/{identity[1]}" if identity else None
