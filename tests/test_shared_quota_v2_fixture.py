"""Exercise the real shared receipt writer on freshly seeded local v2 fixtures."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from job_scout.shared_index_session import scheduled_scope_id
from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import (
    ProviderFloor,
    QuotaDenial,
    RunScope,
    SharedIndexQuota,
    _advance_window,
)
from job_scout.storage.shared_quota_v2_fixture import (
    FixtureSharedIndexQuotaV2,
    TrustedV2FixtureAuthority,
)
from job_scout.storage.shared_quota_v2_preview import (
    CursorImage,
    ProposedSource,
    TrustedPredecessorFixture,
    preview_v1_to_v2,
    snapshot_digest,
)
from job_scout.storage.source_discovery import SHARED_INDEX_QUOTA_SOURCE, SourceDiscoveryStore

NOW=datetime(2026,12,25,8,43,tzinfo=UTC)
EGRESS={ProposedSource.HEADCOUNT:"1"*64,ProposedSource.PEGEL:"2"*64,ProposedSource.YUBHUB:"3"*64}


def _image(store):
    with store.repository.connect() as connection:
        return tuple(CursorImage(row["discovery_source"],row["query_id"],row["crawl_id"],
            row["page"],row["pages"],row["updated_at"]) for row in connection.execute(
                "SELECT discovery_source,query_id,crawl_id,page,pages,updated_at FROM source_discovery_cursors "
                "WHERE discovery_source IN (?,?,?,?) ORDER BY discovery_source,query_id",
                (SHARED_INDEX_QUOTA_SOURCE,"free-index:pegel","free-index:yubhub","free-index:jobseveryhour")).fetchall())


def _seed_fixture(tmp_path,*,records=5,requests=4,cooldown=False):
    clock=[NOW]
    v1=SourceDiscoveryStore(create_repository(tmp_path/"fictional-v1.sqlite"))
    guard=SharedIndexQuota(v1,clock=lambda:clock[0])
    scope=RunScope(scheduled_scope_id(NOW),record_cap=records,request_cap=requests)
    floor=ProviderFloor(NOW.date().isoformat(),NOW.strftime("%Y-%m"),0,0)
    initial=guard.reserve(scope,ordinal=0,source="headcountlabs",max_records=0,floor=floor,
                          bootstrap=True,require_bootstrapped=True)
    assert initial and guard.settle(initial,actual_records=0,floor=floor)
    if cooldown:
        v1.set_cursor(discovery_source="free-index:yubhub",query_id="__cooldown__",
            crawl_id=json.dumps({"until":(NOW+timedelta(seconds=120)).isoformat(),"seconds":120,"reason":"http_429"}),
            page=0,pages=1,updated_at=NOW)
    old=_image(v1)
    witness=TrustedPredecessorFixture(snapshot_digest(old),True,True,True,True)
    preview=preview_v1_to_v2(old,witness)
    # Fresh synthetic v2 seed, not an in-place upgrade of the v1 store.
    store=SourceDiscoveryStore(create_repository(tmp_path/"fictional-v2.sqlite"))
    with store.repository.connect() as connection:
        connection.executemany("INSERT INTO source_discovery_cursors "
            "(discovery_source,query_id,crawl_id,page,pages,updated_at) VALUES (?,?,?,?,?,?)",
            [(row.discovery_source,row.query_id,row.crawl_id,row.page,row.pages,row.updated_at) for row in preview.rows])
    authority=TrustedV2FixtureAuthority(old,witness,preview,scope,NOW,floor,tuple(EGRESS.items()))
    fixture=FixtureSharedIndexQuotaV2(store,clock=lambda:clock[0],authority=authority)
    assert _image(v1)==old
    return fixture,store,clock,authority,v1


def _reserve(fixture,authority,ordinal,source,maximum):
    return fixture.reserve(authority.scope,ordinal=ordinal,source=source,max_records=maximum,
                           floor=authority.floor,egress_scope_sha256=EGRESS[source])


def _settle(fixture,authority,permit,actual,source):
    return fixture.settle(permit,actual_records=actual,floor=authority.floor,
                          egress_scope_sha256=EGRESS[source])


def test_three_sources_share_request_and_record_budget_without_alias(tmp_path):
    fixture,store,_,authority,v1=_seed_fixture(tmp_path)
    hcl=_reserve(fixture,authority,1,ProposedSource.HEADCOUNT,1)
    assert hcl and _settle(fixture,authority,hcl,1,ProposedSource.HEADCOUNT)
    pegel=_reserve(fixture,authority,2,ProposedSource.PEGEL,2)
    assert pegel and not _settle(fixture,authority,pegel,None,ProposedSource.PEGEL)
    assert fixture.last_denial is QuotaDenial.UNKNOWN_RESPONSE
    yub=_reserve(fixture,authority,3,ProposedSource.YUBHUB,2)
    assert yub and yub.source=="yubhub"
    assert not _settle(fixture,authority,yub,1,ProposedSource.PEGEL)
    assert _settle(fixture,authority,yub,1,ProposedSource.YUBHUB)
    assert not _settle(fixture,authority,yub,1,ProposedSource.YUBHUB)
    assert _reserve(fixture,authority,4,ProposedSource.YUBHUB,1) is None
    assert fixture.last_denial is QuotaDenial.RUN_REQUEST_CAP
    state=fixture.diagnostics()
    assert (state["hcl_confirmed"],state["pegel_confirmed"],state["yub_confirmed"])==(1,0,1)
    assert (state["hcl_pending"],state["pegel_pending"],state["yub_pending"])==(0,2,0)
    assert state["conservative_requests"]==4 and state["conservative_records"]==4
    assert not state["admission_authority"]
    records=json.loads(next(row.crawl_id for row in _image(store) if row.query_id=="run:"+authority.scope.run_id))
    assert [entry[1] for entry in records["attempts"]]==["headcountlabs","headcountlabs","pegel","yubhub"]
    assert records["attempts"][2][3] is None
    assert _image(v1)==authority.predecessor
    with pytest.raises(ValueError):
        SharedIndexQuota(store,clock=lambda:NOW).diagnostics()  # v1 must reject v2


def test_cross_source_record_cap_and_confirmed_yub_overrun(tmp_path):
    fixture,_,_,authority,_=_seed_fixture(tmp_path,records=3,requests=5)
    pegel=_reserve(fixture,authority,1,ProposedSource.PEGEL,2)
    assert pegel
    assert _reserve(fixture,authority,2,ProposedSource.YUBHUB,2) is None
    assert fixture.last_denial is QuotaDenial.RUN_RECORD_CAP
    yub=_reserve(fixture,authority,2,ProposedSource.YUBHUB,1)
    assert yub and not _settle(fixture,authority,yub,2,ProposedSource.YUBHUB)
    assert fixture.last_denial is QuotaDenial.PROVIDER_OVERRUN
    state=fixture.diagnostics()
    assert state["halted"] and state["yub_confirmed"]==2 and state["pegel_pending"]==2
    assert _reserve(fixture,authority,3,ProposedSource.HEADCOUNT,0) is None


def test_dedicated_conservative_local_source_rate_and_other_source_available(tmp_path):
    fixture,_,_,authority,_=_seed_fixture(tmp_path,records=1,requests=40)
    for ordinal in range(1,31):
        permit=_reserve(fixture,authority,ordinal,ProposedSource.YUBHUB,1)
        assert permit and _settle(fixture,authority,permit,0,ProposedSource.YUBHUB)
    assert _reserve(fixture,authority,31,ProposedSource.YUBHUB,1) is None
    assert fixture.last_denial is QuotaDenial.SOURCE_REQUEST_CAP
    pegel=_reserve(fixture,authority,31,ProposedSource.PEGEL,1)
    assert pegel and _settle(fixture,authority,pegel,1,ProposedSource.PEGEL)
    state=fixture.diagnostics()
    assert state["yub_requests"]==30 and state["pegel_requests"]==1 and state["hcl_requests"]==1
    assert state["conservative_requests"]==32 and state["conservative_records"]==1


def test_wrong_typed_source_egress_scope_and_expiry_never_reserve(tmp_path):
    fixture,store,clock,authority,_=_seed_fixture(tmp_path)
    before=_image(store)
    for source,egress,scope in (("yubhub",EGRESS[ProposedSource.YUBHUB],authority.scope),
            (ProposedSource.YUBHUB,EGRESS[ProposedSource.PEGEL],authority.scope),
            (ProposedSource.YUBHUB,EGRESS[ProposedSource.YUBHUB],replace(authority.scope,record_cap=4))):
        assert fixture.reserve(scope,ordinal=1,source=source,max_records=1,
                               floor=authority.floor,egress_scope_sha256=egress) is None
    clock[0]+=timedelta(minutes=30)
    assert _reserve(fixture,authority,1,ProposedSource.YUBHUB,1) is None
    assert _image(store)==before


def test_explicit_seed_no_auto_migration_or_restart_authority(tmp_path):
    fixture,store,_,authority,v1=_seed_fixture(tmp_path)
    with pytest.raises(ValueError):
        FixtureSharedIndexQuotaV2(v1,clock=lambda:NOW,authority=authority)
    assert _image(v1)==authority.predecessor
    assert _reserve(fixture,authority,1,ProposedSource.YUBHUB,1)
    with pytest.raises(ValueError,match="predecessor changed"):
        FixtureSharedIndexQuotaV2(store,clock=lambda:NOW,authority=authority)
    with store.repository.connect() as connection:
        connection.execute("DELETE FROM source_discovery_cursors WHERE discovery_source=? AND query_id='__state__'",
                           (SHARED_INDEX_QUOTA_SOURCE,))
    with pytest.raises(ValueError):
        _reserve(fixture,authority,2,ProposedSource.YUBHUB,1)


def test_shared_rollover_retains_yub_pending_maxima_in_proposed_layout(tmp_path):
    fixture,_,_,authority,_=_seed_fixture(tmp_path)
    pending=_reserve(fixture,authority,1,ProposedSource.YUBHUB,2)
    confirmed=_reserve(fixture,authority,2,ProposedSource.YUBHUB,1)
    assert pending and confirmed and _settle(fixture,authority,confirmed,1,ProposedSource.YUBHUB)
    # Pure helper exercise only; fixture writer cannot extend original slot.
    state={key:value for key,value in fixture.diagnostics().items()
           if key not in {"admission_authority","conservative_records","conservative_requests"}}
    future=datetime(2027,1,1,tzinfo=UTC)
    assert _advance_window(state,future,validate=fixture._validate_aggregate,prefixes=fixture._prefixes)
    assert state["yub_pending"]==2 and state["yub_confirmed"]==0 and state["yub_requests"]==0
    assert state["pending_attempts"]==1 and state["day_pending_attempts"]==0



def test_preserved_source_hold_blocks_only_its_bucket_under_shared_writer(tmp_path):
    fixture,store,clock,authority,_=_seed_fixture(tmp_path,cooldown=True)
    assert _reserve(fixture,authority,1,ProposedSource.YUBHUB,1) is None
    assert fixture.last_denial is QuotaDenial.SOURCE_COOLDOWN
    assert fixture.diagnostics()["yub_requests"]==0
    pegel=_reserve(fixture,authority,1,ProposedSource.PEGEL,1)
    assert pegel and _settle(fixture,authority,pegel,1,ProposedSource.PEGEL)
    clock[0]+=timedelta(seconds=120)
    yub=_reserve(fixture,authority,2,ProposedSource.YUBHUB,1)
    assert yub
    assert next(row for row in _image(store) if row.query_id=="__cooldown__")==next(
        row for row in authority.predecessor if row.query_id=="__cooldown__")


def test_concurrent_different_sources_same_ordinal_only_one_charge(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    fixture,_,_,authority,_=_seed_fixture(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts=[pool.submit(_reserve,fixture,authority,1,source,1)
                  for source in (ProposedSource.YUBHUB,ProposedSource.PEGEL)]
        permits=[future.result() for future in attempts]
    assert sum(permit is not None for permit in permits)==1
    state=fixture.diagnostics()
    assert state["yub_pending"]+state["pegel_pending"]==1
    assert state["yub_requests"]+state["pegel_requests"]==1
