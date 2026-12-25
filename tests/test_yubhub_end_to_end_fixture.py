"""Disposable shared V2 quota → exact Yub diagnostic → source-specific encrypted report."""
from datetime import timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from test_shared_quota_v2_fixture import EGRESS, NOW, _seed_fixture
from test_yubhub_isolated_diagnostic import CANARY, row

from job_scout.private_link_report import recipient_public_key
from job_scout.storage.shared_quota_v2_preview import ProposedSource
from job_scout.yubhub_fixture_session import (
    TrustedYubHubFixtureEvidence,
    YubHubFixturePage,
    YubHubFixtureSession,
)
from job_scout.yubhub_isolated_diagnostic import ENDPOINT, QUERY, YubHubDiagnosticFixture
from job_scout.yubhub_private_report import open_yubhub_private_report, seal_yubhub_fixture_report

SOURCE = ProposedSource.YUBHUB
PAGE = YubHubFixturePage("us", "/search", tuple((k, v) for k,v in QUERY.items() if k!="page"))


@pytest.fixture
def authority(tmp_path):
    guard,store,clock,_,_=_seed_fixture(tmp_path,records=12,requests=3)
    evidence=TrustedYubHubFixtureEvidence(SOURCE,EGRESS[SOURCE],1,(PAGE,))
    return guard,store,clock,evidence


def _response(rows):
    return httpx.Response(200,json={"data":{"jobs":rows}})


def test_exact_shared_quota_and_encrypted_private_display(authority):
    guard,_,_,evidence=authority
    session=YubHubFixtureSession(guard,evidence)
    index_calls,employer_calls=[],[]
    posting=row(1)
    def index(request):
        assert guard.diagnostics()["yub_pending"]==12
        assert guard.diagnostics()["yub_requests"]==1
        assert request.url==httpx.URL(ENDPOINT,params={**QUERY,"perPage":12})
        index_calls.append(request.method)
        return _response([posting])
    def employer(request):
        assert guard.diagnostics()["yub_pending"]==0
        assert guard.diagnostics()["yub_confirmed"]==1
        employer_calls.append(request.method)
        canonical=posting["source_url"]
        if request.url.host=="api.smartrecruiters.com":
            return httpx.Response(200,json={"id":"700000000001","name":"Software Engineer","active":True,
                "releasedDate":(NOW-timedelta(hours=2)).isoformat(),"postingUrl":canonical,"applyUrl":canonical+"/apply",
                "company":{"identifier":"Synthetic","name":"Synthetic"},
                "location":{"country":"us","remote":True,"city":"Remote"},
                "jobAd":{"sections":{"jobDescription":{"text":"Remote software engineer role"}}}})
        assert str(request.url)==canonical+"/apply"
        return httpx.Response(200,text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                              headers={"Content-Type":"text/html"})
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as e):
        params={"mode":"proof","enabled":True,"index_client":i,"employer_client":e,"now":NOW}
        outcome=YubHubDiagnosticFixture().run(**params,fixture_session=session)
        assert YubHubDiagnosticFixture().run(**params,fixture_session=session).report["status"]=="shared_authority_held"
        assert YubHubDiagnosticFixture().run(**params,fixture_session=YubHubFixtureSession(guard,evidence)).report["status"]=="shared_authority_held"
    assert len(index_calls)==1 and len(employer_calls)==2
    assert outcome.report["fixture_visible_forms"]==1 and outcome.report["shared_production_quota_proven"] is False
    assert guard.diagnostics()["hcl_confirmed"]==0 and guard.diagnostics()["pegel_confirmed"]==0
    key=X25519PrivateKey.from_private_bytes(bytes([9])*32)
    envelope=seal_yubhub_fixture_report(recipient_public_key(key),outcome,run_id=1234,attempt=1)
    assert envelope is not None and CANARY.encode() not in envelope
    rows=open_yubhub_private_report(key,envelope,run_id=1234,attempt=1)
    assert len(rows)==1 and rows[0].source=="yubhub" and rows[0].region=="us"
    assert rows[0].url==posting["source_url"]+"/apply" and rows[0].attribution=="Data by YubHub"


@pytest.mark.parametrize("scenario",["duplicate","nonjson","lost","overrun","rate","rate_body_held","rate403","stale_clock","schema"])
def test_shared_unknown_or_overrun_holds_before_any_employer(authority,scenario):
    guard,_,_,evidence=authority
    session=YubHubFixtureSession(guard,evidence)
    calls=[]
    def index(request):
        calls.append(request.method)
        if scenario=="duplicate":
            return httpx.Response(200,content=b'{"data":{"jobs":[],"jobs":[]}}')
        if scenario=="nonjson":
            return httpx.Response(200,content=b'{"data":{"jobs":[NaN]}}')
        if scenario=="lost":
            raise httpx.ReadTimeout("synthetic",request=request)
        if scenario=="rate":
            return httpx.Response(429,headers={"Retry-After":"60"})
        if scenario=="rate_body_held":
            return httpx.Response(429,headers={"Retry-After":"60","Set-Cookie":"synthetic=canary"})
        if scenario=="rate403":
            return httpx.Response(403,headers={"Retry-After":"60"})
        if scenario=="schema":
            assert guard.diagnostics()["yub_pending"]==1
            return _response([row(1)])
        return _response([row(n) for n in range(13)])
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("employer GET")),trust_env=False) as e):
        outcome=YubHubDiagnosticFixture().run(mode="schema" if scenario=="schema" else "proof",
            enabled=True,index_client=i,employer_client=e,now=NOW+timedelta(seconds=1) if scenario=="stale_clock" else NOW,
            fixture_session=session)
    state=guard.diagnostics()
    assert not outcome.selected and outcome.report["employer_requests"]==0
    assert len(calls)==(0 if scenario=="stale_clock" else 1)
    if scenario=="overrun":
        assert state["halted"] and state["yub_confirmed"]==13 and outcome.report["raw_records"]==13
    elif scenario=="stale_clock":
        assert state["yub_requests"]==0
    elif scenario=="schema":
        assert state["yub_confirmed"]==1 and state["yub_pending"]==0
        assert outcome.report["status"]=="partial_schema_observed"
    else:
        assert state["yub_pending"]==12 and state["yub_confirmed"]==0
        assert session._inflight is None
        if scenario.startswith("rate"):
            assert session.last_rate_limited
            pending=guard.store.get_cursor(discovery_source="free-index:yubhub",query_id="__cooldown__")
            assert pending is not None
    key=X25519PrivateKey.from_private_bytes(bytes([9])*32)
    assert seal_yubhub_fixture_report(recipient_public_key(key),outcome,run_id=1234,attempt=1) is None
