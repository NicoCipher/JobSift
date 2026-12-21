"""Disposable SQLite history for board selection; not production admission or delivery."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from validation.no_neon_discovery.board_plan import PROVIDERS, BoardEvidence, plan_by_provider

WINDOW = timedelta(hours=72)
STATUSES = frozenset({"success", "partial", "failed", "rate_limited"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS cycle_receipts (run TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS boards (
    identity TEXT PRIMARY KEY, source TEXT NOT NULL, first_due INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    board TEXT NOT NULL REFERENCES boards(identity),
    run TEXT NOT NULL, observed INTEGER NOT NULL, next_due INTEGER NOT NULL,
    requests INTEGER NOT NULL, status TEXT NOT NULL, outcome TEXT NOT NULL,
    PRIMARY KEY(board, run)
);
CREATE INDEX IF NOT EXISTS observation_window ON observations(board, observed);
CREATE TABLE IF NOT EXISTS verified_jobs (
    board TEXT NOT NULL REFERENCES boards(identity),
    job_identity TEXT NOT NULL, first_seen INTEGER NOT NULL,
    PRIMARY KEY(board, job_identity)
);
CREATE INDEX IF NOT EXISTS job_window ON verified_jobs(board, first_seen);
"""


@dataclass(frozen=True)
class VerifiedJobEvidence:
    """Only the upstream verifier may supply this evidence, never the review list."""

    identity: str
    first_published_at: datetime


def _unix(value):
    if value.utcoffset() is None:
        raise ValueError("board evidence requires an explicit timezone")
    return int(value.timestamp())


class BoardHistory:
    def __init__(self, path):
        self.path = path
        with closing(self._connect()) as db:
            db.executescript(SCHEMA)

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def stage_board(self, source, identity, *, first_due, allowed_providers=PROVIDERS):
        self.stage_boards(((source, identity),), first_due=first_due, allowed_providers=allowed_providers)

    def stage_boards(self, entries, *, first_due, allowed_providers=PROVIDERS):
        due = _unix(first_due)
        rows = []
        for source, identity in entries:
            key = identity.casefold()
            if source not in allowed_providers or not key.startswith(source + ":") or len(key) > 250:
                raise ValueError("board is outside this review cohort")
            rows.append((key, source, due))
        with closing(self._connect()) as db, db:
            db.executemany("INSERT OR IGNORE INTO boards VALUES (?, ?, ?)", rows)

    def record_check(self, identity, run, *, observed, next_due, requests, status, verified=()):
        key = identity.casefold()
        observed_ts, due_ts = _unix(observed), _unix(next_due)
        if (not 1 <= len(run) <= 120 or type(requests) is not int or not 1 <= requests <= 50
                or status not in STATUSES or due_ts < observed_ts
                or (verified and status != "success")):
            raise ValueError("invalid board observation")
        eligible = {}
        for item in verified:
            if not isinstance(item, VerifiedJobEvidence) or not 1 <= len(item.identity) <= 250:
                raise ValueError("verified job identity required")
            _unix(item.first_published_at)
            if not observed - WINDOW <= item.first_published_at <= observed:
                raise ValueError("original posting date outside review window")
            stamp = _unix(item.first_published_at)
            if eligible.setdefault(item.identity, stamp) != stamp:
                raise ValueError("old and new posting evidence conflict")
        outcome = json.dumps([observed_ts, due_ts, requests, status, sorted(eligible.items())])
        with closing(self._connect()) as db, db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, run, observed_ts, due_ts, requests, status, outcome),
            ).rowcount
            if not inserted:
                previous = db.execute(
                    "SELECT outcome FROM observations WHERE board=? AND run=?", (key, run),
                ).fetchone()
                if previous != (outcome,):
                    raise ValueError("same run identity has conflicting evidence")
                return
            db.executemany(
                """INSERT INTO verified_jobs VALUES (?, ?, ?)
                   ON CONFLICT(board, job_identity) DO UPDATE
                   SET first_seen=MIN(verified_jobs.first_seen, excluded.first_seen)""",
                [(key, job, observed_ts) for job in eligible],
            )

    def claim_cycle(self, run, *, prior_run=None):
        if not isinstance(run, str) or not 1 <= len(run) <= 120:
            raise ValueError("invalid cycle identity")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM observations WHERE run IN (?, ?) LIMIT 1", (run, prior_run),
            ).fetchone():
                raise ValueError("cycle already observed")
            if not db.execute("INSERT OR IGNORE INTO cycle_receipts VALUES (?)", (run,)).rowcount:
                raise ValueError("cycle already claimed")

    def evidence(self, now):
        observed = _unix(now)
        cutoff = _unix(now - WINDOW)
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT b.identity, b.source,
                       MAX(b.first_due, COALESCE((
                           SELECT MAX(o.next_due) FROM observations o
                           WHERE o.board=b.identity AND o.observed<=?
                       ), b.first_due)),
                       NOT EXISTS (
                           SELECT 1 FROM observations o
                           WHERE o.board=b.identity AND o.observed<=? AND o.status='success'
                       ),
                       (SELECT COUNT(*) FROM verified_jobs j
                        WHERE j.board=b.identity AND j.first_seen BETWEEN ? AND ?),
                       COALESCE((SELECT SUM(o.requests) FROM observations o
                                 WHERE o.board=b.identity AND o.observed BETWEEN ? AND ?), 0)
                FROM boards b
            """, (observed, observed, cutoff, observed, cutoff, observed)).fetchall()
        evidence = [
            BoardEvidence(key, source, datetime.fromtimestamp(due, UTC),
                          bool(unseen), count, requests if not unseen else 0)
            for key, source, due, unseen, count, requests in rows
        ]
        return evidence

    def plan(self, now, *, provider_caps, global_cap):
        return plan_by_provider(
            self.evidence(now), now, provider_caps=provider_caps, global_cap=global_cap,
        )
