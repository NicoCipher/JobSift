"""Actual existing synthetic January bootstrap and one exact journal CAS."""

import hashlib
import json
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest
from test_shared_index_journal import JournalFixture

from job_scout.headcount_daily_bootstrap import DailyHeadcountBootstrapSession
from job_scout.headcount_usage_fields import _TIME_BASIS, _month_reset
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
from job_scout.storage.shared_index_quota import ProviderFloor, RunScope, SharedIndexQuota
from job_scout.storage.shared_index_reset_migration import (
    VerifiedResetMigrationWitness,
    propose_post_reset_v3_migration,
)
from job_scout.storage.shared_index_slot_checkpoint import _export
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

DEC = datetime(2026, 12, 31, 23, tzinfo=UTC)
JAN = datetime(2027, 1, 1, 0, 19, tzinfo=UTC)


class ResetFixture(JournalFixture):
    migration_allowed = False

    def authorize_checkpoint(self, pin, *, operation):
        if operation == "migrate_v2_after_reset":
            return self.migration_allowed and pin == self.pin()
        return super().authorize_checkpoint(pin, operation=operation)


def seed_december(pending=False):
    with TemporaryDirectory() as root:
        store = SourceDiscoveryStore(SQLiteRepository(Path(root) / "quota.db"))
        guard = SharedIndexQuota(store, clock=lambda: DEC)
        floor = ProviderFloor(DEC.date().isoformat(), "2026-12", 12, 1)
        run = RunScope(DEC.date().isoformat() + ":" + str(uuid4()), 5, 2)
        boot = guard.reserve(
            run,
            ordinal=0,
            source="headcountlabs",
            max_records=0,
            floor=floor,
            bootstrap=True,
            require_bootstrapped=True,
        )
        assert boot and guard.settle(boot, actual_records=0, floor=floor)
        charge = guard.reserve(
            run,
            ordinal=1,
            source="headcountlabs",
            max_records=5,
            floor=floor,
            require_bootstrapped=True,
        )
        assert charge
        if not pending:
            assert guard.settle(charge, actual_records=3, floor=floor)
        return _export(store)


def bootstrap(monkeypatch, *, pending=False, bad_header=False):
    key = b"fixture only".ljust(32, b"x")
    fixture = ResetFixture(key)
    fixture.record = IndexCheckpointRecord(
        "a" * 40,
        "b" * 40,
        seal_counter_checkpoint(
            decode_counter_checkpoint(seed_december(pending)),
            key=key,
            repository_id=REPOSITORY_ID,
            ref=JOURNAL_REF,
            parent="b" * 40,
        ),
    )
    charge = IndexQuotaJournal(fixture).continuity_bootstrap_charge(
        fixture.pin(), key=key, now=JAN, standing_account_scope_verified=True
    )
    assert len(charge.reservations) == 1 and charge.denial is None
    charged_pin = fixture.pin()
    calls = []
    hour = JAN.replace(minute=0)

    def handler(_transport, request):
        calls.append(request.url)
        assert request.method == "GET" and request.url.host == "api.headcountlabs.com"
        headers = {
            "content-type": "application/json",
            "X-Data-Requests-Window": "day",
            "X-Data-Requests-Used": "1",
            "X-Data-Requests-Limit": "1000",
            "X-Data-Requests-Remaining": "999",
            "X-Data-Records-Used": "3",
            "X-Data-Records-Limit": "100000",
            "X-Data-Records-Remaining": "99997",
            "X-Data-Records-Reset": (JAN if bad_header else _month_reset(JAN)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "X-Data-Records-Charged": "0",
        }
        body = json.dumps(
            {
                "query_timestamp": JAN.isoformat(),
                "time_basis": _TIME_BASIS,
                "group_by": None,
                "data": [],
            }
        ).encode()
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))

    def deny(*args, **kwargs):
        pytest.fail("external network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handler)
    account = hashlib.sha256(b"fixture-key").hexdigest()

    def settle(*, permit, actual_records, floor):
        return IndexQuotaJournal(fixture).bootstrap_settle(
            charged_pin, permit, key=key, actual_records=actual_records, now=JAN, floor=floor
        )

    with httpx.Client(
        transport=httpx.HTTPTransport(retries=0, verify=True), trust_env=False
    ) as client:
        session = DailyHeadcountBootstrapSession(
            charge=charge,
            account_key_sha256=account,
            original_hour=hour,
            verified_at=JAN,
            deadline=JAN + timedelta(minutes=5),
            standing_account_scope_verified=True,
            client=client,
            clock=lambda: JAN,
            settle_confirmed=settle,
        )
        assert session.confirmed_reset is None
        if bad_header:
            with pytest.raises(IndexJournalHeld):
                session.observe_and_settle("fixture-key")
            assert session.confirmed_reset is None
            return None
        floor = session.observe_and_settle("fixture-key")
        assert session.confirmed_reset.floor == floor and floor.records == 3 and len(calls) == 1
    pin = fixture.pin()
    before = encode_counter_checkpoint(
        open_counter_checkpoint(
            fixture.record.ciphertext,
            key=key,
            repository_id=REPOSITORY_ID,
            ref=JOURNAL_REF,
            parent=pin.parent,
        )
    )
    witness = VerifiedResetMigrationWitness(
        pin,
        session.confirmed_reset,
        JAN,
        JAN + timedelta(minutes=5),
        "f" * 64,
        account,
        True,
        True,
        True,
    )
    return fixture, key, before, witness


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "owner_missing",
        "wrong_pin",
        "old_reset",
        "old_bootstrap",
        "unknown_usage",
        "pending",
        "before_reset",
        "lost_ack",
        "conflict",
    ],
)
def test_only_exact_reset_and_authorized_cas(monkeypatch, case):
    fixture, key, before, witness = bootstrap(monkeypatch, pending=case == "pending")
    pin = fixture.pin()
    fixture.migration_allowed = case != "owner_missing"
    now = JAN
    if case == "wrong_pin":
        witness = replace(witness, predecessor=replace(pin, ciphertext_sha256="b" * 64))
    elif case == "old_reset":
        witness = replace(witness, bootstrap=replace(witness.bootstrap, next_reset=JAN))
    elif case == "old_bootstrap":
        witness = replace(witness, bootstrap=replace(witness.bootstrap, charge_head="c" * 40))
    elif case == "unknown_usage":
        witness = replace(witness, no_unjournaled_new_month_usage=False)
    elif case == "before_reset":
        now = DEC
    elif case in {"lost_ack", "conflict"}:
        fixture.mode = case
    journal = IndexQuotaJournal(fixture)
    if case == "ok":
        proposed = propose_post_reset_v3_migration(
            before, now=now, witness=witness, predecessor=pin
        )
        result = journal.migrate_after_reset(pin, key=key, now=now, witness=witness)
        assert not result.admission_authority and result.checkpoint_head == fixture.record.head
        assert fixture.record.parent == pin.head
        after = encode_counter_checkpoint(
            open_counter_checkpoint(
                fixture.record.ciphertext,
                key=key,
                repository_id=REPOSITORY_ID,
                ref=JOURNAL_REF,
                parent=pin.head,
            )
        )
        assert proposed == after and json.loads(after)["version"] == 3
        before_rows = decode_counter_checkpoint(before)
        after_rows = decode_counter_checkpoint(after)
        assert [r for r in before_rows if r.query_id != "__state__"] == [
            r for r in after_rows if r.query_id != "__state__"
        ]
        old = json.loads(next(r.crawl_id for r in before_rows if r.query_id == "__state__"))
        new = json.loads(next(r.crawl_id for r in after_rows if r.query_id == "__state__"))
        assert new == {**old, "version": 2, "yub_confirmed": 0, "yub_pending": 0, "yub_requests": 0}
        assert new["provider_records"] == 3
    else:
        with pytest.raises(IndexJournalHeld):
            journal.migrate_after_reset(pin, key=key, now=now, witness=witness)
        if case not in {"lost_ack", "conflict"}:
            assert fixture.pin() == pin and fixture.creations == 2
    count = fixture.creations
    with pytest.raises(IndexJournalHeld):
        journal.migrate_after_reset(pin, key=key, now=now, witness=witness)
    assert fixture.creations == count


def test_wrong_provider_reset_does_not_mint_observation(monkeypatch):
    bootstrap(monkeypatch, bad_header=True)
