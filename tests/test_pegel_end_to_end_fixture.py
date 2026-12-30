"""Disposable shared quota → exact diagnostic → private attributed report."""
import json
from datetime import timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from test_pegel_fixture_session import NOW
from test_pegel_isolated_diagnostic import CANARY, row

from job_scout.pegel_fixture_session import PegelFixtureSession, TrustedPegelFixtureEvidence
from job_scout.pegel_isolated_diagnostic import ENDPOINT, PARAMS, PegelDiagnosticFixture
from job_scout.pegel_private_report import open_pegel_private_report, seal_pegel_fixture_report
from job_scout.private_link_report import recipient_public_key
from job_scout.shared_index_session import scheduled_scope_id
from job_scout.storage.factory import create_repository
from job_scout.storage.shared_index_quota import ProviderFloor, RunScope, SharedIndexQuota
from job_scout.storage.source_discovery import SourceDiscoveryStore


@pytest.fixture
def authority(tmp_path):
    store = SourceDiscoveryStore(create_repository(tmp_path / "synthetic.sqlite"))
    clock = [NOW]
    guard = SharedIndexQuota(store, clock=lambda: clock[0])
    scope = RunScope(scheduled_scope_id(NOW), record_cap=12, request_cap=3)
    floor = ProviderFloor(NOW.date().isoformat(), NOW.strftime("%Y-%m"), 0, 0)
    initial = guard.reserve(scope, ordinal=0, source="headcountlabs", max_records=0, floor=floor,
                            bootstrap=True, require_bootstrapped=True)
    assert initial and guard.settle(initial, actual_records=0, floor=floor)
    evidence = TrustedPegelFixtureEvidence("pegel", "1" * 64, scope, NOW, floor, 1, ("berlin",))
    return guard, clock, evidence


def _response(data):
    return httpx.Response(200, json={"data": data, "publicationEligibilityVersion": 1,
        "pagination":{"page":1,"pageSize":12,"totalCount":len(data),"totalPages":int(bool(data))}})


def test_shared_quota_actual_diagnostic_and_private_display(authority):
    guard, _, evidence = authority
    session = PegelFixtureSession(guard, evidence)
    index_calls, employer_calls = [], []
    posting = row(1)
    def index(request):
        assert guard.diagnostics()["pegel_pending"] == 12
        assert guard.diagnostics()["pegel_requests"] == 1
        assert request.url == httpx.URL(ENDPOINT, params=PARAMS)
        index_calls.append(request.method)
        return _response([posting])
    def employer(request):
        assert guard.diagnostics()["pegel_pending"] == 0
        assert guard.diagnostics()["pegel_confirmed"] == 1
        employer_calls.append(request.method)
        canonical = posting["atsUrl"]
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={"id":"700000000001", "name":"Software Engineer", "active":True,
                "releasedDate":(NOW-timedelta(hours=2)).isoformat(), "postingUrl":canonical,
                "applyUrl":canonical+"/apply", "company":{"identifier":"Synthetic","name":"Synthetic"},
                "location":{"country":"de","remote":True,"city":"Remote"},
                "jobAd":{"sections":{"jobDescription":{"text":"Remote software engineer role"}}}})
        assert str(request.url) == canonical+"/apply"
        return httpx.Response(200, text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                              headers={"Content-Type":"text/html"})
    with (httpx.Client(transport=httpx.MockTransport(index), trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as e):
        outcome = PegelDiagnosticFixture().run(enabled=True,index_client=i,employer_client=e,now=NOW,fixture_session=session)
        assert PegelDiagnosticFixture().run(enabled=True,index_client=i,employer_client=e,now=NOW,fixture_session=session).report["status"] == "shared_authority_held"
        assert PegelDiagnosticFixture().run(enabled=True,index_client=i,employer_client=e,now=NOW,
            fixture_session=PegelFixtureSession(guard,evidence)).report["status"] == "shared_authority_held"
    assert len(index_calls)==1 and len(employer_calls)==2
    assert outcome.report["fixture_visible_forms"]==1 and outcome.report["shared_production_quota_proven"] is False
    assert guard.diagnostics()["hcl_confirmed"]==0 and guard.diagnostics()["pegel_confirmed"]==1
    key=X25519PrivateKey.from_private_bytes(bytes([9])*32)
    envelope=seal_pegel_fixture_report(recipient_public_key(key),outcome,run_id=1234,attempt=1)
    assert envelope is not None and CANARY.encode() not in envelope
    rows=open_pegel_private_report(key,envelope,run_id=1234,attempt=1)
    assert len(rows)==1 and rows[0].source=="pegel" and rows[0].region=="DE"
    assert rows[0].url == posting["atsUrl"]+"/apply" and rows[0].attribution_url == posting["pegelUrl"]


@pytest.mark.parametrize("scenario", ["duplicate", "nan", "infinity", "negative_infinity", "lost", "overrun", "rate", "rate_cookie", "stale_clock"])
def test_shared_unknown_or_overrun_holds_before_any_employer(authority,scenario):
    guard,_,evidence=authority
    session=PegelFixtureSession(guard,evidence)
    calls=[]
    def index(request):
        calls.append(request.method)
        if scenario=="duplicate":
            return httpx.Response(200,content=b'{"data":[],"data":[],"publicationEligibilityVersion":1,"pagination":{"page":1,"pageSize":12,"totalCount":0,"totalPages":0}}')
        if scenario in {"nan", "infinity", "negative_infinity"}:
            invalid = {"nan": b"NaN", "infinity": b"Infinity", "negative_infinity": b"-Infinity"}[scenario]
            return httpx.Response(200, content=b'{"data":['+invalid+b'],"publicationEligibilityVersion":1,"pagination":{"page":1,"pageSize":12,"totalCount":1,"totalPages":1}}')
        if scenario=="lost":
            raise httpx.ReadTimeout("synthetic",request=request)
        if scenario=="rate":
            return httpx.Response(429,headers={"Retry-After":"60"})
        if scenario=="rate_cookie":
            return httpx.Response(429, headers={"Retry-After":"120", "Set-Cookie":"synthetic=private-canary"},
                                  content=b"private-body-canary")
        return _response([row(n) for n in range(13)])
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("employer GET")),trust_env=False) as e):
        outcome=PegelDiagnosticFixture().run(enabled=True,index_client=i,employer_client=e,
            now=NOW+timedelta(seconds=1) if scenario=="stale_clock" else NOW,fixture_session=session)
    state=guard.diagnostics()
    assert not outcome.selected and outcome.report["employer_requests"]==0
    assert len(calls)==(0 if scenario=="stale_clock" else 1)
    if scenario=="overrun":
        assert state["halted"] and state["pegel_confirmed"]==13 and outcome.report["raw_records"]==13
    elif scenario=="stale_clock":
        assert state["pegel_requests"]==0
    else:
        assert state["pegel_pending"]==12 and state["pegel_confirmed"]==0
        assert session._inflight is None  # no replacement observation possible
        assert not outcome.report["raw_count_confirmed"]
    if scenario=="rate_cookie":
        assert outcome.report["status"]=="rate_limited"
        cursor=guard.store.get_cursor(discovery_source="free-index:pegel", query_id="__cooldown__")
        assert json.loads(cursor["crawl_id"])=={"until":(NOW+timedelta(seconds=120)).isoformat(),
                                               "reason":"http_429", "seconds":120}
        assert "canary" not in repr(outcome) and "canary" not in cursor["crawl_id"]
    key=X25519PrivateKey.from_private_bytes(bytes([9])*32)
    assert seal_pegel_fixture_report(recipient_public_key(key),outcome,run_id=1234,attempt=1) is None
