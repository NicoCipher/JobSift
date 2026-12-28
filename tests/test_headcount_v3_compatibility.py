"""Existing Headcount-only hosted transitions on a genuinely migrated image."""
from dataclasses import replace
from datetime import timedelta

import pytest
from test_shared_index_journal import JournalFixture
from test_shared_index_reset_migration import JAN
from test_shared_index_v3_slots import _admission, _setup, _state

from job_scout.storage.shared_index_checkpoint_encryption import (
    open_counter_checkpoint,
    seal_counter_checkpoint,
)
from job_scout.storage.shared_index_counter_snapshot import (
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_journal import (
    JOURNAL_REF,
    REPOSITORY_ID,
    IndexCheckpointRecord,
    IndexJournalHeld,
    IndexQuotaJournal,
)
from job_scout.storage.shared_index_quota import ProviderFloor, QuotaDenial
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan
from job_scout.storage.shared_index_v3_slot_checkpoint import (
    propose_v3_slot_charge,
    propose_v3_slot_settlement,
)
from job_scout.storage.shared_quota_v2_preview import ProposedSource


def test_existing_headcount_journal_operations_after_real_fixture_migration(monkeypatch):
    checkpoint, floor = _setup(monkeypatch)
    # Previous hourly sources already used their real shared budget.
    other_plan = SlotQuotaPlan(JAN.replace(minute=0), (
        PlannedQuotaAttempt("yubhub", 10), PlannedQuotaAttempt("pegel", 10),
    ))
    others = propose_v3_slot_charge(checkpoint, other_plan, now=JAN, floor=floor,
                                    admission=_admission(other_plan, JAN))
    checkpoint = propose_v3_slot_settlement(
        others.checkpoint, tuple((r, 2) for r in others.reservations), now=JAN, floor=floor
    ).checkpoint
    key = b"x" * 32
    fixture = JournalFixture(key)
    fixture.record = IndexCheckpointRecord("a" * 40, "b" * 40, seal_counter_checkpoint(
        decode_counter_checkpoint(checkpoint), key=key, repository_id=REPOSITORY_ID,
        ref=JOURNAL_REF, parent="b" * 40,
    ))

    def current():
        return _state(encode_counter_checkpoint(open_counter_checkpoint(
            fixture.record.ciphertext, key=key, repository_id=REPOSITORY_ID, ref=JOURNAL_REF,
            parent=fixture.record.parent,
        )))

    now = JAN + timedelta(hours=1)
    plan = SlotQuotaPlan(now.replace(minute=0), (PlannedQuotaAttempt("headcountlabs", 50),))
    admission = _admission(plan, now)
    for invalid in (None, replace(admission, source_grants=((ProposedSource.YUBHUB, "a" * 64),)),
                    replace(admission, expires_at=now), replace(admission, plan_sha256="b" * 64)):
        with pytest.raises(IndexJournalHeld):
            IndexQuotaJournal(fixture).continuity_bootstrap_charge(
                fixture.pin(), key=key, now=now, standing_account_scope_verified=True, v3_admission=invalid)
    assert fixture.creations == 0
    ready = IndexQuotaJournal(fixture).continuity_bootstrap_charge(
        fixture.pin(), key=key, now=now, standing_account_scope_verified=True, v3_admission=admission)
    assert ready.denial is QuotaDenial.REPLAY_OR_ORDER and not ready.reservations
    assert fixture.creations == 0
    charge, exact_floor = IndexQuotaJournal(fixture).charge_recurring_headcount(
        fixture.pin(), plan, key=key, now=now, standing_account_scope_verified=True, v3_admission=admission)
    assert exact_floor == floor and len(charge.reservations) == 1
    assert fixture.creations == 1
    for foreign in others.reservations:
        with pytest.raises(IndexJournalHeld):
            IndexQuotaJournal(fixture).settle(
                fixture.pin(), ((foreign, 2),), key=key, now=now, floor=floor, v3_admission=admission)
    settled = IndexQuotaJournal(fixture).settle(fixture.pin(), ((charge.reservations[0], 2),),
        key=key, now=now, floor=floor, v3_admission=admission)
    assert settled.settled_count == 1
    assert (current()["yub_confirmed"], current()["pegel_confirmed"]) == (2, 2)
    assert current()["hcl_confirmed"] == 2
    replay, _ = IndexQuotaJournal(fixture).charge_recurring_headcount(
        fixture.pin(), plan, key=key, now=now, standing_account_scope_verified=True, v3_admission=admission)
    assert replay.denial is QuotaDenial.REPLAY_OR_ORDER and not replay.reservations
    tomorrow = now + timedelta(days=1)
    next_plan = replace(plan, original_hour=tomorrow.replace(minute=0))
    next_admission = _admission(next_plan, tomorrow)
    boot = IndexQuotaJournal(fixture).continuity_bootstrap_charge(
        fixture.pin(), key=key, now=tomorrow, standing_account_scope_verified=True, v3_admission=next_admission)
    assert len(boot.reservations) == 1 and boot.reservations[0].bootstrap
    held = IndexQuotaJournal(fixture).continuity_bootstrap_charge(
        fixture.pin(), key=key, now=tomorrow, standing_account_scope_verified=True, v3_admission=next_admission)
    assert held.denial is QuotaDenial.BOOTSTRAP_HELD
    # Actual observed new-day floor, not a zeroed month counter.
    new_floor = ProviderFloor(tomorrow.date().isoformat(), "2027-01", 5, 1)
    finished = IndexQuotaJournal(fixture).bootstrap_settle(fixture.pin(), boot.reservations[0],
        key=key, actual_records=0, now=tomorrow, floor=new_floor, v3_admission=next_admission)
    assert finished.settled_count == 1
    assert (current()["yub_confirmed"], current()["pegel_confirmed"]) == (2, 2)
    assert current()["hcl_confirmed"] == 2
    next_charge, refreshed_floor = IndexQuotaJournal(fixture).charge_recurring_headcount(
        fixture.pin(), next_plan, key=key, now=tomorrow, standing_account_scope_verified=True,
        v3_admission=next_admission)
    assert refreshed_floor == new_floor and len(next_charge.reservations) == 1
    next_settle = IndexQuotaJournal(fixture).settle(fixture.pin(), ((next_charge.reservations[0], 2),),
        key=key, now=tomorrow, floor=replace(new_floor, records=7, requests=2), v3_admission=next_admission)
    assert next_settle.settled_count == 1 and current()["hcl_confirmed"] == 4
    assert (current()["yub_confirmed"], current()["pegel_confirmed"]) == (2, 2)
    # No new hosted operation authorization was granted.
    assert not fixture.authorize_checkpoint(fixture.pin(), operation="v3_charge")
    assert not fixture.authorize_checkpoint(fixture.pin(), operation="migrate_v2_after_reset")
