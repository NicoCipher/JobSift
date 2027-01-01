"""Shared source-inventory run membership and provenance."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from job_scout.collectors.workday import HPE_BOARD_ID
from job_scout.domain.models import Job
from job_scout.retention import retention_basis
from job_scout.storage.refresh_schedule import ScheduledCommit, _mark_completed

HPE_TARGET_ID = f"workday:{HPE_BOARD_ID}"


def latest_hpe_observation(connection):
    """Read the newest committed HPE attempt without treating a partial index as liveness."""
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inventory_target_observations'"
    ).fetchone():
        return None
    return connection.execute(
        "SELECT o.status,o.completed_at FROM inventory_target_observations o "
        "JOIN inventory_runs r ON r.run_id=o.run_id "
        "WHERE o.target_identity=? AND r.status!='running' "
        "ORDER BY o.completed_at DESC,o.run_id DESC LIMIT 1",
        (HPE_TARGET_ID,),
    ).fetchone()


# Each exact-route probe is indexable and bounded even when observations accumulate.
# A route with more evidence than this budget stays in ordinary fairness.
_REPEAT_INVALID_ROUTE_LIMIT = 256
_REPEAT_INVALID_POSTGRES_BATCH = 64


def _invalid_route_evidence(connection, identities: tuple[str, ...]):
    """Read bounded route history; never order or exclude evidence by text time."""
    fields = (
        "o.target_identity,o.source,o.started_at,o.completed_at,o.status,"
        "o.raw_postings_received,o.normalized_jobs,r.status AS run_status,"
        "r.started_at AS run_started_at,r.completed_at AS run_completed_at "
    )
    if getattr(connection, "is_postgres", False):
        for start in range(0, len(identities), _REPEAT_INVALID_POSTGRES_BATCH):
            group = identities[start:start + _REPEAT_INVALID_POSTGRES_BATCH]
            placeholders = ",".join("(?)" for _ in group)
            yield from connection.execute(
                f"SELECT {fields} FROM (VALUES {placeholders}) AS wanted(identity) "
                "CROSS JOIN LATERAL (SELECT * FROM inventory_target_observations source_rows "
                "WHERE source_rows.target_identity=wanted.identity LIMIT ?) o "
                "JOIN inventory_runs r ON r.run_id=o.run_id",
                (*group, _REPEAT_INVALID_ROUTE_LIMIT + 1),
            ).fetchall()
    else:
        for identity in identities:
            yield from connection.execute(
                f"SELECT {fields} FROM (SELECT * FROM inventory_target_observations "
                "WHERE target_identity=? LIMIT ?) o "
                "JOIN inventory_runs r ON r.run_id=o.run_id",
                (identity, _REPEAT_INVALID_ROUTE_LIMIT + 1),
            ).fetchall()


def _observation_time(value) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Observation has no time zone")
    return stamp.astimezone(UTC)


def _route_invalid_periods(rows, *, source: str, now: datetime, oldest: datetime):
    if len(rows) > _REPEAT_INVALID_ROUTE_LIMIT:
        return None
    evidence = []
    try:
        for row in rows:
            if row["run_status"] == "running":
                continue
            # A canonical committed run older than this window cannot be a
            # recent observation. An unusable run time never proves it is old.
            committed = _observation_time(row["run_completed_at"])
            if committed < oldest:
                continue
            started = _observation_time(row["started_at"])
            completed = _observation_time(row["completed_at"])
            run_started = _observation_time(row["run_started_at"])
            if row["source"] != source or not run_started <= started <= completed <= committed <= now:
                return None
            if completed >= oldest:
                evidence.append((started, completed, row))
    except (TypeError, ValueError, OverflowError):
        return None
    return sorted(evidence, key=lambda item: item[1], reverse=True)


def recently_persistent_invalid_targets(
    connection, *, now: datetime, approved: dict[str, str] | None = None,
    manual_day: bool = False,
) -> dict[str, str]:
    """Return a conservative twelve-hour (manual trial: 24h) fairness hint, never invalidation evidence.

    The source/date index only finds promising routes. It does not select or
    order the receipts used as proof: parse and validate exact committed
    evidence before applying either time window or choosing the latest three.
    """
    if now.utcoffset() is None:
        return {}
    now = now.astimezone(UTC)
    cooldown = timedelta(hours=24 if manual_day else 12)
    oldest = now - timedelta(days=7)
    anchors = connection.execute(
        "SELECT DISTINCT o.source,o.target_identity "
        "FROM inventory_target_observations o JOIN inventory_runs r ON r.run_id=o.run_id "
        "WHERE o.source IN ('ashby','greenhouse','lever') "
        "AND o.completed_at>=? AND o.completed_at<=? "
        "AND o.status='invalid_target' AND r.status!='running'",
        # A loose index anchor includes valid inputs carrying a UTC offset.
        # A false positive here does not supply any evidence for a deferral.
        ((now - cooldown - timedelta(days=1)).isoformat(), (now + timedelta(days=1)).isoformat()),
    ).fetchall()
    routes = {}
    for row in anchors:
        identity, source = row["target_identity"], row["source"]
        if approved is None or approved.get(identity) == source:
            routes.setdefault(identity, set()).add(source)
    by_target = {}
    for row in _invalid_route_evidence(connection, tuple(sorted(routes))):
        by_target.setdefault(row["target_identity"], []).append(row)

    return _invalid_hints(routes, by_target, now=now, oldest=oldest, cooldown=cooldown)


def _invalid_hints(routes, by_target, *, now, oldest, cooldown):
    deferred = {}
    for identity, sources in routes.items():
        if len(sources) != 1:
            continue
        source = next(iter(sources))
        periods = _route_invalid_periods(
            by_target.get(identity, ()), source=source, now=now, oldest=oldest,
        )
        if not periods or len(periods) < 3:
            continue
        latest = periods[:3]
        if (
            now - latest[0][1] >= cooldown
            or (len(periods) > 3 and periods[3][1] == latest[-1][1])
            or any(started < oldest or row["status"] != "invalid_target"
                   or row["raw_postings_received"] or row["normalized_jobs"]
                   for started, _, row in latest)
            or any(earlier[1] >= later[0] for later, earlier in pairwise(latest))
        ):
            continue
        deferred[identity] = source
    return deferred


def bounded_ashby_pilot_hints(connection, *, approved, now, stats=None):
    """Exact ordinary Ashby routes only; cap server-side JSON before transfer.

    The same time/order/overflow evaluator is used as the reviewed cooldown.
    No anchors from other providers and no payload/description columns.
    """
    from job_scout.repeat_invalid_pilot import RESULT_CAP

    if not approved or any(source != "ashby" or not key.startswith("ashby:")
                           for key, source in approved.items()):
        return {}
    if sum(len(key.encode()) + 32 for key in approved) > 100_000:
        return {}
    if not getattr(connection, "is_postgres", False):
        return recently_persistent_invalid_targets(connection, now=now, approved=approved)
    now = now.astimezone(UTC)
    cooldown, oldest = timedelta(hours=12), now - timedelta(days=7)
    placeholders = ",".join("(?)" for _ in approved)
    connection.execute("SET LOCAL statement_timeout = '10s'")
    row = connection.execute(
        f"""
        WITH wanted(identity) AS (VALUES {placeholders}),
        anchored AS MATERIALIZED (
            SELECT w.identity FROM wanted w WHERE EXISTS (
                SELECT 1 FROM inventory_target_observations o
                JOIN inventory_runs r ON r.run_id=o.run_id
                WHERE o.target_identity=w.identity AND o.source='ashby'
                AND o.status='invalid_target' AND r.status!='running'
                AND o.completed_at>=? AND o.completed_at<=?
            )
        ), evidence AS (
            SELECT o.target_identity,o.source,o.started_at,o.completed_at,o.status,
                   o.raw_postings_received,o.normalized_jobs,r.status AS run_status,
                   r.started_at AS run_started_at,r.completed_at AS run_completed_at
            FROM anchored w
            CROSS JOIN LATERAL (
                SELECT * FROM inventory_target_observations
                WHERE target_identity=w.identity LIMIT ?
            ) o JOIN inventory_runs r ON r.run_id=o.run_id
        ), payload AS MATERIALIZED (
            SELECT COALESCE(jsonb_agg(to_jsonb(evidence)), '[]'::jsonb)::text AS body
            FROM evidence
        )
        SELECT CASE WHEN octet_length(body)<=? THEN body ELSE NULL END AS body
        FROM payload
        """,
        (*sorted(approved), (now - cooldown - timedelta(days=1)).isoformat(),
         (now + timedelta(days=1)).isoformat(), _REPEAT_INVALID_ROUTE_LIMIT+1, RESULT_CAP),
    ).fetchone()
    if not row or row["body"] is None:
        return {}
    if stats is not None:
        stats["history_response_bytes"] = len(row["body"].encode())
    rows = json.loads(row["body"])
    by_target = {}
    for item in rows:
        by_target.setdefault(item["target_identity"], []).append(item)
    routes = {key: {"ashby"} for key in by_target if key in approved}
    return _invalid_hints(routes, by_target, now=now, oldest=oldest, cooldown=cooldown)


# Ordinary planning: at most 16 recent invalid anchors per existing provider.
# Read only complete bounded evidence for those exact selected identities.
_ORDINARY_INVALID_ANCHORS_PER_SOURCE = 16
_ORDINARY_INVALID_HISTORY_BYTES = 128_000

# Fixed row projection for the private, in-process PostgreSQL read. Do not
# change the evaluator or persist a second format. This saves repeated JSON
# object keys without dropping any older, contradictory or running evidence.
_ORDINARY_INVALID_FIELDS = (
    "target_identity", "source", "started_at", "completed_at", "status",
    "raw_postings_received", "normalized_jobs", "run_status", "run_started_at", "run_completed_at",
)


def _decode_ordinary_invalid_rows(payload):
    if not isinstance(payload, list):
        return None
    rows = []
    for row in payload:
        if (
            not isinstance(row, list) or len(row) != len(_ORDINARY_INVALID_FIELDS)
            or any(not isinstance(row[index], str) for index in (0, 1, 2, 3, 4, 7, 8))
            or any(type(row[index]) is not int or row[index] < 0 for index in (5, 6))
            or (row[9] is not None and not isinstance(row[9], str))
        ):
            return None
        rows.append(dict(zip(_ORDINARY_INVALID_FIELDS, row, strict=True)))
    return rows



def bounded_ordinary_invalid_hints(connection, *, approved: dict[str, str], now: datetime, stats: dict | None = None):
    """Temporary hints for already selected, unambiguous static Ashby/Lever routes.

    This is not an admission, pilot, or new collection authority. A response
    over the bound, a malformed result or missing evidence cannot defer a route.
    """
    def unavailable(reason="history_unavailable"):
        if stats is not None:
            stats["reason"] = reason
        return {}

    if stats is not None:
        stats["reason"] = "no_proof"
    if now.utcoffset() is None or not approved or len(approved) > 500:
        return {}
    if any(source not in {"ashby", "lever"} or not identity.startswith(source + ":")
           for identity, source in approved.items()):
        return {}
    if sum(len(identity.encode()) + len(source.encode()) + 16
           for identity, source in approved.items()) > 64_000:
        return {}
    now = now.astimezone(UTC)
    cooldown, oldest = timedelta(hours=12), now - timedelta(days=7)
    anchor_bounds = ((now - cooldown - timedelta(days=1)).isoformat(),
                     (now + timedelta(days=1)).isoformat())
    pairs = tuple(sorted(approved.items()))
    diagnostic_row = None
    if getattr(connection, "is_postgres", False):
        placeholders = ",".join("(CAST(? AS TEXT),CAST(? AS TEXT))" for _ in pairs)
        params = tuple(value for pair in pairs for value in pair)
        connection.execute("SET LOCAL statement_timeout = '5s'")
        row = connection.execute(
            f"""
            WITH wanted(identity,source) AS (VALUES {placeholders}),
            anchored AS MATERIALIZED (
                SELECT w.identity,w.source,row_number() OVER (
                    PARTITION BY w.source ORDER BY w.identity
                ) AS rank
                FROM wanted w WHERE EXISTS (
                    SELECT FROM inventory_target_observations o
                    JOIN inventory_runs r ON r.run_id=o.run_id
                    WHERE o.target_identity=w.identity AND o.source=w.source
                    AND o.status='invalid_target' AND r.status!='running'
                    AND o.completed_at>=? AND o.completed_at<=?
                )
            ), picked AS MATERIALIZED (
                SELECT identity,source,rank FROM anchored WHERE rank<=?
            ), evidence AS MATERIALIZED (
                SELECT o.target_identity,o.source,o.started_at,o.completed_at,o.status,
                       o.raw_postings_received,o.normalized_jobs,r.status AS run_status,
                       r.started_at AS run_started_at,r.completed_at AS run_completed_at
                FROM picked w CROSS JOIN LATERAL (
                    SELECT * FROM inventory_target_observations
                    WHERE target_identity=w.identity LIMIT ?
                ) o JOIN inventory_runs r ON r.run_id=o.run_id
            ), limits AS (SELECT CAST(? AS BIGINT) AS cap),
            route_arrays AS MATERIALIZED (
                SELECT target_identity, count(*) AS row_count,
                       jsonb_agg(jsonb_build_array(target_identity,source,started_at,completed_at,status,
                           raw_postings_received,normalized_jobs,run_status,run_started_at,run_completed_at))::text AS array_text
                FROM evidence GROUP BY target_identity
            ), packets AS MATERIALIZED (
                SELECT w.identity,w.source,w.rank,
                       substring(a.array_text FROM 2 FOR char_length(a.array_text)-2) AS body
                FROM route_arrays a JOIN picked w ON w.identity=a.target_identity
                -- A probe at the row limit plus one cannot establish full history.
                WHERE a.row_count <= {_REPEAT_INVALID_ROUTE_LIMIT}
            ), sized AS MATERIALIZED (
                SELECT p.*,
                       sum(octet_length(p.body)+1) OVER (
                           ORDER BY rank,source,identity ROWS UNBOUNDED PRECEDING
                       ) AS cumulative_bytes
                FROM packets p CROSS JOIN limits l
                -- Each packet is complete or omitted, never cut mid-route.
                WHERE octet_length(p.body)+2<=l.cap
            ), payload AS MATERIALIZED (
                SELECT '[' || COALESCE(string_agg(s.body, ',' ORDER BY rank,source,identity), '') || ']' AS body,
                       count(*) AS packed_routes
                FROM sized s CROSS JOIN limits l
                WHERE s.cumulative_bytes<=l.cap-1
            )
            SELECT CASE WHEN EXISTS (
                       SELECT FROM evidence e JOIN picked w ON w.identity=e.target_identity
                       WHERE e.source IS DISTINCT FROM w.source
                   ) THEN NULL WHEN octet_length(body)<=cap THEN body ELSE NULL END AS body,
                   octet_length(body) AS body_bytes,
                   (SELECT count(*) FROM picked) AS picked_routes,
                   packed_routes,
                   (SELECT count(*) FROM route_arrays WHERE row_count > {_REPEAT_INVALID_ROUTE_LIMIT}) AS row_cap_skipped_routes,
                   (SELECT count(*) FROM packets)-packed_routes AS byte_cap_skipped_routes
            FROM payload CROSS JOIN limits
            """,
            (*params, *anchor_bounds, _ORDINARY_INVALID_ANCHORS_PER_SOURCE,
             _REPEAT_INVALID_ROUTE_LIMIT + 1, _ORDINARY_INVALID_HISTORY_BYTES),
        ).fetchone()
        if not row or not isinstance(row["body"], str):
            try:
                size = row["body_bytes"] if row else None
            except (KeyError, TypeError, IndexError):
                size = None
            return unavailable("oversize" if isinstance(size, int) and size > _ORDINARY_INVALID_HISTORY_BYTES
                               else "history_unavailable")
        if len(row["body"].encode()) > _ORDINARY_INVALID_HISTORY_BYTES:
            return unavailable("oversize")
        try:
            rows = _decode_ordinary_invalid_rows(json.loads(row["body"]))
        except (TypeError, ValueError):
            return unavailable()
        if rows is None:
            return unavailable()
        diagnostic_row = row
    else:
        anchored = []
        counts = {"ashby": 0, "lever": 0}
        for identity, source in pairs:
            if counts[source] >= _ORDINARY_INVALID_ANCHORS_PER_SOURCE:
                continue
            anchor = connection.execute(
                "SELECT 1 FROM inventory_target_observations o JOIN inventory_runs r "
                "ON r.run_id=o.run_id WHERE o.target_identity=? AND o.source=? "
                "AND o.status='invalid_target' AND r.status!='running' "
                "AND o.completed_at>=? AND o.completed_at<=? LIMIT 1",
                (identity, source, *anchor_bounds),
            ).fetchone()
            if anchor:
                anchored.append(identity)
                counts[source] += 1
        rows = [dict(row) for row in _invalid_route_evidence(connection, tuple(anchored))]
        if len(json.dumps(rows).encode()) > _ORDINARY_INVALID_HISTORY_BYTES:
            return unavailable("oversize")

    by_target = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("target_identity"), str):
            return unavailable()
        identity = row["target_identity"]
        if identity not in approved or row.get("source") != approved[identity]:
            return unavailable()
        by_target.setdefault(identity, []).append(row)
    if any(sum(approved[key] == source for key in by_target) > _ORDINARY_INVALID_ANCHORS_PER_SOURCE
           for source in ("ashby", "lever")):
        return unavailable()
    routes = {
        identity: {approved[identity]} for identity, evidence in by_target.items()
        if not any(row.get("run_status") == "running" for row in evidence)
    }
    try:
        hints = _invalid_hints(routes, by_target, now=now, oldest=oldest, cooldown=cooldown)
    except (KeyError, TypeError, ValueError, OverflowError):
        return unavailable()
    # Optional projection only: never use diagnostic counters as proof.
    if stats is not None and diagnostic_row is not None:
        names = ("picked_routes", "packed_routes", "row_cap_skipped_routes", "byte_cap_skipped_routes")
        try:
            counts = {key: diagnostic_row[key] for key in names}
        except (KeyError, TypeError, IndexError):
            counts = {}
        bound = min(len(approved), 2 * _ORDINARY_INVALID_ANCHORS_PER_SOURCE)
        if (counts and all(type(count) is int and 0 <= count <= bound for count in counts.values())
                and counts["packed_routes"] == len(by_target)
                and counts["picked_routes"] == (
                    counts["packed_routes"] + counts["row_cap_skipped_routes"] + counts["byte_cap_skipped_routes"]
                )):
            stats.update(counts)
    return hints


INVENTORY_RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory_runs (
  run_id TEXT PRIMARY KEY,
  plan_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  completed_at TEXT,
  status TEXT NOT NULL CHECK(status IN ('running','success','partial','failure')),
  membership_count INTEGER NOT NULL DEFAULT 0 CHECK(membership_count >= 0)
);
CREATE INDEX IF NOT EXISTS ix_inventory_runs_plan_started
  ON inventory_runs(plan_id, started_at);
CREATE TABLE IF NOT EXISTS inventory_run_jobs (
  run_id TEXT NOT NULL REFERENCES inventory_runs(run_id) ON DELETE CASCADE,
  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  target_identity TEXT NOT NULL,
  PRIMARY KEY(run_id, job_id, target_identity)
);
CREATE INDEX IF NOT EXISTS ix_inventory_run_jobs_run
  ON inventory_run_jobs(run_id, job_id);
CREATE TABLE IF NOT EXISTS inventory_target_observations (
  run_id TEXT NOT NULL REFERENCES inventory_runs(run_id) ON DELETE CASCADE,
  target_identity TEXT NOT NULL,
  source TEXT NOT NULL,
  started_at TEXT NOT NULL,
  completed_at TEXT NOT NULL,
  status TEXT NOT NULL,
  runtime_ms INTEGER NOT NULL CHECK(runtime_ms >= 0),
  raw_postings_received INTEGER NOT NULL CHECK(raw_postings_received >= 0),
  normalized_jobs INTEGER NOT NULL CHECK(normalized_jobs >= 0),
  postings_with_trustworthy_timestamps INTEGER NOT NULL
    CHECK(postings_with_trustworthy_timestamps >= 0),
  postings_at_most_24h_old INTEGER NOT NULL
    CHECK(postings_at_most_24h_old >= 0),
  PRIMARY KEY(run_id, target_identity)
);
CREATE INDEX IF NOT EXISTS ix_inventory_target_observations_target_completed
  ON inventory_target_observations(target_identity, completed_at);
CREATE INDEX IF NOT EXISTS ix_inventory_target_observations_source_completed
  ON inventory_target_observations(source, completed_at);
CREATE TABLE IF NOT EXISTS inventory_target_coverage_state (
  target_identity TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  first_observed_at TEXT NOT NULL,
  previous_observed_at TEXT,
  last_observed_at TEXT NOT NULL,
  observation_count INTEGER NOT NULL CHECK(observation_count >= 1),
  last_run_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_inventory_target_coverage_state_source_last
  ON inventory_target_coverage_state(source, last_observed_at);
"""


@dataclass(frozen=True)
class InventoryRunRecord:
    run_id: str
    plan_id: str
    started_at: datetime
    completed_at: datetime | None
    status: str
    membership_count: int


class InventoryRunStore:
    def __init__(self, repository):
        self.repository = repository
        with repository.connect() as connection:
            connection.executescript(INVENTORY_RUN_SCHEMA)
            if not getattr(connection, "is_postgres", False):
                columns = {
                    row["name"]
                    for row in connection.execute(
                        "PRAGMA table_info(inventory_runs)"
                    ).fetchall()
                }
                if "membership_count" not in columns:
                    connection.execute(
                        "ALTER TABLE inventory_runs ADD COLUMN "
                        "membership_count INTEGER NOT NULL DEFAULT 0 "
                        "CHECK(membership_count >= 0)"
                    )
                    connection.execute(
                        "UPDATE inventory_runs SET membership_count=("
                        "SELECT COUNT(*) FROM inventory_run_jobs "
                        "WHERE inventory_run_jobs.run_id=inventory_runs.run_id)"
                    )

    @staticmethod
    def _record(row) -> InventoryRunRecord:
        return InventoryRunRecord(
            run_id=row["run_id"],
            plan_id=row["plan_id"],
            started_at=datetime.fromisoformat(row["started_at"]),
            completed_at=(
                datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None
            ),
            status=row["status"],
            membership_count=int(row["membership_count"]),
        )

    def get(self, run_id: str) -> InventoryRunRecord | None:
        with self.repository.connect() as connection:
            row = connection.execute(
                "SELECT run_id,plan_id,started_at,completed_at,status,membership_count "
                "FROM inventory_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        return self._record(row) if row is not None else None

    def create(self, *, run_id: str, plan_id: str, started_at: datetime) -> None:
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO inventory_runs "
                "(run_id,plan_id,started_at,completed_at,status) VALUES (?,?,?,?,?)",
                (run_id, plan_id, started_at.isoformat(), None, "running"),
            )

    def create_if_absent(self, *, run_id: str, plan_id: str, started_at: datetime) -> bool:
        """Create a deterministic run receipt, or verify the existing receipt."""
        started = started_at.isoformat()
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            inserted = connection.execute(
                "INSERT OR IGNORE INTO inventory_runs "
                "(run_id,plan_id,started_at,completed_at,status) VALUES (?,?,?,?,?)",
                (run_id, plan_id, started, None, "running"),
            ).rowcount
            row = connection.execute(
                "SELECT run_id,plan_id,started_at,completed_at,status,membership_count "
                "FROM inventory_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        if row is None:
            raise RuntimeError("inventory run receipt was not created")
        if row["plan_id"] != plan_id or row["started_at"] != started:
            raise ValueError("inventory run identity collision")
        return inserted == 1

    def add_memberships(
        self,
        *,
        run_id: str,
        memberships: Iterable[tuple[str, str]],
    ) -> int:
        """Attach target/job pairs to one run in a single transaction."""
        rows = [(run_id, job_id, target_identity) for target_identity, job_id in memberships]
        if not rows:
            return 0
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                "INSERT OR IGNORE INTO inventory_run_jobs "
                "(run_id,job_id,target_identity) VALUES (?,?,?)",
                rows,
            )
        return len(rows)

    def add_jobs(
        self,
        *,
        run_id: str,
        target_identity: str,
        jobs: list[Job],
    ) -> int:
        return self.add_memberships(
            run_id=run_id,
            memberships=((target_identity, job.id) for job in jobs),
        )

    def persist_jobs_and_finish(
        self,
        *,
        run_id: str,
        jobs: Iterable[Job],
        memberships: Iterable[tuple[str, Job]],
        retained_memberships: Iterable[tuple[str, str, str, str, datetime]] = (),
        retained_gaps: set[tuple[str, str]] | None = None,
        stale_jobs: Iterable[Job] = (),
        invalidated_identities: Iterable[tuple[str, str, str]] = (),
        checkpoint_invalidations: Iterable[tuple[tuple[str, str, str], datetime]] = (),
        competing_board_cutoffs: dict[tuple[str, str], datetime] | None = None,
        target_observations: Iterable[
            tuple[str, str, str, datetime, datetime, int, int, int, int, int]
        ] = (),
        pruned_at: datetime | None = None,
        status: str,
        completed_at: datetime,
        scheduled_commit: ScheduledCommit | None = None,
    ) -> set[tuple[str, str, str]]:
        """Persist one fan-in atomically; return checkpoint closures held as stale."""
        if status not in {"success", "partial", "failure"}:
            raise ValueError("invalid inventory run status")
        if scheduled_commit is not None:
            if type(scheduled_commit) is not ScheduledCommit:
                raise ValueError("exact scheduled cohort completion required")
            scheduled_commit.__post_init__()
        marked = False
        job_values = list(jobs)
        membership_values = list(memberships)
        retained_values = list(dict.fromkeys(retained_memberships))
        stale_values = list(stale_jobs)
        invalidation_values = list(dict.fromkeys(invalidated_identities))
        checkpoint_values = list(checkpoint_invalidations)
        held_checkpoint = set()
        observation_values = list(target_observations)
        now = datetime.now(UTC).isoformat()
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # A direct-job verification may commit while a board collection
            # is in flight. Read only matching boards' newer identities (no
            # payloads) under the same writer lock and hold stale mutations.
            if competing_board_cutoffs:
                cutoffs = sorted(competing_board_cutoffs.items())
                newer = {}
                for offset in range(0, len(cutoffs), 50):
                    chunk = cutoffs[offset:offset + 50]
                    clauses = " OR ".join(
                        "(source=? AND source_board_id=? AND (last_seen_at>=? OR "
                        "(lifecycle='closed' AND last_verified_at>=?)))"
                        for _ in chunk
                    )
                    parameters = tuple(v for (source, board), cutoff in chunk
                                       for v in (source, board, cutoff.isoformat(), cutoff.isoformat()))
                    for row in connection.execute(
                        "SELECT id,source,source_board_id,source_job_id,last_seen_at,last_verified_at,lifecycle "
                        "FROM jobs WHERE " + clauses, parameters,
                    ).fetchall():
                        newer[(row["source"], row["source_board_id"], row["source_job_id"])] = row

                def retain(job):
                    identity = (job.source, job.source_board_id, job.source_job_id)
                    row = newer.get(identity)
                    if row is None:
                        return True
                    try:
                        latest = datetime.fromisoformat(row["last_seen_at"])
                        if row["lifecycle"] == "closed":
                            latest = max(latest, datetime.fromisoformat(row["last_verified_at"]))
                        if latest < job.last_seen_at:
                            return True
                    except (ValueError, TypeError):
                        pass
                    # Membership keeps the canonical existing id without
                    # rewriting the newer official observation or its keys.
                    job.id = row["id"]
                    return False

                job_values = [job for job in job_values if retain(job)]
                stale_values = [job for job in stale_values if retain(job)]
                held = set(invalidation_values) & set(newer)
                held_checkpoint.update(held)
                invalidation_values = [identity for identity in invalidation_values if identity not in held]
            self.repository._record_pruned_identities_in_connection(
                connection,
                stale_values,
                pruned_at=pruned_at,
            )
            retained_updates = []
            missing_boards: set[tuple[str, str]] = set()
            # Resolve only compact identity rows under the writer lock. A
            # warm hit cannot reopen a newer closure or hide absent payloads.
            for offset in range(0, len(retained_values), 100):
                chunk = retained_values[offset:offset + 100]
                values_sql = ",".join("(?,?,?,?,?)" for _ in chunk)
                params = tuple(value for t, source, board, pid, checked in chunk
                               for value in (t, source, board, pid, checked.isoformat()))
                rows = connection.execute(
                    "WITH retained(target_key,source,board,pid,checked) AS (VALUES " + values_sql + ") "
                    "SELECT r.target_key,r.source,r.board,r.pid,r.checked,j.id,j.lifecycle "
                    "FROM retained r LEFT JOIN jobs j ON j.source=r.source "
                    "AND j.source_board_id=r.board AND j.source_job_id=r.pid",
                    params,
                ).fetchall()
                for row in rows:
                    if row["id"] is None or row["lifecycle"] == "closed":
                        missing_boards.add((row["source"], row["board"]))
                    else:
                        retained_updates.append(row)
            if missing_boards:
                if retained_gaps is not None:
                    retained_gaps.update(missing_boards)
                if status == "success":
                    status = "partial"
                invalidation_values = [identity for identity in invalidation_values if identity[:2] not in missing_boards]
            # A separate job-first observation may have refreshed a vacancy
            # since our board snapshot. Hold the older closure under the same
            # writer lock; never invalidate a newer known-active observation.
            for identity, cutoff in checkpoint_values:
                if identity[:2] in missing_boards:
                    held_checkpoint.add(identity)
                    continue
                row = connection.execute(
                    "SELECT last_seen_at FROM jobs WHERE source=? AND source_board_id=? AND source_job_id=?",
                    identity,
                ).fetchone()
                if row is None:
                    continue
                if identity in held_checkpoint:
                    continue
                try:
                    seen = datetime.fromisoformat(row["last_seen_at"])
                    if seen.utcoffset() is None or cutoff.utcoffset() is None or seen > cutoff:
                        held_checkpoint.add(identity)
                        continue
                except (TypeError, ValueError):
                    held_checkpoint.add(identity)
                    continue
                if identity not in invalidation_values:
                    invalidation_values.append(identity)
            if invalidation_values:
                self.repository._compact_invalidated_identities_in_connection(
                    connection,
                    invalidation_values,
                    invalidated_at=completed_at,
                )
            self.repository._upsert_jobs_in_connection(
                connection,
                job_values,
                now,
            )
            if membership_values:
                connection.executemany(
                    "INSERT OR IGNORE INTO inventory_run_jobs "
                    "(run_id,job_id,target_identity) VALUES (?,?,?)",
                    [
                        (run_id, job.id, target_identity)
                        for target_identity, job in membership_values
                    ],
                )
            if retained_updates:
                connection.executemany(
                    "UPDATE jobs SET "
                    "last_seen_at=CASE WHEN last_seen_at<? THEN ? ELSE last_seen_at END, "
                    "last_verified_at=CASE WHEN last_verified_at<? THEN ? ELSE last_verified_at END "
                    "WHERE id=? AND lifecycle!='closed'",
                    [(row["checked"],) * 4 + (row["id"],) for row in retained_updates],
                )
                connection.executemany(
                    "INSERT OR IGNORE INTO inventory_run_jobs (run_id,job_id,target_identity) VALUES (?,?,?)",
                    [(run_id, row["id"], row["target_key"]) for row in retained_updates],
                )
            if observation_values:
                connection.executemany(
                    "INSERT INTO inventory_target_observations "
                    "(run_id,target_identity,source,started_at,completed_at,status,"
                    "runtime_ms,raw_postings_received,normalized_jobs,"
                    "postings_with_trustworthy_timestamps,"
                    "postings_at_most_24h_old) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            run_id,
                            target_identity,
                            source,
                            started_at.isoformat(),
                            completed.isoformat(),
                            target_status,
                            runtime_ms,
                            raw_postings_received,
                            normalized_jobs,
                            timestamped,
                            fresh_24h,
                        )
                        for (
                            target_identity,
                            source,
                            target_status,
                            started_at,
                            completed,
                            runtime_ms,
                            raw_postings_received,
                            normalized_jobs,
                            timestamped,
                            fresh_24h,
                        ) in observation_values
                    ],
                )
                successful_observations = [
                    value
                    for value in observation_values
                    if value[2] in {"success", "partial"}
                ]
                if successful_observations:
                    connection.executemany(
                        "INSERT INTO inventory_target_coverage_state "
                        "(target_identity,source,first_observed_at,previous_observed_at,"
                        "last_observed_at,observation_count,last_run_id) "
                        "VALUES (?,?,?,NULL,?,1,?) "
                        "ON CONFLICT(target_identity) DO UPDATE SET "
                        "source=excluded.source,"
                        "first_observed_at=CASE WHEN excluded.first_observed_at<"
                        "inventory_target_coverage_state.first_observed_at "
                        "THEN excluded.first_observed_at "
                        "ELSE inventory_target_coverage_state.first_observed_at END,"
                        "previous_observed_at=CASE WHEN excluded.last_observed_at>"
                        "inventory_target_coverage_state.last_observed_at "
                        "THEN inventory_target_coverage_state.last_observed_at "
                        "ELSE inventory_target_coverage_state.previous_observed_at END,"
                        "last_observed_at=CASE WHEN excluded.last_observed_at>"
                        "inventory_target_coverage_state.last_observed_at "
                        "THEN excluded.last_observed_at "
                        "ELSE inventory_target_coverage_state.last_observed_at END,"
                        "observation_count=CASE WHEN excluded.last_observed_at>"
                        "inventory_target_coverage_state.last_observed_at "
                        "THEN inventory_target_coverage_state.observation_count+1 "
                        "ELSE inventory_target_coverage_state.observation_count END,"
                        "last_run_id=CASE WHEN excluded.last_observed_at>"
                        "inventory_target_coverage_state.last_observed_at "
                        "THEN excluded.last_run_id "
                        "ELSE inventory_target_coverage_state.last_run_id END",
                        [
                            (
                                target_identity,
                                source,
                                completed.isoformat(),
                                completed.isoformat(),
                                run_id,
                            )
                            for (
                                target_identity,
                                source,
                                _target_status,
                                _started_at,
                                completed,
                                _runtime_ms,
                                _raw_postings_received,
                                _normalized_jobs,
                                _timestamped,
                                _fresh_24h,
                            ) in successful_observations
                        ],
                    )
            updated = connection.execute(
                "UPDATE inventory_runs SET status=?,completed_at=?,"
                "membership_count=(SELECT COUNT(*) FROM inventory_run_jobs "
                "WHERE run_id=?) WHERE run_id=? AND status='running'",
                (status, completed_at.isoformat(), run_id, run_id),
            ).rowcount
            if updated != 1:
                raise ValueError("running inventory run not found")
            if scheduled_commit is not None:
                row = connection.execute(
                    "SELECT plan_id FROM inventory_runs WHERE run_id=?", (run_id,)
                ).fetchone()
                if row is None or row["plan_id"] != scheduled_commit.plan_id:
                    raise ValueError("scheduled completion does not match inventory plan")
                if (not scheduled_commit.local_holds and not missing_boards
                        and (status == "success" or status == "partial" and scheduled_commit.hpe_deferred)):
                    marked = _mark_completed(connection, schedule_key="hourly-live-inventory",
                                             cohort=scheduled_commit.cohort,
                                             completed=completed_at.astimezone(UTC))
                    if not marked:
                        raise ValueError("scheduled cohort already completed")
        if scheduled_commit is not None:
            scheduled_commit.marked_completed = marked
        return held_checkpoint

    def finish(
        self,
        *,
        run_id: str,
        status: str,
        completed_at: datetime,
    ) -> None:
        if status not in {"success", "partial", "failure"}:
            raise ValueError("invalid inventory run status")
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                "UPDATE inventory_runs SET status=?,completed_at=?,"
                "membership_count=(SELECT COUNT(*) FROM inventory_run_jobs "
                "WHERE run_id=?) WHERE run_id=?",
                (status, completed_at.isoformat(), run_id, run_id),
            ).rowcount
            if updated != 1:
                raise ValueError("inventory run not found")

    def prune_memberships(
        self,
        *,
        retention_hours: int = 72,
        evaluated_at: datetime | None = None,
    ) -> dict[str, int]:
        """Remove memberships for completed runs outside the operational window.

        Run receipts and target observations are deliberately retained: receipts
        protect idempotency, while observations support coverage reporting/replay.
        """
        if retention_hours < 1:
            raise ValueError("retention_hours must be at least 1")
        evaluation_time = evaluated_at or datetime.now(UTC)
        evaluation_time = (
            evaluation_time.replace(tzinfo=UTC)
            if evaluation_time.tzinfo is None
            else evaluation_time.astimezone(UTC)
        )
        cutoff = (evaluation_time - timedelta(hours=retention_hours)).isoformat()
        with self.repository.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            deleted = connection.execute(
                "DELETE FROM inventory_run_jobs WHERE run_id IN ("
                "SELECT run_id FROM inventory_runs "
                "WHERE status IN ('success','partial','failure') "
                "AND completed_at IS NOT NULL AND completed_at < ?"
                ")",
                (cutoff,),
            ).rowcount
        return {
            "membership_rows_deleted": max(0, int(deleted)),
            "membership_retention_hours": retention_hours,
        }

    def membership_count(self, run_id: str) -> int:
        """Return the immutable count stored in the run receipt."""
        with self.repository.connect() as connection:
            row = connection.execute(
                "SELECT membership_count FROM inventory_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def job_ids(self, run_id: str) -> tuple[str, ...]:
        with self.repository.connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT job_id FROM inventory_run_jobs "
                "WHERE run_id=? ORDER BY job_id",
                (run_id,),
            ).fetchall()
        return tuple(row[0] for row in rows)

    def active_job_ids(
        self,
        run_id: str,
        *,
        retention_hours: int,
        evaluated_at: datetime | None = None,
    ) -> tuple[str, ...]:
        """Return active job IDs inside the shared retention window."""
        if retention_hours < 1:
            raise ValueError("retention_hours must be at least 1")
        evaluation_time = evaluated_at or datetime.now(UTC)
        evaluation_time = (
            evaluation_time.replace(tzinfo=UTC)
            if evaluation_time.tzinfo is None
            else evaluation_time.astimezone(UTC)
        )
        cutoff = evaluation_time - timedelta(hours=retention_hours)
        active: list[str] = []
        with self.repository.connect() as connection:
            if getattr(connection, "is_postgres", False):
                # Production only needs IDs here. Apply retention inside Neon so
                # candidate selection does not download the same job JSON again
                # after evaluation already consumed it.
                rows = connection.execute(
                    "SELECT DISTINCT r.job_id FROM inventory_run_jobs r "
                    "JOIN jobs j ON j.id=r.job_id "
                    "LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
                    "WHERE r.run_id=? AND j.lifecycle!='closed' AND "
                    "COALESCE(NULLIF(e.posted_at,''), "
                    "NULLIF(j.payload_json::jsonb->>'posted_at',''), "
                    "j.first_seen_at)::timestamptz >= ?::timestamptz "
                    "ORDER BY r.job_id",
                    (run_id, cutoff.isoformat()),
                ).fetchall()
                return tuple(row["job_id"] for row in rows)

            rows = connection.execute(
                "SELECT DISTINCT r.job_id,j.payload_json,j.first_seen_at,"
                "e.posted_at AS retention_posted_at FROM inventory_run_jobs r "
                "JOIN jobs j ON j.id=r.job_id "
                "LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
                "WHERE r.run_id=? AND j.lifecycle!='closed' "
                "ORDER BY r.job_id",
                (run_id,),
            ).fetchall()
        for row in rows:
            job = Job.model_validate_json(row["payload_json"])
            retention_posted_at = (
                datetime.fromisoformat(row["retention_posted_at"])
                if row["retention_posted_at"]
                else None
            )
            basis = retention_basis(
                retention_posted_at=retention_posted_at,
                posted_at=job.posted_at,
                first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
            )
            if basis >= cutoff:
                active.append(row["job_id"])
        return tuple(active)

    def target_job_ids(self, run_id: str, target_identity: str) -> tuple[str, ...]:
        with self.repository.connect() as connection:
            rows = connection.execute(
                "SELECT job_id FROM inventory_run_jobs "
                "WHERE run_id=? AND target_identity=? ORDER BY job_id",
                (run_id, target_identity),
            ).fetchall()
        return tuple(row[0] for row in rows)
