"""Disposable v2 writer compatibility only; no migration or production issuer.

Uses the existing reserve/settle transactions and exact receipt logic. A fresh
local fixture must already contain an externally asserted pure preview image.
No automatic initialization, upgrade, source transport or runtime wiring.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from job_scout.shared_index_session import scheduled_scope_id
from job_scout.storage.shared_index_quota import (
    ProviderFloor,
    QuotaDenial,
    Reservation,
    RunScope,
    SharedIndexQuota,
    _decode,
    _utc,
)
from job_scout.storage.shared_quota_v2_preview import (
    CursorImage,
    ProposedSource,
    TrustedPredecessorFixture,
    V2Preview,
    compare_and_swap_preview,
    proposed_counter_prefix,
    snapshot_digest,
    validate_proposed_v2_aggregate,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE, SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


@dataclass(frozen=True)
class TrustedV2FixtureAuthority:
    predecessor: tuple[CursorImage,...] = field(repr=False)
    witness: TrustedPredecessorFixture
    preview: V2Preview
    scope: RunScope
    original_slot: datetime
    floor: ProviderFloor
    egress_scopes: tuple[tuple[ProposedSource,str],...] = field(repr=False)


class FixtureSharedIndexQuotaV2(SharedIndexQuota):
    """Separate local-only writer; not callable through existing source sessions."""

    _sources = frozenset(source.value for source in ProposedSource)
    _prefixes = ("hcl","pegel","yub")
    _requires_existing_state = True

    @staticmethod
    def _validate_aggregate(value):
        validate_proposed_v2_aggregate(value)
        return _utc(datetime.fromisoformat(value["last_at"]))

    @staticmethod
    def _counter_prefix(source):
        return proposed_counter_prefix(ProposedSource(source))

    def _source_request_limit(self, source):
        # Conservative local slot cap, not provider-wide egress usage proof.
        return {"yubhub":30,"pegel":60}.get(source)

    def _source_admission_held(self, connection, source, now):
        if source not in {"pegel","yubhub"}:
            return False
        # Read the existing source-wide fixture cooldown under the same
        # quota writer lock before accepting a new request. Never add a
        # source-specific store or infer missing external egress authority.
        row=connection.execute(
            "SELECT crawl_id,page,pages FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            ("free-index:"+source,"__cooldown__"),
        ).fetchone()
        if row is None:
            return False
        payload=_decode(row["crawl_id"],4096)
        if (row["page"]!=0 or row["pages"]!=1 or type(payload) is not dict
                or set(payload)!={"until","reason","seconds"} or payload["reason"]!="http_429"
                or type(payload["seconds"]) is not int or payload["seconds"]<0):
            raise ValueError("malformed fixture cooldown")
        until=_utc(datetime.fromisoformat(payload["until"]))
        if until.isoformat()!=payload["until"]:
            raise ValueError("malformed fixture cooldown")
        return now<until

    def __init__(self, store, *, clock, authority: TrustedV2FixtureAuthority):
        if (
            type(store) is not SourceDiscoveryStore or type(store.repository) is not SQLiteRepository
            or store.repository.remote_url or type(authority) is not TrustedV2FixtureAuthority
            or type(authority.scope) is not RunScope or type(authority.floor) is not ProviderFloor
            or type(authority.egress_scopes) is not tuple or not authority.egress_scopes
        ):
            raise ValueError("local v2 fixture authority unavailable")
        slot=_utc(authority.original_slot)
        if (authority.scope.run_id!=scheduled_scope_id(slot)
                or slot.hour not in {0,8,16} or slot.minute!=43 or slot.second or slot.microsecond):
            raise ValueError("local v2 fixture scope invalid")
        scopes={}
        for entry in authority.egress_scopes:
            if (type(entry) is not tuple or len(entry)!=2 or type(entry[0]) is not ProposedSource
                    or type(entry[1]) is not str or not re.fullmatch(r"[0-9a-f]{64}",entry[1])
                    or entry[1]=="0"*64 or entry[0] in scopes):
                raise ValueError("local v2 fixture source authority invalid")
            scopes[entry[0]]=entry[1]
        expected=compare_and_swap_preview(authority.predecessor,authority.witness,authority.preview)
        # Onboarding a disposable fresh seed is read-only here, never an
        # in-place rewrite. A replay/restart needs a different trusted image.
        with store.repository.connect() as connection:
            observed=tuple(CursorImage(row["discovery_source"],row["query_id"],row["crawl_id"],
                                      row["page"],row["pages"],row["updated_at"])
                           for row in connection.execute(
                "SELECT discovery_source,query_id,crawl_id,page,pages,updated_at FROM source_discovery_cursors "
                "WHERE discovery_source IN (?,?,?,?) ORDER BY discovery_source,query_id",
                (SHARED_INDEX_QUOTA_SOURCE,"free-index:pegel","free-index:yubhub","free-index:jobseveryhour"),
            ).fetchall())
        if observed!=expected or snapshot_digest(observed)!=authority.preview.successor_sha256:
            raise ValueError("explicit v2 fixture predecessor changed")
        self.authority=authority
        self._egress=scopes
        super().__init__(store,clock=clock)

    def _within_slot(self):
        now=_utc(self.clock())
        slot=_utc(self.authority.original_slot)
        return slot<=now<slot+timedelta(minutes=30) and now.date()==slot.date()

    def _authorized(self, source, scope, floor, egress):
        return (
            type(source) is ProposedSource and scope==self.authority.scope
            and type(floor) is ProviderFloor and floor==self.authority.floor
            and type(egress) is str and self._egress.get(source)==egress
            and self._within_slot()
        )

    def reserve(self, scope:RunScope, *, ordinal:int, source:ProposedSource, max_records:int,
                floor:ProviderFloor, egress_scope_sha256:str) -> Reservation|None:
        if not self._authorized(source,scope,floor,egress_scope_sha256):
            self._deny(QuotaDenial.RUN_WINDOW_EXPIRED)
            return None
        permit=super().reserve(scope,ordinal=ordinal,source=source.value,max_records=max_records,
                               floor=floor,require_bootstrapped=True)
        if permit is not None and not self._within_slot():
            self._deny(QuotaDenial.RUN_WINDOW_EXPIRED)
            return None
        return permit

    def settle(self,reservation:Reservation, *,actual_records:int|None,floor:ProviderFloor,
               egress_scope_sha256:str) -> bool:
        if type(reservation) is not Reservation:
            self._deny(QuotaDenial.RECEIPT_MISMATCH)
            return False
        try:
            source=ProposedSource(reservation.source)
        except ValueError:
            self._deny(QuotaDenial.RECEIPT_MISMATCH)
            return False
        if not self._authorized(source,reservation.scope,floor,egress_scope_sha256):
            self._deny(QuotaDenial.RECEIPT_MISMATCH)
            return False
        return super().settle(reservation,actual_records=actual_records,floor=floor)
