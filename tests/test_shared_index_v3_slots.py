"""Existing quota algebra on the distinctly versioned V3 authenticated image."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_shared_index_reset_migration import JAN, bootstrap

from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_quota import ProviderFloor, QuotaDenial
from job_scout.storage.shared_index_reset_migration import propose_post_reset_v3_migration
from job_scout.storage.shared_index_slot_checkpoint import (
    PlannedQuotaAttempt,
    SlotQuotaPlan,
    propose_slot_charge,
)
from job_scout.storage.shared_index_v3_slot_checkpoint import (
    V3SlotAdmission,
    propose_v3_bootstrap_charge,
    propose_v3_bootstrap_settlement,
    propose_v3_slot_charge,
    propose_v3_slot_settlement,
    propose_v3_source_cooldown,
    v3_plan_digest,
)
from job_scout.storage.shared_quota_v2_preview import ProposedSource


def _state(checkpoint):
    return json.loads(
        next(r.crawl_id for r in decode_counter_checkpoint(checkpoint) if r.query_id == "__state__")
    )


def _admission(plan, now):
    return V3SlotAdmission(
        plan.original_hour,
        v3_plan_digest(plan),
        tuple(
            (ProposedSource(source), "a" * 64)
            for source in sorted({attempt.source for attempt in plan.attempts})
        ),
        now,
        plan.original_hour + timedelta(hours=1),
    )


def _setup(monkeypatch):
    fixture, _key, before, witness = bootstrap(monkeypatch)
    checkpoint = propose_post_reset_v3_migration(
        before, now=JAN, witness=witness, predecessor=fixture.pin()
    )
    return checkpoint, witness.bootstrap.floor


def test_v3_same_hour_shared_cap_and_exact_settlement(monkeypatch):
    checkpoint, floor = _setup(monkeypatch)
    plan = SlotQuotaPlan(
        JAN.replace(minute=0),
        (
            PlannedQuotaAttempt("headcountlabs", 20),
            PlannedQuotaAttempt("yubhub", 10),
            PlannedQuotaAttempt("pegel", 10),
        ),
    )
    admission = _admission(plan, JAN)
    result = propose_v3_slot_charge(checkpoint, plan, now=JAN, floor=floor, admission=admission)
    assert len(result.reservations) == 3 and not result.admission_authority
    state = _state(result.checkpoint)
    assert (state["hcl_pending"], state["yub_pending"], state["pegel_pending"]) == (20, 10, 10)
    settled = propose_v3_slot_settlement(
        result.checkpoint, ((result.reservations[1], 4),), now=JAN, floor=floor
    )
    state = _state(settled.checkpoint)
    assert state["yub_confirmed"] == 4 and state["yub_pending"] == 0
    assert state["hcl_pending"] == 20 and state["pegel_pending"] == 10
    replay = propose_v3_slot_charge(
        settled.checkpoint, plan, now=JAN, floor=floor, admission=admission
    )
    assert replay.denial == QuotaDenial.REPLAY_OR_ORDER and not replay.reservations
    with pytest.raises(ValueError):
        propose_slot_charge(checkpoint, plan, now=JAN, floor=floor)


def test_v3_yub_429_preserves_charge_and_blocks_new_slot(monkeypatch):
    checkpoint, floor = _setup(monkeypatch)
    plan = SlotQuotaPlan(JAN.replace(minute=0), (PlannedQuotaAttempt("yubhub", 10),))
    admitted = _admission(plan, JAN)
    charge = propose_v3_slot_charge(checkpoint, plan, now=JAN, floor=floor, admission=admitted)
    hold = propose_v3_source_cooldown(
        charge.checkpoint,
        plan,
        charge.reservations[0],
        now=JAN,
        observed_at=JAN,
        retry_after_seconds=7200,
        admission=admitted,
    )
    assert _state(hold.checkpoint) == _state(charge.checkpoint)
    assert _state(hold.checkpoint)["yub_pending"] == 10
    with pytest.raises(ValueError, match="already consumed"):
        propose_v3_source_cooldown(
            hold.checkpoint,
            plan,
            charge.reservations[0],
            now=JAN + timedelta(minutes=1),
            observed_at=JAN + timedelta(minutes=1),
            retry_after_seconds=7200,
            admission=admitted,
        )

    later = JAN + timedelta(hours=1)
    next_plan = SlotQuotaPlan(later.replace(minute=0), (PlannedQuotaAttempt("yubhub", 10),))
    denied = propose_v3_slot_charge(
        hold.checkpoint, next_plan, now=later, floor=floor, admission=_admission(next_plan, later)
    )
    assert not denied.reservations
    assert _state(denied.checkpoint)["yub_pending"] == 10
    assert any(
        r.discovery_source == "free-index:yubhub"
        for r in decode_counter_checkpoint(denied.checkpoint)
    )
    with pytest.raises(ValueError):
        propose_v3_source_cooldown(
            charge.checkpoint,
            plan,
            replace(charge.reservations[0], token="a"),
            now=JAN,
            observed_at=JAN,
            retry_after_seconds=600,
            admission=admitted,
        )


def test_v3_next_day_bootstrap_keeps_unsettled_source_charge(monkeypatch):
    checkpoint, floor = _setup(monkeypatch)
    plan = SlotQuotaPlan(JAN.replace(minute=0), (PlannedQuotaAttempt("yubhub", 10),))
    charge = propose_v3_slot_charge(
        checkpoint, plan, now=JAN, floor=floor, admission=_admission(plan, JAN)
    )
    tomorrow = JAN + timedelta(days=1)
    daily = propose_v3_bootstrap_charge(
        charge.checkpoint, now=tomorrow, floor=None, standing_scope_verified=True
    )
    assert len(daily.reservations) == 1 and daily.reservations[0].bootstrap is True
    state = _state(daily.checkpoint)
    assert state["yub_pending"] == 10 and state["pending_attempts"] == 2
    new_floor = ProviderFloor(tomorrow.date().isoformat(), tomorrow.strftime("%Y-%m"), 5, 1)
    settled = propose_v3_bootstrap_settlement(
        daily.checkpoint, daily.reservations[0], actual_records=0, now=tomorrow, floor=new_floor
    )
    assert settled.settled_count == 1 and _state(settled.checkpoint)["yub_pending"] == 10
    assert _state(settled.checkpoint)["provider_records"] == 5


@pytest.mark.parametrize("case", ["wrong_plan", "wrong_source", "third_source", "expired"])
def test_v3_requires_exact_separate_source_grant(monkeypatch, case):
    checkpoint, floor = _setup(monkeypatch)
    plan = SlotQuotaPlan(JAN.replace(minute=0), (PlannedQuotaAttempt("yubhub", 10),))
    admission = _admission(plan, JAN)
    if case == "wrong_plan":
        admission = replace(admission, plan_sha256="b" * 64)
    elif case == "wrong_source":
        admission = replace(admission, source_grants=((ProposedSource.PEGEL, "a" * 64),))
    elif case == "third_source":
        plan = SlotQuotaPlan(plan.original_hour, (PlannedQuotaAttempt("jobseveryhour", 10),))
        admission = replace(
            admission,
            plan_sha256=v3_plan_digest(plan),
            source_grants=(("jobseveryhour", "a" * 64),),
        )
    else:
        admission = replace(admission, expires_at=JAN)
    with pytest.raises(ValueError):
        propose_v3_slot_charge(checkpoint, plan, now=JAN, floor=floor, admission=admission)


def test_v3_requires_distinct_host_operation_and_exact_cas(monkeypatch):
    from job_scout.storage.shared_index_journal import IndexJournalHeld, IndexQuotaJournal

    fixture, key, _, witness = bootstrap(monkeypatch)
    fixture.migration_allowed = True
    migrated = IndexQuotaJournal(fixture).migrate_after_reset(
        fixture.pin(), key=key, now=JAN, witness=witness
    )
    pin = fixture.pin()
    assert migrated.checkpoint_head == pin.head
    plan = SlotQuotaPlan(JAN.replace(minute=0), (PlannedQuotaAttempt("yubhub", 10),))
    admission = _admission(plan, JAN)
    # Production's existing authority is unchanged and rejects this operation.
    with pytest.raises(IndexJournalHeld):
        IndexQuotaJournal(fixture).charge_v3(
            pin, plan, key=key, now=JAN, floor=witness.bootstrap.floor, admission=admission
        )
    assert fixture.pin() == pin
    monkeypatch.setattr(
        fixture,
        "authorize_checkpoint",
        lambda actual, *, operation: actual == pin and operation == "v3_charge",
    )
    journal = IndexQuotaJournal(fixture)
    charged = journal.charge_v3(
        pin, plan, key=key, now=JAN, floor=witness.bootstrap.floor, admission=admission
    )
    assert charged.checkpoint_head == fixture.pin().head and fixture.pin().parent == pin.head
    assert not charged.admission_authority and len(charged.reservations) == 1
    with pytest.raises(IndexJournalHeld):
        journal.charge_v3(
            pin, plan, key=key, now=JAN, floor=witness.bootstrap.floor, admission=admission
        )
    assert len(charged.reservations) == 1
    settled_pin = fixture.pin()
    monkeypatch.setattr(
        fixture,
        "authorize_checkpoint",
        lambda actual, *, operation: actual == settled_pin and operation == "v3_settle",
    )
    settled = IndexQuotaJournal(fixture).settle_v3(
        settled_pin,
        ((charged.reservations[0], 4),),
        key=key,
        now=JAN,
        floor=witness.bootstrap.floor,
    )
    assert settled.settled_count == 1 and settled.checkpoint_head == fixture.pin().head


def test_authenticated_429_at_hour_end_persists_before_next_slot(monkeypatch):
    checkpoint, floor = _setup(monkeypatch)
    plan = SlotQuotaPlan(JAN.replace(minute=0), (PlannedQuotaAttempt("yubhub", 10),))
    admitted = _admission(plan, JAN)
    charge = propose_v3_slot_charge(checkpoint, plan, now=JAN, floor=floor, admission=admitted)
    observed = plan.original_hour + timedelta(minutes=59, seconds=50)
    committed = observed + timedelta(seconds=20)
    hold = propose_v3_source_cooldown(
        charge.checkpoint,
        plan,
        charge.reservations[0],
        now=committed,
        observed_at=observed,
        retry_after_seconds=600,
        admission=admitted,
    )
    next_plan = SlotQuotaPlan(
        committed.replace(minute=0, second=0), (PlannedQuotaAttempt("yubhub", 10),)
    )
    next_result = propose_v3_slot_charge(
        hold.checkpoint,
        next_plan,
        now=committed,
        floor=floor,
        admission=_admission(next_plan, committed),
    )
    assert not next_result.reservations and _state(next_result.checkpoint)["yub_pending"] == 10
    with pytest.raises(ValueError, match="expired"):
        propose_v3_source_cooldown(
            charge.checkpoint,
            plan,
            charge.reservations[0],
            now=observed + timedelta(minutes=2),
            observed_at=observed,
            retry_after_seconds=600,
            admission=admitted,
        )
