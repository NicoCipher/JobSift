"""Pending snapshot preview projection preserves the signed frozen content."""

import base64
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from test_daily_batch import posting, seed
from test_operator_snapshot import FakeSheet
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout import operator_snapshot
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

__all__ = ["migration_database"]

KEY = b"p" * 32
FIELDS = ("Job Title", "Company Name", "Job Link", "Job Platform")


def _fixture(repository):
    client = "preview-projection-fixture"
    dest = ClientSheetDestinationStore(repository).register_google_sheet(
        client_id=client,
        destination_id="jobs",
        display_name="Fixture",
        spreadsheet="fixture-preview-sheet",
        tab_name="Sheet1",
        column_mapping={
            "Job Title": "JOB TITLE",
            "Company Name": "COMPANY NAME",
            "Job Link": "LINKS",
            "Job Description": "DESCRIPTION",
        },
        gateway=FakeSheet(),
    )
    ClientDeliveryProfileStore(repository).upsert(
        client_id=client,
        destination_id=dest.destination_id,
        sourcing_plan_id="fixture",
        daily_quota=100,
        status="paused",
        delivery_mode="review",
        timezone="Africa/Lagos",
    )
    now = datetime.now(UTC)
    jobs = [
        posting(
            f"synthetic-preview-{i}",
            description_text=(f"Synthetic role {i} diverse long description. " * 256),
            title=f"Backend engineer {i}",
            company=f"Employer {i}",
            employer_id=f"preview-emp-{i}",
            canonical_url=f"https://fixture.invalid/preview/{i}",
            job_url=f"https://fixture.invalid/preview/{i}",
            posted_at=now,
            discovered_at=now,
            last_seen_at=now,
        )
        for i in range(55)
    ]
    seed(repository, jobs, client=client)
    ids = tuple(job.id for job in jobs)
    batch = prepare_daily_batch(
        repository=repository,
        request=DailyBatchRequest(
            client_id=client,
            destination=dest.logical_uri,
            destination_id=dest.destination_id,
            destination_config_sha256=dest.config_sha256,
            idempotency_key="preview-fixture",
            requested_quota=len(ids),
            evidence_scope_id="preview-fixture",
            evaluation_id="preview-fixture",
            candidate_job_ids=ids,
            evidence_sha256=DailyBatchStore(repository).evidence_digest(client, ids),
        ),
    )
    assert batch.selected_count == 55
    with repository.connect() as connection:
        # Synthetic legacy data: these exact values must retain Python's
        # default/coercion behavior rather than change the signed preview.
        rows = connection.execute(
            operator_snapshot._PENDING_PREVIEW_ROWS_SQL, (batch.batch_id, 50)
        ).fetchall()
        patches = [
            lambda row: row.update({"Job Title": None}),
            lambda row: row.update({"Company Name": {"legacy": "value", "ordered": 1}}),
            lambda row: row.pop("Job Platform", None),
            lambda row: row.update({"Job Link": "https://fixture.invalid/" + "x" * 2050}),
            lambda row: row.update({"Job Description": row["Job Description"] + chr(0)}),
            lambda row: row.update(
                {"Job Title": "  " + "é" * 300 + "  ", "Job Platform": "x" * 100}
            ),
        ]
        for saved, change in zip(rows, patches):
            value = json.loads(saved["export_row_json"])
            change(value)
            connection.execute(
                "UPDATE daily_batch_items SET export_row_json=? WHERE batch_id=? AND ordinal=?",
                (json.dumps(value, ensure_ascii=False), batch.batch_id, saved["ordinal"]),
            )
    return batch


def _unseal(snapshot):
    result = dict(snapshot)
    result.pop("observed_at")  # Different read observation, not changed content.
    for profile in result["profiles"]:
        pending = profile["pending_batch"]
        if pending is None:
            continue
        ciphertext = pending.pop("preview_ciphertext")
        version, iv, body, tag = ciphertext.split(".")
        assert version == "v1"

        def decode(value):
            return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

        context = (
            f"jobsift-operator-preview-v1:{profile['profile_id']}:{pending['batch_id']}".encode()
        )
        encrypted = decode(body) + decode(tag)
        with pytest.raises(InvalidTag):
            AESGCM(KEY).decrypt(decode(iv), encrypted, b"wrong-profile-and-batch")
        plaintext = AESGCM(KEY).decrypt(decode(iv), encrypted, context)
        pending["preview_plaintext_bytes"] = plaintext
        pending["preview_plaintext"] = json.loads(plaintext)
    return result


def _reference_projection(raw):
    """Logical projection only, not actual PostgreSQL bytes or transfer."""
    payload = json.loads(raw)
    if (
        not isinstance(payload, dict)
        or "\\u0000" in raw
        or any(type(payload[key]) is not str for key in FIELDS if key in payload)
    ):
        return raw
    return json.dumps({key: payload.get(key, "") for key in FIELDS}, ensure_ascii=False)


def exercise_pending_preview_projection(repository, monkeypatch):
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(KEY).rstrip(b"=").decode())
    batch = _fixture(repository)
    with repository.connect() as connection:
        native = getattr(connection, "is_postgres", False)
        before = connection.execute(
            "SELECT ordinal,export_row_json FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
            (batch.batch_id,),
        ).fetchall()
        original = [(r["ordinal"], r["export_row_json"]) for r in before]
    connect = repository.connect
    bytes_seen = []
    calls_seen = []
    connect_counts = []
    query_before = operator_snapshot._PENDING_PREVIEW_ROWS_SQL
    query_after = operator_snapshot._POSTGRES_PENDING_PREVIEW_ROWS_SQL

    def read(projected):
        connect_counts.append(0)

        class TracedConnection:
            def __init__(self, wrapped):
                self.wrapped = wrapped

            def __getattr__(self, name):
                return getattr(self.wrapped, name)

            def execute(self, sql, *args):
                cursor = self.wrapped.execute(sql, *args)
                if sql not in (query_before, query_after):
                    return cursor
                rows = cursor.fetchall()
                calls_seen.append(sql)
                # On SQLite, model the exact logical projected field shape
                # after the unchanged real read. Native CI executes actual PG
                # SELECT and records returned payload bytes, not modeled ones.
                if projected and not native:
                    rows = [
                        {
                            "ordinal": r["ordinal"],
                            "export_row_json": _reference_projection(r["export_row_json"]),
                        }
                        for r in rows
                    ]
                bytes_seen.append(sum(len(r["export_row_json"].encode("utf-8")) for r in rows))
                return SimpleNamespace(fetchall=lambda: rows)

        @contextmanager
        def traced_connect():
            connect_counts[-1] += 1
            with connect() as c:
                yield TracedConnection(c)

        # Read the original query through the actual snapshot before/after.
        with patch.object(repository, "connect", traced_connect), patch.object(
            operator_snapshot,
            "_POSTGRES_PENDING_PREVIEW_ROWS_SQL",
            query_after if projected else query_before,
        ):
            return _unseal(operator_snapshot.snapshot(repository))

    old = read(False)
    new = read(True)
    assert new == old
    pending = new["profiles"][0]["pending_batch"]
    assert pending["batch_id"] == batch.batch_id and pending["preview_truncated"] is True
    assert pending["selected_count"] == 55 and len(pending["preview_plaintext"]) == 50
    assert pending["preview_plaintext"][0]["title"] == "None"
    assert pending["preview_plaintext"][1]["company"] == "{'legacy': 'value', 'ordered': 1}"
    assert pending["preview_plaintext"][2]["platform"] == ""
    assert pending["preview_plaintext"][3]["link"] is None
    assert pending["preview_plaintext"][5]["title"] == "é" * 240
    assert pending["preview_plaintext"][5]["platform"] == "x" * 80
    assert calls_seen == [query_before, query_after if native else query_before]
    assert connect_counts[0] == connect_counts[1]
    assert bytes_seen[1] < bytes_seen[0] / 5
    print(
        f"Pending preview payloads: {bytes_seen[0]:,} -> {bytes_seen[1]:,} B ({'native PostgreSQL' if native else 'logical projected shape only'})"
    )
    with repository.connect() as connection:
        frozen = connection.execute(
            "SELECT ordinal,export_row_json FROM daily_batch_items WHERE batch_id=? ORDER BY ordinal",
            (batch.batch_id,),
        ).fetchall()
        assert [(r["ordinal"], r["export_row_json"]) for r in frozen] == original
        if native:
            projected = connection.execute(query_after, (batch.batch_id, 50)).fetchall()
            # Explicit null, non-string object and NUL-in-unused-description
            # are exact full-row fallbacks, while missing key is safely empty.
            for i in (0, 1, 4):
                assert projected[i]["export_row_json"] == original[i][1]
            assert json.loads(projected[2]["export_row_json"])["Job Platform"] == ""
            # Invalid JSON also remains exactly as before and snapshot still fails closed.
            connection.execute(
                "UPDATE daily_batch_items SET export_row_json=? WHERE batch_id=? AND ordinal=?",
                ("{", batch.batch_id, original[0][0]),
            )
    if native:
        with pytest.raises(json.JSONDecodeError):
            operator_snapshot.snapshot(repository)
        with (
            patch.object(operator_snapshot, "_POSTGRES_PENDING_PREVIEW_ROWS_SQL", query_before),
            pytest.raises(json.JSONDecodeError),
        ):
            operator_snapshot.snapshot(repository)


def test_pending_preview_projection_preserves_local_signed_response(tmp_path, monkeypatch):
    exercise_pending_preview_projection(SQLiteRepository(tmp_path / "preview.sqlite3"), monkeypatch)


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="native disposable CI PostgreSQL only",
)
def test_native_postgres_pending_preview_projection(migration_database, monkeypatch):
    from job_scout.storage.postgres import PostgresRepository

    exercise_pending_preview_projection(PostgresRepository(migration_database), monkeypatch)
