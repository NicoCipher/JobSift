"""The owner setup is separate from current usage and source authorization."""
import hashlib
import hmac
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from job_scout.headcount_standing_free_only_policy import (
    CurrentFreeOnlyContinuity,
    VerifiedFreeOnlySetup,
    prepare_standing_free_only_policy,
    verify_standing_free_only_policy,
)
from job_scout.headcountlabs import MONTHLY_RECORD_CAP
from job_scout.storage.shared_index_journal import IndexJournalHeld
from job_scout.storage.shared_index_quota import ProviderFloor


def test_one_time_setup_does_not_require_hourly_billing_page_but_current_floor_is_mandatory():
    setup_at=datetime(2026,12,28,18,tzinfo=UTC)
    issued=setup_at+timedelta(minutes=2)
    expires=issued+timedelta(days=30)
    key=b'k'*32; account_key='synthetic'
    binding=hmac.new(key,account_key.encode(),hashlib.sha256).hexdigest()
    setup=VerifiedFreeOnlySetup(binding,setup_at-timedelta(days=1),'a'*64,setup_at,288,100000,True,True,True)
    raw=prepare_standing_free_only_policy(setup,issued_at=issued,expires_at=expires,authorize=lambda *_:True)
    for invalid in (replace(setup,paid_off_confirmed=False),replace(setup,sole_consumer_owner_confirmed=False),
                    replace(setup,provider_free_limit=100001),replace(setup,owner_setup_authorized=False)):
        with pytest.raises(IndexJournalHeld):
            prepare_standing_free_only_policy(invalid,issued_at=issued,expires_at=expires,authorize=lambda *_:True)
    with pytest.raises(IndexJournalHeld):
        prepare_standing_free_only_policy(setup,issued_at=issued,expires_at=expires,authorize=lambda *_:False)
    now=setup_at+timedelta(hours=3)
    floor=ProviderFloor(now.date().isoformat(),now.strftime('%Y-%m'),300,10)
    current=CurrentFreeOnlyContinuity(binding,setup.key_updated_at,'a'*64,now,'b'*40,floor,350,
        True,True,True,True,True,True,True)
    def verify(witness=current,at=now,planned=60,policy=raw,secret=account_key):
        return verify_standing_free_only_policy(policy,expected_sha256=hashlib.sha256(raw).hexdigest(),
            current=witness,now=at,account_key=secret,checkpoint_key=key,planned_records=planned)
    accepted=verify()
    assert accepted.confirmed_paid_off_at_setup==setup_at
    assert accepted.expires_at==now+timedelta(minutes=30)
    assert accepted.monthly_record_ceiling==MONTHLY_RECORD_CAP==90000
    assert verify(replace(current,conservative_records=89940)).monthly_record_ceiling==90000
    for invalid in (replace(current,conservative_records=89941),replace(current,conservative_records=299),
            replace(current,floor=replace(floor,records=287)),replace(current,floor=None),
            replace(current,no_known_account_configuration_change=False),replace(current,owner_policy_current=False),
            replace(current,exclusive_use_authority_current=False),replace(current,current_period_reconciled=False),
            replace(current,all_outstanding_usage_accounted=False),replace(current,no_credential_shadow=False),
            replace(current,key_updated_at=now),replace(current,source_config_sha256='c'*64),
            replace(current,observed_at=now-timedelta(minutes=31))):
        with pytest.raises(IndexJournalHeld): verify(invalid)
    with pytest.raises(IndexJournalHeld): verify(planned=61)
    with pytest.raises(IndexJournalHeld): verify(secret='different')
    with pytest.raises(IndexJournalHeld): verify(policy=raw+b' ')
    jan=datetime(2027,1,1,tzinfo=UTC)
    rolled=replace(current,observed_at=jan,floor=ProviderFloor('2027-01-01','2027-01',0,1),conservative_records=0)
    assert verify(rolled,at=jan).confirmed_paid_off_at_setup==setup_at
    with pytest.raises(IndexJournalHeld): verify(replace(rolled,current_period_reconciled=False),at=jan)

    with pytest.raises(IndexJournalHeld): verify(replace(rolled,observed_at=jan-timedelta(minutes=1)),at=jan)
    late=jan-timedelta(minutes=10)
    pre_reset=replace(current,observed_at=late,floor=ProviderFloor('2026-12-31','2026-12',300,10))
    assert verify(pre_reset,at=late).expires_at==jan


def test_verified_free_only_cost_policy_is_bound_to_actual_journal_predecessor(monkeypatch):
    from test_shared_index_reset_migration import JAN, bootstrap
    from test_shared_index_v3_slots import _admission

    from job_scout.storage.shared_index_journal import IndexQuotaJournal
    from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan

    fixture,checkpoint_key,_,witness=bootstrap(monkeypatch)
    fixture.migration_allowed=True
    IndexQuotaJournal(fixture).migrate_after_reset(fixture.pin(),key=checkpoint_key,now=JAN,witness=witness)
    pin=fixture.pin();floor=witness.bootstrap.floor
    observation=IndexQuotaJournal(fixture).observe_current_free_only_floor(pin,key=checkpoint_key,now=JAN)
    assert observation.checkpoint_head==pin.head and observation.floor==floor and not observation.admission_authority
    assert fixture.pin()==pin  # read-only current observation, no quota commit
    for invalid_time in (JAN+timedelta(days=1),JAN-timedelta(minutes=1)):
        with pytest.raises(IndexJournalHeld):
            IndexQuotaJournal(fixture).observe_current_free_only_floor(pin,key=checkpoint_key,now=invalid_time)
    account_key='synthetic';binding=hmac.new(checkpoint_key,account_key.encode(),hashlib.sha256).hexdigest()
    prior=JAN-timedelta(days=1)
    setup=VerifiedFreeOnlySetup(binding,prior-timedelta(days=1),'a'*64,prior,288,100000,True,True,True)
    raw=prepare_standing_free_only_policy(setup,issued_at=prior,expires_at=prior+timedelta(days=30),authorize=lambda *_:True)
    current=CurrentFreeOnlyContinuity(binding,setup.key_updated_at,'a'*64,JAN,pin.head,floor,floor.records,
        True,True,True,True,True,True,True)
    cost=verify_standing_free_only_policy(raw,expected_sha256=hashlib.sha256(raw).hexdigest(),current=current,
        now=JAN,account_key=account_key,checkpoint_key=checkpoint_key,planned_records=50)
    plan=SlotQuotaPlan(JAN.replace(minute=0),(PlannedQuotaAttempt('headcountlabs',50),))
    admission=_admission(plan,JAN)
    for invalid in (replace(cost,current_checkpoint_head='e'*40),replace(cost,planned_records=49),
                    replace(cost,floor=replace(floor,records=floor.records+1)),
                    replace(cost,conservative_records=cost.conservative_records+1)):
        with pytest.raises(IndexJournalHeld):
            IndexQuotaJournal(fixture).charge_recurring_headcount(pin,plan,key=checkpoint_key,now=JAN,
                standing_account_scope_verified=True,v3_admission=admission,standing_free_only_policy=invalid)
        assert fixture.pin()==pin
    charge,actual_floor=IndexQuotaJournal(fixture).charge_recurring_headcount(pin,plan,key=checkpoint_key,now=JAN,
        standing_account_scope_verified=True,v3_admission=admission,standing_free_only_policy=cost)
    assert len(charge.reservations)==1 and charge.reservations[0].max_records==50 and actual_floor==floor
    assert fixture.pin().parent==pin.head

    # Even a contradictory external witness cannot clear known unresolved
    # reservations in the authenticated checkpoint for the next hour.
    next_hour=JAN+timedelta(hours=1)
    pending_pin=fixture.pin()
    pending=replace(current,observed_at=next_hour,checkpoint_head=pending_pin.head,
        conservative_records=cost.conservative_records+50)
    pending_cost=verify_standing_free_only_policy(raw,expected_sha256=hashlib.sha256(raw).hexdigest(),
        current=pending,now=next_hour,account_key=account_key,checkpoint_key=checkpoint_key,planned_records=50)
    next_plan=SlotQuotaPlan(next_hour.replace(minute=0),(PlannedQuotaAttempt('headcountlabs',50),))
    with pytest.raises(IndexJournalHeld):
        IndexQuotaJournal(fixture).charge_recurring_headcount(pending_pin,next_plan,key=checkpoint_key,now=next_hour,
            standing_account_scope_verified=True,v3_admission=_admission(next_plan,next_hour),standing_free_only_policy=pending_cost)
    assert fixture.pin()==pending_pin
    with pytest.raises(IndexJournalHeld):
        IndexQuotaJournal(fixture).observe_current_free_only_floor(pending_pin,key=checkpoint_key,now=next_hour)
