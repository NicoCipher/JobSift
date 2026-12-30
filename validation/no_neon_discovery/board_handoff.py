"""Carry bounded review evidence to a fresh local runner without copying a database."""

import json
import os
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from validation.no_neon_discovery.board_history import BoardHistory, VerifiedJobEvidence, _unix

FORMAT = "jobsift-no-neon-board-history-v1"
MAX_BYTES = 512 * 1024
MAX_BOARDS = 2_000
MAX_EVENTS = 8_000
MAX_AGE = timedelta(hours=48)


def _bounded_rows(db, query, limit):
    rows = db.execute(query + " LIMIT ?", (limit + 1,)).fetchall()
    if len(rows) > limit:
        raise ValueError("history exceeds snapshot row limit")
    return rows


def export_history(history, *, as_of):
    """Export only board identities, timing, request counts and verifier identities."""
    with closing(history._connect()) as db, db:
        db.execute("BEGIN")
        boards = _bounded_rows(
            db, "SELECT source, identity, first_due FROM boards ORDER BY identity", MAX_BOARDS,
        )
        events = _bounded_rows(
            db,
            "SELECT board, run, outcome FROM observations ORDER BY observed, board, run",
            MAX_EVENTS,
        )
    payload = {
        "format": FORMAT, "created": _unix(as_of), "boards": boards,
        "events": [[board, run, json.loads(outcome)] for board, run, outcome in events],
    }
    snapshot = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    if len(snapshot) > MAX_BYTES:
        raise ValueError("history exceeds snapshot byte limit")
    return snapshot


def _time(epoch):
    if type(epoch) is not int or epoch < 0:
        raise ValueError("invalid snapshot timestamp")
    return datetime.fromtimestamp(epoch, UTC)


def restore_history(snapshot, destination, *, now):
    """Restore to a new path atomically; the caller must verify artifact provenance."""
    now = _time(_unix(now))
    if not isinstance(snapshot, bytes) or not 0 < len(snapshot) <= MAX_BYTES:
        raise ValueError("invalid snapshot size")
    destination = Path(destination)
    data = json.loads(snapshot)
    if (not isinstance(data, dict) or set(data) != {"format", "created", "boards", "events"}
            or data["format"] != FORMAT):
        raise ValueError("unknown snapshot format")
    created = _time(data["created"])
    if not now - MAX_AGE <= created <= now:
        raise ValueError("expired or future board history")
    boards, events = data["boards"], data["events"]
    if (not isinstance(boards, list) or len(boards) > MAX_BOARDS
            or not isinstance(events, list) or len(events) > MAX_EVENTS):
        raise ValueError("invalid snapshot row count")
    with TemporaryDirectory(prefix="jobsift-restore-", dir=destination.parent) as temp:
        pending = Path(temp) / "pending.sqlite3"
        result = BoardHistory(pending)
        identities = set()
        for source, identity, first_due in boards:
            if (not isinstance(source, str) or not isinstance(identity, str)
                    or identity != identity.casefold() or identity in identities):
                raise ValueError("invalid or duplicate snapshot board")
            result.stage_board(source, identity, first_due=_time(first_due))
            identities.add(identity)
        event_ids = set()
        for identity, run, outcome in events:
            if (not isinstance(identity, str) or not isinstance(run, str)
                    or identity not in identities or (identity, run) in event_ids):
                raise ValueError("invalid or duplicate snapshot event")
            event_ids.add((identity, run))
            observed, next_due, attempts, status, verified = outcome
            observed_at = _time(observed)
            if observed_at > created:
                raise ValueError("snapshot contains an event from the future")
            result.record_check(
                identity, run, observed=observed_at, next_due=_time(next_due), requests=attempts,
                status=status, verified=tuple(
                    VerifiedJobEvidence(job, _time(published)) for job, published in verified
                ),
            )
        # Never mutate or silently overwrite a working history.
        os.link(pending, destination)
    return BoardHistory(destination)
