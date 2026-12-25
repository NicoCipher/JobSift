"""Synthetic two-stage isolated YubHub diagnostic; no network or production authority."""
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.yubhub_isolated_diagnostic import QUERY, YubHubDiagnosticFixture, main

NOW = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
CANARY = "synthetic-private-canary"


def row(n, **updates):
    return {"id": f"{CANARY}-{n}", "title": "Senior Software Engineer",
            "company": "Synthetic", "location": "Remote, United States",
            "work_arrangement": "remote", "enriched_at": 100,
            "source_url": f"https://jobs.smartrecruiters.com/Synthetic/{700000000000+n}-software-role",
            **updates}


def exercise(rows, *, mode="proof", status=200, scenario="visible", wrapper=None):
    index_calls, employer_calls = [], []

    def index(request):
        index_calls.append(request)
        assert request.method == "GET"
        assert request.url.host == "api.yubhub.co" and request.url.path == "/search"
        assert dict(request.url.params) == {**{k: str(v) for k, v in QUERY.items()},
                                            "perPage": "1" if mode == "schema" else "12"}
        return httpx.Response(status, json=wrapper if wrapper is not None else {"data":{"jobs":rows}})

    def employer(request):
        employer_calls.append(request)
        assert request.method == "GET"
        if request.url.host == "api.smartrecruiters.com":
            posting = int(request.url.path.split("/")[-1])
            n = posting - 700000000000
            canonical = f"https://jobs.smartrecruiters.com/Synthetic/{posting}-software-role"
            if scenario == "rate":
                return httpx.Response(429)
            if scenario == "unknown":
                return httpx.Response(200, json={"wrong": CANARY})
            if n == 3:
                return httpx.Response(410)
            return httpx.Response(200, json={
                "id": str(posting), "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW-timedelta(hours=80 if n==2 else 2)).isoformat(),
                "postingUrl": canonical, "applyUrl": canonical+"/apply",
                "company": {"identifier":"Synthetic","name":"Synthetic"},
                "location":{"country":"de" if n==4 else "us","remote":True,"city":"Remote"},
                "jobAd":{"sections":{"jobDescription":{"text":"Remote software engineer role"}}}})
        assert request.url.host == "jobs.smartrecruiters.com"
        if scenario == "form_closed":
            return httpx.Response(410)
        if scenario == "form_rate":
            return httpx.Response(429)
        if scenario == "form_cookie":
            return httpx.Response(200, headers={"Set-Cookie": "secret=canary"}, text="fixture")
        return httpx.Response(200, text=(
            '<form><input type="email"><input type="file" name="resume">'
            '<button type="submit">Apply</button></form>' if scenario=="visible" else "<p>Apply</p>"),
            headers={"Content-Type":"text/html"})

    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as e):
        fixture = YubHubDiagnosticFixture()
        assert fixture.run(mode=mode, enabled=False,index_client=i,employer_client=e,now=NOW).report["status"]=="authority_held"
        assert not index_calls and not employer_calls
        report = fixture.run(mode=mode,enabled=True,index_client=i,employer_client=e,now=NOW)
        assert fixture.run(mode=mode,enabled=True,index_client=i,employer_client=e,now=NOW).report["status"]=="already_consumed"
    assert report.report["index_requests"] == len(index_calls) == 1
    assert report.report["employer_requests"] == len(employer_calls) <= 6
    assert CANARY not in json.dumps(report.report) and CANARY not in repr(report)
    return report, employer_calls


def test_schema_one_get_no_employer_and_fixed_shape_only():
    outcome, calls=exercise([row(1, **{CANARY: CANARY})],mode="schema")
    assert not calls and not outcome.selected
    assert outcome.report["status"]=="partial_schema_observed"
    assert outcome.report["schema_version"]=="not_documented"
    assert outcome.report["partial_shape_counts"]["source_url_string"]==1
    assert outcome.report["partial_shape_counts"]["enriched_at_integer"]==1


@pytest.mark.parametrize("rows,status,wrapper,expected", [
    ([row(1), row(2)],200,None,"record_overrun"),
    ([],429,None,"rate_limited"),
    ([],200,{"jobs":[]}, "index_contract_held"),
    ([],200,None,"empty_schema_observation"),
])
def test_schema_unknown_or_overrun_held(rows,status,wrapper,expected):
    outcome,calls=exercise(rows,mode="schema",status=status,wrapper=wrapper)
    assert outcome.report["status"]==expected and not calls and not outcome.selected
    if expected=="record_overrun":
        assert outcome.report["raw_records"]==2 and outcome.report["raw_record_count_known"]
    if expected in {"rate_limited", "index_contract_held"}:
        assert not outcome.report["raw_record_count_known"]


def test_mixed_exact_source_employer_freshness_region_and_form():
    outcome,calls=exercise([row(1),row(1),row(2),row(3),row(4),row(5,source_url=None,apply_url=row(5)["source_url"])])
    summary=outcome.report
    assert summary["status"]=="fixture_complete"
    assert summary["raw_records"]==6 and len(calls)==5
    assert summary["fixture_strong_matches"]==summary["fixture_visible_forms"]==1
    assert summary["dispositions"]["duplicate"]==1
    assert summary["dispositions"]["stale_over_72h"]==1
    assert summary["dispositions"]["closed_at_employer"]==1
    assert outcome.selected[0].source=="yubhub" and outcome.selected[0].url.endswith("/apply")
    assert outcome.selected[0].attribution=="Data by YubHub"
    assert outcome.selected[0].attribution_url.startswith("https://yubhub.co")


@pytest.mark.parametrize("scenario,expected,calls",[
    ("rate","employer_rate_limited",1),("unknown","employer_response_held",1),
    ("form_closed","fixture_complete",3),("form_rate","form_rate_limited",3),
    ("form_cookie","form_response_held",3),("no_form","fixture_complete",3),
])
def test_negative_form_and_rate_holds(scenario,expected,calls):
    outcome,actual=exercise([row(1),row(2)],scenario=scenario)
    assert outcome.report["status"]==expected and len(actual)==calls
    assert not outcome.selected
    if scenario=="form_closed":
        assert outcome.report["fixture_strong_matches"]==0
        assert outcome.report["dispositions"]["form_closed_signal"]==1


def test_cap_exact_and_no_unproven_form_selected():
    outcome,calls=exercise([row(n) for n in (1,5,6,7,8)])
    assert len(calls)==6
    assert outcome.report["fixture_strong_matches"]==4 and outcome.report["fixture_visible_forms"]==2
    assert {x.url for x in outcome.selected}=={str(r.url) for r in calls if r.url.host=="jobs.smartrecruiters.com"}


def test_overrun_and_real_transport_never_check_employers(monkeypatch,capsys):
    outcome,calls=exercise([row(n) for n in range(13)])
    assert outcome.report["status"]=="record_overrun" and outcome.report["raw_records"]==13 and not calls
    with (httpx.Client(trust_env=False) as real,
          httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("GET")),trust_env=False) as mock):
        assert YubHubDiagnosticFixture().run(mode="schema",enabled=True,index_client=real,
            employer_client=mock,now=NOW).report["status"]=="authority_held"
    monkeypatch.setattr("sys.argv", ["fixture", "--yubhub-isolated-check", "schema"])
    assert main()==2
    assert json.loads(capsys.readouterr().out)["status"]=="authority_held"


@pytest.mark.parametrize("response", [
    httpx.Response(200,content=b'{"data":{"jobs":[],"jobs":[{}]}}'),
    httpx.Response(302,headers={"Location":"https://foreign.invalid"}),
    httpx.Response(200,headers={"Set-Cookie":"synthetic=canary"},json={"data":{"jobs":[]}}),
])
def test_schema_duplicate_keys_redirect_and_cookie_hold_without_second_get(response):
    calls=[]
    def request(req):
        calls.append(req)
        return response
    with (httpx.Client(transport=httpx.MockTransport(request),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("employer GET")),trust_env=False) as e):
        outcome=YubHubDiagnosticFixture().run(mode="schema",enabled=True,index_client=i,employer_client=e,now=NOW)
    assert len(calls)==outcome.report["index_requests"]==1
    assert outcome.report["status"] in {"index_response_held","fixture_error_held"}
    assert not outcome.report["raw_record_count_known"] and not outcome.selected


class _Chunks(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks=chunks
        self.closed=False
    def __iter__(self):
        yield from self.chunks
    def close(self):
        self.closed=True


@pytest.mark.parametrize("kind", ["bounded", "overrun", "compressed", "invalid_length"])
def test_schema_bounded_raw_response_stream(kind):
    from job_scout.yubhub_isolated_diagnostic import MAX_RESPONSE_BYTES
    raw=b'{"data":{"jobs":[]}}'
    chunks=[raw]
    headers={}
    if kind=="overrun":
        chunks=[b"x"*8192]*(MAX_RESPONSE_BYTES//8192+1)
    if kind=="compressed":
        headers={"Content-Encoding":"gzip"}
    if kind=="invalid_length":
        headers={"Content-Length":str(len(raw)+1)}
    stream=_Chunks(chunks)
    calls=[]
    def request(req):
        calls.append(req)
        assert req.headers["Accept-Encoding"]=="identity"
        return httpx.Response(200,stream=stream,headers=headers)
    with (httpx.Client(transport=httpx.MockTransport(request),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail("employer GET")),trust_env=False) as e):
        outcome=YubHubDiagnosticFixture().run(mode="schema",enabled=True,index_client=i,employer_client=e,now=NOW)
    assert len(calls)==outcome.report["index_requests"]==1 and stream.closed
    if kind=="bounded":
        assert outcome.report["status"]=="empty_schema_observation"
        assert outcome.report["raw_record_count_known"]
    else:
        assert outcome.report["status"]=="fixture_error_held"
        assert not outcome.report["raw_record_count_known"]
    assert not outcome.selected


def test_direct_fixture_elapsed_scope_and_transport_rejections():
    from job_scout.yubhub_isolated_diagnostic import ENDPOINT, _BudgetedFixture
    mock=httpx.MockTransport(lambda _:pytest.fail("unexpected request"))
    url=httpx.URL(ENDPOINT,params={**QUERY,"perPage":1})
    guard=_BudgetedFixture(mock,1,expected_url=url)
    for other in (httpx.URL(ENDPOINT,params={**QUERY,"perPage":2}),
                  httpx.URL(str(url).replace("https://","http://")),
                  httpx.URL(str(url).replace("api.yubhub.co","api.yubhub.co:444"))):
        with pytest.raises(httpx.RequestError):
            guard.send(httpx.Request("GET",other))
    for headers in ({"Cookie":"canary"},{"Authorization":"canary"},{"Proxy-Authorization":"canary"}):
        with pytest.raises(httpx.RequestError):
            guard.send(httpx.Request("GET",url,headers=headers))
    assert guard.attempts==0
    class WrongTransport(httpx.MockTransport):
        pass
    with pytest.raises(ValueError):
        _BudgetedFixture(WrongTransport(lambda _:None),1,expected_url=url)
