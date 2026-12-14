"""Read-only Breezy shadow for the four owner-selected boards; never publishes."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from job_scout.collectors.breezy import BreezyCollector
from job_scout.domain.models import CollectionStatus, SourceTarget
from job_scout.matching.matcher import match_job
from job_scout.search_brief import load_search_brief

BOARDS = (
    ("bitdeer", "Bitdeer Technologies Group"),
    ("uvation", "Uvation"),
    ("next-generation-inc", "Next Generation Inc"),
    ("nationsbenefits", "NationsBenefits"),
)


def main() -> None:
    now = datetime.now(UTC)
    brief = load_search_brief(Path("config/search_briefs/taiwo_software_remote_us_v2.json"))
    collector = BreezyCollector(budget=12, clock=lambda: now)
    output = []
    try:
        for board, company in BOARDS:
            r = collector.collect(SourceTarget(board_id=board, company=company))
            fresh = [
                j
                for j in r.jobs
                if j.posted_at and timedelta(0) <= now - j.posted_at <= timedelta(hours=72)
            ]
            matches = Counter(match_job(j, brief).decision.value for j in fresh)
            output.append(
                {
                    "board": board,
                    "status": r.status.value,
                    "received": r.raw_postings_received,
                    "unique_visible": len(r.jobs),
                    "corroborated_72h": len(fresh),
                    "match_decisions": dict(matches),
                    "collection_complete": r.status is CollectionStatus.SUCCESS,
                    "links_published": 0,
                }
            )
    finally:
        collector.close()
    print(json.dumps({"checked_at": now.isoformat(), "boards": output}, indent=2))


if __name__ == "__main__":
    main()
