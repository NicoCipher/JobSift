"""PostgreSQL persistence adapter for JobSift production.

The application stores timestamps and JSON as text today so Postgres can preserve
the existing deterministic behavior during migration. SQLite remains the local
and test backend. Production selects this repository explicitly through the
storage factory when NEON_DATABASE_URL is configured.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from job_scout.dedupe.resolver import delivery_keys
from job_scout.domain.models import Job, JobLifecycle
from job_scout.domain.review_preview import REVIEW_CLIENTS, REVIEW_PROVIDERS
from job_scout.incremental_collection import INCREMENTAL_SOURCES
from job_scout.storage.postgres_connect import connect_postgres
from job_scout.storage.sqlite import SQLiteRepository

POSTGRES_SCHEMA_VERSION = "postgres-v1"
_WRITE_LOCK_KEY = 1246700874
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_POSTGRES_BATCH_ROWS = 500


def _chunks(values, size: int = _POSTGRES_BATCH_ROWS):
    for start in range(0, len(values), size):
        yield values[start : start + size]


_REPLACE_CONFLICTS = {
    "job_retention_evidence": (
        "(job_id) DO UPDATE SET posted_at=excluded.posted_at"
    ),
    "posting_delivery_groups": (
        "(job_id) DO UPDATE SET group_id=excluded.group_id"
    ),
    "job_matches": (
        "(job_id,client_id) DO UPDATE SET "
        "decision=excluded.decision,score=excluded.score,"
        "matched_reasons_json=excluded.matched_reasons_json,"
        "rejection_reasons_json=excluded.rejection_reasons_json,"
        "evaluated_at=excluded.evaluated_at,matcher_version=excluded.matcher_version"
    ),
    "scoped_job_matches": (
        "(job_id,client_id,match_scope_id) DO UPDATE SET "
        "decision=excluded.decision,score=excluded.score,"
        "matched_reasons_json=excluded.matched_reasons_json,"
        "rejection_reasons_json=excluded.rejection_reasons_json,"
        "evaluated_at=excluded.evaluated_at,matcher_version=excluded.matcher_version"
    ),
}


class PostgresRow:
    """sqlite3.Row-compatible access over a psycopg dict row."""

    def __init__(self, values: dict[str, Any]) -> None:
        self._values = values
        self._ordered = tuple(values.values())

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._values[key]
        return self._ordered[key]

    def __iter__(self):
        return iter(self._ordered)

    def __len__(self) -> int:
        return len(self._ordered)

    def keys(self):
        return self._values.keys()


class PostgresCursor:
    def __init__(self, cursor) -> None:
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        return PostgresRow(row) if isinstance(row, dict) else row

    def fetchall(self):
        rows = self._cursor.fetchall()
        return [PostgresRow(row) if isinstance(row, dict) else row for row in rows]

    def __iter__(self):
        for row in self._cursor:
            yield PostgresRow(row) if isinstance(row, dict) else row


def _table_info_query(statement: str) -> str | None:
    match = re.fullmatch(
        r"\s*PRAGMA\s+table_info\(([^)]+)\)\s*;?\s*",
        statement,
        flags=re.IGNORECASE,
    )
    if match is None:
        return None
    table = match.group(1).strip().strip("'\"")
    if not _IDENTIFIER.fullmatch(table):
        raise ValueError("unsafe table name in schema inspection")
    return (
        "SELECT column_name AS name FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name="
        f"'{table}' ORDER BY ordinal_position"
    )


def translate_sql(statement: str) -> tuple[str, tuple[Any, ...] | None]:
    """Translate the narrow SQLite dialect used by JobSift into PostgreSQL."""

    sql = statement.strip()
    upper = sql.upper()

    if upper == "BEGIN IMMEDIATE":
        # SQLite serialized every writer. Preserve that correctness property
        # during the first Postgres migration with one transaction-scoped lock.
        return "SELECT pg_advisory_xact_lock(%s)", (_WRITE_LOCK_KEY,)
    if upper == "BEGIN":
        # psycopg opens a transaction on the first command.
        return "SELECT 1", None
    if upper.startswith("PRAGMA FOREIGN_KEYS"):
        return "SELECT 1", None
    if upper.startswith("PRAGMA FOREIGN_KEY_CHECK"):
        # PostgreSQL checks foreign keys on writes; an empty result mirrors a
        # successful SQLite foreign_key_check.
        return "SELECT NULL WHERE FALSE", None

    table_info = _table_info_query(sql)
    if table_info is not None:
        return table_info, None

    normalized = re.sub(r"\s+", " ", sql)
    sqlite_master = re.fullmatch(
        r"SELECT 1 FROM sqlite_master WHERE type='table' AND name='([^']+)'",
        normalized,
        flags=re.IGNORECASE,
    )
    if sqlite_master is not None:
        table = sqlite_master.group(1)
        if not _IDENTIFIER.fullmatch(table):
            raise ValueError("unsafe table name in schema inspection")
        return (
            "SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=%s",
            (table,),
        )
    if re.fullmatch(
        r"SELECT 1 FROM sqlite_master WHERE type='table' AND name=\?",
        normalized,
        flags=re.IGNORECASE,
    ):
        return (
            "SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=%s",
            None,
        )

    ignore = re.match(
        r"^INSERT\s+OR\s+IGNORE\s+INTO\s+",
        sql,
        flags=re.IGNORECASE,
    )
    if ignore is not None:
        sql = re.sub(
            r"^INSERT\s+OR\s+IGNORE\s+INTO\s+",
            "INSERT INTO ",
            sql,
            count=1,
            flags=re.IGNORECASE,
        ).rstrip(";")
        sql += " ON CONFLICT DO NOTHING"

    replace = re.match(
        r"^INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\b",
        sql,
        flags=re.IGNORECASE,
    )
    if replace is not None:
        table = replace.group(1)
        conflict = _REPLACE_CONFLICTS.get(table)
        if conflict is None:
            raise ValueError(f"unsupported SQLite REPLACE target for Postgres: {table}")
        sql = re.sub(
            r"^INSERT\s+OR\s+REPLACE\s+INTO\s+",
            "INSERT INTO ",
            sql,
            count=1,
            flags=re.IGNORECASE,
        ).rstrip(";")
        sql += f" ON CONFLICT {conflict}"

    sql = sql.replace(
        "MAX(job_identity_ledger.was_delivered,excluded.was_delivered)",
        "GREATEST(job_identity_ledger.was_delivered,excluded.was_delivered)",
    )
    if "?" in sql:
        # psycopg interprets percent signs whenever parameters are supplied.
        # Preserve literal SQL percent signs (for example LIKE 'prefix:%')
        # while converting SQLite qmark placeholders to psycopg placeholders.
        sql = sql.replace("%", "%%").replace("?", "%s")
    return sql, None


class PostgresConnection:
    """Small DB-API compatibility surface used by existing JobSift stores."""

    is_postgres = True

    def __init__(self, connection) -> None:
        self._connection = connection

    def execute(self, statement: str, parameters: Iterable[Any] = ()) -> PostgresCursor:
        sql, replacement_parameters = translate_sql(statement)
        values = (
            tuple(replacement_parameters)
            if replacement_parameters is not None
            else tuple(parameters)
        )
        cursor = self._connection.cursor()
        if values:
            cursor.execute(sql, values)
        else:
            cursor.execute(sql)
        return PostgresCursor(cursor)

    def executemany(
        self,
        statement: str,
        parameters: Iterable[Iterable[Any]],
    ) -> PostgresCursor:
        sql, replacement_parameters = translate_sql(statement)
        if replacement_parameters is not None:
            raise ValueError("translated statement cannot be used with executemany")
        cursor = self._connection.cursor()
        cursor.executemany(sql, [tuple(row) for row in parameters])
        return PostgresCursor(cursor)

    def executescript(self, _script: str) -> None:
        # PostgreSQL runtime DDL is intentionally disabled. The versioned Neon
        # migration owns schema creation; store initializers only verify/use it.
        return None

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        self._connection.close()


class PostgresRepository(SQLiteRepository):
    """Postgres implementation reusing JobSift's repository domain semantics."""

    def __init__(self, database_url: str, *, initialized_only: bool = False) -> None:
        self.initialized_only = initialized_only
        value = database_url.strip()
        if not value:
            raise ValueError("Postgres database URL must not be blank")
        if not value.startswith(("postgresql://", "postgres://")):
            raise ValueError("Postgres database URL must use postgresql://")
        self.database_url = value
        self.path = "<postgres>"
        self.remote_url = "postgresql://remote"
        self.auth_token = ""
        self._turso_sync = None
        self._turso_error = ()

        with self.connect() as connection:
            row = connection.execute(
                "SELECT schema_version FROM jobsift_schema_metadata "
                "WHERE singleton=TRUE"
            ).fetchone()
            if row is None or row["schema_version"] != POSTGRES_SCHEMA_VERSION:
                raise RuntimeError(
                    "Neon schema is not initialized at the expected JobSift version"
                )
            trigger_count = connection.execute(
                "SELECT COUNT(*) AS count "
                "FROM pg_trigger t "
                "JOIN pg_class c ON c.oid=t.tgrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "JOIN (VALUES "
                "('outcome_events_no_update','operator_outcome_events'),"
                "('outcome_events_no_delete','operator_outcome_events'),"
                "('outcome_events_no_truncate','operator_outcome_events'),"
                "('outcome_imports_no_update','operator_outcome_imports'),"
                "('outcome_imports_no_delete','operator_outcome_imports'),"
                "('outcome_imports_no_truncate','operator_outcome_imports')"
                ") AS expected(trigger_name,table_name) "
                "ON expected.trigger_name=t.tgname AND expected.table_name=c.relname "
                "WHERE NOT t.tgisinternal AND n.nspname='public' "
                "AND t.tgenabled IN ('O','A')"
            ).fetchone()
            if trigger_count is None or int(trigger_count["count"]) != 6:
                raise RuntimeError(
                    "Neon operator-state immutability triggers are not installed"
                )

            if not initialized_only:
                self._repair_legacy_delivery_groups_if_needed(connection)

    def _repair_legacy_delivery_groups_if_needed(
        self,
        connection: PostgresConnection,
    ) -> None:
        """Repair migration-era delivery-group gaps without locking clean startups."""

        missing_group = connection.execute(
            "SELECT 1 FROM jobs j LEFT JOIN posting_delivery_groups g "
            "ON g.job_id=j.id WHERE g.job_id IS NULL LIMIT 1"
        ).fetchone()
        missing_delivery = connection.execute(
            "SELECT 1 FROM exports e "
            "JOIN posting_delivery_groups g ON g.job_id=e.job_id "
            "LEFT JOIN group_deliveries d ON d.group_id=g.group_id "
            "AND d.client_id=e.client_id AND d.destination=e.destination "
            "WHERE d.group_id IS NULL LIMIT 1"
        ).fetchone()
        if missing_group is None and missing_delivery is None:
            return

        # Legacy repair is rare but touches shared delivery-group state. Keep
        # the existing global writer serialization only when repair is needed,
        # then re-read under the lock so concurrent normal writers stay safe.
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            "SELECT j.payload_json FROM jobs j LEFT JOIN posting_delivery_groups g "
            "ON g.job_id=j.id WHERE g.job_id IS NULL ORDER BY j.id"
        ).fetchall()
        for row in rows:
            self._assign_group(connection, Job.model_validate_json(row[0]))
        connection.execute(
            "INSERT OR IGNORE INTO group_deliveries "
            "SELECT g.group_id,e.client_id,e.destination,e.job_id,e.exported_at "
            "FROM exports e JOIN posting_delivery_groups g ON g.job_id=e.job_id "
            "ORDER BY e.exported_at,e.job_id"
        )

    def _existing_jobs_in_connection(
        self,
        connection: PostgresConnection,
        jobs: list[Job],
    ) -> dict[tuple[str, str, str], PostgresRow]:
        """Fetch existing provider identities in bounded set-oriented reads."""
        identities = list(
            dict.fromkeys(
                (job.source, job.source_board_id, job.source_job_id)
                for job in jobs
            )
        )
        existing: dict[tuple[str, str, str], PostgresRow] = {}
        for chunk in _chunks(identities):
            placeholders = ",".join("(?,?,?)" for _ in chunk)
            rows = connection.execute(
                "SELECT id,source,source_board_id,source_job_id,content_fingerprint,"
                "encode(sha256(convert_to(payload_json,'UTF8')),'hex') AS payload_sha256 "
                + (",CASE WHEN source IN ('workable','ashby') THEN payload_json::jsonb->'raw_metadata'->>'employer_publication_required' "
                   "ELSE NULL END AS proof_required " if any(identity[0] in {"workable", "ashby"} for identity in chunk) else "")
                + (",CASE WHEN source='greenhouse' THEN payload_json::jsonb->'raw_metadata'->>'greenhouse_parent_pair_sha256' END AS greenhouse_pair, "
                   "CASE WHEN source='greenhouse' THEN payload_json::jsonb->'raw_metadata'->>'greenhouse_parent_pair_conflict' END AS greenhouse_conflict " if any(identity[0] == "greenhouse" for identity in chunk) else "")
                + (",CASE WHEN source IN ('lever','smartrecruiters') THEN payload_json::jsonb->'raw_metadata'->'scoped_compact_core_v1' IS NOT NULL ELSE false END AS compact_required,"
                   "CASE WHEN source IN ('lever','smartrecruiters') THEN payload_json::jsonb->'raw_metadata'->'scoped_compact_core_v1'->>'dedupe_sha256' END AS compact_key "
                   if any(identity[0] in {"lever", "smartrecruiters"} for identity in chunk) else "")
                + "FROM jobs WHERE (source,source_board_id,source_job_id) IN "
                f"({placeholders})",
                [value for identity in chunk for value in identity],
            ).fetchall()
            for row in rows:
                existing[
                    (row["source"], row["source_board_id"], row["source_job_id"])
                ] = row
        return existing

    def _merge_delivery_groups_bulk_in_connection(
        self,
        connection: PostgresConnection,
        merge_map: dict[str, str],
    ) -> None:
        """Merge persisted delivery groups in bounded set-oriented statements.

        The legacy resolver processes losing groups in sorted order. When two
        losing groups carry delivery history for the same client/destination,
        the lexicographically first losing group wins unless the canonical
        target already has history. Process sorted chunks in order and use
        DISTINCT ON inside each chunk to preserve that precedence.
        """
        ordered = sorted(merge_map.items())
        if not getattr(connection, "is_postgres", False):
            # The cross-backend semantic regressions intentionally run the
            # Postgres grouping algorithm against SQLite. Keep that harness
            # portable while production Postgres uses the bounded set path.
            for old_group, new_group in ordered:
                connection.execute(
                    "INSERT OR IGNORE INTO group_deliveries "
                    "SELECT ?,client_id,destination,job_id,exported_at "
                    "FROM group_deliveries WHERE group_id=?",
                    (new_group, old_group),
                )
                connection.execute(
                    "DELETE FROM group_deliveries WHERE group_id=?",
                    (old_group,),
                )
                connection.execute(
                    "UPDATE posting_delivery_groups SET group_id=? WHERE group_id=?",
                    (new_group, old_group),
                )
                connection.execute(
                    "DELETE FROM delivery_groups WHERE id=?",
                    (old_group,),
                )
            return

        for chunk in _chunks(ordered):
            values_sql = ",".join("(?,?)" for _ in chunk)
            mapping_parameters = [
                value
                for old_group, new_group in chunk
                for value in (old_group, new_group)
            ]
            connection.execute(
                "WITH mapping(old_group,new_group) AS (VALUES "
                f"{values_sql}) "
                "INSERT INTO group_deliveries "
                "(group_id,client_id,destination,job_id,exported_at) "
                "SELECT new_group,client_id,destination,job_id,exported_at "
                "FROM ("
                "SELECT DISTINCT ON (m.new_group,d.client_id,d.destination) "
                "m.new_group,d.client_id,d.destination,d.job_id,d.exported_at,"
                "m.old_group "
                "FROM mapping m JOIN group_deliveries d "
                "ON d.group_id=m.old_group "
                "ORDER BY m.new_group,d.client_id,d.destination,m.old_group"
                ") winners "
                "ON CONFLICT DO NOTHING",
                mapping_parameters,
            )
            old_groups = [old_group for old_group, _new_group in chunk]
            old_placeholders = ",".join("?" for _ in old_groups)
            connection.execute(
                f"DELETE FROM group_deliveries WHERE group_id IN ({old_placeholders})",
                old_groups,
            )
            connection.execute(
                "UPDATE posting_delivery_groups AS p SET group_id=m.new_group "
                "FROM (VALUES "
                f"{values_sql}) AS m(old_group,new_group) "
                "WHERE p.group_id=m.old_group",
                mapping_parameters,
            )
            connection.execute(
                f"DELETE FROM delivery_groups WHERE id IN ({old_placeholders})",
                old_groups,
            )

    def _assign_groups_bulk_in_connection(
        self,
        connection: PostgresConnection,
        jobs: list[Job],
    ) -> None:
        """Assign delivery groups with legacy ordering and bounded DB round trips.

        The row-at-a-time resolver intentionally makes delivery-key visibility
        change as each posting is processed. Preserve that exact behavior in
        memory: a changed posting's old keys disappear before the next posting
        is resolved, while group merges remain sticky forever.
        """
        if not jobs:
            return

        ordered_jobs = list(jobs)
        job_ids = sorted({job.id for job in ordered_jobs})
        incoming_keys = [
            (job, sorted(delivery_keys(job)))
            for job in ordered_jobs
        ]

        existing_job_groups: dict[str, str] = {}
        old_keys_by_job: dict[str, set[tuple[str, str]]] = {
            job_id: set() for job_id in job_ids
        }
        for chunk in _chunks(job_ids):
            placeholders = ",".join("?" for _ in chunk)
            group_rows = connection.execute(
                "SELECT job_id,group_id FROM posting_delivery_groups "
                f"WHERE job_id IN ({placeholders})",
                chunk,
            ).fetchall()
            existing_job_groups.update(
                {row["job_id"]: row["group_id"] for row in group_rows}
            )

        relevant_keys = sorted(
            {
                key
                for _job, keys in incoming_keys
                for key in keys
            }
        )
        holders_by_key: dict[
            tuple[str, str], dict[str, str]
        ] = {key: {} for key in relevant_keys}
        for chunk in _chunks(relevant_keys):
            placeholders = ",".join("(?,?)" for _ in chunk)
            rows = connection.execute(
                "SELECT k.kind,k.value,k.job_id,g.group_id "
                "FROM delivery_keys k JOIN posting_delivery_groups g "
                "ON g.job_id=k.job_id "
                f"WHERE (k.kind,k.value) IN ({placeholders})",
                [value for key in chunk for value in key],
            ).fetchall()
            for row in rows:
                key = (row["kind"], row["value"])
                holder = row["job_id"]
                holders_by_key.setdefault(key, {})[holder] = row["group_id"]
                # Only incoming relevant keys can affect the sequential
                # resolver. Recover their old memberships from this same
                # holder read; unrelated old keys cannot appear in it and
                # are still deleted by job ID after the merge.
                if holder in old_keys_by_job:
                    old_keys_by_job[holder].add(key)

        parent: dict[str, str] = {}

        def find(value: str) -> str:
            parent.setdefault(value, value)
            while parent[value] != value:
                parent[value] = parent[parent[value]]
                value = parent[value]
            return value

        def union(left: str, right: str) -> str:
            left_root, right_root = find(left), find(right)
            if left_root == right_root:
                return left_root
            winner, loser = sorted((left_root, right_root))
            parent[loser] = winner
            return winner

        database_groups: set[str] = set(existing_job_groups.values())
        for holders in holders_by_key.values():
            database_groups.update(holders.values())
        for group_id in database_groups:
            find(group_id)

        assigned_group_by_job: dict[str, str] = {}
        current_keys_by_job = {
            job_id: set(keys)
            for job_id, keys in old_keys_by_job.items()
        }
        final_keys_by_job: dict[str, list[tuple[str, str]]] = {}
        for job, new_keys in incoming_keys:
            own_group = str(
                uuid5(
                    NAMESPACE_URL,
                    json.dumps([job.source, job.source_board_id, job.source_job_id]),
                )
            )
            visible_groups = {find(own_group)}
            existing_group = existing_job_groups.get(job.id)
            if existing_group is not None:
                visible_groups.add(find(existing_group))
            previous_assignment = assigned_group_by_job.get(job.id)
            if previous_assignment is not None:
                visible_groups.add(find(previous_assignment))
            for key in new_keys:
                visible_groups.update(
                    find(group_id)
                    for group_id in holders_by_key.get(key, {}).values()
                )

            group_id = min(visible_groups)
            for other in sorted(visible_groups):
                group_id = union(group_id, other)
            assigned_group_by_job[job.id] = find(group_id)
            existing_job_groups[job.id] = assigned_group_by_job[job.id]

            # Mirror sequential _assign_group exactly, including repeated
            # provider identities in the same batch: each occurrence sees the
            # key state left by the previous occurrence of that same posting.
            for key in current_keys_by_job[job.id]:
                holders = holders_by_key.get(key)
                if holders is not None:
                    holders.pop(job.id, None)
            for key in new_keys:
                holders_by_key.setdefault(key, {})[job.id] = assigned_group_by_job[
                    job.id
                ]
            current_keys_by_job[job.id] = set(new_keys)
            final_keys_by_job[job.id] = new_keys

        final_job_groups = {
            job_id: find(group_id)
            for job_id, group_id in assigned_group_by_job.items()
        }
        canonical_groups = sorted(set(final_job_groups.values()))
        if canonical_groups:
            connection.executemany(
                "INSERT INTO delivery_groups (id) VALUES (?) ON CONFLICT DO NOTHING",
                [(group_id,) for group_id in canonical_groups],
            )

        merge_map = {
            group_id: find(group_id)
            for group_id in database_groups
            if find(group_id) != group_id
        }
        self._merge_delivery_groups_bulk_in_connection(
            connection,
            merge_map,
        )

        connection.executemany(
            "INSERT INTO posting_delivery_groups (job_id,group_id) VALUES (?,?) "
            "ON CONFLICT(job_id) DO UPDATE SET group_id=excluded.group_id",
            [(job_id, final_job_groups[job_id]) for job_id in job_ids],
        )
        for chunk in _chunks(job_ids):
            placeholders = ",".join("?" for _ in chunk)
            connection.execute(
                f"DELETE FROM delivery_keys WHERE job_id IN ({placeholders})",
                chunk,
            )
        key_rows = [
            (job_id, kind, value)
            for job_id in job_ids
            for kind, value in final_keys_by_job.get(job_id, ())
        ]
        if key_rows:
            connection.executemany(
                "INSERT INTO delivery_keys (job_id,kind,value) VALUES (?,?,?) "
                "ON CONFLICT DO NOTHING",
                key_rows,
            )

    def _upsert_jobs_in_connection(
        self,
        connection: PostgresConnection,
        jobs: Iterable[Job],
        now: str,
    ) -> dict[str, JobLifecycle]:
        """Set-oriented Postgres upsert sized for 20k-posting fan-in payloads."""
        values = list(jobs)
        if not values:
            return {}

        from job_scout.compact_core_proof import (
            SOURCES,
            carried_compact_hold,
            compact_dedupe_key,
            requires_compact_proof,
        )
        from job_scout.greenhouse_pair import CONFLICT, PAIR, preserve_pair

        known = self._existing_jobs_in_connection(connection, values)
        states: dict[str, JobLifecycle] = {}
        rows = []
        seen_updates = []
        occurrences = Counter((job.source, job.source_board_id, job.source_job_id) for job in values)
        for job in values:
            identity = (job.source, job.source_board_id, job.source_job_id)
            previous = known.get(identity)
            if job.source in SOURCES and previous is not None and (
                "compact_required" in set(previous.keys()) and previous["compact_required"] in (True, 1, "true")
            ):
                carried_compact_hold(job, previous_key=previous["compact_key"], same_content=previous["content_fingerprint"] == job.content_fingerprint)
            if job.source in {"workable", "ashby"} and previous is not None and (
                "proof_required" in set(previous.keys()) and previous["proof_required"] in ("true", True, 1)
            ):
                job.raw_metadata = {**job.raw_metadata, "employer_publication_required": True}
            if job.source == "greenhouse" and previous is not None:
                preserve_pair(job, previous["greenhouse_pair"], previous["greenhouse_conflict"])
            if previous is None:
                state = JobLifecycle.NEW
                known[identity] = {
                    "id": job.id,
                    "content_fingerprint": job.content_fingerprint,
                    "proof_required": job.source in {"workable", "ashby"} and job.raw_metadata.get("employer_publication_required") is True,
                    "compact_required": requires_compact_proof(job),
                    "compact_key": compact_dedupe_key(job),
                    "greenhouse_pair": job.raw_metadata.get(PAIR),
                    "greenhouse_conflict": job.raw_metadata.get(CONFLICT),
                }
            else:
                job.id = previous["id"]
                state = (
                    JobLifecycle.CHANGED
                    if previous["content_fingerprint"] != job.content_fingerprint
                    else JobLifecycle.SEEN
                )
                known[identity] = {
                    "id": job.id,
                    "content_fingerprint": job.content_fingerprint,
                    "proof_required": job.source in {"workable", "ashby"} and job.raw_metadata.get("employer_publication_required") is True,
                    "compact_required": requires_compact_proof(job),
                    "compact_key": compact_dedupe_key(job),
                    "greenhouse_pair": job.raw_metadata.get(PAIR),
                    "greenhouse_conflict": job.raw_metadata.get(CONFLICT),
                }
            states[job.id] = state
            payload = json.dumps(
                {
                    key: value
                    for key, value in json.loads(job.model_dump_json()).items()
                    if key not in {"discovered_at", "last_seen_at"}
                },
                separators=(",", ":"),
                sort_keys=True,
            )
            # Compare the exact persisted payload, not just the title/description
            # fingerprint. Edits, date corrections, changed remote evidence, and
            # republished postings must still take the full write path. A repeated
            # identity within one batch keeps its original sequential write order.
            if (
                previous is not None
                and state is JobLifecycle.SEEN
                and occurrences[identity] == 1
                and "payload_sha256" in set(previous.keys())
                and previous["payload_sha256"] == hashlib.sha256(payload.encode("utf-8")).hexdigest()
            ):
                seen_updates.append((str(job.canonical_url), job.last_seen_at.isoformat(), now, state.value, job.id))
                continue
            rows.append(
                (
                    job.id,
                    job.source,
                    job.source_job_id,
                    job.source_board_id,
                    str(job.canonical_url),
                    job.content_fingerprint,
                    job.discovered_at.isoformat(),
                    job.last_seen_at.isoformat(),
                    now,
                    state.value,
                    payload,
                )
            )

        if seen_updates:
            connection.executemany(
                "UPDATE jobs SET canonical_url=?,last_seen_at=?,last_verified_at=?,lifecycle=? WHERE id=?",
                seen_updates,
            )
        if rows:
            connection.executemany(
                "INSERT INTO jobs "
                "(id,source,source_job_id,source_board_id,canonical_url,"
                "content_fingerprint,first_seen_at,last_seen_at,last_verified_at,"
                "lifecycle,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(source,source_board_id,source_job_id) DO UPDATE SET "
                "canonical_url=excluded.canonical_url,"
                "content_fingerprint=excluded.content_fingerprint,"
                "last_seen_at=excluded.last_seen_at,"
                "last_verified_at=excluded.last_verified_at,"
                "lifecycle=excluded.lifecycle,"
                "payload_json=CASE "
                "WHEN (jobs.payload_json::jsonb - 'discovered_at' - 'last_seen_at') "
                "IS DISTINCT FROM excluded.payload_json::jsonb "
                "THEN excluded.payload_json "
                "WHEN jsonb_exists_any(jobs.payload_json::jsonb, "
                "ARRAY['discovered_at','last_seen_at']) "
                "THEN (jobs.payload_json::jsonb - 'discovered_at' - 'last_seen_at')::text "
                "ELSE jobs.payload_json END",
                rows,
            )

        job_ids = sorted({job.id for job in values})
        for chunk in _chunks(job_ids):
            placeholders = ",".join("?" for _ in chunk)
            connection.execute(
                f"DELETE FROM job_retention_evidence WHERE job_id IN ({placeholders})",
                chunk,
            )

        self._assign_groups_bulk_in_connection(connection, values)
        return states

    def prune_stale_inventory(
        self,
        *,
        retention_hours: int = 72,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Prune stale payloads with set-based PostgreSQL statements.

        SQLite keeps the compatibility implementation in its repository. On
        PostgreSQL, avoid issuing several queries per stale job: classify the
        complete retention cohort once, then update/delete it in bounded SQL
        statements while preserving unresolved batches and delivery identity.
        """
        if retention_hours < 1:
            raise ValueError("retention_hours must be at least 1")

        current = self._aware(now or datetime.now(UTC))
        cutoff = datetime.fromtimestamp(
            current.timestamp() - retention_hours * 3600,
            tz=UTC,
        )
        counts = {
            "deleted_jobs": 0,
            "compacted_jobs": 0,
            "deleted_delivered_candidates": 0,
            "skipped_unresolved": 0,
        }

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("SET LOCAL TIME ZONE 'UTC'")

            counts["deleted_delivered_candidates"] = connection.execute(
                "DELETE FROM daily_batch_candidates WHERE batch_id IN ("
                "SELECT batch_id FROM daily_batches "
                "WHERE status='delivered' AND assembled_at<?"
                ")",
                (cutoff.isoformat(),),
            ).rowcount

            connection.execute(
                """
                CREATE TEMP TABLE jobsift_prune_candidates ON COMMIT DROP AS
                SELECT
                    j.id,
                    j.canonical_url,
                    j.first_seen_at,
                    j.last_seen_at,
                    j.payload_json,
                    NULLIF(e.posted_at,'') AS retention_posted_at,
                    CASE WHEN NULLIF(j.payload_json::jsonb->>'posted_at','')
                        ~ '(Z|[+-][0-9][0-9]:[0-9][0-9])$'
                        THEN (j.payload_json::jsonb->>'posted_at')::timestamptz
                        ELSE NULL END AS review_posted_at,
                    j.payload_json::jsonb->'raw_metadata'->>'date_precision' AS date_precision,
                    COALESCE(j.source='ashby' AND
                        j.payload_json::jsonb->'raw_metadata'->>'employer_publication_required'='true',
                        FALSE) AS ashby_proof_required,
                    COALESCE(j.source='greenhouse' AND (
                        j.payload_json::jsonb->'raw_metadata'->>'greenhouse_parent_pair_conflict'='true' OR
                        (j.payload_json::jsonb->'raw_metadata'->>'greenhouse_parent_pair_sha256' IS NOT NULL AND EXISTS (
                        SELECT 1 FROM posting_delivery_groups g WHERE g.job_id=j.id AND (
                            EXISTS (SELECT 1 FROM group_deliveries d WHERE d.group_id=g.group_id) OR
                            EXISTS (SELECT 1 FROM daily_batch_items i JOIN daily_batches b ON b.batch_id=i.batch_id
                                    WHERE i.delivery_group_id=g.group_id AND b.export_after_sha256 IS NOT NULL)
                        )))), FALSE) AS greenhouse_pair_exposure,
                    EXISTS (
                        SELECT 1
                        FROM daily_batches b
                        LEFT JOIN daily_batch_candidates c ON c.batch_id=b.batch_id
                        LEFT JOIN daily_batch_items i ON i.batch_id=b.batch_id
                        WHERE b.status!='delivered'
                          AND (c.job_id=j.id OR i.representative_job_id=j.id)
                    ) AS unresolved,
                    EXISTS (
                        SELECT 1
                        FROM daily_batch_items i
                        JOIN daily_batches b ON b.batch_id=i.batch_id
                        WHERE i.representative_job_id=j.id
                    ) AS selected_batch,
                    EXISTS (
                        SELECT 1
                        FROM daily_batch_candidates c
                        JOIN daily_batches b ON b.batch_id=c.batch_id
                        WHERE c.job_id=j.id
                    ) AS candidate_batch,
                    EXISTS (
                        SELECT 1 FROM group_deliveries d WHERE d.job_id=j.id
                    ) AS delivered,
                    EXISTS (
                        SELECT 1 FROM exports e WHERE e.job_id=j.id
                    ) AS exported
                FROM jobs j
                LEFT JOIN job_retention_evidence e ON e.job_id=j.id
                WHERE j.lifecycle!='closed'
                  AND COALESCE(
                      NULLIF(e.posted_at,'')::timestamptz,
                      NULLIF(j.payload_json::jsonb->>'posted_at','')::timestamptz,
                      j.first_seen_at::timestamptz
                  ) < ?
                """,
                (cutoff.isoformat(),),
            )

            summary = connection.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE unresolved) AS skipped_unresolved,
                    COUNT(*) FILTER (
                        WHERE NOT unresolved
                          AND (selected_batch OR candidate_batch OR delivered OR exported OR ashby_proof_required OR greenhouse_pair_exposure)
                    ) AS compacted_jobs,
                    COUNT(*) FILTER (
                        WHERE NOT unresolved
                          AND NOT (selected_batch OR candidate_batch OR delivered OR exported OR ashby_proof_required OR greenhouse_pair_exposure)
                    ) AS deleted_jobs
                FROM jobsift_prune_candidates
                """
            ).fetchone()
            if summary is not None:
                counts["skipped_unresolved"] = int(summary["skipped_unresolved"])
                counts["compacted_jobs"] = int(summary["compacted_jobs"])
                counts["deleted_jobs"] = int(summary["deleted_jobs"])

            # Keep the first descriptive snapshot; only promote the delivered bit.
            # Additional Review-only retention is restricted to a dated stale
            # deletion with a paired confirmed match, not every seen or rejected row.
            review_provider_params = ",".join("?" for _ in REVIEW_PROVIDERS)
            connection.execute(
                f"""
                INSERT INTO job_identity_ledger (
                    source,source_board_id,source_job_id,canonical_url,employer_id,
                    company,first_seen_at,last_seen_at,pruned_at,was_delivered
                )
                SELECT
                    payload_json::jsonb->>'source',
                    payload_json::jsonb->>'source_board_id',
                    payload_json::jsonb->>'source_job_id',
                    canonical_url,
                    payload_json::jsonb->>'employer_id',
                    payload_json::jsonb->>'company',
                    first_seen_at,
                    last_seen_at,
                    ?,
                    CASE WHEN delivered OR exported THEN 1 ELSE 0 END
                FROM jobsift_prune_candidates
                WHERE NOT unresolved
                  AND (
                    payload_json::jsonb->>'source' IN (?,?)
                    OR (
                        NOT (selected_batch OR candidate_batch OR delivered OR exported)
                        AND payload_json::jsonb->>'source' IN ({review_provider_params})
                        AND review_posted_at IS NOT NULL
                        AND (retention_posted_at IS NULL OR CASE
                            WHEN retention_posted_at ~ '(Z|[+-][0-9][0-9]:[0-9][0-9])$'
                            THEN retention_posted_at::timestamptz = review_posted_at
                            ELSE FALSE END)
                        AND CASE
                            WHEN date_precision='utc_day'
                                THEN review_posted_at::time='00:00:00'
                                     AND review_posted_at + INTERVAL '24 hours' <= ?
                            WHEN date_precision='instant' THEN review_posted_at < ?
                            WHEN payload_json::jsonb->>'source'='workable' THEN FALSE
                            WHEN date_precision IN ('day','date_only','civil_day')
                              OR (date_precision IS NULL AND review_posted_at::time='00:00:00')
                                THEN review_posted_at::time='00:00:00'
                                     AND review_posted_at + INTERVAL '36 hours' <= ?
                            ELSE date_precision IS NULL AND review_posted_at < ?
                        END
                        AND (
                            EXISTS (
                                SELECT 1 FROM job_matches m
                                WHERE m.job_id=jobsift_prune_candidates.id AND m.client_id IN (?,?)
                                AND m.decision IN ('strong_match','possible_match')
                            ) OR EXISTS (
                                SELECT 1 FROM scoped_job_matches m
                                WHERE m.job_id=jobsift_prune_candidates.id AND m.client_id IN (?,?)
                                AND m.decision IN ('strong_match','possible_match')
                            )
                        )
                    )
                  )
                ON CONFLICT (source,source_board_id,source_job_id) DO UPDATE SET
                    was_delivered=GREATEST(
                        job_identity_ledger.was_delivered,
                        excluded.was_delivered
                    )
                WHERE job_identity_ledger.was_delivered < excluded.was_delivered
                """,
                (
                    current.isoformat(), *sorted(INCREMENTAL_SOURCES), *sorted(REVIEW_PROVIDERS),
                    *((current - timedelta(hours=72)).isoformat(),) * 4,
                    *sorted(REVIEW_CLIENTS), *sorted(REVIEW_CLIENTS),
                ),
            )

            connection.execute(
                "DELETE FROM job_matches WHERE job_id IN ("
                "SELECT id FROM jobsift_prune_candidates WHERE NOT unresolved)"
            )
            connection.execute(
                "DELETE FROM scoped_job_matches WHERE job_id IN ("
                "SELECT id FROM jobsift_prune_candidates WHERE NOT unresolved)"
            )

            connection.execute(
                """
                UPDATE jobs
                SET payload_json=(
                    payload_json::jsonb || jsonb_build_object(
                        'description_text',NULL,
                        'description_html',NULL,
                        'raw_metadata',CASE WHEN source IN ('workable','ashby') AND
                            payload_json::jsonb->'raw_metadata'->>'employer_publication_required'='true'
                            THEN '{"employer_publication_required":true}'::jsonb
                            WHEN source IN ('lever','smartrecruiters') AND payload_json::jsonb->'raw_metadata'->'scoped_compact_core_v1' IS NOT NULL
                            THEN jsonb_build_object('scoped_compact_core_v1',jsonb_build_object('scope',NULL,'dedupe_sha256',payload_json::jsonb->'raw_metadata'->'scoped_compact_core_v1'->'dedupe_sha256'))
                            WHEN source='greenhouse' THEN jsonb_strip_nulls(jsonb_build_object(
                                'greenhouse_parent_pair_sha256',payload_json::jsonb->'raw_metadata'->'greenhouse_parent_pair_sha256',
                                'greenhouse_parent_pair_conflict',payload_json::jsonb->'raw_metadata'->'greenhouse_parent_pair_conflict'))
                            ELSE '{}'::jsonb END,
                        'offices','[]'::jsonb
                    )
                )::text,
                    lifecycle=?
                WHERE id IN (
                    SELECT id
                    FROM jobsift_prune_candidates
                    WHERE NOT unresolved
                      AND (selected_batch OR candidate_batch OR delivered OR exported OR ashby_proof_required OR greenhouse_pair_exposure)
                )
                """,
                (JobLifecycle.CLOSED.value,),
            )

            connection.execute(
                """
                CREATE TEMP TABLE jobsift_prune_deleted_groups ON COMMIT DROP AS
                SELECT DISTINCT p.group_id
                FROM posting_delivery_groups p
                JOIN jobsift_prune_candidates t ON t.id=p.job_id
                WHERE NOT t.unresolved
                  AND NOT (
                      t.selected_batch OR t.candidate_batch OR t.delivered OR t.exported OR t.ashby_proof_required OR t.greenhouse_pair_exposure
                  )
                """
            )
            connection.execute(
                "DELETE FROM delivery_keys WHERE job_id IN ("
                "SELECT id FROM jobsift_prune_candidates "
                "WHERE NOT unresolved AND NOT "
                "(selected_batch OR candidate_batch OR delivered OR exported OR ashby_proof_required OR greenhouse_pair_exposure))"
            )
            connection.execute(
                "DELETE FROM posting_delivery_groups WHERE job_id IN ("
                "SELECT id FROM jobsift_prune_candidates "
                "WHERE NOT unresolved AND NOT "
                "(selected_batch OR candidate_batch OR delivered OR exported OR ashby_proof_required OR greenhouse_pair_exposure))"
            )
            connection.execute(
                "DELETE FROM jobs WHERE id IN ("
                "SELECT id FROM jobsift_prune_candidates "
                "WHERE NOT unresolved AND NOT "
                "(selected_batch OR candidate_batch OR delivered OR exported OR ashby_proof_required OR greenhouse_pair_exposure))"
            )
            connection.execute(
                """
                DELETE FROM delivery_groups g
                WHERE g.id IN (SELECT group_id FROM jobsift_prune_deleted_groups)
                  AND NOT EXISTS (
                      SELECT 1 FROM posting_delivery_groups p WHERE p.group_id=g.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM group_deliveries d WHERE d.group_id=g.id
                  )
                """
            )
            connection.execute(
                "DELETE FROM job_retention_evidence WHERE job_id IN ("
                "SELECT id FROM jobsift_prune_candidates WHERE NOT unresolved)"
            )

        return counts

    @contextmanager
    def connect(self) -> Iterator[PostgresConnection]:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as error:
            raise RuntimeError(
                "install job-scout[postgres] for Neon/Postgres persistence"
            ) from error

        raw = None
        try:
            raw = connect_postgres(
                "repository", self.database_url,
                row_factory=dict_row,
                autocommit=False,
                connect_timeout=5,
            )
            raw.execute("SET LOCAL lock_timeout = '5s'")
            connection = PostgresConnection(raw)
            yield connection
            connection.commit()
        except psycopg.IntegrityError as error:
            if raw is not None:
                raw.rollback()
            raise sqlite3.IntegrityError(str(error)) from error
        except psycopg.Error as error:
            if raw is not None:
                raw.rollback()
            raise sqlite3.DatabaseError(str(error)) from error
        except Exception:
            if raw is not None:
                raw.rollback()
            raise
        finally:
            if raw is not None:
                raw.close()
