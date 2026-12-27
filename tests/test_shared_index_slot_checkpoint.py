"""Offline exact-plan accounting against the original quota writer."""
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_quota import (
    MONTHLY_RECORD_CAP,
    ProviderFloor,
    QuotaDenial,
    RunScope,
    SharedIndexQuota,
    _decode,
)
from job_scout.storage.shared_index_slot_checkpoint import (
    PlannedQuotaAttempt,
    SlotQuotaPlan,
    _export,
    propose_daily_bootstrap_charge,
    propose_daily_bootstrap_settlement,
    propose_slot_charge,
    propose_slot_settlement,
)
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2027, 1, 1, 10, tzinfo=UTC)


def _floor(at=NOW, records=0):
    return ProviderFloor(at.date().isoformat(), at.strftime("%Y-%m"), records, 0)


def _seed():
    with TemporaryDirectory() as root:
        store = SourceDiscoveryStore(SQLiteRepository(Path(root) / "quota.db"))
        guard = SharedIndexQuota(store, clock=lambda: NOW)
        scope = RunScope(NOW.date().isoformat() + ":" + str(uuid4()), 0, 1)
        permit = guard.reserve(scope, ordinal=0, source="headcountlabs", max_records=0,
                               floor=_floor(), bootstrap=True, require_bootstrapped=True)
        assert permit and guard.settle(permit, actual_records=0, floor=_floor())
        return _export(store)


def _state(checkpoint):
    return _decode(next(row.crawl_id for row in decode_counter_checkpoint(checkpoint)
                        if row.query_id == "__state__"), 1024)


class SharedSlotCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.initial = _seed()
        self.plan = SlotQuotaPlan(NOW, (PlannedQuotaAttempt("headcountlabs", 10),
                                       PlannedQuotaAttempt("pegel", 5)))

    def test_precharge_and_exact_settlement_preserve_unknown(self):
        proposal = propose_slot_charge(self.initial, self.plan, now=NOW, floor=_floor())
        self.assertFalse(proposal.admission_authority)
        self.assertIsNone(proposal.denial)
        self.assertEqual(len(proposal.reservations), 2)
        charged = _state(proposal.checkpoint)
        self.assertEqual((charged["hcl_pending"], charged["pegel_pending"]), (10, 5))
        self.assertEqual(_state(self.initial)["pending_attempts"], 0)
        settled = propose_slot_settlement(
            proposal.checkpoint, ((proposal.reservations[0], 4),), now=NOW, floor=_floor())
        self.assertEqual((settled.settled_count, settled.held_count), (1, 0))
        after = _state(settled.checkpoint)
        self.assertEqual((after["hcl_confirmed"], after["pegel_pending"]), (4, 5))
        self.assertEqual(after["pending_attempts"], 1)
        replay = propose_slot_charge(settled.checkpoint, self.plan, now=NOW, floor=_floor())
        self.assertEqual(replay.denial, QuotaDenial.REPLAY_OR_ORDER)
        self.assertEqual(replay.reservations, ())
        self.assertEqual(_state(replay.checkpoint), after)

    def test_partial_charge_denial_never_exposes_receipts(self):
        proposed = propose_slot_charge(self.initial, self.plan, now=NOW,
                                       floor=_floor(records=MONTHLY_RECORD_CAP-10))
        self.assertEqual(proposed.denial, QuotaDenial.MONTHLY_RECORD_CAP)
        self.assertEqual(proposed.reservations, ())
        self.assertEqual(_state(proposed.checkpoint)["hcl_pending"], 0)
        self.assertEqual(_state(proposed.checkpoint)["pending_attempts"], 0)
        self.assertEqual(len(decode_counter_checkpoint(proposed.checkpoint)),
                         len(decode_counter_checkpoint(self.initial)))
        self.assertEqual(_state(proposed.checkpoint)["provider_records"], MONTHLY_RECORD_CAP-10)

    def test_invalid_plan_and_expired_scope(self):
        for plan in (SlotQuotaPlan(NOW, (PlannedQuotaAttempt("headcountlabs", 61),)),
                     SlotQuotaPlan(NOW, (PlannedQuotaAttempt("yubhub", 1),)),
                     SlotQuotaPlan(NOW, (PlannedQuotaAttempt("pegel", True),)),
                     SlotQuotaPlan(NOW-timedelta(hours=1), self.plan.attempts)):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                propose_slot_charge(self.initial, plan, now=NOW, floor=_floor())

    def test_overrun_persists_halt_and_replay_is_held(self):
        charge = propose_slot_charge(self.initial, self.plan, now=NOW, floor=_floor())
        result = propose_slot_settlement(
            charge.checkpoint, ((charge.reservations[0], 11),), now=NOW, floor=_floor())
        self.assertEqual((result.settled_count, result.held_count), (0, 1))
        state = _state(result.checkpoint)
        self.assertTrue(state["halted"])
        self.assertEqual(state["hcl_confirmed"], 11)
        self.assertEqual(state["pegel_pending"], 5)
        repeated = propose_slot_settlement(
            result.checkpoint, ((charge.reservations[0], 11),), now=NOW, floor=_floor())
        self.assertEqual(_state(repeated.checkpoint), state)

    def test_daily_bootstrap_preserves_pending_and_requires_exact_settlement(self):
        before = propose_slot_charge(self.initial, self.plan, now=NOW, floor=_floor())
        new_day = NOW + timedelta(days=1)
        floor = _floor(new_day, records=300)
        charged = propose_daily_bootstrap_charge(before.checkpoint, now=new_day, floor=floor)
        self.assertFalse(charged.admission_authority)
        self.assertEqual(len(charged.reservations), 1)
        permit = charged.reservations[0]
        self.assertTrue(permit.bootstrap)
        self.assertEqual(_state(charged.checkpoint)["hcl_pending"], 10)
        self.assertEqual(_state(charged.checkpoint)["provider_records"], 300)
        retry = propose_daily_bootstrap_charge(charged.checkpoint, now=new_day, floor=floor)
        self.assertEqual(retry.reservations, ())
        self.assertEqual(retry.denial, QuotaDenial.BOOTSTRAP_HELD)
        next_plan = SlotQuotaPlan(new_day, self.plan.attempts)
        blocked = propose_slot_charge(charged.checkpoint, next_plan, now=new_day, floor=floor)
        self.assertEqual(blocked.reservations, ())
        settled = propose_daily_bootstrap_settlement(charged.checkpoint, permit, actual_records=0,
                                                     now=new_day, floor=floor)
        self.assertEqual(settled.settled_count, 1)
        self.assertEqual(_state(settled.checkpoint)["hcl_pending"], 10)
        after = propose_slot_charge(settled.checkpoint, next_plan, now=new_day, floor=floor)
        self.assertEqual(len(after.reservations), 2)
        duplicate = propose_daily_bootstrap_charge(settled.checkpoint, now=new_day, floor=floor)
        self.assertEqual(duplicate.reservations, ())

    def test_remote_configuration_is_held_before_repository_creation(self):
        with patch.dict("os.environ", {"TURSO_DATABASE_URL": "fixture-remote-sentinel"}), patch(
                "job_scout.storage.shared_index_slot_checkpoint.SQLiteRepository") as repository:
            with self.assertRaises(ValueError):
                propose_daily_bootstrap_charge(self.initial, now=NOW, floor=_floor())
            repository.assert_not_called()

    def test_bootstrap_rejects_empty_predecessor_and_duplicate_ready_marker(self):
        with self.assertRaises(ValueError):
            propose_daily_bootstrap_charge(b"", now=NOW, floor=_floor())
        duplicate = propose_daily_bootstrap_charge(self.initial, now=NOW, floor=_floor())
        self.assertEqual(duplicate.reservations, ())
        self.assertEqual(duplicate.checkpoint, self.initial)

    def test_cross_month_unknown_remains_reserved(self):
        charge = propose_slot_charge(self.initial, self.plan, now=NOW, floor=_floor())
        next_month = datetime(2027, 2, 1, 10, tzinfo=UTC)
        settled = propose_slot_settlement(
            charge.checkpoint, ((charge.reservations[0], 2),), now=next_month, floor=_floor(next_month))
        self.assertEqual(settled.held_count, 1)
        self.assertEqual(_state(settled.checkpoint)["hcl_pending"], 10)
        self.assertEqual(_state(settled.checkpoint)["pegel_pending"], 5)


if __name__ == "__main__":
    unittest.main()
