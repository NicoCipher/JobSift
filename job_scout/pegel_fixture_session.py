"""Prospective Pegel exact-request authority for trusted disposable fixtures only.

No production issuer or transport. The existing v1 quota ledger distinguishes
Headcount and Pegel; no YubHub authority is created or aliased here.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from threading import Lock

import httpx

from job_scout.shared_index_session import scheduled_scope_id
from job_scout.storage.shared_index_quota import (
    ProviderFloor,
    Reservation,
    RunScope,
    SharedIndexQuota,
    _scope_day,
    _utc,
)
from job_scout.storage.source_discovery import _begin_write

_ENDPOINT = "https://pegel.berlin/api/v1/jobs"
_MARKETS = frozenset({"berlin", "hamburg", "munich", "paris"})


def _reject_json_constant(_):
    raise ValueError("non-JSON fixture constant")


def record_fixture_rate_limit(guard, source: str, response: httpx.Response) -> None:
    """Exact source fixture cooldown under the existing writer lock."""
    from job_scout.free_job_indexes import (
        MAX_COOLDOWN_SECONDS,
        PEGEL_DEFAULT_COOLDOWN_SECONDS,
        YUBHUB_DEFAULT_COOLDOWN_SECONDS,
        _fixture_store,
        _parse_retry_after,
    )

    if source not in {"pegel","yubhub"} or not _fixture_store(guard.store):
        raise ValueError("fixture cooldown authority unavailable")
    default = PEGEL_DEFAULT_COOLDOWN_SECONDS if source=="pegel" else YUBHUB_DEFAULT_COOLDOWN_SECONDS
    minimum = 1 if source=="pegel" else YUBHUB_DEFAULT_COOLDOWN_SECONDS
    namespace="free-index:"+source
    with guard.store.repository.connect() as connection:
        _begin_write(connection)
        now=_utc(guard.clock())
        delay=_parse_retry_after(response.headers.get("Retry-After"),now,default)
        until=now+timedelta(seconds=min(max(delay,minimum),MAX_COOLDOWN_SECONDS))
        existing=connection.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            (namespace,"__cooldown__"),
        ).fetchone()
        previous=PegelFixtureSession._cooldown_until(existing)
        until=max(until,previous) if previous is not None else until
        payload=json.dumps({"until":until.isoformat(),"reason":"http_429",
                             "seconds":int((until-now).total_seconds())},sort_keys=True,separators=(",",":"))
        connection.execute(
            "INSERT INTO source_discovery_cursors "
            "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(discovery_source,query_id) DO UPDATE SET "
            "crawl_id=excluded.crawl_id,updated_at=excluded.updated_at",
            (namespace,"__cooldown__",payload,0,1,now.isoformat()),
        )


@dataclass(frozen=True)
class TrustedPegelFixtureEvidence:
    """Test-injected source/egress/scope assertion; never environment authority."""

    source: str
    egress_scope_sha256: str = field(repr=False)
    scope: RunScope
    original_slot: datetime
    floor: ProviderFloor
    next_ordinal: int
    markets: tuple[str, ...]


class PegelFixtureSession:
    """Pre-charge only exact permitted fixture pages, settle exact known reply."""

    def __init__(self, guard: SharedIndexQuota, evidence: TrustedPegelFixtureEvidence):
        from job_scout.storage.shared_quota_v2_fixture import FixtureSharedIndexQuotaV2
        from job_scout.storage.shared_quota_v2_preview import ProposedSource

        if (type(guard) not in (SharedIndexQuota, FixtureSharedIndexQuotaV2)
                or type(evidence) is not TrustedPegelFixtureEvidence
                or type(evidence.source) is not str or evidence.source != "pegel"
                or type(evidence.scope) is not RunScope):
            raise ValueError("Pegel fixture authority unavailable")
        slot = _utc(evidence.original_slot)
        if (
            type(evidence.egress_scope_sha256) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", evidence.egress_scope_sha256)
            or evidence.egress_scope_sha256 == "0" * 64
            or evidence.scope.run_id != scheduled_scope_id(slot)
            or _scope_day(evidence.scope) != slot.date().isoformat()
            or slot.hour not in {0, 8, 16} or slot.minute != 43 or slot.second or slot.microsecond
            or type(evidence.floor) is not ProviderFloor
            or type(evidence.next_ordinal) is not int
            or not 1 <= evidence.next_ordinal < evidence.scope.request_cap
            or type(evidence.markets) is not tuple or not evidence.markets
            or any(type(market) is not str or market not in _MARKETS for market in evidence.markets)
            or len(set(evidence.markets)) != len(evidence.markets)
        ):
            raise ValueError("Pegel fixture authority unavailable")
        # Local one-scheduled-slot cap <=40 is below documented 60/min/IP.
        # This is NOT a global egress-rate proof for other consumers.
        self._v2 = type(guard) is FixtureSharedIndexQuotaV2
        if self._v2 and (
            slot != _utc(guard.authority.original_slot)
            or not guard._authorized(ProposedSource.PEGEL, evidence.scope, evidence.floor,
                                     evidence.egress_scope_sha256)
        ):
            raise ValueError("Pegel fixture authority unavailable")
        self.guard = guard
        self.evidence = evidence
        self.ordinal = evidence.next_ordinal
        self._held = False
        self._inflight: tuple[Reservation, httpx.URL] | None = None
        self._lock = Lock()
        self.last_confirmed_charge: int | None = None
        self.last_rate_limited = False

    def _within_slot(self) -> bool:
        now = _utc(self.guard.clock())
        slot = _utc(self.evidence.original_slot)
        return slot <= now < slot + timedelta(minutes=30) and now.date() == slot.date()

    @staticmethod
    def _cooldown_until(row):
        if row is None:
            return None
        payload = json.loads(row["crawl_id"])
        return _utc(datetime.fromisoformat(payload["until"]))

    def _cooldown_active(self) -> bool:
        row = self.guard.store.get_cursor(discovery_source="free-index:pegel", query_id="__cooldown__")
        until = self._cooldown_until(row)
        return until is not None and _utc(self.guard.clock()) < until

    def _record_rate_limit(self, response: httpx.Response) -> None:
        record_fixture_rate_limit(self.guard, "pegel", response)
        self.last_rate_limited = True

    def reserve(self, client: httpx.Client, store, url: str, params: dict | None) -> Reservation | None:
        from job_scout.free_job_indexes import _fixture_client, _fixture_store

        with self._lock:
            self.last_confirmed_charge = None
            self.last_rate_limited = False
            if (
                self._held or not self._within_slot()
                or not _fixture_client(client) or not _fixture_store(store)
                or self.guard.store is not store
                or url != _ENDPOINT or type(params) is not dict
                or set(params) != {"market", "role", "postedWithin", "page", "pageSize"}
                or params["market"] not in self.evidence.markets
                or params["role"] != "software-engineering"
                or params["postedWithin"] != "7d"
                or type(params["page"]) is not int or params["page"] != 1
                or type(params["pageSize"]) is not int
                or not 1 <= params["pageSize"] <= self.evidence.scope.record_cap
            ):
                return None
            # Any uncertain reservation acknowledgement holds this session.
            self._held = True
            try:
                if self._cooldown_active():
                    return None
                if self._v2:
                    from job_scout.storage.shared_quota_v2_preview import ProposedSource

                    permit = self.guard.reserve(
                        self.evidence.scope, ordinal=self.ordinal, source=ProposedSource.PEGEL,
                        max_records=params["pageSize"], floor=self.evidence.floor,
                        egress_scope_sha256=self.evidence.egress_scope_sha256,
                    )
                else:
                    permit = self.guard.reserve(
                        self.evidence.scope, ordinal=self.ordinal, source="pegel",
                        max_records=params["pageSize"], floor=self.evidence.floor,
                        require_bootstrapped=True,
                    )
                if permit is None or not self._within_slot() or self._cooldown_active():
                    return None
                self.ordinal += 1
                self._inflight = (permit, httpx.URL(url, params=params))
                return permit
            except (RuntimeError, ValueError, TypeError, KeyError, OSError, sqlite3.DatabaseError):
                return None

    def hold_unknown(self, permit: Reservation) -> None:
        """Consume an unusable fixture reply without releasing its pending debit."""
        with self._lock:
            if self._inflight is not None and self._inflight[0] == permit:
                self._inflight = None

    def settle(self, permit: Reservation, response: httpx.Response) -> bool:
        from job_scout.free_job_indexes import MAX_RESPONSE_BYTES

        with self._lock:
            try:
                if self._inflight is None:
                    return False
                expected_permit, expected_url = self._inflight
                # One settlement observation only. Unknown or mismatched
                # reply must never be replaced by a later fabricated success.
                self._inflight = None
                if (
                    permit != expected_permit or response.history
                    or response.request.method != "GET" or response.request.url != expected_url
                ):
                    return False
                # An exact 429 signals throttling, not a known record debit.
                # Retain the pending maximum but commit source-wide cooldown.
                if response.status_code == 429:
                    self._record_rate_limit(response)
                    return False
                if (not self._within_slot() or response.status_code != 200
                        or len(response.content) > MAX_RESPONSE_BYTES):
                    return False
                def unique(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise ValueError("ambiguous fixture response")
                        result[key] = value
                    return result

                body = json.loads(response.content, object_pairs_hook=unique, parse_constant=_reject_json_constant)
                if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                    return False
                version, pagination = body.get("publicationEligibilityVersion"), body.get("pagination")
                if type(version) is not int or version != 1:
                    return False
                actual = len(body["data"])
                if actual <= permit.max_records and (
                    type(pagination) is not dict
                    or not all(type(pagination.get(key)) is int for key in ("page", "pageSize", "totalCount", "totalPages"))
                    or pagination["page"] != 1 or pagination["pageSize"] != permit.max_records
                    or pagination["totalCount"] < actual or pagination["totalPages"] < int(actual > 0)
                ):
                    return False
                # Known exact version-one over-return is charged even if its
                # pagination metadata contradicts the returned record count.
                if self._v2:
                    settled = self.guard.settle(
                        permit, actual_records=actual, floor=self.evidence.floor,
                        egress_scope_sha256=self.evidence.egress_scope_sha256,
                    )
                else:
                    settled = self.guard.settle(permit, actual_records=actual, floor=self.evidence.floor)
                self.last_confirmed_charge = actual
                if not settled:
                    return False
                self._held = False
                self._inflight = None
                return True
            except (RuntimeError, ValueError, TypeError, KeyError, OSError, sqlite3.DatabaseError):
                return False
