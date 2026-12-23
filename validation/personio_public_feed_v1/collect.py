"""Explicit one-board review only. Not called by production scheduling or delivery."""

import argparse
import json
from dataclasses import asdict
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .review import MAX_FEED_BYTES, PersonioLead, personio_feed_url, review_personio_feed


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def collect_personio_leads(board: str, zone: str) -> tuple[PersonioLead, ...] | None:
    url = personio_feed_url(board, zone)
    if url is None:
        return None
    opener = build_opener(_NoRedirect())
    request = Request(url, headers={"Accept": "application/xml, text/xml"})
    try:
        with opener.open(request, timeout=8) as response:
            if (
                response.geturl() != url
                or response.status != 200
                or response.headers.get_content_type() not in {"application/xml", "text/xml"}
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            ):
                return None
            body = response.read(MAX_FEED_BYTES + 1)
            if len(body) > MAX_FEED_BYTES:
                return None
            size = response.headers.get("Content-Length")
            if size is not None and (not size.isdecimal() or int(size) != len(body)):
                return None
    except (OSError, HTTPException, URLError, ValueError):
        return None
    captured = datetime.now(UTC)
    return review_personio_feed(
        board=board,
        zone=zone,
        response_url=url,
        status=200,
        redirected=False,
        bounded_complete=True,
        observed_at=captured,
        now=captured,
        body=body,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", required=True, help="Exact Personio company subdomain, not a URL")
    parser.add_argument("--zone", required=True, choices=("de", "com"))
    args = parser.parse_args()
    leads = collect_personio_leads(args.board, args.zone)
    if leads is None:
        print(json.dumps({"status": "unverified", "leads": None, "delivery_allowed": False}))
        return 2
    print(json.dumps({
        "status": "review_only",
        "original_dates_verified": 0,
        "delivery_allowed": False,
        "leads": [asdict(lead) for lead in leads],
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
