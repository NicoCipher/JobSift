"""Bounded Teamtailor public RSS collection for offline/shadow review only."""

import re
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from validation.teamtailor_rss_v1.review import _MAX_FEED_BYTES, FeedLead, parse_feed

BOARD_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.na)?")
TIMEOUT_SECONDS = 8


@dataclass(frozen=True)
class BoardCapture:
    board: str
    outcome: str
    leads: tuple[FeedLead, ...] = ()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def collect_board(board: str, *, opener=None) -> BoardCapture:
    """Fetch one approved board. A failed/incomplete read never says a vacancy closed."""
    if not isinstance(board, str) or not BOARD_SLUG.fullmatch(board):
        return BoardCapture("", "invalid_board")
    host = f"{board}.teamtailor.com"
    url = f"https://{host}/jobs.rss"
    transport = opener if opener is not None else build_opener(_NoRedirect)
    request = Request(
        url, headers={"Accept": "application/rss+xml, application/xml, text/xml",
                      "Accept-Encoding": "identity", "User-Agent": "JobSift-Review/1"},
    )
    try:
        with transport.open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.geturl() != url or response.status != 200:
                return BoardCapture(board, "unexpected_response")
            encoding = response.headers.get("Content-Encoding", "identity")
            if encoding.strip().lower() != "identity":
                return BoardCapture(board, "unsupported_encoding")
            length = response.headers.get("Content-Length")
            if length is not None and (
                not re.fullmatch(r"[0-9]{1,8}", length) or int(length) > _MAX_FEED_BYTES
            ):
                return BoardCapture(board, "oversized_or_invalid_length")
            body = response.read(_MAX_FEED_BYTES + 1)
            if len(body) > _MAX_FEED_BYTES or (length is not None and len(body) != int(length)):
                return BoardCapture(board, "incomplete_or_oversized")
    except HTTPError as error:
        status = error.code
        error.close()
        return BoardCapture(board, "rate_limited" if status == 429 else "upstream_http_error")
    except (HTTPException, OSError, URLError):
        return BoardCapture(board, "network_failure")
    leads = parse_feed(host=host, response_url=url, status=200, redirected=False,
                       complete_body=True, body=body)
    return BoardCapture(board, "collected" if leads is not None else "invalid_feed", leads or ())

