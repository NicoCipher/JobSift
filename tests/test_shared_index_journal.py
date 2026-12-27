"""Offline protected-checkpoint coordination with synthetic Git acknowledgments."""
import hashlib
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from test_shared_index_slot_checkpoint import _seed

from job_scout.storage.shared_index_checkpoint_encryption import seal_counter_checkpoint
from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_journal import (
    INITIAL_README_HEAD,
    JOURNAL_REF,
    REPOSITORY_ID,
    IndexCheckpointPin,
    IndexCheckpointRecord,
    IndexJournalHeld,
    IndexQuotaJournal,
)
from job_scout.storage.shared_index_quota import ProviderFloor
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan

NOW = datetime(2027, 1, 1, 10, tzinfo=UTC)


class JournalFixture:
    def __init__(self, key):
        self.record = IndexCheckpointRecord("a"*40,"b"*40,
            seal_counter_checkpoint(decode_counter_checkpoint(_seed()),key=key,
                repository_id=REPOSITORY_ID,ref=JOURNAL_REF,parent="b"*40))
        self.child = None
        self.mode = "ok"
        self.creations = 0

    def authorize_checkpoint(self, pin, *, operation):
        return operation in {"charge", "settle", "bootstrap_charge", "bootstrap_settle"}

    def read_checkpoint(self):
        if self.mode == "lost_readback" and self.record == self.child:
            raise RuntimeError("fictional transport error")
        if self.mode == "wrong_type" and self.record == self.child:
            class IncorrectRecord:
                def __eq__(self, other):
                    return True
                def __ne__(self, other):
                    return False
            return IncorrectRecord()
        return self.record

    def create_checkpoint(self, parent, ciphertext):
        self.creations += 1
        self.child = IndexCheckpointRecord(hashlib.sha256(ciphertext).hexdigest()[:40], parent, ciphertext)
        return self.child

    def advance_nonforce(self, parent, child):
        if self.mode == "conflict" or self.record.head != parent:
            return False
        self.record = self.child
        if self.mode == "lost_ack":
            raise RuntimeError("fictional transport error")
        return child == self.record.head

    def pin(self):
        return IndexCheckpointPin(self.record.head,self.record.parent,
                                  hashlib.sha256(self.record.ciphertext).hexdigest())


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.key=os.urandom(32)
        self.transport=JournalFixture(self.key)
        self.plan=SlotQuotaPlan(NOW,(PlannedQuotaAttempt("headcountlabs",2),))
        self.floor=ProviderFloor("2027-01-01","2027-01",0,0)

    def charge(self, journal, pin=None):
        return journal.charge(pin or self.transport.pin(),self.plan,key=self.key,now=NOW,floor=self.floor)

    def test_confirmed_charge_returns_one_accounting_receipt_without_egress(self):
        journal=IndexQuotaJournal(self.transport)
        pin=self.transport.pin()
        result=self.charge(journal,pin)
        self.assertEqual(len(result.reservations),1)
        self.assertFalse(result.admission_authority)
        self.assertEqual(result.checkpoint_head,self.transport.record.head)
        with self.assertRaises(IndexJournalHeld):
            self.charge(journal,pin)

    def test_unknown_commit_or_readback_returns_no_receipt(self):
        for mode in ("conflict","lost_ack","lost_readback","wrong_type"):
            with self.subTest(mode=mode):
                transport=JournalFixture(self.key)
                transport.mode=mode
                journal=IndexQuotaJournal(transport)
                pin=transport.pin()
                with self.assertRaises(IndexJournalHeld):
                    journal.charge(pin,self.plan,key=self.key,now=NOW,floor=self.floor)
                with self.assertRaises(IndexJournalHeld):
                    journal.charge(pin,self.plan,key=self.key,now=NOW,floor=self.floor)
                self.assertEqual(transport.creations,1)

    def test_wrong_pin_or_uninitialized_readme_held_without_creation(self):
        for pin in (IndexCheckpointPin("d"*40,"b"*40,"e"*64),
                    IndexCheckpointPin(INITIAL_README_HEAD,"b"*40,"d"*64)):
            with self.subTest(pin=pin), self.assertRaises(IndexJournalHeld):
                self.charge(IndexQuotaJournal(self.transport),pin)
        self.assertEqual(self.transport.creations,0)

    def test_authorization_failure_does_not_read(self):
        transport=Mock()
        transport.authorize_checkpoint.return_value=False
        with self.assertRaises(IndexJournalHeld):
            self.charge(IndexQuotaJournal(transport),self.transport.pin())
        transport.read_checkpoint.assert_not_called()

    def test_first_headcount_import_reads_exact_genesis_only(self):
        self.transport.record=IndexCheckpointRecord('a'*40,INITIAL_README_HEAD,
            seal_counter_checkpoint(decode_counter_checkpoint(_seed()),key=self.key,
                repository_id=REPOSITORY_ID,ref=JOURNAL_REF,parent=INITIAL_README_HEAD))
        result,floor=IndexQuotaJournal(self.transport).charge_first_headcount(self.transport.pin(),self.plan,key=self.key,now=NOW)
        self.assertEqual(floor,self.floor)
        self.assertEqual(len(result.reservations),1)
        self.assertFalse(result.admission_authority)
        with self.assertRaises(IndexJournalHeld):
            IndexQuotaJournal(self.transport).charge_first_headcount(self.transport.pin(),self.plan,key=self.key,now=NOW)

    def test_real_recurring_bootstrap_uses_durable_zero_record_reservation(self):
        tomorrow = NOW + timedelta(days=1)
        floor = ProviderFloor(tomorrow.date().isoformat(), tomorrow.strftime("%Y-%m"), 4, 1)
        planned = SlotQuotaPlan(tomorrow, self.plan.attempts)
        with self.assertRaises(IndexJournalHeld):
            IndexQuotaJournal(self.transport).continuity_bootstrap_charge(self.transport.pin(), key=self.key,
                now=tomorrow, standing_account_scope_verified=False)
        self.assertEqual(self.transport.creations, 0)
        charge = IndexQuotaJournal(self.transport).continuity_bootstrap_charge(self.transport.pin(), key=self.key,
            now=tomorrow, standing_account_scope_verified=True)
        self.assertEqual(len(charge.reservations), 1)
        self.assertTrue(charge.reservations[0].bootstrap)
        self.assertEqual(charge.reservations[0].max_records, 0)
        self.assertFalse(charge.admission_authority)
        replay = IndexQuotaJournal(self.transport).continuity_bootstrap_charge(self.transport.pin(), key=self.key,
            now=tomorrow, standing_account_scope_verified=True)
        self.assertFalse(replay.reservations)
        with self.assertRaises(IndexJournalHeld):
            IndexQuotaJournal(self.transport).charge_recurring_headcount(self.transport.pin(), planned, key=self.key,
                now=tomorrow, standing_account_scope_verified=True)
        settle = IndexQuotaJournal(self.transport).bootstrap_settle(self.transport.pin(), charge.reservations[0],
            key=self.key, actual_records=0, now=tomorrow, floor=floor)
        self.assertEqual(settle.settled_count, 1)
        permitted, exact_floor = IndexQuotaJournal(self.transport).charge_recurring_headcount(self.transport.pin(),
            planned, key=self.key, now=tomorrow, standing_account_scope_verified=True)
        self.assertEqual(exact_floor, floor)
        self.assertEqual(len(permitted.reservations), 1)
        reused, _ = IndexQuotaJournal(self.transport).charge_recurring_headcount(self.transport.pin(), planned,
            key=self.key, now=tomorrow, standing_account_scope_verified=True)
        self.assertFalse(reused.reservations)

    def test_bootstrap_receipt_requires_durable_commit_and_exact_settlement(self):
        tomorrow = NOW + timedelta(days=1)
        floor = ProviderFloor("2027-01-02", "2027-01", 300, 12)
        result = IndexQuotaJournal(self.transport).bootstrap_charge(
            self.transport.pin(), key=self.key, now=tomorrow, floor=floor)
        self.assertEqual(len(result.reservations), 1)
        self.assertFalse(result.admission_authority)
        blocked = IndexQuotaJournal(self.transport).charge(
            self.transport.pin(), SlotQuotaPlan(tomorrow, self.plan.attempts),
            key=self.key, now=tomorrow, floor=floor)
        self.assertEqual(blocked.reservations, ())
        settled = IndexQuotaJournal(self.transport).bootstrap_settle(
            self.transport.pin(), result.reservations[0], key=self.key, actual_records=0,
            now=tomorrow, floor=floor)
        self.assertEqual(settled.settled_count, 1)
        self.assertFalse(settled.admission_authority)
        allowed = IndexQuotaJournal(self.transport).charge(
            self.transport.pin(), SlotQuotaPlan(tomorrow, self.plan.attempts),
            key=self.key, now=tomorrow, floor=floor)
        self.assertEqual(len(allowed.reservations), 1)
