"""Pure cursor-image migration preview: no repository or storage operations."""

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from job_scout.storage.shared_index_quota import _encode, _initial, _validate_state
from job_scout.storage.shared_quota_v2_preview import (
    CursorImage,
    ProposedSource,
    TrustedPredecessorFixture,
    compare_and_swap_preview,
    preview_v1_to_v2,
    proposed_counter_prefix,
    snapshot_digest,
    validate_proposed_v2_aggregate,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE

NOW=datetime(2026,12,25,8,43,tzinfo=UTC)
OLDER="2026-12-24:00000000-0000-4000-8000-000000000001"
RUN="2026-12-25:00000000-0000-4000-8000-000000000002"
BOOT="00000000-0000-4000-8000-000000000003"
PEGL="00000000-0000-4000-8000-000000000004"
HCL="00000000-0000-4000-8000-000000000005"


def _row(key,value,page=0,pages=1,source=SHARED_INDEX_QUOTA_SOURCE):
    return CursorImage(source,key,_encode(value),page,pages,NOW.isoformat())


def _snapshot():
    state=_initial(NOW)
    state.update(hcl_confirmed=12,pegel_confirmed=4,hcl_requests=1,pegel_requests=1,
                 hcl_pending=1,pegel_pending=2,pending_attempts=2,day_pending_attempts=1,
                 provider_records=100,provider_requests=15)
    _validate_state(state)
    return (
        _row("__state__",state),
        _row("__bootstrap__",{"day":"2026-12-25","token":BOOT,"ready":True,"owner":RUN}),
        _row("run:"+RUN,{"record_cap":3,"request_cap":3,
              "attempts":[[BOOT,"headcountlabs",0,0,True],[PEGL,"pegel",2,None,False]]},1,41),
        _row("run:"+OLDER,{"record_cap":4,"request_cap":2,"attempts":[[HCL,"headcountlabs",1,None,False]]},1,41),
        _row("__cooldown__",{"until":"2026-12-25T09:00:00+00:00","seconds":1020,"reason":"http_429"},
             source="free-index:pegel"),
        _row("feed:"+"a"*24,{"etag":"fictional","last_fetched_at":NOW.isoformat()},
             source="free-index:yubhub"),
    )


def _witness(rows):
    return TrustedPredecessorFixture(snapshot_digest(rows),True,True,True,True)


def _replace_json(rows,key,transform):
    return tuple(replace(row,crawl_id=_encode(transform(json.loads(row.crawl_id)))) if row.query_id==key
                 else row for row in rows)


def test_exact_predecessor_preview_preserves_pending_bootstrap_and_hold_bytes():
    rows=_snapshot()
    witness=_witness(rows)
    before=snapshot_digest(rows)
    plan=preview_v1_to_v2(rows,witness)
    assert not plan.admission_authority
    assert snapshot_digest(rows)==before
    assert plan.predecessor_sha256==before and plan.successor_sha256!=before
    expected={row.query_id:row for row in rows}
    actual={row.query_id:row for row in plan.rows}
    assert all(actual[key]==row for key,row in expected.items() if key!="__state__")
    v2=json.loads(actual["__state__"].crawl_id)
    v1=json.loads(expected["__state__"].crawl_id)
    assert v2=={**v1,"version":2,"yub_confirmed":0,"yub_pending":0,"yub_requests":0}
    validate_proposed_v2_aggregate(v2)
    with pytest.raises(ValueError):
        _validate_state(v2)  # old runtime refuses downgrade/mismatched schema
    assert compare_and_swap_preview(tuple(reversed(rows)),witness,plan)==plan.rows
    with pytest.raises(ValueError):
        compare_and_swap_preview(plan.rows,witness,plan)
    with pytest.raises(ValueError):
        preview_v1_to_v2(plan.rows,_witness(plan.rows))


def test_typed_sources_never_alias_and_v2_aggregate_validates_combined_caps():
    assert proposed_counter_prefix(ProposedSource.YUBHUB)=="yub"
    assert proposed_counter_prefix(ProposedSource.PEGEL)=="pegel"
    assert proposed_counter_prefix(ProposedSource.HEADCOUNT)=="hcl"
    for raw in ("yubhub","pegel","headcountlabs",True):
        with pytest.raises(ValueError):
            proposed_counter_prefix(raw)
    rows=_snapshot()
    state=json.loads(next(row.crawl_id for row in preview_v1_to_v2(rows,_witness(rows)).rows if row.query_id=="__state__"))
    # Future proposed dedicated bucket is tested as data shape only, no writer.
    state.update(yub_requests=1,yub_pending=2,pending_attempts=3,day_pending_attempts=2)
    validate_proposed_v2_aggregate(state)
    for changed in ({**state,"yub_pending":True},{**state,"unknown":0},
                    {**state,"yub_requests":1000},{**state,"yub_pending":100000}):
        with pytest.raises(ValueError):
            validate_proposed_v2_aggregate(changed)


def test_stale_or_incomplete_witness_cannot_replace_snapshot():
    rows=_snapshot()
    witness=_witness(rows)
    plan=preview_v1_to_v2(rows,witness)
    for bad in (replace(witness,all_source_modes_paused=False),replace(witness,complete_authoritative_snapshot=False),
                replace(witness,prior_and_pending_charges_reconciled=False),replace(witness,egress_holds_reconciled=False)):
        with pytest.raises(ValueError,match="trusted"):
            preview_v1_to_v2(rows,bad)
    changed=_replace_json(rows,"__state__",lambda s:{**s,"provider_records":101})
    with pytest.raises(ValueError,match="predecessor changed"):
        compare_and_swap_preview(changed,witness,plan)
    with pytest.raises(ValueError):
        compare_and_swap_preview(rows,witness,replace(plan,admission_authority=True))


@pytest.mark.parametrize("case",["missing_pending","wrong_charge","duplicate_token","unknown_state","wrong_source",
                                "malformed_run","missing_bootstrap","unknown_hold","missing_state","duplicate_row"])
def test_ambiguous_predecessor_rejected_even_with_synthetic_matching_digest(case):
    rows=_snapshot()
    if case=="missing_pending":
        rows=tuple(row for row in rows if row.query_id!="run:"+OLDER)
    elif case=="wrong_charge":
        rows=_replace_json(rows,"__state__",lambda s:{**s,"pegel_pending":1})
    elif case=="duplicate_token":
        rows=_replace_json(rows,"run:"+OLDER,lambda s:{**s,"attempts":[[PEGL,"headcountlabs",1,None,False]]})
    elif case=="unknown_state":
        rows=_replace_json(rows,"__state__",lambda s:{**s,"mystery":0})
    elif case=="wrong_source":
        rows=_replace_json(rows,"run:"+OLDER,lambda s:{**s,"attempts":[[HCL,"yubhub",1,None,False]]})
    elif case=="malformed_run":
        rows=tuple(replace(row,page=0) if row.query_id=="run:"+OLDER else row for row in rows)
    elif case=="missing_bootstrap":
        rows=tuple(row for row in rows if row.query_id!="__bootstrap__")
    elif case=="unknown_hold":
        rows=_replace_json(rows,"__cooldown__",lambda s:{**s,"unproved":True})
    elif case=="missing_state":
        rows=tuple(row for row in rows if row.query_id!="__state__")
    elif case=="duplicate_row":
        rows=rows+(rows[0],)
    with pytest.raises(ValueError):
        preview_v1_to_v2(rows,_witness(rows))


def test_duplicate_json_fields_and_tampered_successor_are_not_accepted():
    rows=_snapshot()
    witness=_witness(rows)
    plan=preview_v1_to_v2(rows,witness)
    duplicate=tuple(replace(row,crawl_id=row.crawl_id[:-1]+',"version":1}')
                    if row.query_id=="__state__" else row for row in rows)
    with pytest.raises(ValueError):
        preview_v1_to_v2(duplicate,_witness(duplicate))
    with pytest.raises(ValueError,match="plan changed"):
        compare_and_swap_preview(rows,witness,replace(plan,successor_sha256="0"*64))
    with pytest.raises(ValueError,match="plan changed"):
        compare_and_swap_preview(rows,witness,replace(plan,rows=plan.rows[1:]))


def _settled_pegel_overrun(rows, *, halted):
    rows=_replace_json(rows,"run:"+RUN,lambda s:{**s,"attempts":[
       [BOOT,"headcountlabs",0,0,True],[PEGL,"pegel",1,2,False]]})
    rows=tuple(replace(row,page=0) if row.query_id=="run:"+RUN else row for row in rows)
    return _replace_json(rows,"__state__",lambda s:{**s,"pegel_pending":0,
                       "pegel_confirmed":6,"pending_attempts":1,"day_pending_attempts":0,
                       "halted":halted})


def test_unhalted_retained_overrun_cannot_preview_but_halted_state_preserved():
    rows=_settled_pegel_overrun(_snapshot(),halted=False)
    with pytest.raises(ValueError,match="unhalted predecessor overrun"):
        preview_v1_to_v2(rows,_witness(rows))
    halted=_settled_pegel_overrun(_snapshot(),halted=True)
    # A legitimate old-day same-month late confirmation charges current day
    # request and current month records but does not change its original scope.
    halted=_replace_json(halted,"run:"+OLDER,lambda s:{**s,"attempts":[[HCL,"headcountlabs",1,1,False]]})
    halted=tuple(replace(row,page=0) if row.query_id=="run:"+OLDER else row for row in halted)
    halted=_replace_json(halted,"__state__",lambda s:{**s,"hcl_pending":0,"pending_attempts":0,
                          "hcl_requests":2,"hcl_confirmed":13})
    plan=preview_v1_to_v2(halted,_witness(halted))
    expected={row.query_id:row for row in halted}
    actual={row.query_id:row for row in plan.rows}
    assert all(expected[key]==actual[key] for key in expected if key!="__state__")
    state=json.loads(actual["__state__"].crawl_id)
    assert state["halted"] is True and state["hcl_confirmed"]==13 and state["pegel_confirmed"]==6


@pytest.mark.parametrize("overrun",[False,True])
def test_impossible_capped_run_charge_rejected_even_if_retained_overrun(overrun):
    rows=_snapshot()
    another="00000000-0000-4000-8000-000000000006"
    rows=_replace_json(rows,"run:"+RUN,lambda s:{**s,"record_cap":1,"attempts":[
        [BOOT,"headcountlabs",0,0,True],[PEGL,"pegel",1,2 if overrun else 1,False],
        [another,"pegel",1,None,False]]})
    rows=_replace_json(rows,"__state__",lambda s:{**s,"pegel_requests":2,"pegel_pending":1,
                          "pegel_confirmed":6 if overrun else 5,"halted":overrun})
    with pytest.raises(ValueError,match="run charge exceeds immutable cap"):
        preview_v1_to_v2(rows,_witness(rows))


def test_halted_confirmed_bootstrap_overrun_preserves_charge_and_unready_marker():
    rows=_snapshot()
    rows=_replace_json(rows,"__state__",lambda s:{**s,"halted":True,"hcl_confirmed":13,
                          "pegel_requests":0,"pegel_pending":0,"pending_attempts":1,"day_pending_attempts":0})
    rows=_replace_json(rows,"__bootstrap__",lambda s:{**s,"ready":False})
    rows=_replace_json(rows,"run:"+RUN,lambda s:{**s,"attempts":[[BOOT,"headcountlabs",0,1,True]]})
    rows=tuple(replace(row,page=0) if row.query_id=="run:"+RUN else row for row in rows)
    plan=preview_v1_to_v2(rows,_witness(rows))
    assert next(row for row in plan.rows if row.query_id=="__bootstrap__")==next(
        row for row in rows if row.query_id=="__bootstrap__")
    state=json.loads(next(row.crawl_id for row in plan.rows if row.query_id=="__state__"))
    assert state["halted"] is True and state["hcl_confirmed"]==13


def test_current_unready_bootstrap_forbids_later_current_day_attempts_not_old_day_late_count():
    rows=_snapshot()
    rows=_replace_json(rows,"__bootstrap__",lambda s:{**s,"ready":False})
    rows=_replace_json(rows,"run:"+RUN,lambda s:{**s,"attempts":[
                     [BOOT,"headcountlabs",0,None,True],[PEGL,"pegel",2,None,False]]})
    rows=tuple(replace(row,page=2) if row.query_id=="run:"+RUN else row for row in rows)
    rows=_replace_json(rows,"__state__",lambda s:{**s,"pending_attempts":3,"day_pending_attempts":2})
    with pytest.raises(ValueError,match="unready predecessor bootstrap"):
        preview_v1_to_v2(rows,_witness(rows))
    # Original current-day bootstrap is pending. A previous day terminal
    # confirmation may have increased current day HCL requests and been pruned.
    rows=tuple(row for row in rows if row.query_id!="run:"+OLDER)
    rows=_replace_json(rows,"run:"+RUN,lambda s:{**s,"attempts":[[BOOT,"headcountlabs",0,None,True]]})
    rows=tuple(replace(row,page=1) if row.query_id=="run:"+RUN else row for row in rows)
    rows=_replace_json(rows,"__state__",lambda s:{**s,"hcl_requests":2,"hcl_confirmed":13,
                          "hcl_pending":0,"pegel_pending":0,"pegel_requests":0,
                          "pending_attempts":1,"day_pending_attempts":1})
    plan=preview_v1_to_v2(rows,_witness(rows))
    state=json.loads(next(row.crawl_id for row in plan.rows if row.query_id=="__state__"))
    assert state["hcl_requests"]==2 and state["hcl_confirmed"]==13 and state["pending_attempts"]==1


@pytest.mark.parametrize("key,updated_at", [
    ("run:"+RUN,"2026-12-25T08:43:01+00:00"),
    ("run:"+RUN,"2026-12-24T23:59:59+00:00"),
    ("run:"+OLDER,"2026-12-23T23:59:59+00:00"),
    ("__bootstrap__","2026-12-25T08:43:01+00:00"),
    ("__bootstrap__","2026-12-24T23:59:59+00:00"),
])
def test_quota_receipt_timestamp_outside_atomic_predecessor_range_held(key,updated_at):
    rows=tuple(replace(row,updated_at=updated_at) if row.query_id==key else row for row in _snapshot())
    with pytest.raises(ValueError,match="timestamp inconsistent"):
        preview_v1_to_v2(rows,_witness(rows))


def test_later_independent_source_cooldown_timestamp_preserved():
    rows=tuple(replace(row,updated_at="2026-12-25T08:44:00+00:00")
               if row.query_id=="__cooldown__" else row for row in _snapshot())
    plan=preview_v1_to_v2(rows,_witness(rows))
    assert next(row for row in plan.rows if row.query_id=="__cooldown__")==next(
        row for row in rows if row.query_id=="__cooldown__")


@pytest.mark.parametrize("bootstrap_overrun",[True,False])
def test_real_disposable_v1_writer_overrun_image_can_be_previewed(tmp_path,bootstrap_overrun):
    from job_scout.storage.factory import create_repository
    from job_scout.storage.shared_index_quota import ProviderFloor, RunScope, SharedIndexQuota
    from job_scout.storage.source_discovery import SourceDiscoveryStore

    # Only create an existing-v1 synthetic local ledger; preview does not
    # mutate it. This mirrors the actual reserve/settle writer semantics.
    store=SourceDiscoveryStore(create_repository(tmp_path/"fictional-v1.sqlite"))
    guard=SharedIndexQuota(store,clock=lambda:NOW)
    scope=RunScope(RUN,3,3)
    floor=ProviderFloor(NOW.date().isoformat(),NOW.strftime("%Y-%m"),0,0)
    bootstrap=guard.reserve(scope,ordinal=0,source="headcountlabs",max_records=0,floor=floor,
                            bootstrap=True,require_bootstrapped=True)
    assert bootstrap
    if bootstrap_overrun:
        assert not guard.settle(bootstrap,actual_records=1,floor=floor)
    else:
        assert guard.settle(bootstrap,actual_records=0,floor=floor)
        permit=guard.reserve(scope,ordinal=1,source="pegel",max_records=1,floor=floor,
                            require_bootstrapped=True)
        assert permit and not guard.settle(permit,actual_records=2,floor=floor)
    def image():
        with store.repository.connect() as connection:
            return tuple(CursorImage(row["discovery_source"],row["query_id"],row["crawl_id"],
                        row["page"],row["pages"],row["updated_at"]) for row in connection.execute(
                    "SELECT discovery_source,query_id,crawl_id,page,pages,updated_at FROM source_discovery_cursors "
                    "WHERE discovery_source=? ORDER BY query_id",(SHARED_INDEX_QUOTA_SOURCE,)).fetchall())
    rows=image()
    plan=preview_v1_to_v2(rows,_witness(rows))
    assert image()==rows
    state=json.loads(next(row.crawl_id for row in plan.rows if row.query_id=="__state__"))
    assert state["halted"] and state["hcl_confirmed"]==int(bootstrap_overrun)
    assert state["pegel_confirmed"]==0 if bootstrap_overrun else state["pegel_confirmed"]==2


def test_same_day_duplicate_true_bootstrap_rejected_but_later_control_allowed():
    rows=_snapshot()
    second_run="2026-12-25:00000000-0000-4000-8000-000000000006"
    token="00000000-0000-4000-8000-000000000007"
    rows=_replace_json(rows,"__state__",lambda s:{**s,"hcl_requests":2})
    duplicate=rows+(_row("run:"+second_run,{"record_cap":1,"request_cap":1,
                 "attempts":[[token,"headcountlabs",0,0,True]]},0,41),)
    with pytest.raises(ValueError,match="duplicate predecessor daily bootstrap"):
        preview_v1_to_v2(duplicate,_witness(duplicate))
    later_control=rows+(_row("run:"+second_run,{"record_cap":1,"request_cap":1,
                         "attempts":[[token,"headcountlabs",0,0,False]]},0,41),)
    assert not preview_v1_to_v2(later_control,_witness(later_control)).admission_authority


def test_retained_bootstrap_must_match_marker_even_when_old_ready_owner_pruned():
    rows=_snapshot()
    older="2026-12-24:00000000-0000-4000-8000-000000000008"
    older_token="00000000-0000-4000-8000-000000000009"
    # Older ready owner can be pruned; no other retained bootstrap on that day
    # can claim its marker, and no newer visible initial bootstrap can coexist.
    stale=_replace_json(rows,"__bootstrap__",lambda s:{**s,"day":"2026-12-24",
                                    "owner":older,"token":older_token})
    with pytest.raises(ValueError,match="daily bootstrap owner mismatch"):
        preview_v1_to_v2(stale,_witness(stale))
    # Genuine prior ready owner already pruned, no current initial bootstrap.
    old_only=tuple(row for row in stale if row.query_id!="run:"+RUN)
    old_only=_replace_json(old_only,"__state__",lambda s:{**s,"hcl_requests":0,
                              "pegel_requests":0,"pegel_pending":0,"pending_attempts":1,
                              "day_pending_attempts":0})
    plan=preview_v1_to_v2(old_only,_witness(old_only))
    assert next(row for row in plan.rows if row.query_id=="__bootstrap__")==next(
        row for row in old_only if row.query_id=="__bootstrap__")
