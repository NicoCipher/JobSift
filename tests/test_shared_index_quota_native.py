"""Independent storage concurrency and rollover proof with disposable databases only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401

from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.shared_index_quota import ProviderFloor, RunScope, SharedIndexQuota
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

START = datetime(2026, 12, 25, 8, tzinfo=UTC)
FIRST_ORDINAL = 0
MONTH_CAP = 90_000
DAY_CAP = 1_000


@pytest.fixture(params=[
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.skipif(
        not POSTGRES_URL, reason="Native disposable PostgreSQL fixture required",
    )),
])
def independent_quota_stores(request, tmp_path, monkeypatch):
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    current = [START]
    if request.param == "postgres":
        url = request.getfixturevalue("migration_database")

        def repository():
            return PostgresRepository(url)
    else:
        path = tmp_path / "shared-quota.sqlite"

        def repository():
            return SQLiteRepository(path)

    # Separate repository/store objects share only the real disposable DB.
    first_repository = repository()
    first = SharedIndexQuota(SourceDiscoveryStore(first_repository), clock=lambda: current[0])
    second = SharedIndexQuota(SourceDiscoveryStore(repository()), clock=lambda: current[0])
    return first, second, current, first_repository


def scope(now=START, *, records=6, requests=6):
    return RunScope(run_id=f"{now.date().isoformat()}:{uuid4()}", record_cap=records, request_cap=requests)


def floor(now=START, *, records=0, requests=0):
    return ProviderFloor(day=now.date().isoformat(), month=now.strftime("%Y-%m"),
                         records=records, requests=requests)


def reserve(quota, run, *, ordinal=FIRST_ORDINAL, source="headcountlabs", maximum=1, provider_floor=None):
    return quota.reserve(
        run, ordinal=ordinal, source=source, max_records=maximum,
        floor=provider_floor or floor(),
    )


def simultaneous(first, second):
    barrier = Barrier(2)

    def compete(operation):
        barrier.wait(timeout=10)
        return operation()

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(compete, first)
        right = pool.submit(compete, second)
        return [left.result(timeout=15), right.result(timeout=15)]


@pytest.mark.parametrize("second_source", ["headcountlabs", "pegel"])
def test_shared_index_quota_two_connections_near_exact_daily_and_monthly_caps(independent_quota_stores, second_source):
    first, second, current, _repository = independent_quota_stores
    first_run, second_run = scope(), scope()
    near = floor(records=MONTH_CAP - 1, requests=DAY_CAP - 1)
    claims = simultaneous(
        lambda: reserve(first, first_run, source="headcountlabs", provider_floor=near),
        lambda: reserve(second, second_run, source=second_source, provider_floor=near),
    )
    assert sum(claim is not None for claim in claims) == 1
    winner = next(claim for claim in claims if claim is not None)
    # A zero-record confirmed response releases record capacity, never the
    # actual request. Lower stale provider floors cannot reopen the day.
    assert first.settle(winner, actual_records=0, floor=near)
    assert not second.settle(winner, actual_records=0, floor=near)
    assert reserve(second, scope(), provider_floor=floor()) is None
    current[0] += timedelta(days=1)
    tomorrow = floor(current[0], records=MONTH_CAP - 1)
    assert reserve(second, scope(current[0]), provider_floor=tomorrow) is not None
    # Explicit old-day identity remains ineligible after the clean reset.
    assert reserve(first, first_run, ordinal=FIRST_ORDINAL + 1, provider_floor=tomorrow) is None


def test_shared_index_quota_concurrent_same_attempt_confirmed_partial_settlement(independent_quota_stores):
    first, second, _current, _repository = independent_quota_stores
    run = scope(records=4, requests=4)
    near = floor(records=MONTH_CAP - 3)
    claims = simultaneous(
        lambda: reserve(first, run, maximum=2, provider_floor=near),
        lambda: reserve(second, run, maximum=2, provider_floor=near),
    )
    assert sum(claim is not None for claim in claims) == 1
    winner = next(claim for claim in claims if claim is not None)
    assert reserve(first, scope(), maximum=2, provider_floor=near) is None
    # No fabricated owner, source, scope or uncertain response releases held
    # records, even via an independent connection.
    assert not second.settle(replace(winner, token=str(uuid4())), actual_records=0, floor=near)
    assert not second.settle(replace(winner, source="pegel"), actual_records=0, floor=near)
    assert not second.settle(replace(winner, scope=scope()), actual_records=0, floor=near)
    assert not second.settle(winner, actual_records=None, floor=near)
    assert reserve(second, scope(), maximum=2, provider_floor=near) is None
    # Settling only one actual record frees precisely one unused record, so
    # the next independent exact two-record reservation fits.
    assert first.settle(winner, actual_records=1, floor=near)
    assert not second.settle(winner, actual_records=0, floor=near)
    second_claim = reserve(second, scope(), source="pegel", maximum=2, provider_floor=near)
    assert second_claim is not None
    assert reserve(first, scope(), maximum=1, provider_floor=near) is None


def test_shared_index_quota_old_run_and_unknown_attempt_hold_across_utc_month(independent_quota_stores):
    first, second, current, _repository = independent_quota_stores
    current[0] = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    old = scope(current[0])
    near = floor(current[0], records=MONTH_CAP - 2)
    pending = reserve(first, old, maximum=2, provider_floor=near)
    assert pending is not None
    # Simulate a crashed caller: no settlement proof exists. Even in next
    # month the old attempt may finalize late, so it cannot be reclaimed.
    current[0] = datetime(2027, 1, 1, 8, tzinfo=UTC)
    new = floor(current[0], records=MONTH_CAP - 1)
    assert not second.settle(pending, actual_records=0, floor=new)
    assert reserve(second, scope(current[0]), provider_floor=new) is None
    assert reserve(first, old, ordinal=FIRST_ORDINAL + 1, provider_floor=new) is None


def test_shared_index_quota_confirmed_provider_floor_is_monotonic(independent_quota_stores):
    first, second, _current, _repository = independent_quota_stores
    initial = floor(records=MONTH_CAP - 5)
    token = reserve(first, scope(), maximum=2, provider_floor=initial)
    assert token is not None
    # A provider floor may already include local activity, but absent
    # independent inclusion proof the conservative additive accounting holds.
    higher = floor(records=MONTH_CAP - 1)
    assert first.settle(token, actual_records=1, floor=higher)
    assert reserve(second, scope(), provider_floor=initial) is None


def test_shared_index_quota_same_month_late_response_carries_request_uncertainty(independent_quota_stores):
    first, second, current, _repository = independent_quota_stores
    current[0] = datetime(2026, 12, 25, 23, 50, tzinfo=UTC)
    previous_day = floor(current[0], records=MONTH_CAP - 5, requests=DAY_CAP - 1)
    run = scope(current[0])
    token = reserve(first, run, maximum=2, provider_floor=previous_day)
    assert token is not None
    assert reserve(second, scope(current[0]), provider_floor=previous_day) is None
    current[0] = datetime(2026, 12, 26, 0, 10, tzinfo=UTC)
    next_day = floor(current[0], records=MONTH_CAP - 5, requests=DAY_CAP - 2)
    assert second.settle(token, actual_records=1, floor=next_day)
    # The same-month record debit can settle, but provider-side request
    # admission could have crossed midnight. Charge the new day
    # conservatively too. With two slots before reconciliation, only one
    # additional request now fits.
    assert reserve(first, scope(current[0]), maximum=4, provider_floor=next_day) is not None
    assert reserve(second, scope(current[0]), maximum=0, provider_floor=next_day) is None


def test_shared_index_quota_confirmed_overrun_never_refunds_or_restarts(independent_quota_stores):
    first, second, current, _repository = independent_quota_stores
    near = floor(records=MONTH_CAP - 5)
    token = reserve(first, scope(), maximum=1, provider_floor=near)
    assert token is not None
    for malformed in (-1, True, "0"):
        with pytest.raises(ValueError):
            second.settle(token, actual_records=malformed, floor=near)
    assert not second.settle(token, actual_records=2, floor=near)
    assert reserve(first, scope(), maximum=1, provider_floor=near) is None
    current[0] += timedelta(days=1)
    assert reserve(second, scope(current[0]), maximum=0, provider_floor=floor(current[0])) is None


def test_shared_index_quota_commit_ack_loss_leaves_attempt_reserved(independent_quota_stores, monkeypatch):
    first, second, _current, repository = independent_quota_stores
    original_connect = repository.connect
    near = floor(records=MONTH_CAP - 1, requests=DAY_CAP - 1)

    @contextmanager
    def committed_but_reply_lost():
        with original_connect() as connection:
            yield connection
        raise RuntimeError("synthetic lost commit acknowledgement")

    # No successful return can authorize a request when commit response was
    # lost; the other DB connection must still see the committed reservation.
    with monkeypatch.context() as context:
        context.setattr(repository, "connect", committed_but_reply_lost)
        with pytest.raises(RuntimeError, match="lost commit acknowledgement"):
            reserve(first, scope(), provider_floor=near)
    assert reserve(second, scope(), provider_floor=near) is None


def test_shared_index_quota_cross_month_zero_record_response_preserves_request_hold(independent_quota_stores):
    first, second, current, _repository = independent_quota_stores
    current[0] = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    old = scope(current[0])
    token = reserve(first, old, maximum=0, provider_floor=floor(current[0]))
    assert token is not None
    current[0] = datetime(2027, 1, 1, 0, 10, tzinfo=UTC)
    near = floor(current[0], requests=DAY_CAP - 1)
    # No record ambiguity (the authorized maximum was zero), but the
    # unresolved request may have been admitted after midnight.
    assert reserve(second, scope(current[0]), maximum=0, provider_floor=near) is None
    assert second.settle(token, actual_records=0, floor=near)
    assert reserve(first, scope(current[0]), maximum=0, provider_floor=near) is None
