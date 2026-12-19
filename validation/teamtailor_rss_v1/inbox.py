"""Build a bounded manual-review snapshot from saved public Teamtailor data."""
import json
import os
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from validation.teamtailor_rss_v1.detail_review import review_captured_detail

BOARD = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.teamtailor\.com")
COUNTRIES = frozenset({
    "united states", "united states of america", "united kingdom", "ireland", "france",
    "germany", "spain", "italy", "netherlands", "portugal", "belgium", "poland",
    "sweden", "denmark", "finland", "norway", "estonia", "austria", "switzerland",
    "czechia", "czech republic", "greece", "romania", "ukraine", "lithuania",
    "latvia", "slovakia", "slovenia", "luxembourg", "iceland", "croatia",
    "hungary", "bulgaria", "malta", "cyprus",
})


def build_snapshot(raw: str, *, now: datetime) -> dict:
    if len(raw.encode()) > 32_768:
        raise ValueError("Review capture payload exceeds the limit")
    captures = json.loads(raw)
    if not isinstance(captures, list) or not 1 <= len(captures) <= 25:
        raise ValueError("Expected 1 to 25 public captures")
    items = {}
    for capture in captures:
        if not isinstance(capture, dict):
            raise TypeError("Invalid capture")
        url = capture.get("canonical_url")
        posting = capture.get("posting")
        source = capture.get("candidate_url")
        if not isinstance(url, str) or not isinstance(source, str) or not isinstance(posting, dict):
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if not BOARD.fullmatch(parts.netloc):
            continue
        result = review_captured_detail(
            canonical_url=url, feed_url=source,
            posting=posting, apply_control_visible=capture.get("apply_control_visible"),
            allowed_countries=COUNTRIES, now=now,
        )
        if result.disposition != "fresh_advertised_manual_review" or not result.advertised_at:
            continue
        raw_title = posting.get("title")
        title = raw_title.strip()[:180] if isinstance(raw_title, str) else ""
        requirements = posting["applicantLocationRequirements"]
        requirements = [requirements] if isinstance(requirements, dict) else requirements
        regions = sorted({entry["name"].strip().casefold() for entry in requirements})
        key = (parts.netloc, parts.path.split("/")[2].split("-")[0])
        items[key] = {
            "listing_url": url, "title": title or "Teamtailor job",
            "advertised_at": result.advertised_at.isoformat(),
            "regions": regions,
            "first_publication_verified": False,
        }
    return {"version": 1, "review_only": True, "items": list(items.values())}


def main() -> None:
    try:
        snapshot = build_snapshot(os.environ.get("TEAMTAILOR_CAPTURES", ""), now=datetime.now(UTC))
    except (TypeError, ValueError):
        raise SystemExit("Expected 1–25 valid public Teamtailor captures") from None
    print("JOBSIFT_TEAMTAILOR_REVIEW=" + json.dumps(snapshot, ensure_ascii=True))


if __name__ == "__main__":
    main()
