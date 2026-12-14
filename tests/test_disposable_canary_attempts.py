from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from job_scout.canary_slot import CanarySlot
from job_scout.storage.disposable_canary_attempts import DisposableCanaryAttempts
from job_scout.storage.sqlite import SQLiteRepository

FLAGS = {"workable_enabled": True, "breezy_enabled": True}


def receipt(cohort):
    return {
        "cohort": cohort,
        "marked_completed": True,
        "fan_in_status": "success",
        "hpe_deferred": False,
    }


def test_reservation_survives_restart_and_skips_deferred_cohorts(tmp_path):
    db = tmp_path / "attempts.sqlite3"
    ledger = DisposableCanaryAttempts(SQLiteRepository(db))
    assert ledger.reserve(200, {**receipt(200), "hpe_deferred": True}, **FLAGS) is None
    first = ledger.reserve(202, receipt(202), **FLAGS)
    assert first == CanarySlot("workable", "flosum")
    again = DisposableCanaryAttempts(SQLiteRepository(db))
    assert again.reserve(202, receipt(202), **FLAGS) is None
    assert again.reserve(201, receipt(201), **FLAGS) is None
    second = again.reserve(210, receipt(210), **FLAGS)
    assert second == CanarySlot("breezy", "bitdeer")
    assert not again.complete(210, first)
    assert again.complete(210, second)
    assert again.reserve(218, receipt(218), **FLAGS) == CanarySlot("workable", "lawnstarter")


def test_two_runners_can_never_reserve_two_boards_for_one_cohort(tmp_path):
    db = tmp_path / "race.sqlite3"
    runners = [DisposableCanaryAttempts(SQLiteRepository(db)) for _ in range(2)]
    barrier = Barrier(2)

    def reserve(ledger):
        barrier.wait(timeout=5)
        return ledger.reserve(500, receipt(500), **FLAGS)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, runners))
    assert results.count(None) == 1
    assert results.count(CanarySlot("workable", "flosum")) == 1
