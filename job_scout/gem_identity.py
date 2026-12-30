"""Pure exact Gem public posting identity and conservative region signals."""

import re
from urllib.parse import urlsplit

_GEM_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_GEM_POST = re.compile(r"[A-Za-z0-9_-]{1,200}")
_US_REMOTE_LABELS = {"United States", "United States - Remote"}


def _us_remote_label(row):
    location = row.get("location")
    name = location.get("name") if isinstance(location, dict) else None
    return (
        name if row.get("location_type") == "remote"
        and isinstance(name, str) and name in _US_REMOTE_LABELS else None
    )


def _identity(row, board):
    post, internal, req = (row.get(k) for k in ("id", "internal_job_id", "requisition_id"))
    if not isinstance(post, str) or not _GEM_POST.fullmatch(post):
        return None
    if not isinstance(internal, str) or not _GEM_POST.fullmatch(internal):
        return None
    if not isinstance(req, str) or not req.strip() or len(req) > 200:
        return None
    url = row.get("absolute_url")
    if not isinstance(url, str):
        return None
    if any(ord(ch) <= 32 for ch in url):
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if (u.scheme, u.netloc, u.path.rstrip("/"), u.query, u.fragment) != (
            "https", "jobs.gem.com", f"/{board}/{post}", "", ""):
        return None
    return post, internal, req.strip()

_GEM_URL = re.compile(
    r"https://jobs\.gem\.com/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/([A-Za-z0-9_-]{1,200})"
)


def exact_gem_coordinates(url: object) -> tuple[str, str] | None:
    """One exact canonical job; no rewriting, query, fragment or alternate host."""
    if not isinstance(url, str) or len(url) > 220:
        return None
    match = _GEM_URL.fullmatch(url)
    return match.groups() if match is not None else None
