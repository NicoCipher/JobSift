"""Build a Gem vacancy chronology from paired public archive responses only."""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from validation.gem_job_board_v1.replay import _read_archive, replay


def build_chronology(archives, *, details=8):
    """Summarize current reviewed posts; prior evidence can only make them older."""
    cutoff = timedelta(hours=72)
    stamps = defaultdict(set)
    by_post = defaultdict(set)
    by_internal = defaultdict(set)
    by_requisition = defaultdict(set)
    previous_capture = None
    archive_count = 0
    board = None
    last_rows = []
    partial_count = 0
    for archive in archives:
        if not isinstance(archive, dict):
            raise TypeError("Expected a Gem archive object")
        # Ignore unbound operator-entered dates. Only exact list/detail pairs
        # reviewed by the provider adapter can become historical observations.
        if board is not None and archive.get("board") != board:
            raise ValueError("Gem chronology requires one official board")
        prior = [
            {
                "internal_job_id": internal,
                "requisition_id": requisition,
                "first_published_at": min(stamp for _, stamp in evidence).isoformat(),
            }
            for (internal, requisition), evidence in stamps.items()
            if len(by_internal[internal]) == len(by_requisition[requisition]) == 1
            and all(len(by_post[post]) == 1 for post, _ in evidence)
        ]
        result = replay(archive | {"earliest_observations": prior}, details=details,
                        include_parent_identity=True)
        this_board = result["board"]
        if result["collection_status"] not in ("success", "partial"):
            raise ValueError("Gem capture not reviewable")
        if board is not None and board != this_board:
            raise ValueError("Gem chronology requires one official board")
        board = this_board
        captured_at = datetime.fromisoformat(result["as_of"])
        if previous_capture is not None and previous_capture >= captured_at:
            raise ValueError("Gem captures must have strictly increasing timestamps")
        previous_capture = captured_at
        last_rows = result["observations"]
        archive_count += 1
        partial_count += result["collection_status"] == "partial"

        for row in last_rows:
            post = row["posting_id"]
            internal = row["internal_job_id"]
            requisition = row["requisition_id"]
            pair = (internal, requisition)
            stamp = datetime.fromisoformat(row["first_post_published_at"])
            stamps[pair].add((post, stamp))
            by_post[post].add((pair, stamp))
            by_internal[internal].add(requisition)
            by_requisition[requisition].add(internal)

    if previous_capture is None:
        raise ValueError("Gem chronology needs at least one capture")
    output = []
    for row in last_rows:
        internal, requisition = row["internal_job_id"], row["requisition_id"]
        prior = stamps[(internal, requisition)]
        posts = {post for post, _ in prior}
        ambiguous = (
            len(by_internal[internal]) > 1 or len(by_requisition[requisition]) > 1
            or any(len(by_post[post]) > 1 for post in posts)
        )
        earliest = min(stamp for _, stamp in prior)
        status = "unproven_original_date"
        if ambiguous:
            status = "conflicting_source_history"
        elif previous_capture - earliest > cutoff:
            status = "known_outside_72h"
        output.append({
            "posting_id": row["posting_id"],
            "structured_us_remote": row["structured_us_remote"],
            "earliest_observed_post_publication": None if ambiguous else earliest.isoformat(),
            "observed_aliases": len(posts),
            "disposition": status,
        })
    return {
        "board": board,
        "as_of": previous_capture.isoformat(),
        "archives_reviewed": archive_count,
        "partial_archives": partial_count,
        "review_only": True,
        "delivery_candidates": 0,
        "current_observations": output,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument("--details", type=int, default=8)
    args = parser.parse_args(argv)
    try:
        chronology = build_chronology((_read_archive(path) for path in args.archives),
                                      details=args.details)
    except (OSError, TypeError, ValueError, OverflowError):
        print("Gem captures are unreadable, incompatible, or out of order.", file=sys.stderr)
        return 2
    print(json.dumps(chronology, indent=2))
    return 1 if chronology["partial_archives"] else 0


if __name__ == "__main__":
    sys.exit(main())

