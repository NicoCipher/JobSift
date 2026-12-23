"""Bounded Common Crawl sample for the manual review lane only."""

import argparse
import os
from datetime import UTC, datetime
from pathlib import Path

import httpx

from job_scout.source_discovery import DISCOVERY_QUERIES, CommonCrawlDiscovery, run_once


def build_index_sample(client, store, *, delay_seconds, today=None):
    """One query per manual run, no retries and short per-request timeouts."""
    today = today or datetime.now(UTC).date()
    query = DISCOVERY_QUERIES[today.toordinal() % len(DISCOVERY_QUERIES)]
    client.timeout = httpx.Timeout(5.0)
    return CommonCrawlDiscovery(
        client, store, delay_seconds=delay_seconds, retries=0, queries=(query,),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--base-registry", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--max-health-checks", required=True, type=int, choices=range(1, 13))
    parser.add_argument("--admission-max-age-hours", required=True, type=int, choices=(48,))
    parser.add_argument("--skip-discovery", action="store_true")
    args = parser.parse_args()
    if os.environ.get("JOBSIFT_PERSISTENCE_BACKEND") != "sqlite":
        parser.error("The manual review worker requires local SQLite.")
    run_once(
        database=args.database, base_registry_path=args.base_registry, output=args.output,
        max_health_checks=args.max_health_checks, admission_max_age_hours=args.admission_max_age_hours,
        skip_discovery=args.skip_discovery, discovery_factory=build_index_sample,
        discovery_delay_seconds=0.25,
    )


if __name__ == "__main__":
    main()
