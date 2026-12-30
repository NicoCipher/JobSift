"""YubHub typed REST fixture session using the same v2 shared quota writer.

No full vendor schema, real issuer, source transport or activation is implied.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from threading import Lock

import httpx

from job_scout.pegel_fixture_session import record_fixture_rate_limit
from job_scout.storage.shared_index_quota import Reservation, _utc
from job_scout.storage.shared_quota_v2_fixture import FixtureSharedIndexQuotaV2
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.storage.source_discovery import _begin_write

_BASE="https://api.yubhub.co"


@dataclass(frozen=True)
class YubHubFixturePage:
    region: str
    path: str
    query: tuple[tuple[str,str],...]


@dataclass(frozen=True)
class TrustedYubHubFixtureEvidence:
    source: ProposedSource
    egress_scope_sha256: str = field(repr=False)
    next_ordinal: int
    pages: tuple[YubHubFixturePage,...]


def _valid_page(page):
    if (type(page) is not YubHubFixturePage or page.region not in {"us","europe"}
            or type(page.path) is not str or type(page.query) is not tuple
            or any(type(pair) is not tuple or len(pair)!=2 or any(type(value) is not str for value in pair)
                   for pair in page.query)):
        return False
    query=dict(page.query)
    if len(query)!=len(page.query):
        return False
    if page.path=="/search":
        if (set(query) not in ({"q","arrangement"},{"q","arrangement","country"})
                or query["arrangement"]!="remote" or not re.fullmatch(r"[A-Za-z -]{1,64}",query["q"])):
            return False
        if "country" in query and not re.fullmatch(r"[A-Z]{2}",query["country"]):
            return False
        if page.region=="us":
            return query.get("country")=="US"
        from job_scout.free_job_indexes import _EU_COUNTRY_CODES
        return "country" not in query or query["country"] in _EU_COUNTRY_CODES
    return not query and bool(re.fullmatch(r"/stats/by-facet/(?:skill|category)/[a-z0-9-]{1,64}",page.path))


class YubHubFixtureSession:
    """One source-qualified reservation and one matching observation per attempt."""

    def __init__(self, guard: FixtureSharedIndexQuotaV2, evidence: TrustedYubHubFixtureEvidence):
        if (type(guard) is not FixtureSharedIndexQuotaV2 or type(evidence) is not TrustedYubHubFixtureEvidence
                or evidence.source is not ProposedSource.YUBHUB
                or type(evidence.egress_scope_sha256) is not str
                or not re.fullmatch(r"[0-9a-f]{64}",evidence.egress_scope_sha256)
                or type(evidence.next_ordinal) is not int
                or not 1<=evidence.next_ordinal<guard.authority.scope.request_cap
                or type(evidence.pages) is not tuple or not evidence.pages
                or not all(_valid_page(page) for page in evidence.pages)
                or len(set(evidence.pages))!=len(evidence.pages)
                or not guard._authorized(evidence.source,guard.authority.scope,guard.authority.floor,
                                         evidence.egress_scope_sha256)):
            raise ValueError("YubHub fixture authority unavailable")
        self.guard=guard
        self.evidence=evidence
        self.ordinal=evidence.next_ordinal
        self._lock=Lock()
        self._held=False
        self._inflight: tuple[Reservation,httpx.URL] | None=None
        self._attempted_pages: set[tuple[str,tuple[tuple[str,str],...]]]=set()
        self.last_confirmed_charge: int | None=None
        self.last_rate_limited=False

    def reserve(self,client,http_store,url,params,*,region) -> Reservation|None:
        from job_scout.free_job_indexes import _fixture_client, _fixture_store

        with self._lock:
            self.last_confirmed_charge=None
            self.last_rate_limited=False
            if (self._held or not self.guard._within_slot() or not _fixture_client(client)
                    or not _fixture_store(http_store) or self.guard.store is not http_store
                    or type(params) is not dict or type(params.get("page")) is not int or params["page"]!=1
                    or type(params.get("perPage")) is not int or not 1<=params["perPage"]<=30):
                return None
            extras={key:value for key,value in params.items() if key not in {"page","perPage"}}
            if type(region) is not str or any(type(key) is not str or type(value) is not str for key,value in extras.items()):
                return None
            if not any(region==page.region and url==_BASE+page.path and extras==dict(page.query)
                       for page in self.evidence.pages):
                return None
            page_key=(url,tuple(sorted(extras.items())))
            if page_key in self._attempted_pages:
                return None
            self._held=True
            try:
                permit=self.guard.reserve(self.guard.authority.scope,ordinal=self.ordinal,
                    source=self.evidence.source,max_records=params["perPage"],floor=self.guard.authority.floor,
                    egress_scope_sha256=self.evidence.egress_scope_sha256)
                if permit is None or not self.guard._within_slot():
                    return None
                # Recheck persisted cooldown after reserve acknowledgement.
                # An already charged attempt remains charged if the fence appeared.
                with http_store.repository.connect() as connection:
                    _begin_write(connection)
                    if self.guard._source_admission_held(connection,"yubhub",_utc(self.guard.clock())):
                        return None
                self.ordinal+=1
                self._attempted_pages.add(page_key)
                self._inflight=(permit,httpx.URL(url,params=params))
                return permit
            except (RuntimeError,ValueError,TypeError,KeyError,OSError,sqlite3.DatabaseError):
                return None

    def hold_unknown(self, permit) -> None:
        """Consume only the exact pending observation, preserving its charged maximum."""
        with self._lock:
            if self._inflight is not None and self._inflight[0] == permit:
                self._inflight = None
                self._held = True

    def settle(self,permit,response) -> bool:
        from job_scout.free_job_indexes import MAX_RESPONSE_BYTES

        with self._lock:
            try:
                if self._inflight is None:
                    return False
                expected,expected_url=self._inflight
                self._inflight=None  # one observation; never replace unknown reply
                if (permit!=expected or response.history or response.request.method!="GET"
                        or response.request.url!=expected_url):
                    return False
                if response.status_code==429 or (response.status_code==403 and "Retry-After" in response.headers):
                    record_fixture_rate_limit(self.guard,"yubhub",response)
                    self.last_rate_limited=True
                    return False
                if (not self.guard._within_slot() or response.status_code!=200
                        or len(response.content)>MAX_RESPONSE_BYTES):
                    return False

                def unique(pairs):
                    result={}
                    for key,value in pairs:
                        if key in result:
                            raise ValueError("ambiguous fixture response")
                        result[key]=value
                    return result

                def invalid_constant(_value):
                    raise ValueError("ambiguous fixture response")

                body=json.loads(response.content,object_pairs_hook=unique,parse_constant=invalid_constant)
                data=body.get("data") if type(body) is dict else None
                jobs=data.get("jobs") if type(data) is dict else None
                if type(jobs) is not list:
                    return False
                # Raw typed-list denominator only; this is not a complete
                # JobSummary schema claim. Row qualification happens later.
                actual=len(jobs)
                settled=self.guard.settle(permit,actual_records=actual,floor=self.guard.authority.floor,
                    egress_scope_sha256=self.evidence.egress_scope_sha256)
                self.last_confirmed_charge=actual
                if not settled:
                    return False
                self._held=False
                return True
            except (RuntimeError,ValueError,TypeError,KeyError,OSError,sqlite3.DatabaseError):
                return False
