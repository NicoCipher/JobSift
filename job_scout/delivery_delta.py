"""Reconcile a single registered tab offline with python -m job_scout.delivery_delta evidence.json.

Keep inputs and output private. Supply client_id and destination (client-sheet://...)
at the top level and in each of before, after, history and confirmed. Each section
also needs links, a list of nonblank Job Link values. Capture full tab snapshots
around the trial. Supply prior observed/delivered links as history and frozen links
from delivered batches with verified after-images during the interval as confirmed.
Missing evidence must never be substituted with an empty list. This measures new
links visible across snapshots, not the time of an append or eligibility.
"""

import argparse
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from job_scout.history import source_identity
from job_scout.normalization.core import canonicalize_url


def _links(section: dict, client: str, destination: str) -> Counter[str]:
    if section["client_id"] != client or section["destination"] != destination:
        raise ValueError("mixed client or destination")
    links = section["links"]
    if not isinstance(links, list):
        raise TypeError("expected a list of links")
    counts: Counter[str] = Counter()
    for link in links:
        parts = urlsplit(link)
        if parts.scheme not in {"https", "http"} or not parts.hostname:
            raise ValueError("invalid link in snapshot")
        counts[canonicalize_url(link)] += 1
    return counts


def _identity(url: str):
    provider = source_identity(url)
    if provider[0]:
        return provider
    parts = urlsplit(url)
    return parts._replace(query="&".join(sorted(parts.query.split("&")))).geturl()


def reconcile(evidence: dict) -> dict:
    client = evidence["client_id"]
    destination = evidence["destination"]
    if (
        not client.strip()
        or not destination.startswith("client-sheet://")
        or not urlsplit(destination).netloc
    ):
        raise ValueError("expected a client and registered destination")
    before, after, history, confirmed = (
        _links(evidence[key], client, destination)
        for key in ("before", "after", "history", "confirmed")
    )
    additions = after.keys() - before.keys()
    candidates = (additions & confirmed.keys()) - history.keys()
    seen = {_identity(url) for url in before.keys() | history.keys()}
    new = []
    for url in sorted(candidates):
        identity = _identity(url)
        if identity not in seen:
            new.append(url)
            seen.add(identity)
    return {
        "new_links": new,
        "aliases_excluded": len(candidates) - len(new),
        "unique_new": len(new),
        "added_without_confirmation": len(additions - confirmed.keys()),
        "confirmed_missing_from_sheet": len(confirmed.keys() - after.keys()),
        "confirmed_already_present": len(confirmed.keys() & before.keys()),
        "confirmed_reappearing": len(additions & confirmed.keys() & history.keys()),
        "duplicate_rows_added": sum((after - before).values()) - len(additions),
        "rows_removed": sum((before - after).values()),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    print(json.dumps(reconcile(json.loads(args.evidence.read_text(encoding="utf-8")))))
