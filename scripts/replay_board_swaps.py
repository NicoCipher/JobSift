"""Offline only. Plan from earlier reports, then score against a held-out run."""

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path


def _time(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("Missing timezone")
    return result


def _index(report):
    observed = report["coverage"]["observed"]
    rows = observed["targets"]
    by_id = {row["target_identity"]: row for row in rows}
    receipt = report["fan_in"]
    if (
        not observed["run_id"]
        or receipt["run_id"] != observed["run_id"]
        or receipt["replayed"] is not False
        or receipt["status"] not in {"success", "partial"}
        or len(rows) != len(by_id)
        or len(rows) != receipt["metrics"]["targets_attempted"]
        or any(not k.startswith(row["source"] + ":") for k, row in by_id.items())
    ):
        raise ValueError("Ambiguous inventory evidence")
    return by_id


def _prior_posts(links, known):
    """Reserve at most one slot for a covered employer with repeated past deliveries."""
    posts = defaultdict(set)
    registry = set(known)
    for link in links:
        match = re.fullmatch(
            r"https://job-boards\.greenhouse\.io/([A-Za-z0-9_-]+)/jobs/([1-9][0-9]*)/?(?:[?#].*)?",
            link,
        )
        if match:
            key = "greenhouse:" + match[1]
            if key in registry:
                posts[key].add(match[2])
    return posts


def plan(history, selected, at, verified, known, protected, *, details=2, prior_links=()):
    """Require three continuous empty invalid receipts. Never infer board admission.

    verified is an ordered list of independently reviewed Greenhouse roots.
    known is the active parent registry when using prior_links.
    protected includes productive boards from outside the supplied window.
    prior_links must be verified deliveries for the same client frozen before the history window.
    Each request slot covers one listing OR one follow-up, with retries disabled.
    """
    if (
        len(history) < 3
        or len(selected) != len(set(selected))
        or type(details) is not int
        or details < 0
        or at.utcoffset() is None
    ):
        raise ValueError("Invalid trial inputs")
    seen = set()
    prior = []
    last = None
    for report in history:
        receipt = report["fan_in"]
        start = _time(receipt["collection_started_at"])
        end = _time(receipt["collection_completed_at"])
        if (
            receipt["run_id"] in seen
            or (last and start <= last)
            or not start <= end < at
            or not end <= _time(receipt["persisted_at"]) < at
        ):
            raise ValueError("Require independent earlier runs")
        seen.add(receipt["run_id"])
        last = end
        prior.append((start, end, _index(report)))
    past = _prior_posts(prior_links, known)
    repeated = {}
    for key in sorted(set(selected) - set(protected) - past.keys()):
        previous = None
        for start, end, rows in prior:
            row = rows.get(key)
            if (
                not row
                or row["source"] not in {"greenhouse", "lever", "ashby"}
                or row["status"] != "invalid_target"
                or row["raw_postings_received"] != 0
                or row["normalized_jobs"] != 0
                or (previous and row["previous_completed_at"] != previous)
                or not start <= _time(row["started_at"]) <= _time(row["completed_at"]) <= end
            ):
                break
            previous = row["completed_at"]
        else:
            if at - prior[0][0] <= timedelta(days=7):
                repeated[key] = _time(previous) + timedelta(hours=24)
    # Keep the oldest routes due. A deferred board is due at its ORIGINAL deadline.
    donors = sorted(
        (k for k, due in repeated.items() if k.startswith("greenhouse:") and due > at),
        key=lambda k: (repeated[k], k),
        reverse=True,
    )
    limit = min(6, len(repeated) // 10, len(donors))
    checked = {k.casefold() for k in selected}
    for _, _, rows in prior:
        checked.update(k.casefold() for k in rows)
    blocked = checked | {k.casefold() for k in [*known, *protected]}
    ranked = sorted(
        (k for k in past if len(past[k]) >= 2 and k.casefold() not in checked),
        key=lambda k: (-len(past[k]), k),
    )
    boards = ranked[:1] if limit > details else []
    for key in verified:
        if len(boards) >= limit - details:
            break
        if re.fullmatch(r"greenhouse:[a-zA-Z0-9_-]+", key) and key.casefold() not in blocked:
            boards.append(key)
            blocked.add(key.casefold())
    reserve = details if boards else 0
    deferred = {k: repeated[k].isoformat() for k in donors[: len(boards) + reserve]}
    keep = [k for k in selected if k not in deferred]
    return {
        "repeat_failures": len(repeated),
        "recheck_at": deferred,
        "keep": keep,
        "listing_checks": boards,
        "follow_up_limit": reserve,
    }


def replay(history, holdout, inputs):
    # Only the planned identities and clock go into selection, never held-out results.
    if any(r["fan_in"]["run_id"] == holdout["fan_in"]["run_id"] for r in history):
        raise ValueError("Held-out run repeated in history")
    observed = _index(holdout)
    at = _time(holdout["fan_in"]["collection_started_at"])
    result = plan(history, list(observed), at, **inputs)
    skipped = [observed[k] for k in result["recheck_at"]]
    result["held_out_invalid_empty"] = sum(
        r["status"] == "invalid_target"
        and r["raw_postings_received"] == 0
        and r["normalized_jobs"] == 0
        for r in skipped
    )
    result["held_out_other"] = len(skipped) - result["held_out_invalid_empty"]
    result["retained_count"] = len(result.pop("keep"))
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("inputs", type=Path)
    cli.add_argument("reports", nargs="+", type=Path)
    args = cli.parse_args()
    reports = [json.loads(p.read_text()) for p in args.reports]
    print(
        json.dumps(replay(reports[:-1], reports[-1], json.loads(args.inputs.read_text())), indent=2)
    )
