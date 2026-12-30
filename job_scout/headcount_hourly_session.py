"""One confirmed journal reservation through the existing Headcount GET gate.

This hosted adapter consumes a *previously confirmed* exact plan reservation;
it cannot charge the journal, issue owner approval, choose a provider query,
initialize state or deliver. Any uncertain request/settlement stays held.
"""
from __future__ import annotations

import hashlib
import hmac
import ssl
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Lock

import httpcore
import httpx

from job_scout.headcount_hourly_list_receipt import (
    HeadcountCombinedV3ListEvidence,
    HeadcountHourlyListEvidence,
    HeadcountStandingFreeOnlyListEvidence,
    _combined_member,
    _cost_evidence_valid,
    validate_hourly_list_receipt,
)
from job_scout.headcount_usage_authority import ResponseObservation
from job_scout.headcount_usage_fields import _uint
from job_scout.shared_index_session import SharedIndexSession
from job_scout.storage.shared_index_journal import (
    ConfirmedQuotaCharge,
    ConfirmedQuotaSettlement,
    _sha,
)
from job_scout.storage.shared_index_quota import Reservation, RunScope, _uuid4
from job_scout.storage.shared_index_slot_checkpoint import SlotQuotaPlan, _scope
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

MAX_BODY = 2 * 1024 * 1024


def _direct_client(client, bound_transport, *, request_hooks=(), response_hooks=()) -> bool:
    if (type(client) is not httpx.Client or type(client._transport) is not httpx.HTTPTransport
            or client._transport is not bound_transport or client.is_closed or client.trust_env
            or client.auth is not None or set(client.event_hooks)!={'request','response'}
            or tuple(client.event_hooks['request'])!=request_hooks
            or tuple(client.event_hooks['response'])!=response_hooks or any(client._mounts.values())
            or client.follow_redirects or client.cookies or client.params
            or any(name in client.headers for name in ("authorization", "proxy-authorization", "cookie"))):
        return False
    pool = client._transport._pool
    context = getattr(pool, "_ssl_context", None)
    return (type(pool) is httpcore.ConnectionPool and getattr(pool, "_proxy", None) is None
            and type(getattr(pool, "_retries", None)) is int and pool._retries == 0
            and getattr(pool, "_uds", None) is None and isinstance(context, ssl.SSLContext)
            and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True)


class JournalBoundHeadcountListSession(SharedIndexSession):
    """Exact staged Headcount-only session; the old mock session is unchanged."""

    def __init__(self, *, evidence: HeadcountHourlyListEvidence, store: SourceDiscoveryStore,
                 client: httpx.Client, clock: Callable[[], datetime],
                 settle_confirmed: Callable[..., ConfirmedQuotaSettlement],
                 send_deadline: datetime | None = None,
                 authorize_combined=None, claim_combined_send=None):
        self.evidence = evidence
        self.store = store
        self.client = client
        self.transport = client._transport
        self.clock = clock
        self.settle_confirmed = settle_confirmed
        self.send_deadline = send_deadline
        self.authorize_combined = authorize_combined
        self.claim_combined_send = claim_combined_send
        self.floor = evidence.floor
        self.last_confirmed_charge = None
        self._phase = "new"
        self._validated = False
        self._lock = Lock()
        self._permit = None
        self._observation = None

    def _within_hour(self) -> bool:
        now = self.clock()
        hour = self.evidence.plan.original_hour
        return type(now) is datetime and now.tzinfo is UTC and hour <= now < hour + timedelta(hours=1) and now.date() == hour.date() and (self.send_deadline is None or (type(self.send_deadline) is datetime and self.send_deadline.tzinfo is UTC and now < self.send_deadline))

    def _valid_url(self, url, permit) -> bool:
        try:
            query=url.params.multi_items()
            limits=url.params.get_list("limit")
            return (type(url) is httpx.URL and url == self.evidence.exact_url and url.scheme == "https"
                    and url.host == "api.headcountlabs.com" and url.port is None and not url.userinfo and not url.fragment
                    and url.path == "/v1/jobs" and len({name for name,_ in query}) == len(query)
                    and len(limits)==1 and 0 < _uint(limits[0]) == permit.max_records)
        except (ValueError, TypeError, AttributeError):
            return False

    def _combined_current(self):
        # Both callbacks belong to the protected caller. This transport cannot
        # substitute for genuine independent authorization or a shared claim.
        ev = self.evidence
        try:
            before = self.clock()
            permit = _combined_member(ev,before)
            if (permit is None or not self._within_hour() or not _direct_client(self.client,self.transport)
                    or not callable(self.authorize_combined) or not callable(self.claim_combined_send)
                    or self.authorize_combined(ev,permit) is not True):
                return None
            after = self.clock()
            if (type(after) is not datetime or after.tzinfo is not UTC or after<before
                    or _combined_member(ev,after)!=permit or not self._within_hour()
                    or not _direct_client(self.client,self.transport)):
                return None
            return permit
        except Exception:  # noqa: BLE001 -- any unknown authorization is held.
            return None

    def validates(self, key: str, store, records: int, requests: int, client: httpx.Client) -> bool:
        ev = self.evidence
        if type(ev) is HeadcountCombinedV3ListEvidence:
            permit=self._combined_current()
            self._validated=(self._phase == 'new' and permit is not None and self._valid_url(ev.exact_url,permit)
                and type(store) is SourceDiscoveryStore and store is self.store
                and type(store.repository) is SQLiteRepository and not store.repository.remote_url
                and client is self.client and isinstance(key,str)
                and hashlib.sha256(key.encode()).hexdigest()==ev.account_key_sha256
                and type(records) is int and records==permit.max_records
                and type(requests) is int and requests==1)
            return self._validated
        self._validated = (
            self._phase == "new" and type(ev) in (HeadcountHourlyListEvidence,HeadcountStandingFreeOnlyListEvidence)
            and type(ev.plan) is SlotQuotaPlan and type(ev.confirmed_charge) is ConfirmedQuotaCharge
            and _sha(ev.confirmed_charge.checkpoint_head,40) and ev.headcount_continuity_verified is True
            and ev.other_indexes_held is True and _cost_evidence_valid(ev,self.clock())
            and len(ev.plan.attempts) == 1 and ev.plan.attempts[0].source == "headcountlabs"
            and ev.confirmed_charge.denial is None and ev.confirmed_charge.admission_authority is False
            and type(ev.confirmed_charge.reservations) is tuple and len(ev.confirmed_charge.reservations) == 1
            and type(ev.confirmed_charge.reservations[0]) is Reservation
            and type(ev.confirmed_charge.reservations[0].scope) is RunScope
            and ev.confirmed_charge.reservations[0].scope == _scope(ev.plan, self.clock())
            and _uuid4(ev.confirmed_charge.reservations[0].token)
            and self._valid_url(ev.exact_url, ev.confirmed_charge.reservations[0])
            and type(store) is SourceDiscoveryStore and store is self.store
            and type(store.repository) is SQLiteRepository and not store.repository.remote_url
            and client is self.client and _direct_client(client, self.transport)
            and isinstance(key, str) and hashlib.sha256(key.encode()).hexdigest() == ev.account_key_sha256
            and type(records) is int and records == ev.plan.attempts[0].maximum_records
            and type(requests) is int and requests == 1 and self._within_hour()
        )
        return self._validated

    def reserve(self, path: str, params: dict | None) -> Reservation | None:
        with self._lock:
            if self._phase != "new" or not self._validated:
                return None
            self._phase = "held"
        if path != "/v1/jobs" or not self._within_hour() or not _direct_client(self.client, self.transport):
            return None
        url = httpx.URL("https://api.headcountlabs.com" + path, params=params)
        if type(self.evidence) is HeadcountCombinedV3ListEvidence:
            permit=self._combined_current()
            if permit is None or not self._valid_url(url,permit):
                return None
        else:
            permit = self.evidence.confirmed_charge.reservations[0]
            if (not self._valid_url(url,permit) or permit.ordinal != 0 or permit.source != "headcountlabs"
                    or permit.bootstrap is not False or permit.max_records != self.evidence.plan.attempts[0].maximum_records):
                return None
        with self._lock:
            self._permit = permit
            self._phase = "reserved"
        return permit

    def send_observation(self, *, client, url, params, headers, permit):
        with self._lock:
            if self._phase != "reserved" or client is not self.client or type(permit) is not Reservation or permit != self._permit:
                raise httpx.RequestError("hourly Headcount observation held")
            self._phase = "held"  # Claim before any injected clock or transport call.
        if not self._within_hour() or not _direct_client(client,self.transport):
            raise httpx.RequestError("hourly Headcount observation held")
        request = httpx.Request("GET", url, params=params, headers={**headers,"Accept-Encoding":"identity"},
                                extensions={"timeout":{"connect":5.0,"read":8.0,"write":5.0,"pool":5.0}})
        auth=request.headers.get_list("Authorization")
        if (not self._valid_url(request.url,permit) or len(auth)!=1 or not auth[0].startswith("Bearer ")
                or "," in auth[0] or not auth[0][7:] or any(ch.isspace() for ch in auth[0][7:])
                or not hmac.compare_digest(hashlib.sha256(auth[0][7:].encode()).hexdigest(),self.evidence.account_key_sha256)
                or request.headers.get_list("Cookie") or request.headers.get_list("Proxy-Authorization")):
            raise httpx.RequestError("hourly Headcount observation held")
        if type(self.evidence) is HeadcountCombinedV3ListEvidence:
            try:
                if (self._combined_current()!=permit
                        or self.claim_combined_send(self.evidence,permit) is not True
                        or self._combined_current()!=permit):
                    raise ValueError('combined member held')
            except Exception:  # noqa: BLE001 -- failed or unknown shared claim remains held.
                raise httpx.RequestError('hourly Headcount observation held') from None
        sent = self.clock()
        hour = self.evidence.plan.original_hour
        if type(sent) is not datetime or sent.tzinfo is not UTC or not hour <= sent < hour + timedelta(hours=1) or sent.date()!=hour.date() or (self.send_deadline is not None and sent >= self.send_deadline):
            raise httpx.RequestError("hourly Headcount observation held")
        if (type(self.evidence) is HeadcountCombinedV3ListEvidence
                and (_combined_member(self.evidence,sent)!=permit or not _direct_client(client,self.transport))):
            raise httpx.RequestError('hourly Headcount observation held')
        response = client.send(request,stream=True,follow_redirects=False)
        try:
            if (response.request is not request or response.history or response.headers.get_list("set-cookie")
                    or response.headers.get_list("content-encoding") not in ([],["identity"])):
                raise httpx.RequestError("hourly Headcount observation held")
            lengths=response.headers.get_list("content-length")
            media=response.headers.get_list("content-type")
            if (len(lengths)>1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit()
                                               or int(lengths[0])>MAX_BODY))
                    or len(media)!=1 or media[0].split(";",1)[0].strip().lower() not in {"application/json","application/problem+json"}):
                raise httpx.RequestError("hourly Headcount observation held")
            body=bytearray()
            for chunk in response.iter_raw(chunk_size=8192):
                if len(body)+len(chunk)>MAX_BODY:
                    raise httpx.RequestError("hourly Headcount observation held")
                body.extend(chunk)
            if lengths and len(body)!=int(lengths[0]):
                raise httpx.RequestError("hourly Headcount observation held")
            bounded=httpx.Response(response.status_code,headers=response.headers.multi_items(),content=bytes(body),request=request)
            observed=ResponseObservation(permit,request,bounded,sent,self.clock(),True)
            with self._lock:
                self._observation=observed
                self._phase="observed"
            return bounded
        finally:
            response.close()

    def settle(self, permit, response, path) -> bool:
        with self._lock:
            if (self._phase != "observed" or self._observation is None or path != "/v1/jobs"
                    or type(permit) is not Reservation or permit != self._permit):
                return False
            self._phase = "held"
            observation=self._observation
            self._observation=None
        proof=validate_hourly_list_receipt(response,permit,evidence=self.evidence,observation=observation)
        if proof is None:
            return False
        self.last_confirmed_charge=proof.actual_records
        self.floor=proof.floor
        result=self.settle_confirmed(permit=permit,actual_records=proof.actual_records,floor=proof.floor)
        if (type(result) is not ConfirmedQuotaSettlement or result.admission_authority is not False
                or not _sha(result.checkpoint_head,40) or result.checkpoint_head==self.evidence.confirmed_charge.checkpoint_head
                or type(result.settled_count) is not int or result.settled_count != 1
                or type(result.held_count) is not int or result.held_count != 0):
            return False
        with self._lock:
            self._phase="complete"
        return True

    def hold_unknown(self, permit):
        with self._lock:
            if type(permit) is Reservation and permit == self._permit and self._phase != "complete":
                self._phase="held"
                self._observation=None
