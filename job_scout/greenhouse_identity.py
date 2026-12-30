"""Known exact Greenhouse employer links; no constructed application routes."""

import re
from urllib.parse import parse_qs, unquote, urlsplit

from job_scout.greenhouse_request import _HOSTED

_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_POST = re.compile(r"[1-9][0-9]*", re.ASCII)


def greenhouse_embed_identity(url: str) -> tuple[str, str] | None:
    """The explicitly supplied hosted embedded route identifies both coordinates."""
    try:
        parsed = urlsplit(url)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (
            parsed.scheme != "https" or parsed.hostname not in _HOSTED
            or parsed.port not in (None, 443) or parsed.username is not None
            or parsed.password is not None or parsed.fragment
            or parsed.path.removesuffix("/") != "/embed/job_app"
        ):
            return None
        boards, posts = query.get("for", ()), query.get("token", ())
        if len(boards) != 1 or len(posts) != 1 or not _BOARD.fullmatch(boards[0]) or not _POST.fullmatch(posts[0]):
            return None
        if "gh_jid" in query and query["gh_jid"] != [posts[0]]:
            return None
        return boards[0], posts[0]
    except (TypeError, ValueError):
        return None


def greenhouse_url_conflicts(url: str, board: str, post_id: int) -> bool:
    """Validate explicit employer job coordinates; leave opaque custom paths unchanged."""
    expected = str(post_id)
    try:
        parsed = urlsplit(url)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (
            parsed.username is not None or parsed.password is not None
            or ("gh_jid" in query and query["gh_jid"] != [expected])
        ):
            return True
        if parsed.hostname not in _HOSTED:
            # Custom employer-defined paths may use a different opaque route.
            # A generic landing page needs the explicit job selector.
            generic = parsed.path.rstrip("/").casefold() in {"", "/jobs", "/careers", "/apply"}
            return generic and query.get("gh_jid") != [expected]
        if parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.fragment:
            return True
        if parsed.path.removesuffix("/") == "/embed/job_app":
            identity = greenhouse_embed_identity(url)
            return identity is None or (identity[0].casefold(), identity[1]) != (board.casefold(), expected)
        parts = [unquote(part, errors="strict") for part in parsed.path.removeprefix("/").removesuffix("/").split("/")]
        if any(not part or part in {".", ".."} or any(ch in "/\\?#%" or ord(ch) <= 32 for ch in part) for part in parts):
            return True
        # Greenhouse documents a numeric-only hosted application route too.
        # Do not accept a bare numeric board token as unambiguous evidence.
        if parts == [expected] and board.casefold() != expected:
            return False
        return (
            len(parts) != 3 or parts[1] != "jobs"
            or parts[0].casefold() != board.casefold() or parts[2] != expected
        )
    except (TypeError, ValueError, UnicodeError):
        return True
