"""Disposable source-specific Pegel pre-reservation and exact settlement proof."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.free_job_indexes import fetch_pegel
from job_scout.pegel_fixture_session import PegelFixtureSession, TrustedPegelFixtureEvidence
from job_scout.shared_index_session import scheduled_scope_id
from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import ProviderFloor, RunScope, SharedIndexQuota
from job_scout.storage.source_discovery import SourceDiscoveryStore

NOW = datetime(2026, 12, 25, 8, 43, tzinfo=UTC)


@pytest.fixture
def ledger(tmp_path):
    store=SourceDiscoveryStore(create_repository(tmp_path/"fixture.sqlite"))
    clock=[NOW]
    guard=SharedIndexQuota(store,clock=lambda:clock[0])
    scope=RunScope(scheduled_scope_id(NOW),record_cap=3,request_cap=3)
    floor=ProviderFloor(NOW.date().isoformat(),NOW.strftime("%Y-%m"),0,0)
    bootstrap=guard.reserve(scope,ordinal=0,source="headcountlabs",max_records=0,floor=floor,
                            bootstrap=True,require_bootstrapped=True)
    assert bootstrap and guard.settle(bootstrap,actual_records=0,floor=floor)
    evidence=TrustedPegelFixtureEvidence("pegel","1"*64,scope,NOW,floor,1,("berlin",))
    return store,clock,guard,evidence


def _payload(size, cap):
    row={"id":"fictional","title":"Software Engineer","company":{"name":"Fixture"},
         "status":"active","remoteModeTier":"remote-only",
         "atsUrl":"https://job-boards.greenhouse.io/fixture/jobs/1",
         "pegelUrl":"https://pegel.berlin/jobs/fictional"}
    return {"data":[row]*size,"publicationEligibilityVersion":1,
            "pagination":{"page":1,"pageSize":cap,"totalCount":size,"totalPages":1}}


def test_actual_fixture_fetch_atomic_charge_then_exact_settlement(ledger):
    store,_,guard,evidence=ledger
    session=PegelFixtureSession(guard,evidence)
    calls=[]
    def response(request):
        # Actual fixture callback sees charge already committed.
        diag=guard.diagnostics()
        assert diag["pegel_pending"]==2 and diag["pegel_requests"]==1
        assert "Authorization" not in request.headers
        calls.append(request.method)
        return httpx.Response(200,json=_payload(1,2))
    with httpx.Client(transport=httpx.MockTransport(response),trust_env=False) as client:
        result=fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                          max_records=2,max_requests=1,fixture_session=session)
    assert result.requests_made==len(calls)==1 and result.raw_rows==1
    diag=guard.diagnostics()
    assert diag["pegel_pending"]==0 and diag["pegel_confirmed"]==1
    assert diag["conservative_requests"]==2
    # New source cannot borrow/spoof existing bucket, and original attempt is spent.
    with pytest.raises(ValueError,match="source"):
        guard.reserve(evidence.scope,ordinal=2,source="yubhub",max_records=1,
                      floor=evidence.floor,require_bootstrapped=True)
    with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("duplicate GET")),trust_env=False) as client:
        duplicate=fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                             max_records=2,max_requests=1,fixture_session=PegelFixtureSession(guard,evidence))
    assert duplicate.requests_made==0 and duplicate.error=="shared_authority_unavailable"


@pytest.mark.parametrize("case",["lost","wrong_version","overreturn","wrong_page_size"])
def test_unknown_response_retains_reservation_and_overreturn_halts(ledger,case):
    store,_,guard,evidence=ledger
    session=PegelFixtureSession(guard,evidence)
    calls=[]
    def response(request):
        calls.append(request.method)
        if case=="lost":
            raise httpx.ReadTimeout("synthetic",request=request)
        body=_payload(3 if case=="overreturn" else 1,1 if case=="wrong_page_size" else 2)
        if case=="wrong_version":
            body["publicationEligibilityVersion"]=2
        return httpx.Response(200,json=body)
    with httpx.Client(transport=httpx.MockTransport(response),trust_env=False) as client:
        result=fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                          max_records=2,max_requests=1,fixture_session=session)
        assert result.requests_made==1 and not result.leads
        denied=fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                          max_records=2,max_requests=1,fixture_session=session)
        assert denied.requests_made==0
    assert len(calls)==1
    diag=guard.diagnostics()
    if case=="overreturn":
        assert diag["halted"] and diag["pegel_confirmed"]==3 and result.raw_rows==3
    else:
        assert diag["pegel_pending"]==2 and diag["pegel_confirmed"]==0


def test_wrong_source_scope_and_request_denied_without_charge(ledger):
    store,clock,guard,evidence=ledger
    for bad in (replace(evidence,source="yubhub"),replace(evidence,egress_scope_sha256="0"*64),
                replace(evidence,original_slot=NOW+timedelta(minutes=1))):
        with pytest.raises(ValueError,match="authority"):
            PegelFixtureSession(guard,bad)
    session=PegelFixtureSession(guard,evidence)
    params={"market":"berlin","role":"software-engineering","postedWithin":"7d","page":1,"pageSize":1}
    with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("GET")),trust_env=False) as client:
        for bad_url,bad_params in (("https://other.example/api/v1/jobs",params),
                ("https://pegel.berlin/api/v1/jobs",{**params,"market":"paris"}),
                ("https://pegel.berlin/api/v1/jobs",{**params,"pageSize":True}),
                ("https://pegel.berlin/api/v1/jobs",{**params,"token":"canary"})):
            assert session.reserve(client,store,bad_url,bad_params) is None
        clock[0]+=timedelta(minutes=30)
        assert session.reserve(client,store,"https://pegel.berlin/api/v1/jobs",params) is None
    assert guard.diagnostics()["pegel_requests"]==0


def test_mismatched_response_url_does_not_release_pending(ledger):
    store,_,guard,evidence=ledger
    session=PegelFixtureSession(guard,evidence)
    params={"market":"berlin","role":"software-engineering","postedWithin":"7d","page":1,"pageSize":1}
    with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("GET")),trust_env=False) as client:
        permit=session.reserve(client,store,"https://pegel.berlin/api/v1/jobs",params)
    assert permit
    response=httpx.Response(200,request=httpx.Request("GET","https://other.example/api/v1/jobs"),
                            json=_payload(1,1))
    assert not session.settle(permit,response)
    assert guard.diagnostics()["pegel_pending"]==1


def test_concurrent_same_scope_sessions_only_one_committed_attempt(ledger):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store,_,guard,evidence=ledger
    entered,release=Event(),Event()
    calls=[]
    def response(request):
        assert guard.diagnostics()["pegel_pending"]==2
        calls.append(request.method)
        entered.set()
        assert release.wait(5)
        return httpx.Response(200,json=_payload(1,2))
    first=PegelFixtureSession(guard,evidence)
    second=PegelFixtureSession(guard,evidence)
    def fetch(client,session):
        return fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                           max_records=2,max_requests=1,fixture_session=session)
    with (httpx.Client(transport=httpx.MockTransport(response),trust_env=False) as a,
          httpx.Client(transport=httpx.MockTransport(response),trust_env=False) as b,
          ThreadPoolExecutor(max_workers=2) as pool):
        pending=pool.submit(fetch,a,first)
        assert entered.wait(5)
        try:
            denied=fetch(b,second)
            assert denied.requests_made==0
        finally:
            release.set()
        assert pending.result().requests_made==1
    assert calls==["GET"] and guard.diagnostics()["pegel_confirmed"]==1


def test_exact_429_persists_source_cooldown_and_uses_trusted_clock(ledger):
    store,clock,guard,evidence=ledger
    first=PegelFixtureSession(guard,evidence)
    calls=[]
    def throttled(request):
        calls.append("429")
        return httpx.Response(429,headers={"Retry-After":"120"})
    with httpx.Client(transport=httpx.MockTransport(throttled),trust_env=False) as client:
        result=fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                          max_records=2,max_requests=1,fixture_session=first)
    assert result.requests_made==1 and result.cooldown_applied
    assert result.error=="rate_limited_429" and result.raw_rows==0
    assert guard.diagnostics()["pegel_pending"]==2
    next_evidence=replace(evidence,next_ordinal=2)
    # A caller can give an apparently later fetch clock; the trusted session
    # still checks the persisted source-wide fence using its own clock.
    def should_not_send(request):
        pytest.fail("429 cooldown must prevent second fixture GET")
    with httpx.Client(transport=httpx.MockTransport(should_not_send),trust_env=False) as client:
        hold=fetch_pegel(client,now=NOW+timedelta(minutes=10),store=store,enabled=True,
                        markets=("berlin",),max_records=1,max_requests=1,
                        fixture_session=PegelFixtureSession(guard,next_evidence))
    assert hold.requests_made==0
    assert guard.diagnostics()["pegel_requests"]==1
    # After the exact trusted cooldown expiry, a separately authorized ordinal
    # may use only the one remaining shared record slot.
    clock[0]+=timedelta(seconds=120)
    def recovered(request):
        calls.append("200")
        return httpx.Response(200,json=_payload(1,1))
    with httpx.Client(transport=httpx.MockTransport(recovered),trust_env=False) as client:
        result=fetch_pegel(client,now=clock[0],store=store,enabled=True,markets=("berlin",),
                          max_records=1,max_requests=1,
                          fixture_session=PegelFixtureSession(guard,next_evidence))
    assert result.requests_made==1 and result.raw_rows==1
    diag=guard.diagnostics()
    assert calls==["429","200"] and diag["pegel_pending"]==2 and diag["pegel_confirmed"]==1


def test_mismatched_first_settlement_consumes_attempt_permanently(ledger):
    store,_,guard,evidence=ledger
    session=PegelFixtureSession(guard,evidence)
    params={"market":"berlin","role":"software-engineering","postedWithin":"7d","page":1,"pageSize":1}
    url="https://pegel.berlin/api/v1/jobs"
    with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("GET")),trust_env=False) as client:
        permit=session.reserve(client,store,url,params)
    assert permit
    bad=httpx.Response(200,request=httpx.Request("GET","https://other.example/api/v1/jobs"),
                       json=_payload(1,1))
    good=httpx.Response(200,request=httpx.Request("GET",url,params=params),json=_payload(1,1))
    assert not session.settle(permit,bad)
    assert not session.settle(permit,good)
    assert guard.diagnostics()["pegel_pending"]==1
    assert guard.diagnostics()["pegel_confirmed"]==0


@pytest.mark.parametrize("total_count,total_pages,actual", [(-1,1,1),(0,1,1),(1,-1,1),(1,0,1),(-1,-1,3)])
def test_impossible_pagination_held_except_confirmed_overreturn(ledger,total_count,total_pages,actual):
    store,_,guard,evidence=ledger
    session=PegelFixtureSession(guard,evidence)
    def response(request):
        body=_payload(actual,2)
        body["pagination"].update(totalCount=total_count,totalPages=total_pages)
        return httpx.Response(200,json=body)
    with httpx.Client(transport=httpx.MockTransport(response),trust_env=False) as client:
        result=fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                          max_records=2,max_requests=1,fixture_session=session)
    assert result.requests_made==1 and not result.leads
    diag=guard.diagnostics()
    if actual>2:
        assert diag["halted"] and diag["pegel_confirmed"]==actual and result.raw_rows==actual
    else:
        assert diag["pegel_pending"]==2 and diag["pegel_confirmed"]==0


def test_two_already_admitted_rate_limited_replies_never_shorten_fence(ledger):
    import json

    store,clock,guard,evidence=ledger
    first=PegelFixtureSession(guard,evidence)
    second=PegelFixtureSession(guard,replace(evidence,next_ordinal=2))
    params={"market":"berlin","role":"software-engineering","postedWithin":"7d","page":1,"pageSize":1}
    url="https://pegel.berlin/api/v1/jobs"
    with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("GET")),trust_env=False) as client:
        a=first.reserve(client,store,url,params)
        b=second.reserve(client,store,url,params)
    assert a and b
    request=httpx.Request("GET",url,params=params)
    assert not first.settle(a,httpx.Response(429,request=request,headers={"Retry-After":"120"}))
    clock[0]+=timedelta(seconds=10)
    assert not second.settle(b,httpx.Response(429,request=request,headers={"Retry-After":"60"}))
    row=store.get_cursor(discovery_source="free-index:pegel",query_id="__cooldown__")
    assert json.loads(row["crawl_id"])["until"]==(NOW+timedelta(seconds=120)).isoformat()
    assert guard.diagnostics()["pegel_pending"]==2


@pytest.mark.parametrize("unexpected",[False,True])
def test_failed_fetch_observation_cannot_be_replaced_by_later_exact_response(ledger,unexpected):
    store,_,guard,evidence=ledger
    session=PegelFixtureSession(guard,evidence)
    attempts=[]
    def lose(request):
        # Capture the actual admitted receipt/request, not a fabricated quota key.
        permit,expected_url=session._inflight
        assert request.url==expected_url and guard.diagnostics()["pegel_pending"]==2
        attempts.append((permit,request))
        if unexpected:
            raise RuntimeError("synthetic unexpected transport failure")
        raise httpx.ReadTimeout("synthetic lost response",request=request)
    with httpx.Client(transport=httpx.MockTransport(lose),trust_env=False) as client:
        def fetch():
            return fetch_pegel(client,now=NOW,store=store,enabled=True,markets=("berlin",),
                max_records=2,max_requests=1,fixture_session=session)
        if unexpected:
            with pytest.raises(RuntimeError,match="synthetic unexpected"):
                fetch()
        else:
            result=fetch()
            assert result.requests_made==1 and result.error=="network_error:ReadTimeout"
        assert len(attempts)==1
        permit,request=attempts[0]
        later=httpx.Response(200,request=request,json=_payload(0,2))
        assert not session.settle(permit,later)
        assert not session.settle(permit,later)
        assert fetch().requests_made==0
    state=guard.diagnostics()
    assert state["pegel_pending"]==2 and state["pegel_confirmed"]==0 and state["pegel_requests"]==1
