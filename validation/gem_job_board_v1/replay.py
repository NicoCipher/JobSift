"""Replay an archived public Gem board list and separate detail responses offline."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from job_scout.domain.models import SourceTarget
from validation.gem_job_board_v1.review import GemReviewCollector

_MAX_ARCHIVE_BYTES = 20_000_000


def _read_archive(path: Path):
    with path.open("rb") as source:
        raw = source.read(_MAX_ARCHIVE_BYTES + 1)
    if len(raw) > _MAX_ARCHIVE_BYTES:
        raise ValueError("Gem archive size limit exceeded")
    return json.loads(raw)


def replay(archive, *, details=8, include_parent_identity=False):
    """Return redacted review counts; never publish or make network requests."""
    if not isinstance(archive, dict):
        raise TypeError("Expected a Gem archive object")
    board, list_rows, post_details, as_of, prior = (
        archive.get("board"), archive.get("list"), archive.get("details"),
        archive.get("as_of"), archive.get("earliest_observations", []),
    )
    if (
        not isinstance(board, str) or not isinstance(list_rows, list)
        or not isinstance(post_details, dict) or not isinstance(as_of, str)
        or not isinstance(prior, list)
    ):
        raise TypeError("Archive requires board, as_of, list rows, and separate details by post ID")
    as_of_dt = datetime.fromisoformat(as_of)
    if as_of_dt.utcoffset() is None:
        raise ValueError("Archive timestamp must have an explicit timezone")
    as_of_dt = as_of_dt.astimezone(UTC)
    observations = {}
    for row in prior:
        if not isinstance(row, dict):
            raise TypeError("Invalid Gem history observation")
        internal, req, timestamp = (
            row.get("internal_job_id"), row.get("requisition_id"), row.get("first_published_at"),
        )
        if not all(isinstance(value, str) and value.strip() for value in (internal, req, timestamp)):
            raise ValueError("Incomplete Gem history observation")
        key = (board, internal, req.strip())
        stamp = datetime.fromisoformat(timestamp)
        if stamp.utcoffset() is None or stamp > as_of_dt:
            raise ValueError("Invalid Gem history timestamp")
        stamp = stamp.astimezone(UTC)
        observations[key] = min(observations.get(key, stamp), stamp)

    requests = 0

    def saved_response(request):
        nonlocal requests
        requests += 1
        if request.method != "GET" or request.url.host != "api.gem.com":
            return httpx.Response(404)
        base = f"/job_board/v0/{board}/job_posts/"
        path = request.url.path
        if path == base:
            return httpx.Response(200, json=list_rows)
        if path.startswith(base):
            post_id = path.removeprefix(base)
            if post_id in post_details:
                return httpx.Response(200, json=post_details[post_id])
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(saved_response), trust_env=False) as client:
        result = GemReviewCollector(client, clock=lambda: as_of_dt, details=details).collect(
            SourceTarget(board_id=board, company=board),
            prior=observations,
        )
    return {
        "board": board,
        "as_of": as_of_dt.isoformat(),
        "collection_status": result.status.value,
        "archive_responses_requested": requests,
        "review_only": True,
        "jobs_seen": len(list_rows),
        "jobs_reviewed": len(result.jobs),
        "delivery_candidates": 0,
        "observations": [
            {
                "posting_id": job.source_job_id,
                **({
                    "internal_job_id": job.raw_metadata["internal_job_id"],
                    "requisition_id": job.raw_metadata["requisition_id"],
                } if include_parent_identity else {}),
                "first_post_published_at": job.raw_metadata["first_post_published_at"],
                "earliest_known_vacancy_at": job.raw_metadata["earliest_known_vacancy_at"],
                "structured_us_remote": "United States" in job.eligible_countries,
            }
            for job in result.jobs
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--details", type=int, default=8)
    args = parser.parse_args(argv)
    try:
        summary = replay(_read_archive(args.archive), details=args.details)
    except (OSError, TypeError, ValueError, OverflowError):
        print("Gem archive is unreadable or does not match the replay schema.", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0 if summary["collection_status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())

