"""Exercise the normal registered destination reconciliation with synthetic history."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from pydantic import HttpUrl
from test_delivery_profiles import FakeSheet, make_job, register

from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import JobMatch
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


def exercise_warm_destination_observations(repo, monkeypatch):
    class LostReplySheet(FakeSheet):
        append_calls = 0

        def append_table_rows(self, spreadsheet_id, tab, rows):
            assert (spreadsheet_id, tab) == ("sheet123", "Sheet1")
            self.append_calls += 1
            self.values.extend(row.copy() for row in rows)
            if self.append_calls == 1:
                raise OSError("synthetic lost append reply")

    gateway = LostReplySheet()
    destination = register(repo)
    store = ClientDeliveryProfileStore(repo)
    profile = store.upsert(
        client_id="client-a", destination_id="jobs", sourcing_plan_id="remote-software-v1",
        daily_quota=2000, status="active", delivery_mode="review", timezone="Africa/Lagos",
    )
    urls = [
        f"https://job-boards.greenhouse.io/example-board-{number % 41}/jobs/{number}"
        for number in range(1, 1001)
    ]
    gateway.values.extend(["Role", "Example", url, "Synthetic prior row"] for url in urls)
    gateway.values.append(["Repeated", "Example", urls[0] + "?utm_source=repeat", ""])
    original_connect = repo.connect
    operations = []
    fail_insert_after = None

    class TraceConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, statement, parameters=()):
            nonlocal fail_insert_after
            if statement.startswith("INSERT OR IGNORE INTO destination_observed_links") and fail_insert_after is not None:
                fail_insert_after -= 1
                if fail_insert_after == 0:
                    raise RuntimeError("simulated mid-import failure")
            if "destination_observed_links" in statement and (
                statement.lstrip().startswith(("INSERT", "WITH", "SELECT 1 FROM destination_observed_links WHERE client_id=?"))
            ):
                parameters = tuple(parameters)
                operations.append((statement, parameters))
            return self.connection.execute(statement, parameters)

    @contextmanager
    def traced_connect():
        with original_connect() as connection:
            yield TraceConnection(connection)

    monkeypatch.setattr(repo, "connect", traced_connect)

    def reconcile(expected):
        operations.clear()
        result = store.reconcile_destination_sheet(profile, gateway=gateway)
        assert result == {"observed_links": len(set(urls)), "newly_recorded_links": expected}
        count = len(operations)
        attempted = sum(sql.lstrip().startswith("INSERT") for sql, _ in operations)
        logical_input_bytes = sum(
            len(sql.encode()) + len(json.dumps(args, ensure_ascii=False).encode())
            for sql, args in operations
        )
        return count, attempted, logical_input_bytes

    def rows():
        with original_connect() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT normalized_url,source,source_board_id,source_job_id,first_observed_at "
                "FROM destination_observed_links WHERE client_id=? AND destination=? "
                "ORDER BY normalized_url",
                (profile.client_id, destination.logical_uri),
            ).fetchall()]

    cold = reconcile(1000)
    original_rows = rows()
    assert len(original_rows) == 1000
    assert next(row[1:4] for row in original_rows if row[0] == urls[0]) == ("greenhouse", "example-board-1", "1")
    warm = reconcile(0)
    assert rows() == original_rows
    for number in range(1001, 1004):
        url = f"https://jobs.lever.co/example/{number:08x}-aaaa-4bbb-8ccc-0123456789ab"
        urls.append(url)
        gateway.values.append(["New", "Example", url, "Synthetic new row"])
    mixed = reconcile(3)
    assert len(rows()) == 1003
    assert {row[0]: row for row in rows() if row[0] in {x[0] for x in original_rows}} == {
        row[0]: row for row in original_rows
    }
    prior = make_job().model_copy(update={
        "source": "greenhouse", "source_board_id": "example-board-1",
        "source_job_id": "1", "canonical_url": HttpUrl(urls[0]), "job_url": HttpUrl(urls[0]),
    })
    assert repo.is_historically_surfaced(prior, profile.client_id, destination.logical_uri)

    # The same exact link in another client/destination is a separate observation.
    assert repo.observe_destination_links(client_id="other-client", destination="other", links=[urls[0]]) == (1, 1)
    assert repo.observe_destination_links(client_id=profile.client_id, destination="other", links=[urls[0]]) == (1, 1)

    def refuse(_connection):
        raise RuntimeError("scope changed before import")

    with pytest.raises(RuntimeError, match="scope changed"):
        repo.observe_destination_links(client_id=profile.client_id, destination=destination.logical_uri,
                                       links=[urls[0], "https://example.invalid/new"],
                                       before_import=refuse)
    assert len(rows()) == 1003
    # A mid-transaction failure must roll back even if one new row was sent.
    fail_insert_after = 2
    with pytest.raises(RuntimeError, match="mid-import failure"):
        repo.observe_destination_links(
            client_id=profile.client_id, destination=destination.logical_uri,
            links=[urls[0], "https://example.invalid/new-1", "https://example.invalid/new-2"],
        )
    fail_insert_after = None
    assert len(rows()) == 1003
    print("Observation statements / attempted inserts / logical SQL+parameter bytes:",
          {"cold": cold, "warm": warm, "mixed": mixed})
    assert warm[1] == 0
    assert warm[0] <= 6
    assert mixed[1] == 3
    assert mixed[0] <= 10
    assert cold[1] == 1000
    assert cold[0] <= 1001

    # Use this same reconciled history for a real prepared batch and publisher.
    # The historical exact link is excluded, while one new synthetic vacancy
    # retains an immutable receipt even when its first append reply is lost.
    new_url = "https://job-boards.greenhouse.io/new-example/jobs/9900001"
    fresh = make_job("fresh-job").model_copy(update={
        "source_board_id": "new-example", "source_job_id": "9900001",
        "canonical_url": HttpUrl(new_url), "job_url": HttpUrl(new_url),
        "company": "New Example Employer", "employer_id": "new-example",
        "description_text": "Design unique distributed systems.",
        "content_fingerprint": "fresh-unique-fingerprint",
    })
    for job in (prior, fresh):
        repo.upsert_job(job)
        repo.save_match(JobMatch(job_id=job.id, client_id=profile.client_id, decision="strong_match",
                                 evaluated_at=datetime.now(UTC), matcher_version="synthetic"))
    batches = DailyBatchStore(repo)
    ids = (prior.id, fresh.id)
    batch = prepare_daily_batch(repository=repo, request=DailyBatchRequest(
        client_id=profile.client_id, destination=destination.logical_uri,
        destination_id=destination.destination_id, destination_config_sha256=destination.config_sha256,
        idempotency_key="warm-history-proof", requested_quota=2,
        evidence_scope_id="warm-history-proof", evaluation_id="warm-history-proof",
        candidate_job_ids=ids, evidence_sha256=batches.evidence_digest(profile.client_id, ids),
    ))
    assert batch.selected_count == 1
    assert [item.representative_job_id for item in batch.items] == [fresh.id]
    failed = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert failed.status == "failed" and gateway.append_calls == 1
    urls.append(new_url)
    reconcile(1)
    recovered = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway)
    assert recovered.status == "delivered" and gateway.append_calls == 1
    assert sum(row[2] == new_url for row in gateway.values[1:]) == 1
    reconcile(0)


def test_warm_destination_observations(tmp_path, monkeypatch):
    exercise_warm_destination_observations(SQLiteRepository(tmp_path / "observations.sqlite"), monkeypatch)

def exercise_concurrent_destination_observations(repo):
    # Same scope and identical links in independent transactions: the existing
    # writer lock protects the new membership check and subsequent insertion.
    links = [f"https://example.invalid/parallel/{n}" for n in range(1, 51)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _: repo.observe_destination_links(client_id="parallel", destination="sheet", links=links),
            range(2),
        ))
    assert sorted(results) == [(0, 50), (50, 50)]
    with repo.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM destination_observed_links WHERE client_id=? AND destination=?",
            ("parallel", "sheet"),
        ).fetchone()[0] == 50


def test_concurrent_destination_observations(tmp_path):
    exercise_concurrent_destination_observations(SQLiteRepository(tmp_path / "parallel.sqlite"))
