"""Manual Personio review with an explicit two-employer manifest; never sends jobs."""

import argparse
import json
import re
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, build_opener

from .collect import _NoRedirect, collect_personio_leads
from .pilot import MAX_DETAIL_BYTES, MAX_REQUESTS, BoardReview, DetailSnapshot, review_pilot

_DETAIL_URL = re.compile(
    r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.jobs\.personio\.(?:com|de)"
    r"/job/[1-9][0-9]{0,19}",
    re.ASCII,
)


def capture_detail(url: str) -> DetailSnapshot | None:
    if not _DETAIL_URL.fullmatch(url):
        return None
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(Request(url, headers={"Accept": "text/html"}), timeout=8) as response:
            if (
                response.geturl() != url
                or response.status != 200
                or response.headers.get_content_type() != "text/html"
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            ):
                return None
            body = response.read(MAX_DETAIL_BYTES + 1)
            size = response.headers.get("Content-Length")
            if not 0 < len(body) <= MAX_DETAIL_BYTES or (
                size is not None and (not size.isdecimal() or int(size) != len(body))
            ):
                return None
            return DetailSnapshot(url, body, datetime.now(UTC))
    except (OSError, HTTPException, URLError, ValueError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--request-budget", type=int, default=MAX_REQUESTS)
    args = parser.parse_args()
    try:
        with args.manifest.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("Manifest exceeds 16 KiB.")
        value = json.loads(raw)
        if not isinstance(value, list) or not 1 <= len(value) <= 2:
            raise ValueError("List one or two reviewed employers.")
        boards = []
        for row in value:
            if not isinstance(row, dict) or set(row) != {"board", "zone", "shortlist", "known_ids"}:
                raise ValueError("Each employer needs a board, zone, shortlist and known IDs.")
            if not all(isinstance(row[k], str) for k in ("board", "zone")) or not all(
                isinstance(row[k], list) and all(isinstance(x, str) for x in row[k])
                for k in ("shortlist", "known_ids")
            ):
                raise ValueError("Employer keys and posting IDs must be strings.")
            boards.append(BoardReview(row["board"], row["zone"],
                                      tuple(row["shortlist"]), frozenset(row["known_ids"])))
        report = review_pilot(boards, fetch_feed=collect_personio_leads,
                              fetch_detail=capture_detail, request_budget=args.request_budget)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
