import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Lock

import pytest
from test_shard_fanin import PERSISTED, _artifact, _registry

from job_scout import inventory_refresh
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.optional_ats_v1.coordinator import ReservedBoard, run_optional_attempt

WORKABLE = ReservedBoard("workable", "fixture-workable")
BREEZY = ReservedBoard("breezy", "fixture-breezy")
APPROVED = {"workable": frozenset({WORKABLE.board}), "breezy": frozenset({BREEZY.board})}
CORE = {"cohort": 20, "marked_completed": True, "fan_in_status": "success", "hpe_deferred": False}


class FixtureLedger:
    """In-process coordinator double, not a production reservation implementation."""

    def __init__(self, slot=BREEZY, *, expected_receipt=CORE):
        self.slot = slot
        self.expected_receipt = expected_receipt
        self.claimed = set()
        self.verified_runs = set()
        self.proofs = []
        self.lock = Lock()

    def reserve(self, cohort, receipt, *, enabled):
        assert receipt is self.expected_receipt and enabled == {"workable", "breezy"}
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


@pytest.mark.parametrize("lose_reply", ["collector", "durable_completion"])
def test_lost_reply_keeps_shared_slot_consumed_without_another_provider(lose_reply):
    class LostReplyLedger(FixtureLedger):
        def complete(self, cohort, slot, inventory_run_id):
            assert super().complete(cohort, slot, inventory_run_id)
            raise OSError("simulated lost completion reply")

    ledger = FixtureLedger() if lose_reply == "collector" else LostReplyLedger()
    ledger.verified_runs.add((20, BREEZY, "fixture-run"))
    calls = []

    def collect(cohort, slot):
        calls.append((cohort, slot))
        if lose_reply == "collector":
            raise OSError("simulated lost collector reply")
        return result(cohort, slot)

    with pytest.raises(OSError, match="simulated lost"):
        shared(ledger, collector=collect)
    assert shared(ledger)["status"] == "skipped_no_shared_slot"
    assert calls == [(20, BREEZY)]
    assert bool(ledger.proofs) is (lose_reply == "durable_completion")


@pytest.mark.parametrize("requested", [WORKABLE, BREEZY], ids=["workable", "breezy-fixture"])
@pytest.mark.parametrize("partial", [False, True], ids=["authoritative", "partial"])
def test_native_disposable_fan_in_gates_the_dormant_pure_contract(tmp_path, requested, partial):
    repository = SQLiteRepository(tmp_path / "synthetic-core.sqlite3")
    schedule = InventoryRefreshScheduleStore(repository)
    cohort = schedule.next_due(now=PERSISTED).cohort
    _, registry, manifest = inventory_refresh.build_refresh_plan(
        registry=_registry(), cohort=cohort, shards={"greenhouse": 2},
    )
    artifacts = [
        _artifact(registry, manifest, "greenhouse-000", partial_board="a" if partial else None),
        _artifact(registry, manifest, "greenhouse-001", partial_board="a" if partial else None),
    ]
    report = persist_shard_artifacts(
        repository=repository, registry=registry, manifest=manifest,
        artifacts=artifacts, now=lambda: PERSISTED,
    )
    assert report.status == ("partial" if partial else "success")
    fan_in = tmp_path / "synthetic-report.json"
    fan_in.write_text(json.dumps({"fan_in": report.model_dump(mode="json")}), encoding="utf-8")
    receipt = inventory_refresh.complete_scheduled_cohort(
        repository=repository, cohort=cohort, fan_in_report=fan_in,
    )
    ledger = FixtureLedger(requested, expected_receipt=receipt)
    ledger.verified_runs.add((cohort, requested, "fixture-run"))
    calls = []

    def selected(cohort, slot):
        calls.append((cohort, slot))
        return result(cohort, slot)

    callbacks = {"workable": never, "breezy": never} | {requested.provider: selected}
    outcome = run_optional_attempt(
        cohort=cohort, core_receipt=receipt, standalone_workable=never,
        shared=True, ledger=ledger, approved=APPROVED, collectors=callbacks,
    )
    if partial:
        assert outcome == {"status": "skipped_primary_not_completed"}
        assert ledger.claimed == set() and not calls
        assert schedule.next_due(now=PERSISTED + timedelta(hours=1)).cohort == cohort
    else:
        assert outcome["completed"] is True
        assert calls == [(cohort, requested)]
        repeated = inventory_refresh.complete_scheduled_cohort(
            repository=repository, cohort=cohort, fan_in_report=fan_in,
        )
        assert repeated["marked_completed"] is False
        assert run_optional_attempt(
            cohort=cohort, core_receipt=repeated, standalone_workable=never,
            shared=True, ledger=ledger, approved=APPROVED, collectors=callbacks,
        ) == {"status": "skipped_primary_not_completed"}
        assert calls == [(cohort, requested)]


def test_native_workflow_keeps_only_the_standalone_workable_invocation():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/refresh-live-inventory.yml"
    ).read_text(encoding="utf-8")
    assert workflow.count("python -m job_scout.workable_canary_runner") == 1
    assert "validation.optional_ats_v1" not in workflow
    assert "breezy" not in workflow.casefold()
    persist = workflow.index("- name: Persist shared inventory")
    fan_in = workflow.index("python -m job_scout.inventory_refresh fan-in", persist)
    canary = workflow.index("- name: Collect one approved Workable board")
    deliver = workflow.index("- name: Deliver to active client profiles")
    assert persist < fan_in < canary < deliver
    assert "--schedule-completion-output refresh-result/schedule-complete.json" in workflow[persist:fan_in]
    assert 'if [ "$REFRESH_MODE" = scheduled ]; then' in workflow[persist:fan_in]
    assert "--primary-completion refresh-result/schedule-complete.json" in workflow[canary:deliver]
    assert "inventory_refresh schedule-complete" not in workflow
