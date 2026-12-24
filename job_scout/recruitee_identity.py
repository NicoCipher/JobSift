"""Only exact public Recruitee employer offer and application routes."""

import re

_BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,249}")
_NUMERIC = re.compile(r"[1-9][0-9]{0,19}")
_ROUTE = re.compile(r"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.recruitee\.com/o/([a-z0-9][a-z0-9-]{0,249})(/c/new)?/?")
_GUID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def exact_recruitee_coordinates(url, *, allow_application=False):
    if not isinstance(url, str) or not url.isascii() or len(url) > 350:
        return None
    parts = _ROUTE.fullmatch(url)
    if parts is None or parts[3] and not allow_application:
        return None
    return parts[1], parts[2]


def recruitee_canonical_url(url):
    coord = exact_recruitee_coordinates(url, allow_application=True)
    return f"https://{coord[0]}.recruitee.com/o/{coord[1]}" if coord else None


def numeric_id(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and _NUMERIC.fullmatch(value) else None
