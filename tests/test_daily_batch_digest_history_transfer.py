"""Actual digest and delivery path: don't read unused history in digest-only scope."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_daily_batch import CLIENT, posting, request
from test_job34_paired_delivery import EU, US, Sheet, destination, repo

from job_scout.domain.daily_batch import BatchConflict
from job_scout.domain.models import JobMatch
from job_scout.history import HistoricalRecord
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore

__all__ = ["repo"]


def _record(job, ordinal):
    return HistoricalRecord(
        str(job.canonical_url),
        str(job.canonical_url),
        job.source,
        job.source_board_id,
        job.source_job_id,
        job.title,
        job.company,
        "unknown",
        "History",
        ordinal,
    )


def _observe_history_reads(monkeypatch):
    """Count only actual history SQL requests and logical result column bytes."""
    original = DailyBatchStore._historical_groups
    calls = []

    class CountingConnection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, parameters):
            result = self.connection.execute(sql, parameters).fetchall()
            calls.append(
                (
                    sum(len(str(value).encode()) for value in parameters),
                    sum(len(row["group_id"].encode()) for row in result),
                )
            )
            return SimpleNamespace(fetchall=lambda: result)

    def counted(c, *args, **kwargs):
        return original(CountingConnection(c), *args, **kwargs)

    monkeypatch.setattr(DailyBatchStore, "_historical_groups", staticmethod(counted))
    return calls


def test_digest_only_skips_redundant_history_reads_at_scale(repo, tmp_path, monkeypatch):
    now = datetime.now(UTC)
    jobs = [
        posting(
            n,
            source_board_id=f"fixture-{n}",
            employer_id=f"fixture-{n}",
            company=f"Fixture Employer {n}",
            job_url=f"https://job-boards.greenhouse.io/fixture-{n}/jobs/{n}",
            canonical_url=f"https://job-boards.greenhouse.io/fixture-{n}/jobs/{n}",
            posted_at=now - timedelta(hours=2),
        )
        for n in range(1, 621)
    ]
    ids = tuple(job.id for job in jobs)
    repo.upsert_jobs(jobs)
    repo.save_matches(
        [
            JobMatch(
                job_id=job.id,
                client_id=CLIENT,
                decision="strong_match",
                evaluated_at=now,
                matcher_version="matcher-v1",
            )
            for job in jobs
        ]
    )
    repo.import_historical_records(
        client_id=CLIENT,
        workbook_sha256="a" * 64,
        records=[_record(job, i + 2) for i, job in enumerate(jobs[:550])],
    )
    path = tmp_path / "fixture.csv"
    repo.observe_destination_links(
        client_id=CLIENT,
        destination=str(path),
        links=[str(job.canonical_url) for job in jobs[550:560]],
    )
    store = DailyBatchStore(repo)
    calls = _observe_history_reads(monkeypatch)

    # Actual original path: full authoritative rows and historical groups.
    with repo.connect() as c:
        c.execute("BEGIN")
        baseline = store._digest(store._candidates(c, CLIENT, ids, include_pair_holds=False))
    baseline_reads = calls[:]
    assert len(baseline_reads) == 2
    assert sum(size for _, size in baseline_reads) >= 550 * 36
    calls.clear()

    digest = store.evidence_digest(CLIENT, ids)
    assert digest == baseline
    assert calls == []  # Red on original code: two extra actual history SQL reads.

    # A new observation after digest capture does not alter content evidence,
    # but the authoritative preparation lock must exclude it as well.
    repo.observe_destination_links(
        client_id=CLIENT, destination=str(path), links=[str(jobs[560].canonical_url)]
    )
    req = request(repo, path, jobs, quota=100)
    assert req.evidence_sha256 == baseline
    prepared = prepare_daily_batch(repository=repo, request=req)
    assert len(calls) == 2  # History read stays mandatory under preparation lock.
    assert prepared.selected_count == 59
    selected = {item.representative_job_id for item in prepared.items}
    assert selected == set(ids[561:])
    saved = store.get(prepared.batch_id)
    assert saved.items == prepared.items
    replay = prepare_daily_batch(repository=repo, request=req)
    assert replay == saved  # Reuse immutable receipt and frozen order.
    # A new late observation after prepare must fail before writing any receipt.
    victim = next(job for job in jobs if job.id == prepared.items[0].representative_job_id)
    repo.observe_destination_links(
        client_id=CLIENT, destination=str(path), links=[str(victim.canonical_url)]
    )
    calls.clear()
    failed = finalize_daily_batch(repository=repo, batch_id=prepared.batch_id)
    assert failed.status == "failed" and not path.exists()
    assert calls and store.export_journal(prepared.batch_id) == (None, None)
    print(
        f"DIGEST_HISTORY_SYNTHETIC logical_request_parameter_bytes_before={sum(n for n, _ in baseline_reads)} "
        f"logical_response_bytes_before={sum(n for _, n in baseline_reads)} "
        "logical_request_parameter_bytes_after=0 logical_response_bytes_after=0 "
        "history_queries_before=2 history_queries_after=0"
    )


def test_cross_region_history_remains_authoritative_after_lean_digest(repo, tmp_path, monkeypatch):
    now = datetime.now(UTC)
    job = posting(
        1,
        source_board_id="fixture",
        company="Fixture",
        employer_id="fixture",
        job_url="https://job-boards.greenhouse.io/fixture/jobs/1",
        canonical_url="https://job-boards.greenhouse.io/fixture/jobs/1",
        posted_at=now - timedelta(hours=2),
    )
    repo.upsert_job(job)
    for client in (US, EU, CLIENT):
        repo.save_match(
            JobMatch(
                job_id=job.id,
                client_id=client,
                decision="strong_match",
                evaluated_at=now,
                matcher_version="matcher-v1",
            )
        )
    us, eu = destination(repo, US, Sheet("us")), destination(repo, EU, Sheet("europe"))
    repo.observe_destination_links(
        client_id=EU, destination=eu.logical_uri, links=[str(job.canonical_url)]
    )
    store = DailyBatchStore(repo)
    calls = _observe_history_reads(monkeypatch)
    req = request(
        repo,
        tmp_path / "unused.csv",
        [job],
        client_id=US,
        destination=us.logical_uri,
        destination_id=us.destination_id,
        destination_config_sha256=us.config_sha256,
        evidence_sha256=store.evidence_digest(US, (job.id,)),
        idempotency_key="paired",
    )
    calls.clear()  # request helper also captures its fixture default CLIENT digest.
    assert prepare_daily_batch(repository=repo, request=req).selected_count == 0
    assert calls
    unrelated = request(repo, tmp_path / "other.csv", [job], quota=1)
    assert prepare_daily_batch(repository=repo, request=unrelated).selected_count == 1


def test_digest_preserves_missing_and_changed_authoritative_rows(repo, tmp_path):
    job = posting(1)
    repo.upsert_job(job)
    store = DailyBatchStore(repo)
    with pytest.raises(BatchConflict, match="missing authoritative posting/match"):
        store.evidence_digest(CLIENT, (job.id,))
    repo.save_match(
        JobMatch(
            job_id=job.id,
            client_id=CLIENT,
            decision="strong_match",
            evaluated_at=datetime.now(UTC),
            matcher_version="matcher-v1",
        )
    )
    req = request(repo, tmp_path / "never.csv", [job])
    repo.save_match(
        JobMatch(
            job_id=job.id,
            client_id=CLIENT,
            decision="reject",
            evaluated_at=datetime.now(UTC),
            matcher_version="matcher-v1",
        )
    )
    with pytest.raises(BatchConflict, match="candidate evidence changed"):
        prepare_daily_batch(repository=repo, request=req)


def test_scoped_digest_keeps_exact_match_scope_and_ignores_only_history(
    repo, tmp_path, monkeypatch
):
    job = posting(1)
    repo.upsert_job(job)
    now = datetime.now(UTC)
    default = JobMatch(
        job_id=job.id,
        client_id=CLIENT,
        decision="reject",
        evaluated_at=now,
        matcher_version="matcher-v1",
    )
    scoped = JobMatch(
        job_id=job.id,
        client_id=CLIENT,
        decision="strong_match",
        evaluated_at=now,
        matcher_version="matcher-v1",
    )
    repo.save_match(default)
    repo.save_scoped_match(scoped, "fixture-scope")
    repo.import_historical_records(
        client_id=CLIENT, workbook_sha256="b" * 64, records=[_record(job, 2)]
    )
    calls = _observe_history_reads(monkeypatch)
    store = DailyBatchStore(repo)
    ids = (job.id,)
    with repo.connect() as c:
        c.execute("BEGIN")
        baseline = store._digest(
            store._candidates(
                c,
                CLIENT,
                ids,
                match_scope_id="fixture-scope",
                include_pair_holds=False,
            )
        )
    assert len(calls) == 1
    calls.clear()
    digest = store.evidence_digest(CLIENT, ids, match_scope_id="fixture-scope")
    assert digest == baseline and calls == []
    assert digest != store.evidence_digest(CLIENT, ids)
    with pytest.raises(BatchConflict, match="missing authoritative posting/match"):
        store.evidence_digest(CLIENT, ids, match_scope_id="other-scope")
    req = request(
        repo,
        tmp_path / "scoped.csv",
        [job],
        quota=1,
        evidence_sha256=digest,
        match_scope_id="fixture-scope",
    )
    assert prepare_daily_batch(repository=repo, request=req).selected_count == 0
    assert calls  # Scoped preparation must retain the historical hold.
