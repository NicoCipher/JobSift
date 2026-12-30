"""Actual one-shot Pegel diagnostic rehearsal using synthetic transport only."""
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.pegel_isolated_diagnostic import PARAMS, PegelDiagnosticFixture, main

NOW = datetime(2026,12,25,8,0,tzinfo=UTC)
CANARY = "synthetic-private-canary"


def row(n, **updates):
    return {"id": str(n), "title":"Senior Software Engineer", "company":{"name":"Synthetic"},
            "status":"active","remoteModeTier":"remote-only",
            "atsUrl":f"https://jobs.smartrecruiters.com/Synthetic/{700000000000+n}-software-role",
            "pegelUrl":f"https://pegel.berlin/jobs/{CANARY}-{n}", **updates}


def exercise(rows, *, status=200, scenario="good", **page_updates):
    index_calls, employer_calls = [], []
    def index(request):
        index_calls.append(request)
        assert request.method == "GET"
        assert request.url.host == "pegel.berlin" and request.url.path == "/api/v1/jobs"
        assert dict(request.url.params) == {k:str(v) for k,v in PARAMS.items()}
        return httpx.Response(status,json={"data":rows,"publicationEligibilityVersion":1,
            "pagination":{"page":1,"pageSize":12,"totalCount":len(rows),"totalPages":int(bool(rows)), **page_updates}})
    def employer(request):
        employer_calls.append(request)
        assert request.method == "GET"
        if request.url.host == "api.smartrecruiters.com":
            posting = int(request.url.path.split("/")[-1])
            n = posting - 700000000000
            canonical=f"https://jobs.smartrecruiters.com/Synthetic/{posting}-software-role"
            if scenario == "rate": return httpx.Response(429)
            if scenario == "unknown" and n==2: return httpx.Response(200,json={"wrong":CANARY})
            if n == 3: return httpx.Response(410)
            return httpx.Response(200,json={
                "id":str(posting),"name":"Senior Software Engineer","active":True,
                "releasedDate":(NOW-timedelta(hours=80 if n==2 else 2)).isoformat(),
                "postingUrl":canonical,"applyUrl":canonical+"/apply",
                "company":{"identifier":"Synthetic","name":"Synthetic"},
                "location":{"country":"us" if n==4 else "de","remote":True,"city":"Remote"},
                "jobAd":{"sections":{"jobDescription":{"text":"Remote software engineer role"}}}})
        assert request.url.host == "jobs.smartrecruiters.com"
        if scenario=="form_closed": return httpx.Response(410)
        if scenario=="form_rate": return httpx.Response(429)
        if scenario=="visible":
            return httpx.Response(200,text='<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>',
                                  headers={"Content-Type":"text/html"})
        return httpx.Response(200,text="<p>Apply for role</p>",headers={"Content-Type":"text/html"})
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(employer),trust_env=False) as e):
        f=PegelDiagnosticFixture()
        assert f.run(enabled=False,index_client=i,employer_client=e,now=NOW).report["status"]=="authority_held"
        assert not index_calls and not employer_calls
        report=f.run(enabled=True,index_client=i,employer_client=e,now=NOW)
        assert f.run(enabled=True,index_client=i,employer_client=e,now=NOW).report["status"]=="already_consumed"
    assert report.report["index_requests"]==len(index_calls)==1
    assert report.report["employer_requests"]==len(employer_calls)<=6
    assert CANARY not in json.dumps(report.report) and CANARY not in repr(report)
    return report, employer_calls


def test_mixed_exact_eligibility_attribution_and_cap():
    report,calls=exercise([row(1),row(1),row(2),row(3),row(4),row(5)])
    assert report.report["raw_records"]==6
    assert report.report["status"]=="fixture_complete"
    assert report.report["fixture_strong_matches"]==1
    assert report.report["fixture_visible_forms"]==0
    assert len(calls)==5
    assert report.selected[0].source=="pegel" and report.selected[0].attribution=="Source: Pegel"
    assert report.selected[0].attribution_url ==f"https://pegel.berlin/jobs/{CANARY}-1"
    assert report.selected[0].url.endswith("-software-role")
    assert report.report["dispositions"]["duplicate"]==1
    assert report.report["dispositions"]["stale_over_72h"]==1
    assert report.report["dispositions"]["closed_at_employer"]==1


@pytest.mark.parametrize("rows,status,page,reason",[
    ([row(n) for n in range(13)],200,{},"record_overrun"),
    ([row(1)],200,{"pageSize":1},"index_contract_held"),
    ([],429,{},"rate_limited"),([],404,{},"market_not_public"),
])
def test_index_holds_never_check_employers(rows,status,page,reason):
    outcome,calls=exercise(rows,status=status,**page)
    assert outcome.report["status"]==reason and not calls and not outcome.selected
    if reason=="record_overrun": assert outcome.report["raw_records"]==13


@pytest.mark.parametrize("scenario,expected,calls",[
    ("rate","employer_rate_limited",1),("unknown","employer_response_held",2),
    ("form_closed","fixture_complete",3),("form_rate","form_rate_limited",3),
])
def test_employer_or_form_negative_paths(scenario,expected,calls):
    result,actual=exercise([row(1),row(2)],scenario=scenario)
    assert result.report["status"]==expected and len(actual)==calls
    if scenario != "form_rate": assert not result.selected


def test_real_client_denied_before_requests_and_cli_flag_is_not_authority(monkeypatch,capsys):
    def forbidden(_): pytest.fail("fixture must not be touched")
    with (httpx.Client(trust_env=False) as real,
          httpx.Client(transport=httpx.MockTransport(forbidden),trust_env=False) as mock):
        result=PegelDiagnosticFixture().run(enabled=True,index_client=real,employer_client=mock,now=NOW)
        assert result.report["status"]=="authority_held" and result.report["index_requests"]==0
    monkeypatch.setattr("sys.argv", ["fixture","--pegel-isolated-check"])
    assert main()==2
    assert json.loads(capsys.readouterr().out)["status"]=="authority_held"


def test_actual_six_attempt_cap_and_form_url_binding():
    outcome,calls=exercise([row(n) for n in (1,5,6,7,8)],scenario="visible")
    assert len(calls)==6 and outcome.report["fixture_visible_forms"]==2
    assert outcome.report["fixture_strong_matches"]==4
    forms={str(req.url) for req in calls if req.url.host=="jobs.smartrecruiters.com"}
    assert forms=={x.url for x in outcome.selected if x.form_visible}
    assert all(x.url.endswith("/apply") for x in outcome.selected if x.form_visible)
    assert all(not x.url.endswith("/apply") for x in outcome.selected if not x.form_visible)


def test_malformed_normalization_cannot_erase_raw_debit():
    outcome,_=exercise([None,row(9,atsUrl="https://[malformed"), row(1)])
    assert outcome.report["raw_records"]==3
    assert outcome.report["dispositions"]["malformed_row"]==1
    assert outcome.report["dispositions"]["unmapped_url"]==1
    assert outcome.report["fixture_strong_matches"]==1


@pytest.mark.parametrize("scenario", ["bounded","overlarge","cookie","compressed","truncated"])
def test_actual_fixture_stream_bounds_and_no_response_cookie(scenario):
    class Body(httpx.SyncByteStream):
        def __init__(self):
            self.reads=0
            self.closed=False

        def __iter__(self):
            if scenario == "overlarge":
                for _ in range(300):
                    self.reads+=1
                    yield b"x"*8192
            else:
                self.reads+=1
                yield b'{"data":[],"publicationEligibilityVersion":1,"pagination":{"page":1,"pageSize":12,"totalCount":0,"totalPages":0}}'

        def close(self):
            self.closed=True

    stream=Body()
    headers={}
    if scenario=="cookie":headers["Set-Cookie"]="canary=private"
    if scenario=="compressed":headers["Content-Encoding"]="gzip"
    if scenario=="truncated":headers["Content-Length"]="1"
    calls=[]
    def index(request):
        calls.append(request)
        assert request.headers["accept-encoding"]=="identity"
        assert "cookie" not in request.headers
        return httpx.Response(200,headers=headers,stream=stream)

    def forbidden(_):pytest.fail("no exact employer lead")
    with (httpx.Client(transport=httpx.MockTransport(index),trust_env=False) as i,
          httpx.Client(transport=httpx.MockTransport(forbidden),trust_env=False) as e):
        out=PegelDiagnosticFixture().run(enabled=True,index_client=i,employer_client=e,now=NOW)
    assert len(calls)==out.report["index_requests"]==1
    assert out.report["employer_requests"]==0 and not out.selected
    assert stream.closed
    if scenario=="bounded":
        assert out.report["status"]=="fixture_complete" and out.report["raw_count_confirmed"]
    else:
        assert out.report["status"]=="fixture_error_held" and not out.report["raw_count_confirmed"]
    if scenario=="overlarge":assert stream.reads<300
    if scenario in {"cookie","compressed"}:assert stream.reads==0


def test_recent_index_backfill_never_resets_old_employer_publication():
    outcome, calls = exercise([row(2, postedAt=None, firstSeenAt=NOW.isoformat(),
                                   lastSeenAt=NOW.isoformat())], scenario="visible")
    assert outcome.report["raw_records"] == 1 and outcome.report["raw_count_confirmed"]
    assert outcome.report["dispositions"]["stale_over_72h"] == 1
    assert outcome.report["fixture_strong_matches"] == 0
    assert outcome.report["fixture_visible_forms"] == 0 and not outcome.selected
    assert len(calls) == 1 and calls[0].url.host == "api.smartrecruiters.com"
