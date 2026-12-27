"""Bounded same-ledger Pegel cooldown persistence; no real source request."""
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_shared_index_slot_checkpoint import NOW, _floor, _seed, _state

from job_scout.storage.shared_index_counter_snapshot import (
    decode_counter_checkpoint,
    encode_counter_checkpoint,
)
from job_scout.storage.shared_index_quota import QuotaDenial, _encode
from job_scout.storage.shared_index_slot_checkpoint import (
    PlannedQuotaAttempt,
    SlotQuotaPlan,
    propose_pegel_cooldown,
    propose_slot_charge,
    propose_slot_settlement,
)


def _charged():
    seed = _seed()
    plan = SlotQuotaPlan(NOW, (PlannedQuotaAttempt('headcountlabs', 50), PlannedQuotaAttempt('pegel', 10)))
    charged = propose_slot_charge(seed, plan, now=NOW, floor=_floor())
    assert len(charged.reservations) == 2
    settled = propose_slot_settlement(charged.checkpoint, ((charged.reservations[0], 2),), now=NOW, floor=_floor())
    return seed, plan, settled.checkpoint, charged.reservations[1]


def test_v1_bytes_preserve_and_v2_holds_pending_pegel_after_restart():
    seed, plan, checkpoint, pegel = _charged()
    assert json.loads(seed)['version'] == 1
    assert encode_counter_checkpoint(decode_counter_checkpoint(seed)) == seed
    assert json.loads(checkpoint)['version'] == 1
    hold = propose_pegel_cooldown(checkpoint, plan, pegel, now=NOW, retry_after_seconds=7200)
    assert not hold.admission_authority
    assert json.loads(hold.checkpoint)['version'] == 2
    assert _state(hold.checkpoint) == _state(checkpoint)
    assert _state(hold.checkpoint)['pegel_pending'] == 10
    restored = encode_counter_checkpoint(decode_counter_checkpoint(hold.checkpoint))
    assert restored == hold.checkpoint
    later = NOW + timedelta(hours=1)
    next_plan = replace(plan, original_hour=later)
    blocked = propose_slot_charge(restored, next_plan, now=later, floor=_floor(later))
    assert blocked.reservations == ()
    assert blocked.denial == QuotaDenial.SOURCE_COOLDOWN
    assert _state(blocked.checkpoint)['pegel_pending'] == 10
    assert json.loads(blocked.checkpoint)['pegel_cooldown'] == json.loads(restored)['pegel_cooldown']
    # A separate HCL-only slot remains unaffected by the Pegel hold.
    hcl_only = replace(next_plan, attempts=(PlannedQuotaAttempt('headcountlabs', 50),))
    hcl = propose_slot_charge(restored, hcl_only, now=later, floor=_floor(later))
    assert len(hcl.reservations) == 1 and hcl.reservations[0].source == 'headcountlabs'
    expired = NOW + timedelta(hours=2)
    resumed = propose_slot_charge(restored, replace(plan, original_hour=expired), now=expired, floor=_floor(expired))
    assert len(resumed.reservations) == 2
    assert _state(resumed.checkpoint)['pegel_pending'] == 20


def test_rate_limit_keeps_longer_existing_hold_and_rejects_changed_receipt():
    _, plan, checkpoint, pegel = _charged()
    first = propose_pegel_cooldown(checkpoint, plan, pegel, now=NOW, retry_after_seconds=3600)
    for later in (NOW, NOW + timedelta(minutes=1)):
        with pytest.raises(ValueError, match="receipt already consumed"):
            propose_pegel_cooldown(first.checkpoint, plan, pegel, now=later, retry_after_seconds=3600)
    brief = propose_pegel_cooldown(checkpoint, plan, pegel, now=NOW, retry_after_seconds=60)
    with pytest.raises(ValueError, match="receipt already consumed"):
        propose_pegel_cooldown(brief.checkpoint, plan, pegel, now=NOW + timedelta(minutes=2), retry_after_seconds=60)
    wrong_plan = replace(plan, attempts=(PlannedQuotaAttempt('headcountlabs', 49), PlannedQuotaAttempt('pegel', 10)))
    with pytest.raises(ValueError):
        propose_pegel_cooldown(checkpoint, wrong_plan, pegel, now=NOW, retry_after_seconds=60)
    for altered in (replace(pegel, max_records=9), replace(pegel, ordinal=0), replace(pegel, token='bogus')):
        with pytest.raises(ValueError):
            propose_pegel_cooldown(checkpoint, plan, altered, now=NOW, retry_after_seconds=60)
    settled = propose_slot_settlement(checkpoint, ((pegel, 1),), now=NOW, floor=_floor())
    with pytest.raises(ValueError):
        propose_pegel_cooldown(settled.checkpoint, plan, pegel, now=NOW, retry_after_seconds=60)


@pytest.mark.parametrize('seconds', [0, True, 86_401, -1])
def test_invalid_cooldown_duration_holds(seconds):
    _, plan, checkpoint, pegel = _charged()
    with pytest.raises(ValueError):
        propose_pegel_cooldown(checkpoint, plan, pegel, now=NOW, retry_after_seconds=seconds)


def test_v2_decoder_rejects_wrong_fields_and_noncanonical_hold():
    _, plan, checkpoint, pegel = _charged()
    hold = propose_pegel_cooldown(checkpoint, plan, pegel, now=NOW, retry_after_seconds=60)
    data = json.loads(hold.checkpoint)
    payload, observed = data['pegel_cooldown']
    variants = [
        {**data, 'version': 1},
        {**data, 'pegel_cooldown': [{**payload, 'seconds': 61}, observed]},
        {**data, 'pegel_cooldown': [{**payload, 'href': 'https://invalid.example/'}, observed]},
        {**data, 'pegel_cooldown': [payload, 'not-a-time']},
    ]
    for variant in variants:
        with pytest.raises(ValueError):
            decode_counter_checkpoint(_encode(variant).encode())


def test_journal_requires_distinct_cooldown_authority_and_confirms_readback():
    from test_shared_index_journal import JournalFixture

    from job_scout.storage.shared_index_checkpoint_encryption import open_counter_checkpoint
    from job_scout.storage.shared_index_journal import (
        JOURNAL_REF,
        REPOSITORY_ID,
        IndexJournalHeld,
        IndexQuotaJournal,
    )

    key = b'k' * 32
    transport = JournalFixture(key)
    plan = SlotQuotaPlan(NOW, (PlannedQuotaAttempt('headcountlabs', 50), PlannedQuotaAttempt('pegel', 10)))
    result = IndexQuotaJournal(transport).charge(transport.pin(), plan, key=key, now=NOW, floor=_floor())
    IndexQuotaJournal(transport).settle(transport.pin(), ((result.reservations[0], 3),),
                                        key=key, now=NOW, floor=_floor())
    pegel = result.reservations[1]
    old_pin, creations = transport.pin(), transport.creations
    with pytest.raises(IndexJournalHeld):
        IndexQuotaJournal(transport).hold_pegel_rate_limit(old_pin, plan, pegel,
            key=key, now=NOW, retry_after_seconds=60)
    assert transport.pin() == old_pin and transport.creations == creations
    # Explicit synthetic opt-in is not installed as hosted authority.
    transport.authorize_checkpoint = lambda pin, *, operation: operation == 'pegel_cooldown' and pin == old_pin
    committed = IndexQuotaJournal(transport).hold_pegel_rate_limit(old_pin, plan, pegel,
        key=key, now=NOW, retry_after_seconds=60)
    assert committed.checkpoint_head == transport.record.head and not committed.admission_authority
    rows = open_counter_checkpoint(transport.record.ciphertext, key=key, repository_id=REPOSITORY_ID,
                                   ref=JOURNAL_REF, parent=transport.record.parent)
    restored = encode_counter_checkpoint(rows)
    assert json.loads(restored)['version'] == 2 and _state(restored)['pegel_pending'] == 10


def test_exact_durable_order_and_hcl_settlement_required_before_pegel_hold():
    seed = _seed()
    plan = SlotQuotaPlan(NOW, (PlannedQuotaAttempt('headcountlabs', 50), PlannedQuotaAttempt('pegel', 10)))
    unconfirmed = propose_slot_charge(seed, plan, now=NOW, floor=_floor())
    with pytest.raises(ValueError, match='receipt mismatch'):
        propose_pegel_cooldown(unconfirmed.checkpoint, plan, unconfirmed.reservations[1],
                               now=NOW, retry_after_seconds=60)
    alternate = replace(plan, attempts=(PlannedQuotaAttempt('pegel', 50), PlannedQuotaAttempt('pegel', 10)))
    charged = propose_slot_charge(seed, alternate, now=NOW, floor=_floor())
    settled = propose_slot_settlement(charged.checkpoint, ((charged.reservations[0], 2),),
                                       now=NOW, floor=_floor())
    with pytest.raises(ValueError, match='receipt mismatch'):
        propose_pegel_cooldown(settled.checkpoint, plan, charged.reservations[1],
                               now=NOW, retry_after_seconds=60)


def test_clock_cannot_regress_behind_confirmed_headcount_settlement():
    plan = SlotQuotaPlan(NOW, (PlannedQuotaAttempt('headcountlabs', 50), PlannedQuotaAttempt('pegel', 10)))
    later = NOW + timedelta(minutes=5)
    charged = propose_slot_charge(_seed(), plan, now=later, floor=_floor(later))
    settled = propose_slot_settlement(charged.checkpoint, ((charged.reservations[0], 2),),
                                      now=later, floor=_floor(later))
    with pytest.raises(ValueError, match='clock regressed'):
        propose_pegel_cooldown(settled.checkpoint, plan, charged.reservations[1],
                               now=NOW, retry_after_seconds=60)
