"""Fixtures for the offline masked destination probe against checked-in schema."""

import json
import re
import sqlite3
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from job_scout.delivery_destinations import destination_config_sha, logical_destination
from job_scout.export.batch_sheets import sheet_destination
from validation.sealed_review_acl_v1.destination_fixture_preflight import (
    FixturePin,
    MaskedObservation,
    physical_fingerprint,
    probe_fixture,
)

_CLIENT = "fixture-cypher"
_DEST = "fixture-links"
_BOOK = "fixture-book"
_TITLE = "Fixture Jobs"
_GRID = 4
_KEY = b"k" * 32
_HEADER = ("Job Link",)
_MAPPING = {"Job Link": "Job Link"}
_LOGICAL = logical_destination(_DEST)
_RAW = sheet_destination(_BOOK, _TITLE)
_CONFIG = destination_config_sha(
    client_id=_CLIENT,
    destination_id=_DEST,
    spreadsheet_id=_BOOK,
    sheet_id=_GRID,
    tab_name=_TITLE,
    header=_HEADER,
    column_mapping=_MAPPING,
)
_PIN = FixturePin(
    _CLIENT, _DEST, _CONFIG,
    physical_fingerprint(_KEY, spreadsheet_id=_BOOK, sheet_id=_GRID),
)


@pytest.fixture
def db():
    schema = (
        Path(__file__).resolve().parents[1] / "job_scout/storage/postgres_schema.sql"
    ).read_text()
    connection = sqlite3.connect(":memory:")
    try:
        # These checked-in PostgreSQL table/index definitions use portable SQL.
        definitions = [
            statement for statement in schema.split(";")
            if re.search(
                r"(CREATE TABLE IF NOT EXISTS|\bON) (daily_batches|client_sheet_destinations)\b",
                statement,
            )
        ]
        assert len(definitions) >= 5
        connection.executescript(";".join(definitions))
        connection.execute(
            "INSERT INTO client_sheet_destinations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                _CLIENT, _DEST, "Fixture", _BOOK, _GRID, _TITLE, json.dumps(_HEADER), "unused",
                json.dumps(_MAPPING), _CONFIG, "ready", "created", "updated",
            ),
        )
        connection.commit()
        yield connection
    finally:
        connection.close()


def journal(db, *, client=_CLIENT, route=_LOGICAL, state="prepared", before=None, after=None):
    db.execute(
        """
        INSERT INTO daily_batches
          (batch_id, client_id, destination, idempotency_key, requested_quota,
           selected_count, shortfall, status, assembled_at, request_json, counts_json,
           dedupe_version, export_before_sha256, export_after_sha256)
        VALUES (hex(randomblob(8)),?,?,hex(randomblob(8)),1,0,1,?,'t','{}','{}','1',?,?)
        """,
        (client, route, state, before, after),
    )
    db.commit()


def test_exact_registration_masks_output_and_other_routes(db):
    journal(db, client="other-fixture", route=_RAW, after="do-not-disclose")
    journal(db, route=sheet_destination(_BOOK, "Historical fixture title"), after="old")
    journal(db, route=_LOGICAL, state="delivered", before="old", after="old")
    statements = []
    db.set_trace_callback(statements.append)
    report = probe_fixture(db, pin=_PIN, fingerprint_key=_KEY)
    assert asdict(report) == {
        "registration": "matched",
        "current_keys_outstanding": "no",
        "both_current_keys_outstanding": "no",
        "any_outstanding_across_aliases": "unknown",
        "writer_overlap": "unknown",
    }
    assert not db.in_transaction
    assert "other-fixture" not in repr(report)
    assert "fixture-book" not in repr(report)
    scans = [sql for sql in statements if "FROM main.daily_batches" in sql]
    assert len(scans) == 2 and all(
        "client_id='fixture-cypher'" in sql and "LIMIT 1" in sql for sql in scans
    )
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM daily_batches")


def test_pending_raw_and_logical_are_not_worker_overlap(db):
    journal(db, route=_LOGICAL, state="prepared")
    journal(db, route=_RAW, state="failed", before="before-only")
    report = probe_fixture(db, pin=_PIN, fingerprint_key=_KEY)
    assert report == MaskedObservation("matched", "yes", "yes", "yes", "unknown")


def test_hold_mismatch_and_missing_evidence(db):
    assert probe_fixture(db, pin=replace(_PIN, destination_id="missing"), fingerprint_key=_KEY) == (
        MaskedObservation()
    )
    assert probe_fixture(db, pin=_PIN, fingerprint_key=b"x" * 32) == MaskedObservation()
    db.execute("PRAGMA query_only=OFF")
    db.execute("UPDATE client_sheet_destinations SET tab_name='renamed'")
    db.commit()
    assert probe_fixture(db, pin=_PIN, fingerprint_key=_KEY) == MaskedObservation()


def test_query_fails_closed_without_journal(db):
    db.execute("DROP TABLE daily_batches")
    db.commit()
    assert probe_fixture(db, pin=_PIN, fingerprint_key=_KEY) == MaskedObservation()


def test_reject_attached_database_and_active_fixture_transaction(db):
    db.execute("BEGIN")
    assert probe_fixture(db, pin=_PIN, fingerprint_key=_KEY) == MaskedObservation()
    assert db.in_transaction
    db.rollback()
    db.execute("ATTACH DATABASE ':memory:' AS another")
    assert probe_fixture(db, pin=_PIN, fingerprint_key=_KEY) == MaskedObservation()

def test_query_budget_exhaustion_is_unknown(db, monkeypatch):
    monkeypatch.setattr(sys.modules[probe_fixture.__module__], "_QUERY_STEPS", 1)
    # The exact selector is indexed but proving absence among many delivered
    # generations may still need more VM work. Timeout is not evidence of absence.
    db.executemany(
        """
        INSERT INTO daily_batches
          (batch_id, client_id, destination, idempotency_key, requested_quota,
           selected_count, shortfall, status, assembled_at, request_json, counts_json,
           dedupe_version)
        VALUES (?, ?, ?, ?, 1, 0, 1, 'delivered', 't', '{}', '{}', '1')
        """,
        ((str(i), _CLIENT, _LOGICAL, str(i)) for i in range(100)),
    )
    db.commit()
    assert probe_fixture(db, pin=_PIN, fingerprint_key=_KEY) == MaskedObservation()

def test_anonymous_temporary_database_is_a_supported_fixture():
    with sqlite3.connect("") as fixture:
        assert tuple(fixture.execute("PRAGMA database_list")) == ((0, "main", ""),)
        # This reaches the bounded probe but has no schema, so it cannot clear.
        assert probe_fixture(fixture, pin=_PIN, fingerprint_key=_KEY) == MaskedObservation()
        assert fixture.execute("PRAGMA query_only").fetchone() == (1,)
