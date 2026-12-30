"""Isolated shared-index guard regressions; no actual source or production IO."""

import json
import socket
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import (
    DAILY_REQUEST_CAP,
    MONTHLY_RECORD_CAP,
    ProviderFloor,
    QuotaDenial,
    RunScope,
    SharedIndexQuota,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE, SourceDiscoveryStore

NOW = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)


@pytest.fixture
def local_guard(tmp_path, monkeypatch):
    def deny(*_args, **_kwargs):
        raise AssertionError("shared quota proof cannot use sockets")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    store = SourceDiscoveryStore(create_repository(tmp_path / "quota.db"))
    clock = [NOW]
    return store, clock, SharedIndexQuota(store, clock=lambda: clock[0])


def scope(at=NOW, records=60, requests=40):
    return RunScope(f"{at.date().isoformat()}:{uuid4()}", records, requests)


def floor(at=NOW, records=0, requests=0):
    return ProviderFloor(at.date().isoformat(), at.strftime("%Y-%m"), records, requests)


def reserve(guard, run, ordinal=0, *, maximum=1, source="headcountlabs", current_floor=None):
    return guard.reserve(run, ordinal=ordinal, source=source, max_records=maximum,
                         floor=current_floor or floor())


def test_duplicate_newer_floor_cannot_be_discarded(local_guard):
    _, _, guard = local_guard
    run = scope()
    receipt = reserve(guard, run)
    assert receipt
    assert reserve(guard, run, current_floor=floor(records=MONTHLY_RECORD_CAP - 1)) is None
    assert guard.last_denial is QuotaDenial.REPLAY_OR_ORDER
    assert reserve(guard, run, 1) is None
    assert guard.last_denial is QuotaDenial.MONTHLY_RECORD_CAP
    snapshot = guard.diagnostics()
    assert snapshot["provider_records"] == MONTHLY_RECORD_CAP - 1
    assert snapshot["hcl_pending"] == 1
    assert snapshot["conservative_records"] == MONTHLY_RECORD_CAP


def test_provider_floor_additive_not_max_and_later_charges_preserved(local_guard):
    _, _, guard = local_guard
    run = scope()
    first = reserve(guard, run, maximum=5, current_floor=floor(records=MONTHLY_RECORD_CAP - 8))
    assert first
    second = reserve(guard, run, 1, maximum=2, source="pegel")
    assert second
    assert guard.settle(first, actual_records=3, floor=floor(records=MONTHLY_RECORD_CAP - 7))
    diag = guard.diagnostics()
    assert diag["hcl_confirmed"] == 3 and diag["pegel_pending"] == 2
    assert diag["conservative_records"] == MONTHLY_RECORD_CAP - 2
    assert reserve(guard, run, 2, maximum=3) is None
    assert guard.last_denial is QuotaDenial.MONTHLY_RECORD_CAP
    assert guard.settle(second, actual_records=0, floor=floor())
    assert diag["provider_records"] == guard.diagnostics()["provider_records"]


def test_scope_caps_and_zero_record_requests(local_guard):
    _, _, guard = local_guard
    run = scope(records=2, requests=2)
    control = reserve(guard, run, maximum=0)
    assert control and guard.settle(control, actual_records=0, floor=floor())
    page = reserve(guard, run, 1, maximum=2, source="pegel")
    assert page
    assert guard.settle(page, actual_records=1, floor=floor())
    assert reserve(guard, run, 2, maximum=1) is None
    assert guard.last_denial is QuotaDenial.RUN_REQUEST_CAP
    diag = guard.diagnostics()
    assert diag["conservative_requests"] == 2 and diag["conservative_records"] == 1


def test_late_cross_month_pending_carries_both_windows_and_reason(local_guard):
    store, clock, guard = local_guard
    run = scope()
    old = reserve(guard, run, maximum=10)
    assert old
    clock[0] = NOW + timedelta(days=1)
    at = clock[0]
    assert reserve(guard, run, 1, current_floor=floor(at)) is None
    assert guard.last_denial is QuotaDenial.RUN_WINDOW_EXPIRED
    newer = scope(at)
    assert reserve(guard, newer, current_floor=floor(at, requests=DAILY_REQUEST_CAP - 1)) is None
    assert guard.last_denial is QuotaDenial.DAILY_REQUEST_CAP
    assert not guard.settle(old, actual_records=1, floor=floor(at))
    assert guard.last_denial is QuotaDenial.CROSS_MONTH_UNCERTAIN
    diag = guard.diagnostics()
    assert diag["hcl_pending"] == 10 and diag["pending_attempts"] == 1
    assert diag["day_pending_attempts"] == 0
    with store.repository.connect() as c:
        assert c.execute("SELECT page FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                         (SHARED_INDEX_QUOTA_SOURCE,"run:"+run.run_id)).fetchone()[0] == 1


def test_no_silent_reset_and_namespace_is_protected(local_guard):
    store, _, guard = local_guard
    run = scope()
    assert reserve(guard, run)
    with pytest.raises(ValueError, match="atomic writer"):
        store.set_cursor(discovery_source=SHARED_INDEX_QUOTA_SOURCE,query_id="__state__",
                         crawl_id="{}",page=0,pages=1,updated_at=NOW)
    with store.repository.connect() as c:
        c.execute("DELETE FROM source_discovery_cursors WHERE discovery_source=? AND query_id='__state__'",
                  (SHARED_INDEX_QUOTA_SOURCE,))
    with pytest.raises(ValueError, match="aggregate missing"):
        reserve(guard, run, 1)


def test_prune_valid_old_terminal_but_not_corrupt_or_unresolved(local_guard):
    store, clock, guard = local_guard
    terminal = scope()
    item = reserve(guard, terminal)
    assert item and guard.settle(item, actual_records=1, floor=floor())
    pending = scope()
    assert reserve(guard, pending)
    clock[0] = NOW + timedelta(days=1)
    at = clock[0]
    current = scope(at)
    # An internally corrupt terminal marker over an unresolved payload must
    # never silently delete the outstanding charge.
    with store.repository.connect() as c:
        c.execute("UPDATE source_discovery_cursors SET page=0 WHERE discovery_source=? AND query_id=?",
                  (SHARED_INDEX_QUOTA_SOURCE,"run:"+pending.run_id))
    with pytest.raises(ValueError, match="run ledger malformed"):
        reserve(guard, current, current_floor=floor(at))
    with store.repository.connect() as c:
        key = "run:"+pending.run_id
        assert c.execute("SELECT 1 FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                         (SHARED_INDEX_QUOTA_SOURCE,key)).fetchone()
        c.execute("UPDATE source_discovery_cursors SET page=1 WHERE discovery_source=? AND query_id=?",
                  (SHARED_INDEX_QUOTA_SOURCE,key))
    assert reserve(guard, current, current_floor=floor(at))
    with store.repository.connect() as c:
        assert not c.execute("SELECT 1 FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                             (SHARED_INDEX_QUOTA_SOURCE,"run:"+terminal.run_id)).fetchone()
        assert c.execute("SELECT 1 FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
                         (SHARED_INDEX_QUOTA_SOURCE,"run:"+pending.run_id)).fetchone()


def test_clock_crosses_commit_window_without_permit(local_guard):
    store, _, _ = local_guard
    ticks = iter([NOW, NOW + timedelta(days=1)])
    guard = SharedIndexQuota(store, clock=lambda: next(ticks))
    assert reserve(guard, scope()) is None
    assert guard.last_denial is QuotaDenial.RUN_WINDOW_EXPIRED
    later = SharedIndexQuota(store, clock=lambda: NOW + timedelta(days=1))
    diag = later.diagnostics()
    assert diag["pending_attempts"] == 1 and diag["hcl_pending"] == 1


def test_unresolved_exhaustion_visible_and_no_implicit_reset(local_guard):
    store, clock, guard = local_guard
    run = scope()
    assert reserve(guard, run, maximum=0)
    # Simulate a full durable unresolved ledger in a compact synthetic state;
    # no row is deleted and there is no automatic release at rollover.
    with store.repository.connect() as c:
        row = c.execute("SELECT crawl_id FROM source_discovery_cursors WHERE discovery_source=? AND query_id='__state__'",
                        (SHARED_INDEX_QUOTA_SOURCE,)).fetchone()
        state = json.loads(row["crawl_id"])
        state.update(pending_attempts=DAILY_REQUEST_CAP,day_pending_attempts=1)
        c.execute("UPDATE source_discovery_cursors SET crawl_id=? WHERE discovery_source=? AND query_id='__state__'",
                  (json.dumps(state),SHARED_INDEX_QUOTA_SOURCE))
    clock[0] = NOW + timedelta(days=1)
    assert reserve(guard, scope(clock[0]), current_floor=floor(clock[0])) is None
    assert guard.last_denial is QuotaDenial.UNRESOLVED_ATTEMPT_CAP
    assert guard.diagnostics()["pending_attempts"] == DAILY_REQUEST_CAP
