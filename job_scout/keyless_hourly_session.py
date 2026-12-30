"""A precharged, single-page free-index consumer; no hosted issuer or enablement.

The exact source grant, request and V3 combined plan must already have been
independently admitted by a protected host. Unknown replies remain charged;
only the current journal can confirm settlement or cooldown. No employer,
Neon, or Sheets calls occur here.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock

import httpx

from job_scout.free_job_indexes import (
    MAX_RESPONSE_BYTES,
    PEGEL_BASE,
    PEGEL_DEFAULT_COOLDOWN_SECONDS,
    YUBHUB_API_BASE,
    YUBHUB_DEFAULT_COOLDOWN_SECONDS,
    FreeIndexLead,
    _parse_retry_after,
    normalize_pegel_row,
    normalize_yubhub_row,
)
from job_scout.headcount_hourly_session import _direct_client
from job_scout.headcount_recurring_source import source_only_local_environment
from job_scout.storage.shared_index_journal import (
    ConfirmedQuotaCharge,
    ConfirmedQuotaCooldown,
    ConfirmedQuotaSettlement,
    IndexJournalHeld,
    _sha,
)
from job_scout.storage.shared_index_quota import ProviderFloor, Reservation, _uuid4
from job_scout.storage.shared_index_slot_checkpoint import _scope
from job_scout.storage.shared_index_v3_slot_checkpoint import _authorize
from job_scout.storage.shared_quota_v2_preview import ProposedSource


@dataclass(frozen=True, repr=False)
class KeylessSourceGrant:
    source: ProposedSource
    region: str
    grant_sha256: str
    request_sha256: str
    expires_at: datetime


@dataclass(frozen=True)
class SourceQualifiedDiscoveryPage:
    source: str
    region: str
    raw_records: int
    leads: tuple[FreeIndexLead, ...] = field(repr=False)
    checkpoint_sha: str = field(repr=False)


def _held():
    raise IndexJournalHeld('keyless source held')


def _url(source, region):
    # Only the repository's existing documented typed search contracts.
    if source is ProposedSource.YUBHUB and region == 'us':
        return httpx.URL(YUBHUB_API_BASE+'/search', params={
            'q':'software engineer','country':'US','arrangement':'remote','page':1,'perPage':10,
        })
    if source is ProposedSource.PEGEL and region == 'europe':
        return httpx.URL(PEGEL_BASE+'/api/v1/jobs', params={
            'market':'berlin','role':'software-engineering','postedWithin':'7d','page':1,'pageSize':10,
        })
    _held()


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            _held()
        value[key] = item
    return value


def _reject_constant(_):
    _held()


class KeylessHourlySession:
    """One exact, already reserved plan member; never a source grant issuer."""

    def __init__(self, *, grant, plan, admission, charge, permit, floor, client,
                 authorize, claim_send, settle_confirmed, cooldown_confirmed, clock):
        self.grant, self.plan, self.admission, self.charge = grant, plan, admission, charge
        self.permit, self.floor, self.client = permit, floor, client
        self.transport = client._transport
        self.claim_send = claim_send
        self.authorize, self.settle_confirmed, self.cooldown_confirmed = authorize, settle_confirmed, cooldown_confirmed
        self.clock = clock
        self._lock, self._used = Lock(), False
        self._settled_page = None
        self._verification_claimed = False

    def _current(self):
        now = self.clock()
        grant, charge, permit, plan, admission = self.grant, self.charge, self.permit, self.plan, self.admission
        _authorize(plan, admission, now)
        if (type(grant) is not KeylessSourceGrant or type(grant.source) is not ProposedSource
                or grant.source not in (ProposedSource.YUBHUB, ProposedSource.PEGEL)
                or (grant.source, grant.grant_sha256) not in admission.source_grants
                or not _sha(grant.grant_sha256,64) or not _sha(grant.request_sha256,64)
                or type(grant.expires_at) is not datetime or grant.expires_at.tzinfo is not UTC
                or not now < grant.expires_at <= admission.expires_at
                or type(charge) is not ConfirmedQuotaCharge or charge.denial is not None
                or charge.admission_authority is not False or not _sha(charge.checkpoint_head,40)
                or type(permit) is not Reservation or type(charge.reservations) is not tuple
                or len(charge.reservations) != len(plan.attempts)
                or any(type(p) is not Reservation or type(p.ordinal) is not int or p.ordinal != i
                       or p.source != plan.attempts[i].source or p.max_records != plan.attempts[i].maximum_records
                       or p.scope != _scope(plan,now,allow_yub=True) or not _uuid4(p.token) or p.bootstrap is not False
                       for i,p in enumerate(charge.reservations))
                or len({p.token for p in charge.reservations}) != len(charge.reservations)
                or sum(p == permit for p in charge.reservations) != 1
                or permit.scope != _scope(plan, now, allow_yub=True) or permit.bootstrap is not False
                or permit.source != grant.source.value or permit.max_records != 10
                or type(permit.ordinal) is not int or not 0 <= permit.ordinal < len(plan.attempts)
                or plan.attempts[permit.ordinal].source != permit.source
                or plan.attempts[permit.ordinal].maximum_records != permit.max_records
                or type(self.floor) is not ProviderFloor or self.floor.day != now.date().isoformat()
                or self.floor.month != now.strftime('%Y-%m') or not source_only_local_environment()
                or not _direct_client(self.client,self.transport)
                or self.authorize(grant, plan, admission, charge, permit) is not True):
            _held()
        url=_url(grant.source,grant.region)
        if hashlib.sha256(str(url).encode()).hexdigest() != grant.request_sha256:
            _held()
        after=self.clock()
        if (type(after) is not datetime or after.tzinfo is not UTC or not now<=after<grant.expires_at
                or not source_only_local_environment() or not _direct_client(self.client,self.transport)):
            _held()
        _authorize(plan,admission,after)
        return after,url

    def fetch(self):
        with self._lock:
            if self._used:
                _held()
            self._used=True
            try:
                before,url=self._current()
                # The trusted combined-plan host must atomically consume each
                # exact precharged permit once, across all session instances.
                # Durable replay is still held by the original-hour journal.
                if self.claim_send(self.grant,self.plan,self.admission,self.charge,self.permit) is not True:
                    _held()
                sent,checked_url=self._current()
                if sent<before or checked_url!=url:
                    _held()
                request=httpx.Request('GET',url,headers={'Accept':'application/json','Accept-Encoding':'identity'},
                    extensions={'timeout':{'connect':5.0,'read':8.0,'write':5.0,'pool':5.0}})
                response=self.client.send(request,stream=True,follow_redirects=False)
                try:
                    observed=self.clock()
                    if (response.request is not request or response.history
                            or type(observed) is not datetime or observed.tzinfo is not UTC
                            or not sent <= observed < self.grant.expires_at):
                        _held()
                    if response.status_code==429 or (self.grant.source is ProposedSource.YUBHUB
                            and response.status_code==403 and 'retry-after' in response.headers):
                        default=(YUBHUB_DEFAULT_COOLDOWN_SECONDS if self.grant.source is ProposedSource.YUBHUB
                                 else PEGEL_DEFAULT_COOLDOWN_SECONDS)
                        seconds=max(default,_parse_retry_after(response.headers.get('Retry-After'),observed,default))
                        # Record the exact pre-expiry throttle even if the
                        # bounded protected persistence crosses expiry. That
                        # operation cannot grant a new request or settlement.
                        receipt=self.cooldown_confirmed(self.permit,observed,seconds)
                        if (type(receipt) is not ConfirmedQuotaCooldown or receipt.admission_authority is not False
                                or not _sha(receipt.checkpoint_head,40) or receipt.checkpoint_head==self.charge.checkpoint_head):
                            _held()
                        _held()  # Never settle or retry throttling as success.
                    if (response.status_code!=200 or response.headers.get_list('set-cookie')
                            or response.headers.get_list('content-encoding') not in ([],['identity'])
                            or self.client.cookies):
                        _held()
                    lengths=response.headers.get_list('content-length')
                    media=response.headers.get_list('content-type')
                    if (len(lengths)>1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit()
                            or int(lengths[0])>MAX_RESPONSE_BYTES)) or len(media)!=1
                            or media[0].split(';',1)[0].strip().lower()!='application/json'):
                        _held()
                    body_bytes=bytearray()
                    for chunk in response.iter_raw(chunk_size=8192):
                        if len(body_bytes)+len(chunk)>MAX_RESPONSE_BYTES:
                            _held()
                        body_bytes.extend(chunk)
                    if lengths and len(body_bytes)!=int(lengths[0]):
                        _held()
                    body=json.loads(body_bytes,object_pairs_hook=_unique,parse_constant=_reject_constant)
                finally:
                    response.close()
                    self.client.cookies.clear()
                final,_=self._current()
                if final<observed:
                    _held()
                outer=body.get('data') if type(body) is dict else None
                if self.grant.source is ProposedSource.YUBHUB:
                    rows=outer.get('jobs') if type(outer) is dict else None
                else:
                    rows=outer
                    if type(body.get('publicationEligibilityVersion')) is not int or body['publicationEligibilityVersion']!=1:
                        _held()
                    if type(rows) is list and len(rows)<=self.permit.max_records:
                        pagination=body.get('pagination')
                        if (type(pagination) is not dict or not all(type(pagination.get(k)) is int for k in ('page','pageSize','totalCount','totalPages'))
                                or pagination['page']!=1 or pagination['pageSize']!=self.permit.max_records
                                or pagination['totalCount']<len(rows) or pagination['totalPages']<int(bool(rows))):
                            _held()
                if type(rows) is not list:
                    _held()
                actual=len(rows)
                receipt=self.settle_confirmed(self.permit,actual,self.floor,final)
                if (type(receipt) is not ConfirmedQuotaSettlement or receipt.admission_authority is not False
                        or type(receipt.settled_count) is not int or receipt.settled_count!=1
                        or type(receipt.held_count) is not int or receipt.held_count
                        or not _sha(receipt.checkpoint_head,40) or receipt.checkpoint_head==self.charge.checkpoint_head
                        or actual>self.permit.max_records or not all(type(row) is dict for row in rows)):
                    _held()
                if self.grant.source is ProposedSource.YUBHUB:
                    leads=tuple(normalize_yubhub_row(row,region='us',feed_url=str(url)) for row in rows)
                else:
                    leads=tuple(normalize_pegel_row(row,region='europe',market='berlin',publication_eligibility_version=1) for row in rows)
                page=SourceQualifiedDiscoveryPage(self.grant.source.value,self.grant.region,actual,leads,receipt.checkpoint_head)
                self._settled_page=page
                return page
            except Exception:  # noqa: BLE001 -- unknown outcomes retain debit; no private response escapes.
                _held()

    def claim_verification(self, page):
        """Consume this invocation's actual settled page only once."""
        with self._lock:
            if page is not self._settled_page or page is None or self._verification_claimed:
                _held()
            self._verification_claimed=True
