"""Isolated, unactivated shared index reservation guard.

Uses the existing authoritative discovery cursor transaction, without schema
changes. A future runtime must independently bind original run identity/UTC
clock and trustworthy current account floors; no live caller is enabled here.
A reservation is a one-use pre-send charge, never an expiring lease.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from threading import local
from uuid import UUID, uuid4

from job_scout.headcountlabs import DAILY_REQUEST_CAP, MONTHLY_RECORD_CAP
from job_scout.storage.source_discovery import (
    SHARED_INDEX_QUOTA_SOURCE,
    SourceDiscoveryStore,
    _begin_write,
)

MAX_RUN_RECORDS = 60
MAX_RUN_REQUESTS = 40
MAX_UNRESOLVED_ATTEMPTS = DAILY_REQUEST_CAP
PEGEL_COOLDOWN_SOURCE = "free-index:pegel"
PEGEL_COOLDOWN_KEY = "__cooldown__"
MAX_PEGEL_COOLDOWN_SECONDS = 86_400
_STATE = "__state__"
_BOOTSTRAP = "__bootstrap__"
_RUN_PREFIX = "run:"
_SOURCES = frozenset({"headcountlabs", "pegel"})
_PREFIXES = ("hcl", "pegel")
_MAX_VALUE = 1_000_000_000
_STATE_LIMIT = 1024
_RUN_LIMIT = 4096


class QuotaDenial(StrEnum):
    RUN_WINDOW_EXPIRED = "run_window_expired"
    REPLAY_OR_ORDER = "replay_or_order"
    BOOTSTRAP_HELD = "bootstrap_held"
    RUN_REQUEST_CAP = "run_request_cap"
    SOURCE_REQUEST_CAP = "source_request_cap"
    SOURCE_COOLDOWN = "source_cooldown"
    RUN_RECORD_CAP = "run_record_cap"
    DAILY_REQUEST_CAP = "daily_request_cap"
    MONTHLY_RECORD_CAP = "monthly_record_cap"
    UNRESOLVED_ATTEMPT_CAP = "unresolved_attempt_cap"
    LEDGER_HALTED = "ledger_halted"
    UNKNOWN_RESPONSE = "unknown_response"
    RECEIPT_MISMATCH = "receipt_mismatch"
    CROSS_MONTH_UNCERTAIN = "cross_month_uncertain"
    PROVIDER_OVERRUN = "provider_overrun"


@dataclass(frozen=True)
class RunScope:
    """Trusted original run identity, not a renewable or caller-chosen date.

    The isolated proof accepts a date-qualified UUID4; runtime integration must
    additionally bind that exact original day/ID to its durable event owner.
    """

    run_id: str
    record_cap: int
    request_cap: int = MAX_RUN_REQUESTS


@dataclass(frozen=True)
class ProviderFloor:
    """Independently verified current Headcount account usage lower bound.

    No inclusion watermark for our local charges is assumed. Add all local
    charges conservatively, potentially double counting already included ones.
    Other account consumers after the sample remain outside local authority.
    """

    day: str
    month: str
    records: int
    requests: int


@dataclass(frozen=True)
class Reservation:
    scope: RunScope
    ordinal: int
    source: str
    max_records: int
    token: str = field(repr=False)
    bootstrap: bool = False


def _integer(value, *, limit=_MAX_VALUE):
    return type(value) is int and 0 <= value <= limit


def _uuid4(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


def _scope_day(scope: RunScope) -> str:
    if not isinstance(scope, RunScope) or not isinstance(scope.run_id, str):
        raise TypeError("invalid original run scope")
    day, separator, identity = scope.run_id.partition(":")
    try:
        valid_day = date.fromisoformat(day).isoformat() == day
    except ValueError:
        valid_day = False
    if (
        not separator or not valid_day or not _uuid4(identity)
        or not _integer(scope.record_cap, limit=MAX_RUN_RECORDS)
        or not _integer(scope.request_cap, limit=MAX_RUN_REQUESTS)
        or not scope.request_cap
    ):
        raise ValueError("invalid original run scope")
    return day


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("trusted UTC clock unavailable")
    return value.astimezone(UTC)


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _decode(raw, limit):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > limit:
        raise ValueError("shared quota ledger malformed")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("shared quota ledger malformed")
            result[key] = value
        return result

    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError) as error:
        raise ValueError("shared quota ledger malformed") from error


def _pegel_cooldown_until(raw, page, pages, updated_at):
    """Validate the one bounded source-wide hold; never accept other cursor data."""
    value = _decode(raw, 4096)
    if (type(value) is not dict or set(value) != {"until", "reason", "seconds"}
            or value["reason"] != "http_429"
            or not _integer(value["seconds"], limit=MAX_PEGEL_COOLDOWN_SECONDS)
            or value["seconds"] < 1 or type(value["until"]) is not str
            or type(updated_at) is not str or type(page) is not int or page != 0
            or type(pages) is not int or pages != 1 or _encode(value) != raw):
        raise ValueError("invalid Pegel quota cooldown")
    until = _utc(datetime.fromisoformat(value["until"]))
    observed = _utc(datetime.fromisoformat(updated_at))
    seconds = (until - observed).total_seconds()
    if (until.isoformat() != value["until"] or observed.isoformat() != updated_at
            or not 1 <= seconds <= MAX_PEGEL_COOLDOWN_SECONDS
            or int(seconds) != value["seconds"]):
        raise ValueError("invalid Pegel quota cooldown")
    return until, observed


_COUNTERS = {
    "hcl_confirmed", "pegel_confirmed", "hcl_requests", "pegel_requests",
    "hcl_pending", "pegel_pending", "pending_attempts", "day_pending_attempts",
    "provider_records", "provider_requests",
}
_STATE_FIELDS = _COUNTERS | {"version", "day", "month", "last_at", "halted"}


def _initial(now):
    return {
        **dict.fromkeys(_COUNTERS, 0), "version": 1, "day": now.date().isoformat(),
        "month": now.strftime("%Y-%m"), "last_at": now.isoformat(), "halted": False,
    }


def _validate_state(value):
    if (
        not isinstance(value, dict) or set(value) != _STATE_FIELDS or type(value["version"]) is not int
        or value["version"] != 1 or type(value["halted"]) is not bool
        or not all(_integer(value[name]) for name in _COUNTERS)
        or value["pending_attempts"] > MAX_UNRESOLVED_ATTEMPTS
        or value["day_pending_attempts"] > value["pending_attempts"]
        or value["day_pending_attempts"] > value["hcl_requests"] + value["pegel_requests"]
        or value["hcl_pending"] + value["pegel_pending"] > MONTHLY_RECORD_CAP
        or (value["hcl_pending"] + value["pegel_pending"] and not value["pending_attempts"])
        or value["hcl_requests"] + value["pegel_requests"] > DAILY_REQUEST_CAP
    ):
        raise ValueError("shared quota ledger malformed")
    try:
        prior = _utc(datetime.fromisoformat(value["last_at"]))
    except (ValueError, TypeError):
        raise ValueError("shared quota ledger malformed") from None
    if (
        prior.isoformat() != value["last_at"] or prior.date().isoformat() != value["day"]
        or prior.strftime("%Y-%m") != value["month"]
    ):
        raise ValueError("shared quota ledger malformed")
    return prior


def _apply_floor(state, now, floor, *, validate=_validate_state, prefixes=_PREFIXES):
    if (
        not isinstance(floor, ProviderFloor) or floor.day != now.date().isoformat()
        or floor.month != now.strftime("%Y-%m")
        or not _integer(floor.records) or not _integer(floor.requests)
    ):
        raise ValueError("current provider usage floor unavailable")
    new_day = _advance_window(state, now, validate=validate, prefixes=prefixes)
    state["provider_records"] = max(state["provider_records"], floor.records)
    state["provider_requests"] = max(state["provider_requests"], floor.requests)
    return new_day


def _advance_window(state, now, *, validate=_validate_state, prefixes=_PREFIXES):
    prior = validate(state)
    if now < prior:
        raise ValueError("shared quota clock regressed")
    day, month = now.date().isoformat(), now.strftime("%Y-%m")
    new_day = state["day"] != day
    if new_day:
        state.update(day=day, provider_requests=0, day_pending_attempts=0,
                     **dict.fromkeys((prefix+"_requests" for prefix in prefixes),0))
    if state["month"] != month:
        state.update(month=month, provider_records=0,
                     **dict.fromkeys((prefix+"_confirmed" for prefix in prefixes),0))
    state["last_at"] = now.isoformat()
    # Reset period-specific counters, not pending maxima or halt. A bootstrap
    # without a verified current floor must keep the separate marker pending.
    return new_day


def _records(state, prefixes=_PREFIXES):
    return state["provider_records"] + sum(
        state[prefix+"_confirmed"] + state[prefix+"_pending"] for prefix in prefixes
    )


def _requests(state, prefixes=_PREFIXES):
    return (state["provider_requests"] + sum(state[prefix+"_requests"] for prefix in prefixes)
            + state["pending_attempts"] - state["day_pending_attempts"])


def _source_prefix(source):
    if source not in _SOURCES:
        raise ValueError("unapproved quota source")
    return "hcl" if source == "headcountlabs" else "pegel"


def _run_value(scope):
    return {"record_cap": scope.record_cap, "request_cap": scope.request_cap, "attempts": []}


def _validate_run(value, scope, page, *, sources=_SOURCES):
    if (
        not isinstance(value, dict) or set(value) != {"record_cap", "request_cap", "attempts"}
        or type(value["record_cap"]) is not int or type(value["request_cap"]) is not int
        or value["record_cap"] != scope.record_cap or value["request_cap"] != scope.request_cap
        or not isinstance(value["attempts"], list) or len(value["attempts"]) > scope.request_cap
    ):
        raise ValueError("immutable run scope changed or ledger malformed")
    pending = 0
    tokens = set()
    for entry in value["attempts"]:
        if not isinstance(entry, list) or len(entry) != 5:
            raise ValueError("shared quota run ledger malformed")
        token, source, maximum, actual, bootstrap = entry
        if (
            type(bootstrap) is not bool or (bootstrap and (source != "headcountlabs" or maximum or tokens))
            or not _uuid4(token) or token in tokens or source not in sources
            or not _integer(maximum, limit=scope.record_cap) or (source != "headcountlabs" and maximum == 0)
            or (actual is not None and not _integer(actual))
        ):
            raise ValueError("shared quota run ledger malformed")
        tokens.add(token)
        pending += actual is None
    if type(page) is not int or pending != page:
        raise ValueError("shared quota run ledger malformed")
    return pending


def _run_records(value):
    return sum(maximum if actual is None else actual for _, _, maximum, actual, _ in value["attempts"])


def _read(c, key, limit):
    row = c.execute(
        "SELECT crawl_id,page,pages FROM source_discovery_cursors "
        "WHERE discovery_source=? AND query_id=?",
        (SHARED_INDEX_QUOTA_SOURCE, key),
    ).fetchone()
    if row is None:
        return None
    return _decode(row["crawl_id"], limit), row["page"], row["pages"]


def _write(c, key, value, page, pages, now):
    payload = _encode(value)
    if len(payload.encode("utf-8")) > (_STATE_LIMIT if key == _STATE else _RUN_LIMIT):
        raise ValueError("shared quota ledger exceeds bound")
    c.execute(
        "INSERT INTO source_discovery_cursors "
        "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(discovery_source,query_id) DO UPDATE SET "
        "crawl_id=excluded.crawl_id,page=excluded.page,pages=excluded.pages,updated_at=excluded.updated_at",
        (SHARED_INDEX_QUOTA_SOURCE, key, payload, page, pages, now.isoformat()),
    )


def _delete(c, key):
    c.execute(
        "DELETE FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
        (SHARED_INDEX_QUOTA_SOURCE, key),
    )


def _prune(c, day, *, sources=_SOURCES):
    # Only all-settled past-day rows. Exact old run IDs can never reserve again.
    # Validate bounded compact row payloads once per UTC rollover; a malformed
    # page=0 marker cannot silently delete an unresolved attempt.
    rows = c.execute(
        "SELECT query_id,crawl_id,page,pages FROM source_discovery_cursors "
        "WHERE discovery_source=? AND query_id>=? AND query_id<? AND page=0 "
        "ORDER BY query_id LIMIT ?",
        (SHARED_INDEX_QUOTA_SOURCE, _RUN_PREFIX, _RUN_PREFIX + day + ":", DAILY_REQUEST_CAP),
    ).fetchall()
    for row in rows:
        run = _decode(row["crawl_id"], _RUN_LIMIT)
        if not isinstance(run, dict) or row["pages"] != MAX_RUN_REQUESTS + 1:
            raise ValueError("shared quota run ledger malformed")
        scope = RunScope(row["query_id"].removeprefix(_RUN_PREFIX), run.get("record_cap"), run.get("request_cap"))
        if _scope_day(scope) >= day or _validate_run(run, scope, row["page"], sources=sources):
            raise ValueError("shared quota run ledger malformed")
    if rows:
        c.execute(
            "DELETE FROM source_discovery_cursors WHERE discovery_source=? AND query_id IN ("
            "SELECT query_id FROM source_discovery_cursors WHERE discovery_source=? "
            "AND query_id>=? AND query_id<? AND page=0 ORDER BY query_id LIMIT ?)",
            (SHARED_INDEX_QUOTA_SOURCE, SHARED_INDEX_QUOTA_SOURCE, _RUN_PREFIX,
             _RUN_PREFIX + day + ":", DAILY_REQUEST_CAP),
        )


def _bootstrap_marker(c):
    row = _read(c, _BOOTSTRAP, _STATE_LIMIT)
    if row is None:
        return None
    value, page, pages = row
    if (
        not isinstance(value, dict) or set(value) != {"day", "token", "ready", "owner"}
        or not isinstance(value["day"], str) or not _uuid4(value["token"])
        or not isinstance(value["owner"], str)
        or type(value["ready"]) is not bool or page != 0 or pages != 1
    ):
        raise ValueError("shared quota bootstrap marker malformed")
    owner_day, separator, owner_uuid = value["owner"].partition(":")
    if (date.fromisoformat(value["day"]).isoformat() != value["day"]
            or owner_day != value["day"] or not separator or not _uuid4(owner_uuid)):
        raise ValueError("shared quota bootstrap marker malformed")
    return value


def _verify_bootstrap_owner(c, marker, *, sources=_SOURCES):
    row = _read(c, _RUN_PREFIX + marker["owner"], _RUN_LIMIT)
    if row is None:
        raise ValueError("shared quota bootstrap owner missing")
    run, page, pages = row
    if not isinstance(run, dict) or pages != MAX_RUN_REQUESTS + 1:
        raise ValueError("shared quota bootstrap owner malformed")
    scope = RunScope(marker["owner"], run.get("record_cap"), run.get("request_cap"))
    _scope_day(scope)
    _validate_run(run, scope, page, sources=sources)
    if not run["attempts"]:
        raise ValueError("shared quota bootstrap owner missing")
    token, source, maximum, actual, bootstrap = run["attempts"][0]
    if (token != marker["token"] or source != "headcountlabs" or maximum != 0 or not bootstrap
            or marker["ready"] != (actual == 0)):
        raise ValueError("shared quota bootstrap owner inconsistent")


class SharedIndexQuota:
    """Isolated atomic proof; no environment switch or automatic runtime caller."""

    _sources = _SOURCES
    _prefixes = _PREFIXES
    _requires_existing_state = False
    _validate_aggregate = staticmethod(_validate_state)
    _counter_prefix = staticmethod(_source_prefix)

    def __init__(self, store: SourceDiscoveryStore, *, clock: Callable[[], datetime]):
        self.store = store
        self.clock = clock
        self._local = local()

    @property
    def last_denial(self) -> QuotaDenial | None:
        """Reason for this thread's last held attempt; no automatic reset."""
        return getattr(self._local, "denial", None)

    def _deny(self, reason: QuotaDenial):
        self._local.denial = reason

    def _source_request_limit(self, source: str) -> int | None:
        return None  # default v1 policy unchanged

    def _source_admission_held(self, connection, source: str, now: datetime) -> bool:
        if source != "pegel":
            return False
        row = connection.execute(
            "SELECT crawl_id,page,pages,updated_at FROM source_discovery_cursors "
            "WHERE discovery_source=? AND query_id=?",
            (PEGEL_COOLDOWN_SOURCE, PEGEL_COOLDOWN_KEY),
        ).fetchone()
        if row is None:
            return False
        until, observed = _pegel_cooldown_until(*tuple(row))
        if observed > now:
            raise ValueError("Pegel cooldown clock regressed")
        return now < until

    def diagnostics(self) -> dict:
        """Last persisted compact state, not a fresh quota/admission authority.

        No window reset, provider inference, receipt tokens or raw payloads.
        An uninitialized zero-valued view is never a verified usage floor.
        """
        with self.store.repository.connect() as c:
            state = self._state(c, _utc(self.clock()))
        return {
            **state, "admission_authority": False,
            "conservative_records": _records(state, self._prefixes), "conservative_requests": _requests(state, self._prefixes),
        }

    def _begin(self, c):
        if self.store.repository.remote_url and not getattr(c, "is_postgres", False):
            raise ValueError("shared quota requires authoritative storage")
        _begin_write(c)
        return _utc(self.clock())

    def _state(self, c, now):
        row = _read(c, _STATE, _STATE_LIMIT)
        if row is None:
            # A missing aggregate beside any retained run is not a new ledger.
            if c.execute(
                "SELECT 1 FROM source_discovery_cursors WHERE discovery_source=? LIMIT 1",
                (SHARED_INDEX_QUOTA_SOURCE,),
            ).fetchone() is not None:
                raise ValueError("shared quota aggregate missing")
            if self._requires_existing_state:
                raise ValueError("explicit fixture predecessor required")
            return _initial(now)
        state, page, pages = row
        if page != 0 or pages != 1:
            raise ValueError("shared quota aggregate malformed")
        self._validate_aggregate(state)
        return state

    def _run(self, c, key, scope):
        row = _read(c, key, _RUN_LIMIT)
        if row is None:
            return None
        value, page, pages = row
        if pages != MAX_RUN_REQUESTS + 1:
            raise ValueError("shared quota run ledger malformed")
        _validate_run(value, scope, page, sources=self._sources)
        return value

    def _save(self, c, state, now, *, new_day):
        self._validate_aggregate(state)
        _write(c, _STATE, state, 0, 1, now)
        if new_day:
            _prune(c, state["day"], sources=self._sources)

    def reserve(
        self, scope: RunScope, *, ordinal: int, source: str, max_records: int, floor: ProviderFloor | None,
        bootstrap: bool = False, require_bootstrapped: bool = False, allow_unknown_bootstrap: bool = False,
    ) -> Reservation | None:
        """Charge maximum before GET. Any duplicate or ambiguous commit cannot send."""
        self._local.denial = None
        day = _scope_day(scope)
        prefix = self._counter_prefix(source)
        if (
            not _integer(ordinal, limit=MAX_RUN_REQUESTS)
            or not _integer(max_records, limit=scope.record_cap)
            or (source != "headcountlabs" and max_records == 0)
        ):
            raise ValueError("invalid shared quota attempt")
        if (type(bootstrap) is not bool or type(require_bootstrapped) is not bool
                or type(allow_unknown_bootstrap) is not bool
                or (allow_unknown_bootstrap and not (bootstrap and require_bootstrapped))
                or (floor is None and not allow_unknown_bootstrap)) or (
            bootstrap and (source != "headcountlabs" or max_records or ordinal)
        ):
            raise ValueError("invalid shared quota bootstrap attempt")
        key = _RUN_PREFIX + scope.run_id
        permit = None
        with self.store.repository.connect() as c:
            now = self._begin(c)
            if day != now.date().isoformat():
                return self._deny(QuotaDenial.RUN_WINDOW_EXPIRED)
            state = self._state(c, now)
            marker = _bootstrap_marker(c) if bootstrap or require_bootstrapped else None
            if marker is not None and marker["day"] > day:
                raise ValueError("shared quota bootstrap clock regressed")
            today = marker is not None and marker["day"] == day
            if bootstrap or require_bootstrapped:
                if today:
                    if (state["day"] != day or state["hcl_requests"] < 1
                            or not marker["ready"] and state["day_pending_attempts"] < 1):
                        raise ValueError("shared quota bootstrap aggregate inconsistent")
                    _verify_bootstrap_owner(c, marker, sources=self._sources)
                elif state["day"] == day and state["hcl_requests"]:
                    raise ValueError("shared quota current-day bootstrap marker missing")
            if floor is None:
                # Explicit narrowly authorized one-request bootstrap exception:
                # no current external floor assumption. If ready, reuse the
                # already authenticated persisted sample; otherwise only the
                # zero-record bootstrap may reserve, subject to local limits.
                if today and marker["ready"] and state["day"] != day:
                    raise ValueError("shared quota bootstrap aggregate inconsistent")
                new_day = _advance_window(state, now, validate=self._validate_aggregate, prefixes=self._prefixes)
            else:
                new_day = _apply_floor(state, now, floor, validate=self._validate_aggregate, prefixes=self._prefixes)
            if (today and not marker["ready"]) or (require_bootstrapped and not bootstrap and not today):
                self._save(c, state, now, new_day=new_day)
                return self._deny(QuotaDenial.BOOTSTRAP_HELD)
            first_bootstrap = bootstrap and not today
            found = self._run(c, key, scope)
            run = found if found is not None else _run_value(scope)
            # Only the next ordinal. Neither replay nor a "new" ordinal can
            # clear prior pending charges or increase immutable scope caps.
            if ordinal != len(run["attempts"]):
                # Even an exact replay can carry a newer authoritative
                # provider floor. Retain it without charging a new attempt.
                self._save(c, state, now, new_day=new_day)
                return self._deny(QuotaDenial.REPLAY_OR_ORDER)
            source_limit = self._source_request_limit(source)
            reason = (
                QuotaDenial.LEDGER_HALTED if state["halted"] else
                QuotaDenial.UNRESOLVED_ATTEMPT_CAP if state["pending_attempts"] >= MAX_UNRESOLVED_ATTEMPTS else
                QuotaDenial.RUN_REQUEST_CAP if ordinal >= scope.request_cap else
                QuotaDenial.SOURCE_COOLDOWN if self._source_admission_held(c, source, now) else
                QuotaDenial.SOURCE_REQUEST_CAP if source_limit is not None and sum(
                    entry[1] == source for entry in run["attempts"]
                ) >= source_limit else
                QuotaDenial.DAILY_REQUEST_CAP if _requests(state, self._prefixes) + 1 > DAILY_REQUEST_CAP else
                QuotaDenial.MONTHLY_RECORD_CAP if _records(state, self._prefixes) + max_records > MONTHLY_RECORD_CAP else
                QuotaDenial.RUN_RECORD_CAP if _run_records(run) + max_records > scope.record_cap else None
            )
            if reason is not None:
                # Preserve a larger observed floor even if no attempt allowed.
                self._save(c, state, now, new_day=new_day)
                return self._deny(reason)
            token = str(uuid4())
            if first_bootstrap:
                _write(c, _BOOTSTRAP, {"day": day, "token": token, "ready": False, "owner": scope.run_id}, 0, 1, now)
            run["attempts"].append([token, source, max_records, None, first_bootstrap])
            state[prefix + "_requests"] += 1
            state[prefix + "_pending"] += max_records
            state["pending_attempts"] += 1
            state["day_pending_attempts"] += 1
            self._save(c, state, now, new_day=new_day)
            pending = sum(entry[3] is None for entry in run["attempts"])
            _write(c, key, run, pending, MAX_RUN_REQUESTS + 1, now)
            permit = Reservation(scope, ordinal, source, max_records, token, first_bootstrap)
        # Never return permit before transaction exit acknowledges commit.
        # If the acknowledgement itself crossed the UTC day, fail closed;
        # the durable pending charge stays, including across future days.
        acknowledged_at = _utc(self.clock())
        if acknowledged_at < now or acknowledged_at.date().isoformat() != day:
            return self._deny(QuotaDenial.RUN_WINDOW_EXPIRED)
        return permit

    def settle(self, reservation: Reservation, *, actual_records: int | None, floor: ProviderFloor) -> bool:
        """Release only a proven bounded response from the exact original attempt.

        A lost/unknown response does not settle. Cross-month record settlement
        without a trustworthy period stays pending. An over-return permanently
        freezes this proof namespace; the provider contract breach cannot be
        prevented by a local pre-send reservation.
        """
        self._local.denial = None
        if not isinstance(reservation, Reservation):
            raise TypeError("invalid shared quota receipt")
        day = _scope_day(reservation.scope)
        prefix = self._counter_prefix(reservation.source)
        if (
            type(reservation.bootstrap) is not bool or not _uuid4(reservation.token)
            or not _integer(reservation.ordinal, limit=reservation.scope.request_cap - 1)
            or not _integer(reservation.max_records, limit=reservation.scope.record_cap)
            or (actual_records is not None and not _integer(actual_records))
        ):
            raise ValueError("invalid shared quota receipt")
        if actual_records is None:
            self._deny(QuotaDenial.UNKNOWN_RESPONSE)
            return False
        key = _RUN_PREFIX + reservation.scope.run_id
        with self.store.repository.connect() as c:
            now = self._begin(c)
            run = self._run(c, key, reservation.scope)
            if run is None or reservation.ordinal >= len(run["attempts"]):
                self._deny(QuotaDenial.RECEIPT_MISMATCH)
                return False
            entry = run["attempts"][reservation.ordinal]
            if entry != [reservation.token, reservation.source, reservation.max_records, None, reservation.bootstrap]:
                self._deny(QuotaDenial.RECEIPT_MISMATCH)
                return False
            state = self._state(c, now)
            new_day = _apply_floor(state, now, floor, validate=self._validate_aggregate, prefixes=self._prefixes)
            if (
                state[prefix + "_pending"] < reservation.max_records
                or state["pending_attempts"] < 1 or day > state["day"]
                or (day == state["day"] and state["day_pending_attempts"] < 1)
            ):
                raise ValueError("shared quota pending aggregate inconsistent")
            overrun = actual_records > reservation.max_records
            if day[:7] != state["month"] and (reservation.max_records or actual_records):
                # Provider finalization period is not proved by a late reply.
                # Keep old maximum reserved in this and later periods.
                state["halted"] |= overrun
                self._save(c, state, now, new_day=new_day)
                self._deny(QuotaDenial.PROVIDER_OVERRUN if overrun else QuotaDenial.CROSS_MONTH_UNCERTAIN)
                return False
            if state[prefix + "_confirmed"] + actual_records > _MAX_VALUE:
                state["halted"] = True
                self._save(c, state, now, new_day=new_day)
                self._deny(QuotaDenial.PROVIDER_OVERRUN)
                return False
            state[prefix + "_pending"] -= reservation.max_records
            state["pending_attempts"] -= 1
            if day == state["day"]:
                state["day_pending_attempts"] -= 1
            else:
                # Server admission day is not proved by a late confirmation.
                # Keep the old day charge and replace the carried pending
                # request with a conservative confirmed current-day request.
                state[prefix + "_requests"] += 1
            state[prefix + "_confirmed"] += actual_records
            state["halted"] |= overrun
            entry[3] = actual_records
            marker = _bootstrap_marker(c) if reservation.bootstrap else None
            if reservation.bootstrap and (marker is None or marker["day"] < day
                    or marker["day"] == day and (marker["token"] != reservation.token
                                                 or marker["owner"] != reservation.scope.run_id)):
                raise ValueError("shared quota bootstrap receipt missing")
            if marker is not None and marker["token"] == reservation.token:
                if marker["day"] != day or marker["ready"] or reservation.max_records or reservation.ordinal:
                    raise ValueError("shared quota bootstrap receipt mismatch")
                if day == state["day"] and not overrun:
                    _write(c, _BOOTSTRAP, {**marker, "ready": True}, 0, 1, now)
            self._save(c, state, now, new_day=new_day)
            pending = sum(value[3] is None for value in run["attempts"])
            if not pending and day < state["day"]:
                _delete(c, key)
            else:
                _write(c, key, run, pending, MAX_RUN_REQUESTS + 1, now)
        if overrun:
            self._deny(QuotaDenial.PROVIDER_OVERRUN)
        return not overrun
