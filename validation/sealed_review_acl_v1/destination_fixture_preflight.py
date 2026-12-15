"""Fixture-only masked registration/journal observation; not a release gate."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest, digest
from typing import Literal

from job_scout.delivery_destinations import destination_config_sha, logical_destination
from job_scout.domain.daily_batch import BatchConflict
from job_scout.export.batch_sheets import sheet_destination

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_HEX = re.compile(r"[0-9a-f]{64}")
# Limit outputs and physical SQLite work separately. Neither bound is an
# assertion about PostgreSQL cost; this module cannot connect to PostgreSQL.
_QUERY_STEPS = 100_000
_LOOKUP = """
SELECT spreadsheet_id, sheet_id, tab_name, config_sha256, status, header_json, column_mapping_json
FROM main.client_sheet_destinations WHERE client_id=? AND destination_id=?
LIMIT 2
"""
_JOURNAL = """
SELECT 1 FROM main.daily_batches
WHERE client_id=? AND destination=? AND status!='delivered'
  AND (status='prepared' OR export_before_sha256 IS NOT NULL
       OR export_after_sha256 IS NOT NULL
       OR (status='failed' AND delivered_at IS NULL
           AND error LIKE 'prepared posting is no longer fresh at delivery:%'))
LIMIT 1
"""
State = Literal["yes", "no", "unknown"]


@dataclass(frozen=True)
class FixturePin:
    client_id: str
    destination_id: str
    registration_config_sha256: str
    physical_tab_hmac_sha256: str


@dataclass(frozen=True)
class MaskedObservation:
    registration: Literal["matched", "hold"] = "hold"
    current_keys_outstanding: State = "unknown"
    both_current_keys_outstanding: State = "unknown"
    any_outstanding_across_aliases: State = "unknown"
    writer_overlap: State = "unknown"


def physical_fingerprint(key: bytes, *, spreadsheet_id: str, sheet_id: int) -> str:
    """Bind a stable physical grid, not its mutable title."""
    if (
        type(key) is not bytes
        or len(key) != 32
        or type(spreadsheet_id) is not str
        or not _ID.fullmatch(spreadsheet_id)
        or type(sheet_id) is not int
        or not 0 <= sheet_id <= 2**31 - 1
    ):
        raise ValueError("invalid physical tab fingerprint input")
    grid = json.dumps([spreadsheet_id, sheet_id], separators=(",", ":")).encode("ascii")
    return digest(key, b"jobsift-physical-grid-v1:" + grid, sha256).hex()


def probe_fixture(
    connection: sqlite3.Connection, *, pin: FixturePin, fingerprint_key: bytes
) -> MaskedObservation:
    """Only an owned anonymous SQLite fixture; never opens a connection.

    Invoke after seeding and committing fixture data. An empty main filename
    accepts memory databases and anonymous disposable temp databases, not named
    files or attached DBs. Do not share the connection: a completed probe leaves
    query_only enabled.
    A negative report is confined to the two exact same-client destination
    strings as they are now; that does not prove drainage, absence of an append,
    or completeness of currently configured/historical routes.
    """
    if (
        type(connection) is not sqlite3.Connection
        or type(pin) is not FixturePin
        or type(pin.client_id) is not str
        or not _ID.fullmatch(pin.client_id)
        or type(pin.destination_id) is not str
        or not _ID.fullmatch(pin.destination_id)
        or not all(
            type(value) is str and _HEX.fullmatch(value)
            for value in (pin.registration_config_sha256, pin.physical_tab_hmac_sha256)
        )
        or type(fingerprint_key) is not bytes
        or len(fingerprint_key) != 32
    ):
        return MaskedObservation()
    try:
        if connection.in_transaction or tuple(
            tuple(row) for row in connection.execute("PRAGMA database_list")
        ) != ((0, "main", ""),):
            return MaskedObservation()
        connection.execute("PRAGMA query_only=ON")
        steps_left = _QUERY_STEPS

        def progress() -> int:
            nonlocal steps_left
            steps_left -= 100
            return int(steps_left <= 0)

        connection.set_progress_handler(progress, 100)
        try:
            connection.execute("BEGIN")
            rows = connection.execute(_LOOKUP, (pin.client_id, pin.destination_id)).fetchall()
            if len(rows) != 1:
                return MaskedObservation()
            spreadsheet, grid, title, config, status, headers, mapping = rows[0]
            if (
                status != "ready"
                or not isinstance(config, str)
                or not compare_digest(config, pin.registration_config_sha256)
                or not compare_digest(
                    destination_config_sha(
                        client_id=pin.client_id,
                        destination_id=pin.destination_id,
                        spreadsheet_id=spreadsheet,
                        sheet_id=grid,
                        tab_name=title,
                        header=tuple(json.loads(headers)),
                        column_mapping=json.loads(mapping),
                    ),
                    config,
                )
                or not compare_digest(
                    physical_fingerprint(fingerprint_key, spreadsheet_id=spreadsheet, sheet_id=grid),
                    pin.physical_tab_hmac_sha256,
                )
            ):
                return MaskedObservation()
            routes = logical_destination(pin.destination_id), sheet_destination(spreadsheet, title)
            observed = [
                connection.execute(_JOURNAL, (pin.client_id, route)).fetchone() is not None
                for route in routes
            ]
            return MaskedObservation(
                registration="matched",
                current_keys_outstanding="yes" if any(observed) else "no",
                both_current_keys_outstanding="yes" if all(observed) else "no",
                any_outstanding_across_aliases="yes" if any(observed) else "unknown",
            )
        finally:
            connection.set_progress_handler(None, 0)
            connection.rollback()
    except (sqlite3.Error, BatchConflict, ValueError, TypeError):
        return MaskedObservation()
