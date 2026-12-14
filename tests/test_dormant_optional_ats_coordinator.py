from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

import pytest

from validation.optional_ats_v1.coordinator import ReservedBoard, run_optional_attempt

WORKABLE = ReservedBoard("workable", "fixture-workable")
BREEZY = ReservedBoard("breezy", "fixture-breezy")
APPROVED = {"workable": frozenset({WORKABLE.board}), "breezy": frozenset({BREEZY.board})}
CORE = {"cohort": 20, "marked_completed": True, "fan_in_status": "success", "hpe_deferred": False}


class FixtureLedger:
    """In-process coordinator double, not a production reservation implementation."""

    def __init__(self, slot=BREEZY):
        self.slot = slot
        self.claimed = set()
        self.verified_runs = set()
        self.proofs = []
        self.lock = Lock()

    def reserve(self, cohort, receipt, *, enabled):
        assert receipt is CORE and enabled == {"workable", "breezy"}
        with self.lock:
            if cohort in self.claimed:
                return None
            self.claimed.add(cohort)
            return self.slot

    def complete(self, cohort, slot, inventory_run_id):
        identity = (cohort, slot, inventory_run_id)
        self.proofs.append(identity)
        return identity in self.verified_runs


def never(*_args):
    pytest.fail("unselected ATS runner or standalone fallback was invoked")


def result(cohort, slot, /, **updates):
    return {
        "cohort": cohort, "source": slot.provider, "board": slot.board,
        "inventory_run_id": "fixture-run", "status": "success", "persisted": True,
        **updates,
    }


def shared(ledger, *, collector=never, receipt=CORE):
    return run_optional_attempt(
        cohort=20, core_receipt=receipt, standalone_workable=never,
        shared=True, ledger=ledger, approved=APPROVED,
        collectors={"workable": never, "breezy": collector},
    )


def test_default_preserves_the_standalone_result_as_is():
    legacy = {"status": "success", "board": "fixture-legacy", "persisted": True}
    output = run_optional_attempt(
        cohort=20, core_receipt=CORE, standalone_workable=lambda: legacy,
        approved=APPROVED, collectors={"workable": never, "breezy": never},
    )
    assert output is legacy


@pytest.mark.parametrize("mode", [False, True])
@pytest.mark.parametrize(
    "bad", [{"cohort": 19}, {"cohort": "20"}, {"marked_completed": False},
            {"fan_in_status": "partial"}, {"hpe_deferred": True}],
)
def test_incomplete_core_does_not_reserve_or_request(mode, bad):
    ledger = FixtureLedger()
    output = run_optional_attempt(
        cohort=20, core_receipt={**CORE, **bad}, standalone_workable=never,
        shared=mode, ledger=ledger, approved=APPROVED,
        collectors={"workable": never, "breezy": never},
    )
    assert output == {"status": "skipped_primary_not_completed"}
    assert not ledger.claimed and not ledger.proofs


def test_missing_shared_ledger_never_falls_back_to_standalone():
    assert shared(None, collector=never) == {
        "status": "skipped_shared_unconfigured", "completed": False,
    }


def test_concurrent_callers_dispatch_only_the_reserved_provider_and_board():
    ledger = FixtureLedger()
    ledger.verified_runs.add((20, BREEZY, "fixture-run"))
    calls = []
    ready = Barrier(2)

    def collect(cohort, slot):
        calls.append((cohort, slot))
        return result(cohort, slot)

    def compete(_):
        ready.wait(timeout=5)
        return shared(ledger, collector=collect)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(compete, range(2)))
    assert calls == [(20, BREEZY)] == [(c, s) for c, s, _ in ledger.proofs]
    assert sorted(outcome["status"] for outcome in outcomes) == [
        "skipped_no_shared_slot", "success",
    ]
    assert sum(outcome["completed"] for outcome in outcomes) == 1


@pytest.mark.parametrize("field", [{"board": "other"}, {"source": "workable"}, {"cohort": 19}])
def test_wrong_board_provider_or_cohort_never_confirms_and_cannot_reassign(field):
    ledger = FixtureLedger()
    with pytest.raises(ValueError, match="reserved cohort and board"):
        shared(ledger, collector=lambda c, s: result(c, s, **field))
    assert not ledger.proofs
    assert shared(ledger)["status"] == "skipped_no_shared_slot"


@pytest.mark.parametrize(
    ("reported", "probed"),
    [
        ({"status": "partial"}, False),
        ({"persisted": False}, False),
        ({"inventory_run_id": " "}, False),
        ({}, True),  # Success without independent inventory evidence is not completion.
    ],
)
def test_partial_or_unverified_observation_stays_consumed(reported, probed):
    ledger = FixtureLedger()
    assert shared(ledger, collector=lambda c, s: result(c, s, **reported))["completed"] is False
    assert bool(ledger.proofs) is probed
    assert shared(ledger)["status"] == "skipped_no_shared_slot"


def test_unreviewed_slot_does_not_request_or_complete():
    ledger = FixtureLedger(ReservedBoard("breezy", "not-approved"))
    with pytest.raises(ValueError, match="not approved"):
        shared(ledger)
    assert not ledger.proofs
