"""Opt-in result ceiling for isolated six-item journal rehearsals.

This bounds encoded SQL results only. Never use as a Neon wire guard.
Only the existing JobSift store issues SQL, with a fixed six-item scope.
"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from job_scout.storage.postgres import PostgresRow

KIB = 1024
INITIAL = 512 * KIB
RECOVERY = 192 * KIB
MAX_RESULT = 96 * KIB
MAX_ROWS = 6


class Hold(RuntimeError):
    pass


class Allocation:
    """Consume each slot in full before use. A crash cannot refund an attempt."""

    def __init__(self, directory: Path, *, recovery: bool):
        self.path = directory
        self.recovery = recovery
        if not recovery:
            directory.mkdir(mode=0o700, exist_ok=False)
        else:
            if not (directory / "armed").is_file():
                raise Hold("missing initial reservation")
            for slot in ("reconcile-1", "reconcile-2"):
                try:
                    self._claim(slot)
                    break
                except FileExistsError:
                    continue
            else:
                raise Hold("recovery slots exhausted")
        self.remaining = RECOVERY if recovery else INITIAL
        self.used = 0
        self.closed = False

    def _claim(self, name):
        with (self.path / name).open("xb") as f:
            f.flush()
            os.fsync(f.fileno())
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def arm(self):
        if (self.closed or self.recovery or self.remaining < MAX_RESULT
                or any(self.path.glob("reconcile-*"))):
            raise Hold("insufficient settlement or recovery capacity")
        self._claim("armed")

    def query(self, execute):
        if self.closed or self.remaining < 4:
            raise Hold("budget exhausted")
        cap = min(self.remaining, MAX_RESULT)
        self.remaining -= cap
        self.closed = True
        # Leave this allocation closed on any ambiguous database response.
        value = execute(cap)
        if value is None:
            raise Hold("oversize result or too many rows")
        size = len(value.encode("utf-8"))
        if size > cap:
            raise Hold("invalid result envelope")
        rows = json.loads(value)
        if not isinstance(rows, list) or len(rows) > MAX_ROWS:
            raise Hold("invalid row count")
        self.used += size
        self.remaining += cap - size
        self.closed = False
        return Results(rows)


class Results:
    def __init__(self, rows):
        self.rows = iter(PostgresRow(row) for row in rows)

    def fetchone(self):
        return next(self.rows, None)

    def fetchall(self):
        return list(self.rows)

    def __iter__(self):
        return self.rows


class JournalConnection:
    """Wrap fixed, parameterized journal statements only, never user SQL."""

    def __init__(self, db, allocation):
        self.db = db
        self.budget = allocation
        self.is_postgres = getattr(db, "is_postgres", False)

    def _select(self, sql, params, cap):
        if self.is_postgres:
            # Preserve ordered columns and PostgreSQL text fields without jsonb sorting.
            query = f"""WITH bounded AS MATERIALIZED ({sql} LIMIT 7),
                envelope AS (SELECT count(*) AS n,
                coalesce(json_agg(bounded)::text, '[]') AS body FROM bounded)
                SELECT CASE WHEN n <= 6 AND octet_length(convert_to(body, 'UTF8')) <= {cap}
                            THEN body ELSE NULL END AS packet FROM envelope"""
        else:
            # Metadata only, no data rows. Use the same DB-side byte/row checks.
            cols = self.db.execute(f"SELECT * FROM ({sql}) LIMIT 0", params).description
            names = [c[0] for c in cols]
            if len(set(names)) != len(names):
                raise Hold("ambiguous columns")
            fields = ",".join("'" + n.replace("'", "''") + "',\"" +
                              n.replace('"', '""') + '"' for n in names)
            query = f"""WITH bounded AS MATERIALIZED ({sql} LIMIT 7),
                envelope AS (SELECT count(*) AS n,
                json_group_array(json_object({fields})) AS body FROM bounded)
                SELECT CASE WHEN n <= 6 AND length(CAST(body AS BLOB)) <= {cap}
                            THEN body ELSE NULL END AS packet FROM envelope"""
        return self.db.execute(query, params).fetchone()[0]

    def execute(self, sql, params=()):
        text = sql.strip().rstrip(";")
        if self.budget.closed or ";" in text or re.search(r"\bRETURNING\b", text, re.IGNORECASE):
            raise Hold("unsupported statement")
        if text.upper().startswith("SELECT "):
            return self.budget.query(lambda cap: self._select(text, params, cap))
        if text in ("BEGIN", "BEGIN IMMEDIATE") or re.match(r"^(INSERT|UPDATE|DELETE)\s", text, re.IGNORECASE):
            return self.db.execute(text, params)
        raise Hold("unexpected query type")

    def executemany(self, sql, params):
        for i, values in enumerate(params):
            if i >= MAX_ROWS:
                raise Hold("batch exceeds six")
            self.execute(sql, values)

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()


class JournalCopy:
    initialized_only = True

    def __init__(self, repo, allocation):
        if type(repo).__name__ == "PostgresRepository" or getattr(repo, "remote_url", None):
            raise Hold("remote rehearsal prohibited")
        self.repo = repo
        self.budget = allocation

    @contextmanager
    def connect(self):
        with self.repo.connect() as db:
            if not isinstance(db, sqlite3.Connection):
                raise Hold("local SQLite copy required")
            yield JournalConnection(db, self.budget)


class GuardedCopy:
    """Test gateway only. Require an original-proof batch and disallow all recovery sends."""

    def __init__(self, gateway, budget):
        self.gateway = gateway
        self.budget = budget

    def sheet_metadata(self, book):
        return self.gateway.sheet_metadata(book)

    def read_table_rows(self, book, tab):
        return self.gateway.read_table_rows(book, tab)

    def append_table_rows(self, book, tab, rows):
        if not 1 <= len(rows) <= MAX_ROWS:
            raise Hold("invalid batch")
        self.budget.arm()
        self.gateway.append_table_rows(book, tab, rows)


def finalize_copy(repository, batch, gateway, allocation):
    """Finalize the existing journal on an initialized copy. No automatic retry."""
    from job_scout.export.batch_sheets import GoogleSheetsGateway
    from job_scout.orchestration.daily_batch import finalize_daily_batch

    if (not batch.generation_id or not 1 <= batch.selected_count <= MAX_ROWS
            or not batch.request.original_publication_proofs
            or not batch.request.destination_id or isinstance(gateway, GoogleSheetsGateway)):
        raise Hold("requires a proof-bound client batch and a test gateway")
    return finalize_daily_batch(
        repository=JournalCopy(repository, allocation),
        batch_id=batch.batch_id,
        expected_generation_id=batch.generation_id,
        sheets_gateway=GuardedCopy(gateway, allocation),
        reconcile_only=allocation.recovery,
        confirmed_existing_only=allocation.recovery,
    )
