"""Synthetic trusted-authority contract and actual pre-connect scheduler callback."""

from dataclasses import replace
from datetime import timedelta
from threading import Lock
from uuid import uuid4

import pytest
from test_neon_transfer_budget import EVIDENCE, NOW

from job_scout.neon_guarded_schedule import (
    ConsumedScheduleReservation,
    ScheduleAdmissionHeld,
    ScheduleOperationEnvelope,
    guarded_schedule_prepare,
)
from job_scout.neon_transfer_budget import transfer_admission
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.refresh_schedule import (
    InventoryRefreshScheduleStore,
    ScheduleRecoveryBlocked,
)
from job_scout.storage.sqlite import SQLiteRepository

SCOPE = ScheduleOperationEnvelope(
    repository_id="12345",
    repository_name="NicoCipher/JobSift",
    workflow_path=".github/workflows/refresh-live-inventory.yml",
    event_name="schedule",
    ref="refs/heads/main",
    run_id="98765",
    run_attempt=1,
    head_sha="a" * 40,
    org_id=EVIDENCE.org_id,
    project_id=EVIDENCE.project_id,
    period_start=EVIDENCE.period_start,
    period_end=EVIDENCE.period_end,
    operation_deadline=NOW + timedelta(minutes=5),
    operation_ceiling_bytes=100_000_000,
    operation="schedule-prepare",
    max_lag_hours=24,
    check_auto_proof_receipts=False,
)


class FakeAuthority:
    """Single-process stand-in only; production atomicity must be durable."""

    def __init__(self, expected=SCOPE, *, evidence=EVIDENCE, predecessor="b" * 64):
        self.expected = expected
        self.evidence = evidence
        self.predecessor = predecessor
        self.consumed = set()
        self.lock = Lock()
        self.calls = 0

    def consume_once(self, scope, now):
        with self.lock:
            self.calls += 1
            # The real authority would independently authenticate GitHub,
            # reconcile predecessor claims and account scope under its lock.
            key = (
                scope.repository_id,
                scope.workflow_path,
                scope.run_id,
                scope.run_attempt,
                scope.operation,
            )
            if (
                scope != self.expected
                or key in self.consumed
                or self.predecessor is None
                or transfer_admission(
                    self.evidence,
                    expected_org_id=self.expected.org_id,
                    expected_project_id=self.expected.project_id,
                    now=now,
                    operation_ceiling_bytes=scope.operation_ceiling_bytes,
                    operation_deadline=scope.operation_deadline,
                )
                != "eligible_for_reservation"
            ):
                return None
            self.consumed.add(key)
            return ConsumedScheduleReservation(
                scope,
                self.evidence,
                str(uuid4()),
                self.predecessor,
                now,
                scope.operation_ceiling_bytes,
                "consumed",
            )


def execute(authority, factory, *, scope=SCOPE, clock=lambda: NOW):
    return guarded_schedule_prepare(
        expected=scope, clock=clock, consume_once=authority, repository_factory=factory
    )


def must_not_connect(_scope):
    pytest.fail("guarded repository opened without exact consumed authority")


@pytest.mark.parametrize("scenario", ["idle", "due", "recover", "blocked"])
def test_actual_schedule_state_after_exact_single_use_admission(tmp_path, scenario):
    from job_scout.inventory_refresh import prepare_scheduled_cohort

    def setup(path):
        repo = SQLiteRepository(path)
        runs = InventoryRunStore(repo)
        schedule = InventoryRefreshScheduleStore(repo)
        anchor = (
            NOW
            if scenario == "idle"
            else NOW - timedelta(hours=30 if scenario in {"recover", "blocked"} else 1)
        )
        first = schedule.next_due(now=anchor)
        assert schedule.mark_completed(cohort=first.cohort, completed_at=anchor)
        if scenario == "blocked":
            runs.create(run_id="fixture-running", plan_id="fixture-plan", started_at=anchor)
        return repo

    baseline = setup(tmp_path / "baseline.sqlite3")
    guarded = setup(tmp_path / "guarded.sqlite3")
    authority = FakeAuthority()
    connections = []

    def factory(scope):
        assert scope == SCOPE and authority.consumed
        connections.append(scope)
        return guarded

    if scenario == "blocked":
        with pytest.raises(ScheduleRecoveryBlocked) as first:
            prepare_scheduled_cohort(repository=baseline, now=NOW, max_lag_hours=24)
        with pytest.raises(ScheduleRecoveryBlocked) as second:
            execute(authority.consume_once, factory)
        assert (first.value.active_count, first.value.lag_hours, first.value.limit_hours) == (
            second.value.active_count,
            second.value.lag_hours,
            second.value.limit_hours,
        )
    else:
        result = execute(authority.consume_once, factory)
        assert result == prepare_scheduled_cohort(repository=baseline, now=NOW, max_lag_hours=24)
        assert result["should_run"] == (scenario != "idle")
        assert result["recovery"]["recovered"] == (scenario == "recover")
    assert len(connections) == 1 and len(authority.consumed) == 1
    with pytest.raises(ScheduleAdmissionHeld):
        execute(authority.consume_once, must_not_connect)
    assert authority.calls == 2 and len(connections) == 1 and len(authority.consumed) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"repository_id": "222"},
        {"run_id": "777"},
        {"run_attempt": 2},
        {"head_sha": "f" * 40},
        {"workflow_path": ".github/workflows/other.yml"},
        {"event_name": "workflow_dispatch"},
        {"ref": "refs/heads/other"},
        {"project_id": "another-project"},
        {"org_id": "another-org"},
        {"period_end": SCOPE.period_end + timedelta(days=1)},
        {"operation_deadline": SCOPE.operation_deadline + timedelta(seconds=1)},
        {"operation_ceiling_bytes": 100_000_001},
        {"operation": "wrong"},
        {"max_lag_hours": 25},
        {"check_auto_proof_receipts": True},
    ],
)
def test_foreign_or_changed_immutable_claim_cannot_connect(changes):
    authority = FakeAuthority()
    claim = authority.consume_once(SCOPE, NOW)
    bad = replace(claim, envelope=replace(SCOPE, **changes))
    with pytest.raises(ScheduleAdmissionHeld):
        execute(lambda *_: bad, must_not_connect)


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "canceled"},
        {"state": "reserved"},
        {"reserved_bytes": 100_000_001},
        {"reserved_bytes": True},
        {"reservation_id": "not-a-uuid"},
        {"predecessor_checkpoint_sha256": None},
        {"predecessor_checkpoint_sha256": "0" * 64},
        {"claimed_at": NOW - timedelta(seconds=1)},
        {"claimed_at": NOW + timedelta(seconds=1)},
        {"evidence": replace(EVIDENCE, used_bytes=EVIDENCE.used_bytes + 1)},
        # A consumed receipt valid only under the former 4.7 GB ceiling.
        {"evidence": replace(EVIDENCE, used_bytes=4_500_000_000)},
        {
            "evidence": replace(
                EVIDENCE,
                captured_at=NOW - timedelta(minutes=16),
                metadata_updated_at=NOW - timedelta(minutes=16),
            )
        },
        {"evidence": replace(EVIDENCE, outstanding_complete=False)},
    ],
)
def test_claims_without_exact_consumed_state_proof_time_or_budget_hold(changes):
    claim = FakeAuthority().consume_once(SCOPE, NOW)
    with pytest.raises(ScheduleAdmissionHeld):
        execute(lambda *_: replace(claim, **changes), must_not_connect)


@pytest.mark.parametrize("invalid", [None, True, "eligible_for_reservation", {}])
def test_no_permit_or_caller_flag_cannot_connect(invalid):
    with pytest.raises(ScheduleAdmissionHeld):
        execute(lambda *_: invalid, must_not_connect)


def test_bad_authority_or_missing_predecessor_and_expiry_fail_closed():
    def broken(*_):
        raise RuntimeError("PRIVATE_SYNTHETIC_AUTHORITY_ERROR")

    for authority in (
        None,
        broken,
        FakeAuthority(predecessor=None).consume_once,
        FakeAuthority(evidence=replace(EVIDENCE, used_bytes=EVIDENCE.used_bytes + 1)).consume_once,
    ):
        with pytest.raises(ScheduleAdmissionHeld, match="schedule transfer admission held"):
            execute(authority, must_not_connect)
    moment = iter([NOW, SCOPE.operation_deadline])
    admitted = FakeAuthority()
    with pytest.raises(ScheduleAdmissionHeld):
        execute(admitted.consume_once, must_not_connect, clock=lambda: next(moment))
    assert len(admitted.consumed) == 1  # Expiry cannot release an uncertain consumption.


def test_failed_repository_open_keeps_reservation_and_never_retries():
    authority = FakeAuthority()
    calls = []

    def fail(scope):
        calls.append(scope)
        raise OSError("PRIVATE_SYNTHETIC_BACKEND_ERROR")

    with pytest.raises(ScheduleAdmissionHeld, match="reserved scheduler operation failed") as error:
        execute(authority.consume_once, fail)
    assert "PRIVATE" not in str(error.value) and len(calls) == 1 and len(authority.consumed) == 1
    with pytest.raises(ScheduleAdmissionHeld):
        execute(authority.consume_once, must_not_connect)


@pytest.mark.parametrize(
    "changes",
    [
        {"repository_name": "other/repository"},
        {"run_attempt": 2},
        {"run_id": "0"},
        {"workflow_path": "another-workflow.yml"},
        {"event_name": "workflow_dispatch"},
        {"ref": "refs/heads/other"},
        {"head_sha": "0" * 40},
        {"operation": "other"},
        {"period_start": SCOPE.period_start - timedelta(days=1)},
        {"operation_deadline": SCOPE.period_end},
        {"operation_deadline": NOW},
        {"operation_ceiling_bytes": False},
        {"operation_ceiling_bytes": 4_000_000_001},
        {"operation_ceiling_bytes": 4_700_000_000},
        {"check_auto_proof_receipts": "true"},
    ],
)
def test_invalid_expected_runtime_is_held_before_authority(changes):
    def unexpected(*_):
        pytest.fail("invalid runtime reached reservation authority")

    with pytest.raises(ScheduleAdmissionHeld):
        execute(unexpected, must_not_connect, scope=replace(SCOPE, **changes))


def test_concurrent_fake_authority_consumption_admits_only_one_constructor(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    repo = SQLiteRepository(tmp_path / "concurrent.sqlite3")
    InventoryRunStore(repo)
    authority = FakeAuthority()
    calls = []

    def factory(scope):
        calls.append(scope)
        return repo

    def worker():
        try:
            execute(authority.consume_once, factory)
            return "executed"
        except ScheduleAdmissionHeld:
            return "held"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: worker(), range(2)))
    assert sorted(outcomes) == ["executed", "held"]
    assert len(calls) == 1 and authority.calls == 2 and len(authority.consumed) == 1
