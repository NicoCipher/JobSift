"""Offline only: fake immutable CAS and actual disposable schedule path."""

import hashlib
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from uuid import uuid4

from job_scout.neon_guarded_schedule import (
    ScheduleAdmissionHeld,
    ScheduleOperationEnvelope,
    guarded_schedule_prepare,
    shared_schedule_consumer,
)
from job_scout.neon_transfer_budget import (
    SharedTransferClaim,
    SharedTransferState,
    TransferEvidence,
    propose_shared_transfer,
)
from job_scout.neon_transfer_journal import (
    JournalRecord,
    JournalScope,
    PinnedJournalPredecessor,
    SharedTransferJournal,
    _decode_state,
    _encode_state,
)
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
START, END = datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)
SCOPE = JournalScope("1356268330", "NicoCipher/JobSift", "refs/heads/fixture-transfer-journal",
                     "fixture-org", "fixture-project")
KEY = bytes([17]) * 32
EVIDENCE = TransferEvidence(
    org_id=SCOPE.org_id, project_id=SCOPE.project_id, period_start=START, period_end=END,
    captured_at=NOW, metadata_updated_at=NOW, telemetry_confirmed=True,
    account_scope_confirmed=True, outstanding_complete=True, other_consumers_accounted=True,
    limit_bytes=5_000_000_000, used_bytes=3_700_000_000, outstanding_bytes=100_000_000,
)
STATE = SharedTransferState(SCOPE.org_id, SCOPE.project_id, START, END, NOW, NOW,
                            EVIDENCE.used_bytes, EVIDENCE.outstanding_bytes, ())
SCHEDULE = ScheduleOperationEnvelope(
    repository_id=SCOPE.repository_id, repository_name=SCOPE.repository_name,
    workflow_path=".github/workflows/refresh-live-inventory.yml", event_name="schedule",
    ref="refs/heads/main", run_id="1001", run_attempt=1, head_sha="a" * 40,
    org_id=SCOPE.org_id, project_id=SCOPE.project_id, period_start=START, period_end=END,
    operation_deadline=NOW + timedelta(minutes=5), operation_ceiling_bytes=100_000_000,
    operation="schedule-prepare", max_lag_hours=24, check_auto_proof_receipts=False,
)


def claim(run_id="1001", consumer="automatic", amount=100_000_000):
    routes = {
        "automatic": (".github/workflows/refresh-live-inventory.yml", "schedule", "schedule-prepare"),
        "manual": (".github/workflows/client-delivery-control.yml", "workflow_dispatch", "client-delivery-control"),
        "maintenance": (".github/workflows/database-maintenance.yml", "schedule", "database-maintenance"),
    }
    workflow, event, operation = routes[consumer]
    return SharedTransferClaim(
        repository_id=SCOPE.repository_id, workflow_path=workflow, event_name=event,
        ref="refs/heads/main", run_id=run_id, run_attempt=1, head_sha="a" * 40,
        consumer=consumer, operation=operation, parameters_sha256="b" * 64,
        org_id=SCOPE.org_id, project_id=SCOPE.project_id, period_start=START, period_end=END,
        operation_deadline=NOW + timedelta(minutes=5), operation_ceiling_bytes=amount,
    )


def pin_for(record):
    # Independent fake protected checkpoint, never a real runtime pin issuer.
    return PinnedJournalPredecessor(record.head_sha, record.parent_sha, hashlib.sha256(record.ciphertext).hexdigest())


class FakeCAS:
    def __init__(self, *, state=STATE, barrier=None, mode=None):
        self.lock = Lock()
        self.head = JournalRecord("c" * 40, "d" * 40, _encode_state(state, SCOPE, "d" * 40, KEY, NOW))
        self.records = {self.head.head_sha: self.head}
        self.barrier = barrier
        self.mode = mode
        self.creates = self.advances = self.reads = 0

    def authorize_claim(self, scope, pin, operation, now):
        # Synthetic independently approved exact scope only.
        return scope == SCOPE and type(pin) is PinnedJournalPredecessor and type(operation) is SharedTransferClaim

    def read_head(self, scope):
        assert scope == SCOPE
        with self.lock:
            self.reads += 1
            if self.mode == "lost-readback" and self.advances:
                raise OSError("synthetic uncertain response")
            return self.head

    def create_child(self, scope, parent, ciphertext):
        assert scope == SCOPE and type(ciphertext) is bytes
        child = JournalRecord(hashlib.sha1(parent.encode() + ciphertext, usedforsecurity=False).hexdigest(), parent, ciphertext)
        with self.lock:
            self.creates += 1
            self.records[child.head_sha] = child
        if self.barrier:
            self.barrier.wait(timeout=5)
        return child

    def advance_nonforce(self, scope, expected, child):
        assert scope == SCOPE
        with self.lock:
            self.advances += 1
            if self.mode == "denied" or self.head.head_sha != expected or self.records[child].parent_sha != expected:
                return False
            self.head = self.records[child]
            if self.mode == "lost-cas":
                raise OSError("synthetic lost CAS acknowledgement")
            return True


class SharedJournalTests(unittest.TestCase):
    def pure(self, state=STATE, operation=None, evidence=EVIDENCE, now=NOW):
        return propose_shared_transfer(state, evidence, operation or claim(), now=now, reservation_id=str(uuid4()))

    def test_existing_cap_full_debit_and_no_cross_consumer_refund(self):
        first = self.pure()
        self.assertEqual(first.evidence_before_debit.outstanding_bytes, 100_000_000)
        second = self.pure(first.state, claim("1002", "manual"))
        self.assertEqual(second.evidence_before_debit.outstanding_bytes, 200_000_000)
        self.assertEqual(sum(d.reserved_bytes for d in second.state.debits), 200_000_000)
        self.assertIsNone(self.pure(second.state, claim("1003", "maintenance", 1)))
        # Decreased reported meter or expired operations never refund debit.
        lower = replace(EVIDENCE, used_bytes=0, outstanding_bytes=0)
        self.assertIsNone(self.pure(second.state, claim("1003", "maintenance", 1), lower))
        self.assertIsNone(self.pure(first.state, claim("1001", "manual", 1)))
        self.assertIsNone(self.pure(STATE, claim(amount=200_000_001)))

    def test_month_scope_stale_or_legacy_cap_do_not_admit(self):
        for operation in (
            replace(claim(), org_id="other"), replace(claim(), run_attempt=2),
            replace(claim(), workflow_path=".github/workflows/other.yml"),
            replace(claim(), consumer="manual"), replace(claim(), ref="refs/heads/other"),
            replace(claim(), operation_deadline=NOW), replace(claim(), operation_deadline=END),
        ):
            self.assertIsNone(self.pure(operation=operation))
        high = self.pure(evidence=replace(EVIDENCE, used_bytes=4_500_000_000))
        self.assertIsNone(high.debit)
        self.assertEqual(high.state.provider_used_floor, 4_500_000_000)
        for evidence in (
            replace(EVIDENCE, other_consumers_accounted=False),
            replace(EVIDENCE, captured_at=NOW - timedelta(minutes=1)),
            replace(EVIDENCE, metadata_updated_at=NOW - timedelta(minutes=1)),
        ):
            self.assertIsNone(self.pure(evidence=evidence))
        # Even an otherwise well-shaped new-month meter cannot erase old debit.
        later = END + timedelta(minutes=1)
        new_end = datetime(2027, 2, 1, tzinfo=UTC)
        new = replace(EVIDENCE, period_start=END, period_end=new_end, captured_at=later,
                      metadata_updated_at=later, used_bytes=0, outstanding_bytes=0)
        op = replace(claim(), period_start=END, period_end=new_end, operation_deadline=later + timedelta(minutes=2))
        self.assertIsNone(self.pure(self.pure().state, op, new, later))

    def test_two_independent_writers_one_winner_and_shared_next_debit(self):
        store = FakeCAS(barrier=Barrier(2))
        pin = pin_for(store.head)

        def consume(operation):
            # Distinct independent adapter instances share only the fake CAS.
            journal = SharedTransferJournal(SCOPE, KEY, store)
            return journal.consume(pin=pin, claim=operation, evidence=EVIDENCE, now=NOW)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(consume, (claim(), claim("1002", "manual"))))
        self.assertEqual(sum(item is not None for item in results), 1)
        self.assertEqual((store.creates, store.advances), (2, 2))
        current = _decode_state(store.head, SCOPE, KEY, NOW)
        self.assertEqual(len(current.debits), 1)
        store.barrier = None
        journal = SharedTransferJournal(SCOPE, KEY, store)
        self.assertIsNotNone(journal.consume(pin=pin_for(store.head), claim=claim("1003", "maintenance"),
                                             evidence=EVIDENCE, now=NOW))
        self.assertIsNone(journal.consume(pin=pin_for(store.head), claim=claim("1004", "manual", 1),
                                          evidence=EVIDENCE, now=NOW))
        self.assertEqual(len(_decode_state(store.head, SCOPE, KEY, NOW).debits), 2)

    def test_unknown_commit_and_readback_retain_debit_no_repeat(self):
        for mode in ("lost-cas", "lost-readback"):
            store = FakeCAS(mode=mode)
            journal = SharedTransferJournal(SCOPE, KEY, store)
            pin = pin_for(store.head)
            self.assertIsNone(journal.consume(pin=pin, claim=claim(), evidence=EVIDENCE, now=NOW))
            self.assertEqual((store.creates, store.advances), (1, 1))
            self.assertEqual(len(_decode_state(store.head, SCOPE, KEY, NOW).debits), 1)
            store.mode = None
            for replay_pin in (pin, pin_for(store.head)):
                self.assertIsNone(journal.consume(pin=replay_pin, claim=claim(), evidence=EVIDENCE, now=NOW))
            self.assertEqual((store.creates, store.advances), (1, 1))

    def test_wrong_pin_scope_ciphertext_rollback_and_no_implicit_genesis(self):
        store = FakeCAS()
        journal = SharedTransferJournal(SCOPE, KEY, store)
        pin = pin_for(store.head)
        for bad in (replace(pin, parent_sha="e" * 40), replace(pin, ciphertext_sha256="f" * 64)):
            self.assertIsNone(journal.consume(pin=bad, claim=claim(), evidence=EVIDENCE, now=NOW))
        self.assertIsNone(SharedTransferJournal(SCOPE, bytes([19]) * 32, store).consume(
            pin=pin, claim=claim(), evidence=EVIDENCE, now=NOW))
        self.assertIsNone(journal.consume(pin=pin, claim=replace(claim(), project_id="foreign"),
                                          evidence=EVIDENCE, now=NOW))
        self.assertEqual(store.creates, 0)
        # Even a pin matching corrupted bytes is not authenticated plaintext.
        old = store.head
        sealed = old.ciphertext
        store.head = replace(old, ciphertext=sealed[:-1] + bytes([sealed[-1] ^ 1]))
        self.assertIsNone(journal.consume(pin=pin_for(store.head), claim=claim(), evidence=EVIDENCE, now=NOW))
        self.assertEqual(store.creates, 0)
        store.head = old
        self.assertIsNotNone(journal.consume(pin=pin, claim=claim(), evidence=EVIDENCE, now=NOW))
        expected_new = pin_for(store.head)
        store.head = old
        self.assertIsNone(journal.consume(pin=expected_new, claim=claim("1002", "manual"),
                                          evidence=EVIDENCE, now=NOW))
        store.head = None
        self.assertIsNone(journal.consume(pin=expected_new, claim=claim("1002", "manual"),
                                          evidence=EVIDENCE, now=NOW))
        self.assertEqual(store.creates, 1)

    def test_actual_schedule_callback_no_factory_on_unknown_or_duplicate(self):
        from job_scout.inventory_refresh import prepare_scheduled_cohort
        from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore

        def setup(path):
            repo = SQLiteRepository(path)
            schedule = InventoryRefreshScheduleStore(repo)
            first = schedule.next_due(now=NOW - timedelta(hours=1))
            self.assertTrue(schedule.mark_completed(cohort=first.cohort, completed_at=NOW - timedelta(hours=1)))
            return repo

        with TemporaryDirectory() as directory:
            baseline = setup(Path(directory) / "baseline.sqlite")
            guarded = setup(Path(directory) / "guarded.sqlite")
            expected = prepare_scheduled_cohort(repository=baseline, now=NOW, max_lag_hours=24)
            for mode in ("denied", "lost-cas", "lost-readback", None):
                store = FakeCAS(mode=mode)
                journal = SharedTransferJournal(SCOPE, KEY, store)
                calls = []

                def factory(envelope, *, store=store, calls=calls):
                    # Verify the full durable debit before first factory call.
                    self.assertEqual(envelope, SCHEDULE)
                    self.assertEqual(len(_decode_state(store.head, SCOPE, KEY, NOW).debits), 1)
                    calls.append(envelope)
                    return guarded

                def invoke(*, journal=journal, store=store):
                    return guarded_schedule_prepare(
                        expected=SCHEDULE, clock=lambda: NOW,
                        consume_once=shared_schedule_consumer(expected=SCHEDULE, journal=journal,
                            predecessor=pin_for(store.head), evidence=EVIDENCE),
                        repository_factory=factory,
                    )

                if mode:
                    with self.assertRaises(ScheduleAdmissionHeld):
                        invoke()
                    self.assertEqual(calls, [])
                else:
                    self.assertEqual(invoke(), expected)
                    self.assertEqual(calls, [SCHEDULE])
                    with self.assertRaises(ScheduleAdmissionHeld):
                        invoke()
                    self.assertEqual(calls, [SCHEDULE])


    def test_expiry_after_committed_cas_holds_before_schedule_factory(self):
        store = FakeCAS()
        journal = SharedTransferJournal(SCOPE, KEY, store)
        clock = iter((NOW, SCHEDULE.operation_deadline + timedelta(seconds=1)))
        calls = []
        with self.assertRaises(ScheduleAdmissionHeld):
            guarded_schedule_prepare(
                expected=SCHEDULE, clock=lambda: next(clock),
                consume_once=shared_schedule_consumer(expected=SCHEDULE, journal=journal,
                    predecessor=pin_for(store.head), evidence=EVIDENCE),
                repository_factory=lambda *_: calls.append("forbidden"),
            )
        self.assertEqual(calls, [])
        self.assertEqual((store.creates, store.advances), (1, 1))
        self.assertEqual(len(_decode_state(store.head, SCOPE, KEY, NOW).debits), 1)


    def test_overcap_observation_is_durable_before_later_lower_meter(self):
        for mode in (None, "lost-cas", "lost-readback"):
            store = FakeCAS(mode=mode)
            journal = SharedTransferJournal(SCOPE, KEY, store)
            high = replace(EVIDENCE, used_bytes=4_100_000_000)
            calls = []
            with self.assertRaises(ScheduleAdmissionHeld):
                guarded_schedule_prepare(
                    expected=SCHEDULE, clock=lambda: NOW,
                    consume_once=shared_schedule_consumer(expected=SCHEDULE, journal=journal,
                        predecessor=pin_for(store.head), evidence=high),
                    repository_factory=lambda *_, calls=calls: calls.append("forbidden"),
                )
            self.assertEqual(calls, [])
            self.assertEqual((store.creates, store.advances), (1, 1))
            blocked = _decode_state(store.head, SCOPE, KEY, NOW)
            self.assertEqual(blocked.provider_used_floor, 4_100_000_000)
            self.assertEqual(blocked.debits, ())
            store.mode = None
            later = NOW + timedelta(seconds=1)
            lower = replace(EVIDENCE, captured_at=later, metadata_updated_at=later)
            self.assertIsNone(journal.consume(pin=pin_for(store.head), claim=claim("2000", "manual"),
                                              evidence=lower, now=later))
            blocked = _decode_state(store.head, SCOPE, KEY, later)
            self.assertEqual(blocked.provider_used_floor, 4_100_000_000)
            self.assertEqual(blocked.debits, ())
            # Missing-completeness or older evidence cannot move the
            # checkpoint, even if it reports a higher number.
            before = store.head
            for bad in (replace(high, outstanding_complete=False), high):
                self.assertIsNone(journal.consume(pin=pin_for(store.head), claim=claim("2001", "maintenance"),
                                                  evidence=bad, now=later))
            self.assertEqual(store.head, before)

    def test_concurrent_overcap_observations_one_checkpoint_never_permit(self):
        store = FakeCAS(barrier=Barrier(2))
        pin = pin_for(store.head)
        operations = (claim("3001", "manual"), claim("3002", "maintenance"))

        def observe(pair):
            operation, used = pair
            journal = SharedTransferJournal(SCOPE, KEY, store)
            return journal.consume(pin=pin, claim=operation,
                evidence=replace(EVIDENCE, used_bytes=used), now=NOW)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(observe, zip(operations, (4_100_000_000, 4_200_000_000))))
        self.assertEqual(results, [None, None])
        self.assertEqual((store.creates, store.advances), (2, 2))
        state = _decode_state(store.head, SCOPE, KEY, NOW)
        self.assertIn(state.provider_used_floor, {4_100_000_000, 4_200_000_000})
        self.assertEqual(state.debits, ())
        store.barrier = None
        journal = SharedTransferJournal(SCOPE, KEY, store)
        self.assertIsNone(journal.consume(pin=pin_for(store.head), claim=claim("3003"),
                                          evidence=EVIDENCE, now=NOW))
        self.assertEqual(len(_decode_state(store.head, SCOPE, KEY, NOW).debits), 0)
