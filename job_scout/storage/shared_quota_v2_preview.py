"""Pure, unconnected proposal for an explicit v1-to-v2 cursor-state change.

No DB, migration, issuer, reservation or production reader is implemented.
A full trusted predecessor witness is required to generate even an in-memory
candidate. The running v1 namespace and its exact reader remain unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum

from job_scout.storage.shared_index_quota import (
    _COUNTERS,
    _STATE_FIELDS,
    DAILY_REQUEST_CAP,
    MAX_RUN_REQUESTS,
    MAX_UNRESOLVED_ATTEMPTS,
    MONTHLY_RECORD_CAP,
    RunScope,
    _decode,
    _encode,
    _integer,
    _scope_day,
    _utc,
    _uuid4,
    _validate_run,
    _validate_state,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE


class ProposedSource(StrEnum):
    HEADCOUNT = "headcountlabs"
    PEGEL = "pegel"
    YUBHUB = "yubhub"


def proposed_counter_prefix(source: ProposedSource) -> str:
    if type(source) is not ProposedSource:
        raise ValueError("typed quota source required")
    return {
        ProposedSource.HEADCOUNT:"hcl", ProposedSource.PEGEL:"pegel",
        ProposedSource.YUBHUB:"yub",
    }[source]


_NEW_COUNTERS = frozenset({"yub_confirmed","yub_pending","yub_requests"})
_HOLD_SOURCES = frozenset({"free-index:yubhub","free-index:pegel","free-index:jobseveryhour"})


@dataclass(frozen=True)
class CursorImage:
    discovery_source: str
    query_id: str
    crawl_id: str = field(repr=False)
    page: int
    pages: int
    updated_at: str


@dataclass(frozen=True)
class TrustedPredecessorFixture:
    """External reconciliation assertions supplied only by an isolated test.

    No production constructor; digest alone cannot prove absence of omitted
    historical rows, other users, or a restored namespace.
    """
    sha256: str = field(repr=False)
    complete_authoritative_snapshot: bool
    all_source_modes_paused: bool
    prior_and_pending_charges_reconciled: bool
    egress_holds_reconciled: bool


@dataclass(frozen=True)
class V2Preview:
    predecessor_sha256: str = field(repr=False)
    successor_sha256: str = field(repr=False)
    rows: tuple[CursorImage,...] = field(repr=False)
    # No source activation authorization, including existing HCL/Pegel.
    admission_authority: bool = False


def _timestamp(raw):
    if type(raw) is not str:
        raise ValueError("invalid cursor time")
    value = _utc(datetime.fromisoformat(raw))
    if value.isoformat() != raw:
        raise ValueError("invalid cursor time")
    return value


def _ordered(rows):
    if type(rows) is not tuple or not rows or len(rows)>10_000:
        raise ValueError("complete bounded cursor snapshot required")
    keys=set()
    for row in rows:
        if type(row) is not CursorImage or any(type(value) is not str for value in
                (row.discovery_source,row.query_id,row.crawl_id,row.updated_at)):
            raise ValueError("invalid cursor snapshot")
        if (type(row.page) is not int or type(row.pages) is not int
                or not 0<=row.page<row.pages or len(row.crawl_id.encode("utf-8"))>4096):
            raise ValueError("invalid cursor snapshot")
        _timestamp(row.updated_at)
        key=(row.discovery_source,row.query_id)
        if key in keys:
            raise ValueError("duplicate cursor identity")
        keys.add(key)
    return tuple(sorted(rows,key=lambda row:(row.discovery_source,row.query_id)))


def snapshot_digest(rows: tuple[CursorImage,...]) -> str:
    return hashlib.sha256(_encode([
        [row.discovery_source,row.query_id,row.crawl_id,row.page,row.pages,row.updated_at]
        for row in _ordered(rows)
    ]).encode()).hexdigest()


def _validate_hold(row):
    if row.discovery_source not in _HOLD_SOURCES or row.page!=0 or row.pages!=1:
        raise ValueError("unreconciled egress hold schema")
    payload=_decode(row.crawl_id,4096)
    if not isinstance(payload,dict):
        raise TypeError("unreconciled egress hold schema")
    if row.query_id=="__cooldown__":
        if (set(payload)!={"until","reason","seconds"} or payload["reason"]!="http_429"
                or not _integer(payload["seconds"]) or not _timestamp(payload["until"])):
            raise ValueError("unreconciled egress hold schema")
    elif re.fullmatch(r"feed:[0-9a-f]{24}",row.query_id):
        if (set(payload) not in ({"etag","last_fetched_at"},{"etag","last_fetched_at","attribution"})
                or (payload["etag"] is not None and type(payload["etag"]) is not str)
                or ("attribution" in payload and type(payload["attribution"]) is not str)
                or not _timestamp(payload["last_fetched_at"])):
            raise ValueError("unreconciled egress hold schema")
    else:
        raise ValueError("unreconciled egress hold schema")


def _validate_snapshot(rows, *, version, sources, prefixes):
    quota={row.query_id:row for row in rows if row.discovery_source==SHARED_INDEX_QUOTA_SOURCE}
    state_row=quota.get("__state__")
    if state_row is None or state_row.page!=0 or state_row.pages!=1:
        raise ValueError("authoritative predecessor aggregate missing")
    state=_decode(state_row.crawl_id,1024)
    if version == 1:
        _validate_state(state)
    elif version == 2:
        validate_proposed_v2_aggregate(state)
    else:
        raise ValueError("unsupported aggregate schema")
    if state_row.updated_at!=state["last_at"]:
        raise ValueError("predecessor aggregate time mismatch")
    runs={}
    bootstrap_by_day={}
    tokens=set()
    pending=dict.fromkeys(prefixes,0)
    pending_attempts=day_pending=0
    known_confirmed=dict.fromkeys(prefixes,0)
    known_requests=dict.fromkeys(prefixes,0)
    for row in rows:
        if row.discovery_source!=SHARED_INDEX_QUOTA_SOURCE:
            _validate_hold(row)
            continue
        key=row.query_id
        if key in {"__state__","__bootstrap__"}:
            continue
        if not key.startswith("run:") or row.pages!=MAX_RUN_REQUESTS+1:
            raise ValueError("unknown predecessor cursor")
        value=_decode(row.crawl_id,4096)
        if not isinstance(value,dict):
            raise TypeError("invalid predecessor run")
        scope=RunScope(key.removeprefix("run:"),value.get("record_cap"),value.get("request_cap"))
        day=_scope_day(scope)
        if day>state["day"]:
            raise ValueError("future predecessor run")
        if _timestamp(row.updated_at).date().isoformat()<day or _timestamp(row.updated_at)>_timestamp(state["last_at"]):
            raise ValueError("predecessor run timestamp inconsistent")
        _validate_run(value,scope,row.page,sources=sources)
        # A known overrun always halts v1. Even then the non-overrun
        # capped sum could never exceed the immutable run allowance:
        # pending maxima were reserved before any GET; settlement can
        # only reduce them unless an overrun occurs.
        attempts=value["attempts"]
        if any(actual is not None and actual>maximum for _,_,maximum,actual,_ in attempts) and state["halted"] is not True:
            raise ValueError("unhalted predecessor overrun")
        capped_charge=sum(maximum if actual is None else min(actual,maximum)
                          for _,_,maximum,actual,_ in attempts)
        if capped_charge>scope.record_cap:
            raise ValueError("predecessor run charge exceeds immutable cap")
        runs[scope.run_id]=value
        for token,source,maximum,actual,bootstrap in value["attempts"]:
            if bootstrap:
                if day in bootstrap_by_day:
                    raise ValueError("duplicate predecessor daily bootstrap")
                bootstrap_by_day[day]=(scope.run_id,token)
            if token in tokens:
                raise ValueError("duplicate predecessor reservation identity")
            tokens.add(token)
            prefix=proposed_counter_prefix(ProposedSource(source))
            if day==state["day"]:
                known_requests[prefix]+=1
            if actual is None:
                pending[prefix]+=maximum
                pending_attempts+=1
                day_pending+=int(day==state["day"])
            elif day[:7]==state["month"]:
                known_confirmed[prefix]+=actual
    if (pending_attempts!=state["pending_attempts"] or day_pending!=state["day_pending_attempts"]
            or any(pending[prefix]!=state[prefix+"_pending"] for prefix in pending)
            or any(known_confirmed[prefix]>state[prefix+"_confirmed"] for prefix in pending)
            or any(known_requests[prefix]>state[prefix+"_requests"] for prefix in pending)):
        raise ValueError("ambiguous predecessor charges")
    marker_row=quota.get("__bootstrap__")
    if marker_row is None:
        if state["hcl_requests"] or bootstrap_by_day:
            raise ValueError("unproved predecessor bootstrap owner")
    else:
        marker=_decode(marker_row.crawl_id,1024)
        if (not isinstance(marker,dict) or set(marker)!={"day","token","ready","owner"}
                or type(marker["ready"]) is not bool or not _uuid4(marker["token"])
                or marker_row.page!=0 or marker_row.pages!=1
                or type(marker["day"]) is not str or date.fromisoformat(marker["day"]).isoformat()!=marker["day"]
                or marker["day"]>state["day"] or type(marker["owner"]) is not str
                or not marker["owner"].startswith(marker["day"]+":")):
            raise ValueError("invalid predecessor bootstrap owner")
        if (_timestamp(marker_row.updated_at).date().isoformat()<marker["day"]
                or _timestamp(marker_row.updated_at)>_timestamp(state["last_at"])):
            raise ValueError("predecessor bootstrap timestamp inconsistent")
        visible_owner=bootstrap_by_day.get(marker["day"])
        if (any(day>marker["day"] for day in bootstrap_by_day)
                or visible_owner is not None and visible_owner!=(marker["owner"],marker["token"])):
            raise ValueError("predecessor daily bootstrap owner mismatch")
        if marker["day"]==state["day"] and not marker["ready"]:
            visible=[(run_id,entry) for run_id,value in runs.items()
                     if run_id.split(":",1)[0]==state["day"] for entry in value["attempts"]]
            if (len(visible)!=1 or visible[0][0]!=marker["owner"]
                    or visible[0][1][0]!=marker["token"]):
                raise ValueError("unready predecessor bootstrap has later current-day attempts")
        owner=marker["owner"].partition(":")[2]
        if not _uuid4(owner):
            raise ValueError("invalid predecessor bootstrap owner")
        run=runs.get(marker["owner"])
        if run is None:
            # A past terminal owner may have been pruned by the v1 rollover.
            if marker["day"]==state["day"] or not marker["ready"]:
                raise ValueError("unproved predecessor bootstrap owner")
        else:
            if not run["attempts"]:
                raise ValueError("ambiguous predecessor bootstrap owner")
            token,source,maximum,actual,bootstrap=run["attempts"][0]
            # Match v1's meaning of ready exactly. A halted confirmed
            # bootstrap overrun is not ready, but its actual charge is real.
            if (token!=marker["token"] or source!="headcountlabs" or maximum!=0
                    or bootstrap is not True or marker["ready"]!=(actual==0)):
                raise ValueError("ambiguous predecessor bootstrap owner")
    return state_row,state


def _validate_v1_snapshot(rows):
    return _validate_snapshot(rows, version=1, sources=frozenset(("headcountlabs","pegel")),
                              prefixes=("hcl","pegel"))


def validate_v2_snapshot(rows):
    """Exact structural validation only; no migration or source admission."""
    return _validate_snapshot(rows, version=2, sources=frozenset(source.value for source in ProposedSource),
                              prefixes=("hcl","pegel","yub"))


def validate_proposed_v2_aggregate(value: dict) -> None:
    if (
        type(value) is not dict or set(value)!=_STATE_FIELDS|_NEW_COUNTERS
        or type(value.get("version")) is not int or value["version"]!=2
        or type(value["halted"]) is not bool
        or not all(_integer(value[key]) for key in _COUNTERS|_NEW_COUNTERS)
    ):
        raise ValueError("explicit v2 aggregate required")
    prior=_timestamp(value["last_at"])
    if prior.date().isoformat()!=value["day"] or prior.strftime("%Y-%m")!=value["month"]:
        raise ValueError("invalid shared v2 time")
    requests=sum(value[prefix+"_requests"] for prefix in ("hcl","pegel","yub"))
    pending=sum(value[prefix+"_pending"] for prefix in ("hcl","pegel","yub"))
    if (
        value["pending_attempts"]>MAX_UNRESOLVED_ATTEMPTS
        or value["day_pending_attempts"]>value["pending_attempts"]
        or value["day_pending_attempts"]>requests or requests>DAILY_REQUEST_CAP
        or pending>MONTHLY_RECORD_CAP or (pending and not value["pending_attempts"])
    ):
        raise ValueError("invalid shared v2 totals")


def preview_v1_to_v2(rows: tuple[CursorImage,...], witness: TrustedPredecessorFixture) -> V2Preview:
    if (
        type(witness) is not TrustedPredecessorFixture
        or type(witness.sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}",witness.sha256)
        or not all(flag is True for flag in (witness.complete_authoritative_snapshot,
            witness.all_source_modes_paused,witness.prior_and_pending_charges_reconciled,
            witness.egress_holds_reconciled))
    ):
        raise ValueError("trusted complete predecessor unavailable")
    ordered=_ordered(rows)
    old_digest=snapshot_digest(ordered)
    if not hmac.compare_digest(old_digest,witness.sha256):
        raise ValueError("predecessor changed")
    state_row,state=_validate_v1_snapshot(ordered)
    new_state={**state,"version":2,**dict.fromkeys(_NEW_COUNTERS,0)}
    validate_proposed_v2_aggregate(new_state)
    # Only aggregate bytes change, all run/receipt/bootstrap/hold bytes exact.
    result=tuple(replace(row,crawl_id=_encode(new_state)) if row==state_row else row for row in ordered)
    return V2Preview(old_digest,snapshot_digest(result),result)


def compare_and_swap_preview(rows: tuple[CursorImage,...], witness: TrustedPredecessorFixture,
                             plan: V2Preview) -> tuple[CursorImage,...]:
    """Pure CAS simulation: returns bytes only, no storage operation."""
    if type(plan) is not V2Preview or plan.admission_authority is not False:
        raise ValueError("invalid prospective plan")
    regenerated=preview_v1_to_v2(rows,witness)
    if regenerated!=plan:
        raise ValueError("prospective plan changed")
    return regenerated.rows
