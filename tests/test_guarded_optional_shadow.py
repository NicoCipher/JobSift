from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from job_scout.canary_slot import CanarySlot
from job_scout.storage.disposable_canary_attempts import DisposableCanaryAttempts
from job_scout.storage.sqlite import SQLiteRepository
from validation.breezy_provider_v1.guarded_shadow import run_optional_shadow


def core(cohort):
    return {"cohort": cohort, "marked_completed": True, "fan_in_status": "success", "hpe_deferred": False}


def success(cohort, slot):
    return {"cohort": cohort, "source": slot.provider, "board": slot.board,
            "status": "success", "persisted": True, "inventory_run_id": "fixture-accepted"}


def test_gate_and_one_shared_slot_before_network(tmp_path):
    db = tmp_path / "guarded.sqlite3"
    calls = []
    approved = []

    def collector(cohort, slot):
        calls.append((cohort, slot))
        return success(cohort, slot)

    def proof(cohort, slot, run_id):
        approved.append((cohort, slot, run_id))
        return run_id == "fixture-accepted"

    def check(ledger, receipt):
        return run_optional_shadow(
            ledger, cohort=100, core_receipt=receipt,
            collectors={"workable": collector, "breezy": collector}, verified_inventory=proof,
        )

    attempts = [DisposableCanaryAttempts(SQLiteRepository(db)) for _ in range(2)]
    assert check(attempts[0], {**core(100), "hpe_deferred": True})["status"] == "skipped"
    assert calls == approved == []
    ready = Barrier(2)

    def race(ledger):
        ready.wait(timeout=5)
        return check(ledger, core(100))

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(race, attempts))
    assert sorted(outcome["status"] for outcome in outcomes) == ["skipped", "success"]
    assert calls == [(100, CanarySlot("workable", "flosum"))]
    assert approved == [(100, CanarySlot("workable", "flosum"), "fixture-accepted")]
    assert not attempts[0].complete(100, calls[0][1])


def test_partial_and_mismatched_attempts_remain_consumed(tmp_path):
    storage = DisposableCanaryAttempts(SQLiteRepository(tmp_path / "consumed.sqlite3"))
    def never(*_):
        pytest.fail("Unverified or unreserved work should not proceed")

    def execute(cohort, collect, proof=never):
        return run_optional_shadow(storage, cohort=cohort, core_receipt=core(cohort),
                                   collectors={"breezy": collect}, verified_inventory=proof)

    assert execute(100, lambda c, s: {**success(c, s), "status": "partial"})["completed"] is False
    assert execute(100, never)["status"] == "skipped"
    with pytest.raises(ValueError, match="reserved slot"):
        execute(101, lambda c, s: {**success(c, s), "board": "wrong"})
    assert execute(101, never)["status"] == "skipped"
    assert execute(102, success, lambda *_: False)["completed"] is False
    assert execute(102, never)["status"] == "skipped"
