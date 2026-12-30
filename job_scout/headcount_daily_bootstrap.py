"""Journal-bound, one-request daily Headcount usage refresh.

Call only after a separately verified standing account/runner scope and the
existing authoritative journal acknowledges the zero-record reservation. The
result is usable only after a second durable settlement. No direct source
list, scheduler enablement, credential loader or delivery is included.
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from threading import Lock

import httpx

from job_scout.headcount_hourly_session import _direct_client
from job_scout.headcount_usage_fields import (
    ANALYTICS_BODY_CAP,
    DAILY_REQUEST_CAP,
    FREE_TIER_RECORD_ALLOWANCE,
    _analytics_records,
    _canonical_utc,
    _check_response_freshness,
    _header,
    _month_reset,
    _triad,
    _uint,
    _unique_json,
    usage_window,
)
from job_scout.storage.shared_index_journal import (
    ConfirmedQuotaCharge,
    ConfirmedQuotaSettlement,
    IndexJournalHeld,
    _sha,
)
from job_scout.storage.shared_index_quota import ProviderFloor, Reservation, RunScope, _uuid4
from job_scout.storage.shared_index_slot_checkpoint import _bootstrap_scope


@dataclass(frozen=True, repr=False)
class VerifiedBootstrapReset:
    """In-memory evidence of the actual prior provider observation + durable settlement.

    The protected host must still independently bind this object to the exact
    authenticated account, checkpoint parent and current source continuity.
    """
    charge_head: str
    permit: Reservation = field(repr=False)
    settlement: ConfirmedQuotaSettlement
    floor: ProviderFloor
    account_key_sha256: str = field(repr=False)
    observed_at: datetime
    next_reset: datetime


class DailyHeadcountBootstrapSession:
    def __init__(self, *, charge, account_key_sha256, original_hour, verified_at, deadline,
                 standing_account_scope_verified, client, clock, settle_confirmed):
        self.charge = charge
        self.key_sha256 = account_key_sha256
        self.hour = original_hour
        self.verified_at = verified_at
        self.deadline = deadline
        self.standing_account_scope_verified = standing_account_scope_verified
        self.client = client
        self.transport = client._transport
        self.clock = clock
        self.settle_confirmed = settle_confirmed
        self._claimed = False
        self._confirmed_reset = None
        self._lock = Lock()

    @property
    def confirmed_reset(self):
        return self._confirmed_reset

    def _send_time_valid(self, now):
        return (type(now) is datetime and now.tzinfo is UTC and type(self.hour) is datetime
                and self.hour.tzinfo is UTC and not (self.hour.minute or self.hour.second or self.hour.microsecond)
                and self.hour <= self.verified_at <= now < self.hour + timedelta(hours=1)
                and type(self.deadline) is datetime and self.deadline.tzinfo is UTC and now < self.deadline)

    def observe_and_settle(self, key):
        with self._lock:
            if self._claimed:
                raise IndexJournalHeld('daily Headcount refresh held')
            self._claimed = True
        try:
            now = self.clock()
            charge = self.charge
            if (self.standing_account_scope_verified is not True or type(charge) is not ConfirmedQuotaCharge
                    or charge.denial is not None or charge.admission_authority is not False
                    or not _sha(charge.checkpoint_head,40) or type(charge.reservations) is not tuple
                    or len(charge.reservations) != 1 or not self._send_time_valid(now)
                    or not _direct_client(self.client,self.transport) or not _sha(self.key_sha256,64)
                    or type(key) is not str or not key or ',' in key or any(ch.isspace() for ch in key)
                    or not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(),self.key_sha256)):
                raise IndexJournalHeld('daily Headcount refresh held')
            permit = charge.reservations[0]
            if (type(permit) is not Reservation or type(permit.scope) is not RunScope or permit.scope != _bootstrap_scope(now)
                    or type(permit.ordinal) is not int or permit.ordinal != 0 or permit.source != 'headcountlabs'
                    or type(permit.max_records) is not int or permit.max_records != 0
                    or permit.bootstrap is not True or not _uuid4(permit.token)):
                raise IndexJournalHeld('daily Headcount refresh held')
            start,end = usage_window(now)
            request = httpx.Request('GET','https://api.headcountlabs.com/v1/usage/analytics',
                                    params={'from':start,'to':end},
                                    headers={'Authorization':'Bearer '+key,'Accept-Encoding':'identity',
                                             'Cache-Control':'no-cache, no-store','Accept':'application/json'},
                                    extensions={'timeout':{'connect':5.0,'read':8.0,'write':5.0,'pool':5.0}})
            sent = self.clock()
            if not self._send_time_valid(sent) or not _direct_client(self.client,self.transport):
                raise IndexJournalHeld('daily Headcount refresh held')
            response = self.client.send(request,stream=True,follow_redirects=False)
            try:
                lengths = response.headers.get_list('content-length')
                media = response.headers.get_list('content-type')
                if (response.status_code != 200 or response.request is not request or response.history
                        or response.headers.get_list('set-cookie') or response.headers.get_list('content-encoding') not in ([],['identity'])
                        or len(lengths)>1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit()
                                                            or int(lengths[0])>ANALYTICS_BODY_CAP))
                        or len(media)!=1 or media[0].split(';',1)[0].strip().lower()!='application/json'):
                    raise IndexJournalHeld('daily Headcount refresh held')
                data = bytearray()
                for chunk in response.iter_raw(chunk_size=8192):
                    if len(data)+len(chunk)>ANALYTICS_BODY_CAP:
                        raise IndexJournalHeld('daily Headcount refresh held')
                    data.extend(chunk)
                if lengths and int(lengths[0])!=len(data):
                    raise IndexJournalHeld('daily Headcount refresh held')
                observed = httpx.Response(200,headers=response.headers.multi_items(),content=bytes(data),request=request)
                received = self.clock()
            finally:
                response.close()
            if (type(received) is not datetime or received.tzinfo is not UTC or not sent<=received<self.hour+timedelta(hours=1)
                    or received.date()!=sent.date() or _header(observed,'X-Data-Requests-Window')!='day'):
                raise IndexJournalHeld('daily Headcount refresh held')
            _check_response_freshness(observed,sent,received)
            requests = _triad(observed,'X-Data-Requests',DAILY_REQUEST_CAP)
            records = _triad(observed,'X-Data-Records',FREE_TIER_RECORD_ALLOWANCE)
            next_reset = _canonical_utc(_header(observed,'X-Data-Records-Reset'))
            if next_reset!=_month_reset(sent):
                raise IndexJournalHeld('daily Headcount refresh held')
            body = _unique_json(observed)
            records = max(records,_analytics_records(body,request,sent,received,requests))
            raw_charge = _header(observed,'X-Data-Records-Charged',optional=True)
            actual = 0 if raw_charge is None else _uint(raw_charge)
            if actual>records:
                raise IndexJournalHeld('daily Headcount refresh held')
            floor = ProviderFloor(sent.date().isoformat(),sent.strftime('%Y-%m'),records,requests)
            result = self.settle_confirmed(permit=permit,actual_records=actual,floor=floor)
            if (type(result) is not ConfirmedQuotaSettlement or result.admission_authority is not False
                    or not _sha(result.checkpoint_head,40) or result.checkpoint_head==charge.checkpoint_head
                    or type(result.settled_count) is not int or result.settled_count!=1
                    or type(result.held_count) is not int or result.held_count!=0 or actual!=0):
                raise IndexJournalHeld('daily Headcount refresh held')
            self._confirmed_reset=VerifiedBootstrapReset(charge.checkpoint_head,permit,result,floor,
                                                        self.key_sha256,received,next_reset)
            return floor
        except Exception:  # noqa: BLE001 -- unknown request or settlement stays charged, no raw logs.
            raise IndexJournalHeld('daily Headcount refresh held') from None
