"""Produce a review queue from existing inventory result artifacts, offline.

A repeated invalid-target observation is evidence to investigate a board, not
permission to remove it, declare a cohort complete, or invalidate its jobs.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from zipfile import ZipFile


def _read_evidence(path: Path) -> tuple[str, dict[tuple[str, str], str]]:
    with ZipFile(path) as archive:
        info = archive.getinfo("report.json")
        if info.file_size > 20_000_000:
            raise ValueError("Inventory evidence exceeds the offline size bound")
        report = json.loads(archive.read(info))
    evidence = report["coverage"]["observed"]
    run_id = evidence["run_id"]
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("Missing inventory run identity")
    targets = {}
    for row in evidence["targets"]:
        key = (row["source"], row["target_identity"])
        status = row["status"]
        if not all(isinstance(value, str) and value for value in (*key, status)):
            raise ValueError("Invalid target observation")
        if key in targets:
            raise ValueError(f"Ambiguous repeat observation within one run: {key!r}")
        targets[key] = status
    return run_id, targets


def repeated_invalid_targets(paths: list[Path]) -> dict:
    if len(paths) < 3:
        raise ValueError("Use at least three independent inventory runs")
    runs = {}
    for path in paths:
        run_id, targets = _read_evidence(path)
        if run_id in runs:
            raise ValueError(f"Repeated inventory run: {run_id}")
        runs[run_id] = targets
    invalid = [
        {key for key, status in targets.items() if status == "invalid_target"}
        for targets in runs.values()
    ]
    repeated = sorted(set.intersection(*invalid))
    return {
        "runs_checked": len(runs),
        "invalid_across_all_runs": len(repeated),
        "counts_by_source": dict(Counter(source for source, _ in repeated)),
        "review_queue": [
            {"source": source, "target_identity": identity, "action": "verify_at_employer"}
            for source, identity in repeated
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", nargs="+", type=Path)
    print(json.dumps(repeated_invalid_targets(parser.parse_args().artifacts), indent=2))
