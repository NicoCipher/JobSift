"""Frozen export row projection: measured logical result bytes, not Neon billing."""
import hashlib
import json
import shutil

import pytest
from test_daily_batch import FakeSheets, posting, prepare, request, seed

from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.export.batch_sheets import sheet_destination
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

_HASH_EXPRESSION = "encode(sha256(convert_to(export_row_json,'UTF8')),'hex') AS row_sha256"
_COLUMNS = "ordinal,delivery_group_id,representative_job_id,evidence_sha256,matcher_version,"


def read_kind(sql):
    if _HASH_EXPRESSION in sql:
        return "projected"
    if f"SELECT {_COLUMNS}export_row_json FROM daily_batch_items" in sql:
        return "capture"
    if "SELECT export_row_json FROM daily_batch_items" in sql:
        return "full"
    return None


def logical_bytes(rows):
    return sum(len(str(value).encode("utf-8")) for row in rows for value in row)


class RecordedRows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


def prepare_fixture(repository, size=100):
    jobs = [
        posting(
            i, company=f"Fixture company {i}",
            description_text=(f"Exact synthetic description {i} with café and 日本語. " * 220),
        )
        for i in range(1, size + 1)
    ]
    seed(repository, jobs)
    destination = sheet_destination("example123", "Sheet1")
    batch = prepare(repository, request(repository, destination, jobs, quota=size))
    assert batch.selected_count == size
    return batch


class ProjectionReadRecorder:
    """Simulate only the PG projection result; all workflow/locking is real SQLite."""
    def __init__(self, connection, trace, enabled, mismatch=None):
        self.connection = connection
        self.trace = trace
        self.is_postgres = enabled
        self.mismatch = mismatch

    def execute(self, sql, params):
        kind = read_kind(sql)
        assert kind is not None
        if kind == "projected":
            if self.mismatch == "raw":
                original = self.connection.execute(
                    "SELECT export_row_json FROM daily_batch_items WHERE batch_id=? AND ordinal=1", params,
                ).fetchone()[0]
                changed = json.loads(original)
                changed["Job Description"] += " changed within synthetic second transaction"
                self.connection.execute(
                    "UPDATE daily_batch_items SET export_row_json=? WHERE batch_id=? AND ordinal=1",
                    (json.dumps(changed), *params),
                )
            raw = self.connection.execute(sql.replace(_HASH_EXPRESSION, "export_row_json"), params).fetchall()
            rows = [(*tuple(row)[:5], hashlib.sha256(row[5].encode("utf-8")).hexdigest()) for row in raw]
            if self.mismatch == "hash":
                rows[0] = (*rows[0][:5], "0" * 64)
            elif self.mismatch == "order":
                rows.reverse()
            elif self.mismatch == "identity":
                rows[0] = (*rows[0][:2], "different-job", *rows[0][3:])
            elif self.mismatch == "count":
                rows.pop()
        else:
            rows = self.connection.execute(sql, params).fetchall()
        self.trace.append((kind, len(rows), logical_bytes(rows)))
        return RecordedRows(rows)


def install_projection_recorder(monkeypatch, trace, *, enabled=True, mismatch=None):
    original = DailyBatchStore._frozen_rows

    def record(connection, result, **kwargs):
        return original(ProjectionReadRecorder(connection, trace, enabled, mismatch), result, **kwargs)

    monkeypatch.setattr(DailyBatchStore, "_frozen_rows", staticmethod(record))


def test_same_prepared_receipt_reads_less_exact_frozen_data(tmp_path, monkeypatch):
    original = tmp_path / "prepared.sqlite"
    batch = prepare_fixture(SQLiteRepository(original))
    control_path, optimized_path = tmp_path / "control.sqlite", tmp_path / "optimized.sqlite"
    for target in (control_path, optimized_path):
        shutil.copyfile(original, target)
    outcomes = []
    for path, enabled in ((control_path, False), (optimized_path, True)):
        trace = []
        repository = SQLiteRepository(path)
        gateway = FakeSheets()
        with monkeypatch.context() as scoped:
            install_projection_recorder(scoped, trace, enabled=enabled)
            result = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=gateway)
        assert result.status == "delivered" and gateway.append_calls == 1
        assert result.items == batch.items
        journal = DailyBatchStore(repository).export_journal(batch.batch_id)
        outcomes.append((gateway.values, journal, trace))
    old_values, old_journal, old = outcomes[0]
    new_values, new_journal, new = outcomes[1]
    assert old_values == new_values and old_journal == new_journal
    assert [entry[:2] for entry in old] == [("full", 100), ("full", 100)]
    assert [entry[:2] for entry in new] == [("capture", 100), ("projected", 100)]
    old_bytes = sum(entry[2] for entry in old)
    new_bytes = sum(entry[2] for entry in new)
    assert new_bytes < old_bytes // 2 + 100_000
    print(f"frozen row logical values: baseline={old_bytes} projected={new_bytes}")


@pytest.mark.parametrize("mismatch", ["hash", "order", "identity", "count", "raw"])
def test_mismatched_phase_two_witness_never_appends(tmp_path, monkeypatch, mismatch):
    repository = SQLiteRepository(tmp_path / "mismatch.sqlite")
    batch = prepare_fixture(repository, size=2)
    trace = []
    gateway = FakeSheets()
    install_projection_recorder(monkeypatch, trace, mismatch=mismatch)
    with pytest.raises(RetryableDestinationConflict, match="frozen export rows changed"):
        finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert gateway.append_calls == 0
    assert [entry[0] for entry in trace] == ["capture", "projected"]
    store = DailyBatchStore(repository)
    assert store.get(batch.batch_id).generation_id == batch.generation_id
    before, after = store.export_journal(batch.batch_id)
    assert before is not None and after is not None and before != after
    assert store.get(batch.batch_id).status == "prepared"


def test_lost_append_recovery_does_not_depend_on_ephemeral_witness(tmp_path, monkeypatch):
    repository = SQLiteRepository(tmp_path / "lost.sqlite")
    batch = prepare_fixture(repository, size=2)
    trace = []
    gateway = FakeSheets()
    gateway.uncertain = True
    install_projection_recorder(monkeypatch, trace)
    result = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert result.status == "failed" and gateway.append_calls == 1
    saved = [row.copy() for row in gateway.values]
    journal = DailyBatchStore(repository).export_journal(batch.batch_id)
    assert [entry[0] for entry in trace] == ["capture", "projected"]
    trace.clear()
    recovered = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert recovered.status == "delivered" and gateway.append_calls == 1
    assert gateway.values == saved
    assert DailyBatchStore(repository).export_journal(batch.batch_id) == journal
    assert [entry[0] for entry in trace] == ["full"]

def test_planner_cannot_mutate_cached_raw_rows(tmp_path, monkeypatch):
    from job_scout.export.batch_sheets import BatchSheetPublisher

    repository = SQLiteRepository(tmp_path / "plan.sqlite")
    batch = prepare_fixture(repository, size=2)
    gateway = FakeSheets()
    trace = []
    store = DailyBatchStore(repository)
    publisher = BatchSheetPublisher(batch, gateway)
    install_projection_recorder(monkeypatch, trace)

    def plan(rows):
        journal = publisher.plan(rows)
        rows[0]["Job Description"] = "planner-local mutation"
        return journal

    result = store.finalize(
        batch.batch_id, plan, publisher.inspect, publisher.publish, publish_checked=publisher.publish,
    )
    assert result.status == "delivered"
    assert gateway.append_calls == 1
    assert "planner-local mutation" not in gateway.values[1]
    assert [entry[0] for entry in trace] == ["capture", "projected"]
