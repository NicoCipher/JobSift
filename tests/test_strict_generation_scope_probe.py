import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
from uuid import uuid4

import pytest

from job_scout.delivery_destinations import logical_destination
from job_scout.domain.models import SearchBrief
from job_scout.operator_clients import brief_sha256
from validation.strict_generation_scope_v1 import probe

CLIENT, DEST, PLAN = "sample-client", "sample-destination", "sample-plan"
CONFIG_DIGEST = "c" * 64
DEST_URI = logical_destination(DEST)
SCHEMA = (
    ("CREATE TABLE client_delivery_profiles (client_id TEXT, destination_id TEXT, "
    "sourcing_plan_id TEXT, status TEXT)"),
    ("CREATE TABLE client_sheet_destinations (client_id TEXT, destination_id TEXT, "
    "status TEXT, config_sha256 TEXT)"),
    ("CREATE TABLE operator_clients (client_id TEXT, destination_id TEXT, sourcing_plan_id TEXT, "
    "brief_revision INTEGER, brief_sha256 TEXT, search_brief_json TEXT)"),
    ("CREATE TABLE daily_batches (batch_id TEXT, generation_id TEXT, client_id TEXT, "
    "destination TEXT, status TEXT, delivered_at TEXT, export_before_sha256 TEXT, "
    "export_after_sha256 TEXT, error TEXT, assembled_at TEXT, request_json TEXT)"),
)


def brief(*, enabled=True):
    return SearchBrief.model_validate({
        "brief_version": "operator-style-sourcing-brief-v1",
        "client_id": CLIENT,
        "target_roles": ["Backend Engineer"],
        "target_market": {
            "countries": ["United States"], "intent": "must", "unknown_policy": "reject",
        },
        "work_mode": {
            "modes": ["remote"], "intent": "must", "unknown_policy": "reject",
            "reject_recurring_in_person_attendance": enabled,
        },
    })


def managed_binding(value=None):
    return probe.Binding(
        CLIENT, DEST, PLAN, "managed", "operator-r3", brief_sha256(value or brief()),
    )


def file_binding():
    path = "../search_briefs/sample-v4.json"
    raw = brief().model_dump_json().encode()
    data = json.dumps({
        "plan_id": PLAN, "search_brief": path, "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "greenhouse", "company": "Sample", "board": "sample"}],
    }).encode()
    return (
        probe.Binding(CLIENT, DEST, PLAN, "file", "sample-v4", sha256(raw).hexdigest()),
        probe.FileSnapshot(data, path, raw),
    )


def request(binding, **changes):
    return {
        "client_id": CLIENT,
        "destination": DEST_URI,
        "destination_id": DEST,
        "destination_config_sha256": CONFIG_DIGEST,
        "brief_revision_id": binding.revision,
        "brief_sha256": binding.digest,
        "match_scope_id": binding.digest,
        "candidate_job_ids": ["synthetic-private-marker"],
    } | changes


def seed(c, *, value=None):
    c.execute("INSERT INTO client_delivery_profiles VALUES (?, ?, ?, ?)", (CLIENT, DEST, PLAN, "active"))
    c.execute(
        "INSERT INTO client_sheet_destinations VALUES (?, ?, ?, ?)",
        (CLIENT, DEST, "ready", CONFIG_DIGEST),
    )
    if value is not None:
        c.execute(
            "INSERT INTO operator_clients VALUES (?, ?, ?, ?, ?, ?)",
            (CLIENT, DEST, PLAN, 3, brief_sha256(value), value.model_dump_json()),
        )


def pending(c, binding, *, tag="a", status="prepared", error=None, **changes):
    c.execute(
        "INSERT INTO daily_batches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tag, str(uuid4()), CLIENT, DEST_URI, status, None, None, None, error, tag,
         json.dumps(request(binding, **changes))),
    )


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "fixture.sqlite"
    with closing(sqlite3.connect(path)) as c:
        for ddl in SCHEMA:
            c.execute(ddl)
        seed(c, value=brief())
        c.commit()
    return path


def check(path, binding=None, **kwargs):
    return probe.inspect_sqlite(path, binding or managed_binding(), enabled=True, **kwargs)


def test_sqlite_open_is_default_off_and_missing_does_not_create(tmp_path):
    path = tmp_path / "missing.sqlite"
    assert probe.inspect_sqlite(path, managed_binding()).outcome == "disabled"
    assert probe.inspect_sqlite(path, managed_binding(), enabled="true").outcome == "disabled"
    assert check(path).reason == "read_or_validation_failed"
    assert not path.exists()


def test_managed_none_then_exact_comparable_and_sanitized_report(database):
    assert check(database) == probe.Proof("none", "no_pending_generation", "managed")
    with closing(sqlite3.connect(database)) as c:
        pending(c, managed_binding())
        c.commit()
    before = database.read_bytes()
    result = check(database)
    assert asdict(result) == {
        "outcome": "exact_comparable", "reason": "scope_matches_not_release_permission",
        "authority": "managed",
    }
    assert database.read_bytes() == before


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"brief_revision_id": None}, "frozen_scope_missing"),
        ({"match_scope_id": ""}, "frozen_scope_missing"),
        ({"brief_sha256": "a" * 64}, "frozen_scope_mismatch"),
        ({"brief_revision_id": "operator-r2"}, "frozen_scope_mismatch"),
        ({"match_scope_id": "a" * 64}, "frozen_scope_mismatch"),
        ({"destination_config_sha256": "b" * 64}, "frozen_scope_mismatch"),
    ],
)
def test_frozen_scope_missing_or_mismatch_never_cleans_stale_row(database, changes, reason):
    with closing(sqlite3.connect(database)) as c:
        pending(c, managed_binding(), status="failed",
                error="prepared posting is no longer fresh at delivery: fixture", **changes)
        c.commit()
    before = database.read_bytes()
    assert check(database) == probe.Proof("hold", reason, "managed")
    assert database.read_bytes() == before


def test_managed_unavailable_never_falls_back_and_file_cannot_override_managed(database):
    file, files = file_binding()
    assert check(database, file, files=files).reason == "file_authority_unproved"
    assert check(database, managed_binding(), files=files).reason == "managed_authority_unproved"
    with closing(sqlite3.connect(database)) as c:
        c.execute("DELETE FROM operator_clients")
        c.commit()
    assert check(database).reason == "managed_authority_unproved"
    with closing(sqlite3.connect(database)) as c:
        pending(c, file)
        c.commit()
    assert check(database, file, files=files).authority == "file"
    assert check(database, file, files=files).outcome == "exact_comparable"
    assert check(database, file, files=replace(files, brief_path_as_declared="wrong")).outcome == "hold"


def test_wrong_or_ambiguous_binding_and_managed_content_fail_closed(database):
    assert check(database, replace(managed_binding(), destination_id="other")).reason == (
        "profile_or_destination_unproved"
    )
    with closing(sqlite3.connect(database)) as c:
        c.execute("UPDATE operator_clients SET search_brief_json=?", (brief(enabled=False).model_dump_json(),))
        c.commit()
    assert check(database).reason == "managed_digest_mismatch"
    with closing(sqlite3.connect(database)) as c:
        c.execute(
            "INSERT INTO operator_clients SELECT 'conflicting-client', destination_id, sourcing_plan_id, "
            "brief_revision, brief_sha256, search_brief_json FROM operator_clients"
        )
        c.commit()
    assert check(database).reason == "managed_authority_unproved"


def test_even_accurate_off_brief_and_ambiguous_pending_are_held(database):
    off = brief(enabled=False)
    with closing(sqlite3.connect(database)) as c:
        c.execute("UPDATE operator_clients SET brief_sha256=?, search_brief_json=?",
                  (brief_sha256(off), off.model_dump_json()))
        c.commit()
    assert check(database, managed_binding(off)).reason == "strict_policy_unproved"
    with closing(sqlite3.connect(database)) as c:
        c.execute("UPDATE operator_clients SET brief_sha256=?, search_brief_json=?",
                  (brief_sha256(brief()), brief().model_dump_json()))
        pending(c, managed_binding(), tag="a")
        pending(c, managed_binding(), tag="b")
        c.commit()
    assert check(database).reason == "ambiguous_pending_generation"


def test_sqlite_probe_cannot_write_even_if_an_inner_step_tries(database, monkeypatch):
    before = database.read_bytes()

    def attempt_write(c, *_args, **_kwargs):
        c.execute("DELETE FROM operator_clients")
        pytest.fail("readonly connection let a write through")

    monkeypatch.setattr(probe, "_prove", attempt_write)
    assert check(database).reason == "read_or_validation_failed"
    assert database.read_bytes() == before


@pytest.mark.skipif(not os.getenv("JOBSIFT_TEST_POSTGRES_URL"), reason="requires disposable Postgres")
def test_postgres_probe_uses_read_only_snapshot_and_rolls_back(monkeypatch):
    import psycopg
    from psycopg import sql
    from psycopg.pq import TransactionStatus
    from psycopg.rows import dict_row

    from job_scout.storage.postgres import PostgresConnection

    # Permanent tables only inside an isolated disposable schema; a
    # READ ONLY PostgreSQL transaction can mutate TEMP tables.
    name = sql.Identifier("strict_scope_probe_" + uuid4().hex)
    with psycopg.connect(os.environ["JOBSIFT_TEST_POSTGRES_URL"], row_factory=dict_row) as raw:
        raw.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        raw.execute(sql.SQL("SET search_path TO {}").format(name))
        raw.commit()
        try:
            c = PostgresConnection(raw)
            for ddl in SCHEMA:
                c.execute(ddl)
            seed(c, value=brief())
            pending(c, managed_binding())
            raw.commit()
            assert probe.inspect_postgres(raw, managed_binding(), enabled=True).outcome == "exact_comparable"
            assert raw.info.transaction_status == TransactionStatus.IDLE

            raw.execute("SELECT 1")
            assert probe.inspect_postgres(raw, managed_binding(), enabled=True).reason == (
                "idle_fixture_connection_required"
            )
            assert raw.info.transaction_status == TransactionStatus.INTRANS
            raw.rollback()

            def attempt_write(connection, *_args, **_kwargs):
                flags = connection.execute(
                    "SELECT current_setting('transaction_read_only') AS readonly, "
                    "current_setting('transaction_isolation') AS isolation"
                ).fetchone()
                assert tuple(flags[i] for i in range(2)) == ("on", "repeatable read")
                connection.execute("DELETE FROM operator_clients")
                pytest.fail("readonly connection let a write through")

            monkeypatch.setattr(probe, "_prove", attempt_write)
            assert probe.inspect_postgres(raw, managed_binding(), enabled=True).reason == (
                "read_or_validation_failed"
            )
            assert raw.info.transaction_status == TransactionStatus.IDLE
            assert raw.execute("SELECT COUNT(*) AS count FROM operator_clients").fetchone()["count"] == 1
        finally:
            raw.rollback()
            raw.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))
            raw.commit()
