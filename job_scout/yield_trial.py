"""Read saved fan-in reports and optional reconciled delivery evidence offline."""

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

METRICS = (
    "targets_attempted",
    "targets_succeeded",
    "targets_partial",
    "targets_failed",
    "raw_postings_received",
    "postings_with_trustworthy_timestamps",
    "postings_at_most_24h_old_at_collection",
    "inventory_memberships",
)


def summarize(reports, delta=None, regions=None, db_bytes=None):
    totals = Counter()
    runs = set()
    elapsed = 0.0
    for report in reports:
        receipt = report["fan_in"]
        run_id = receipt["run_id"]
        if not run_id or run_id in runs or receipt["replayed"] is not False:
            raise ValueError("Require distinct original run receipts")
        runs.add(run_id)
        metrics = receipt["metrics"]
        for key in METRICS:
            value = metrics[key]
            if type(value) is not int or value < 0:
                raise ValueError(key)
            totals[key] += value
        if metrics["targets_attempted"] != sum(metrics[key] for key in METRICS[1:4]):
            raise ValueError("Incomplete target accounting")
        start = datetime.fromisoformat(receipt["collection_started_at"])
        end = datetime.fromisoformat(receipt["collection_completed_at"])
        if end < start or not start.tzinfo or not end.tzinfo:
            raise ValueError("Invalid collection interval")
        elapsed += (end - start).total_seconds()
    if not runs:
        raise ValueError("Missing reports")
    if db_bytes is not None and (type(db_bytes) is not int or db_bytes < 0):
        raise ValueError("Invalid database transfer")
    result = dict(
        totals,
        runs=len(runs),
        collection_seconds=round(elapsed, 3),
        db_transfer_bytes=db_bytes,
        unique_added=None,
        verified_new=None,
        verified_per_100_checks=None,
    )
    if delta is None:
        if regions is not None:
            raise ValueError("Missing delivery evidence")
        return result
    links = delta["new_links"]
    if not isinstance(links, list) or not all(
        isinstance(link, str) and link.startswith("https://") for link in links
    ):
        raise ValueError("Expected canonical HTTPS links")
    added = set(links)
    result["unique_added"] = len(added)
    if regions is None:
        return result
    if not isinstance(regions, dict) or not set(regions.values()) <= {"US", "Europe", "both"}:
        raise ValueError("Invalid verified region map")
    counts = Counter(regions[link] for link in added if link in regions)
    verified = sum(counts.values())
    result.update(
        verified_new=verified,
        unverified_added=len(added) - verified,
        by_region={key: counts[key] for key in ("US", "Europe", "both")},
    )
    if checks := totals["targets_attempted"]:
        result["verified_per_100_checks"] = round(100 * verified / checks, 4)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument("--delta", type=Path)
    parser.add_argument("--regions", type=Path)
    parser.add_argument("--db-bytes", type=int)
    args = parser.parse_args()
    print(
        json.dumps(
            summarize(
                [json.loads(path.read_text()) for path in args.reports],
                json.loads(args.delta.read_text()) if args.delta else None,
                json.loads(args.regions.read_text()) if args.regions else None,
                args.db_bytes,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
