"""All seven exact employer-board evidence routes use only disposable state."""
from pathlib import Path

import httpx
import pytest
from test_breezy_private_review import BOARD as BREEZY_BOARD
from test_breezy_private_review import DETAIL as BREEZY_DETAIL
from test_breezy_private_review import POST as BREEZY_POST
from test_breezy_private_review import URL as BREEZY_URL
from test_breezy_private_review import page as breezy_page
from test_gem_private_review import API as GEM_API
from test_gem_private_review import PAYLOAD as GEM_PAYLOAD
from test_gem_private_review import URL as GEM_URL
from test_gem_publication_proof import FORM as GEM_FORM
from test_headcountlabs_verify import NOW, US_BRIEF
from test_optional_board_publication import GEM_FEED, PIN_APPLY, PIN_FEED
from test_optional_exact_publication import (
    BREEZY_APPLY,
    FORM,
    PERSONIO_APPLY,
    PERSONIO_BOARD,
    PERSONIO_URL,
    personio_page,
)
from test_pinpoint_discovery_preparation import FORM as PIN_FORM
from test_pinpoint_private_review import BOARD as PIN_BOARD
from test_pinpoint_private_review import DETAIL as PIN_DETAIL
from test_pinpoint_private_review import POST as PIN_POST
from test_pinpoint_private_review import URL as PIN_URL
from test_pinpoint_private_review import page as pin_page
from test_recruitee_board_publication import FEED as REC_FEED
from test_recruitee_publication_proof import APPLY as REC_APPLY
from test_recruitee_publication_proof import BOARD as REC_BOARD
from test_recruitee_publication_proof import FORM as REC_FORM
from test_recruitee_publication_proof import URL as REC_URL
from test_recruitee_publication_proof import html as rec_page
from test_teamtailor_board_publication import feed_item
from test_teamtailor_private_review import BOARD as TT_BOARD
from test_teamtailor_private_review import DETAIL as TT_DETAIL
from test_teamtailor_private_review import URL as TT_URL
from test_teamtailor_private_review import page as tt_page
from test_teamtailor_publication_proof import ANCHOR
from test_teamtailor_publication_proof import APPLY as TT_APPLY
from test_teamtailor_publication_proof import FORM as TT_FORM
from test_workable_publication_proof import DETAIL as WK_DETAIL
from test_workable_publication_proof import URL as WK_URL
from test_workable_publication_proof import WIDGET as WK_WIDGET
from test_workable_publication_proof import Fixture

from validation import optional_publication_evidence as evidence

SCOPES=[f"pinpoint|{PIN_BOARD}|US","gem|gem-fixture|US",f"teamtailor|{TT_BOARD}|US",
        f"recruitee|{REC_BOARD}|PL",f"personio|{PERSONIO_BOARD}|US",f"breezy|{BREEZY_BOARD}|US","workable|flosum|US"]
TT_FEED=f"https://{TT_BOARD}.teamtailor.com/jobs.rss"
PERSONIO_FEED=f"https://{PERSONIO_BOARD}/xml?language=en"
BREEZY_FEED=f"https://{BREEZY_BOARD}.breezy.hr/json"


@pytest.mark.parametrize("scenario",["all_open","throttle_and_undated"])
def test_exact_all_seven_official_provider_probes_no_staged_records(monkeypatch,scenario):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    fixture=Fixture();calls=[]
    def respond(req):
        url=str(req.url);calls.append(url);assert req.method=="GET"
        assert "authorization" not in req.headers and "cookie" not in req.headers
        if url==PIN_FEED:return httpx.Response(200,json={"data":[{"path":f"/en/postings/{PIN_POST}","url":PIN_URL,"title":PIN_DETAIL["title"],"job":{"id":"123"},"workplace_type":"remote"}]})
        if url==PIN_URL:return pin_page({**PIN_DETAIL,"hiringOrganization":{"name":"Fixture"}},link=PIN_APPLY)
        if url==PIN_APPLY:return httpx.Response(200,text=PIN_FORM,headers={"content-type":"text/html"})
        if url==GEM_FEED:
            if scenario=="throttle_and_undated":return httpx.Response(429,headers={"Retry-After":"60"})
            return httpx.Response(200,json=[GEM_PAYLOAD])
        if url==GEM_API:return httpx.Response(200,json=GEM_PAYLOAD)
        if url==GEM_URL:return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html"})
        if url==TT_FEED:return httpx.Response(200,text="<rss><channel>"+feed_item(TT_URL)+"</channel></rss>")
        if url==TT_URL:return tt_page(TT_DETAIL,extra=ANCHOR)
        if url==TT_APPLY:return httpx.Response(200,text=TT_FORM,headers={"content-type":"text/html"})
        if url==REC_FEED:return httpx.Response(200,text=f"<jobs><job><reference>offer-synthetic:2886556</reference><company_id>131599</company_id><title>Full-Stack Software Engineer</title><remote>true</remote><hybrid>false</hybrid><url>{REC_URL}</url><posted>2026-12-22T07:00:00+00:00</posted></job></jobs>")
        if url in {REC_URL,REC_APPLY}:return httpx.Response(200,text=rec_page(day="2026-12-21",extra=REC_FORM if url==REC_APPLY else ""),headers={"content-type":"text/html"})
        if url==PERSONIO_FEED:return httpx.Response(200,text="<workzag-jobs><position><id>1234567</id><name>Senior Software Engineer</name></position></workzag-jobs>")
        if url==PERSONIO_URL:return personio_page(age=1,country="US")
        if url==PERSONIO_APPLY:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        if url==BREEZY_FEED:return httpx.Response(200,json=[{"id":BREEZY_POST,"friendly_id":BREEZY_POST+"-software-engineer","name":"Senior Software Engineer","locations":[{"is_remote":True}]}])
        if url==BREEZY_URL:
            detail={**BREEZY_DETAIL,"hiringOrganization":{"name":"Breezy Fixture"},"jobLocation":{"address":{"addressCountry":"US"}},"applicantLocationRequirements":{"@type":"Country","name":"United States"}}
            if scenario=="throttle_and_undated":detail.pop("datePosted")
            return breezy_page(detail,link=BREEZY_APPLY)
        if url==BREEZY_APPLY:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        if url in {WK_WIDGET,WK_DETAIL,WK_URL,WK_URL+"/apply"}:return fixture.handler(req)
        raise AssertionError("unexpected employer request")
    def client(**kwargs):return httpx.Client(transport=httpx.MockTransport(respond),**kwargs)
    result=evidence.run_evidence(SCOPES,now=NOW,client_factory=client)
    rows={row["provider"]:row for row in result["boards"]}
    assert result["production_writes"] is False and result["confirmed_deliveries"]==0
    assert result["request_cap"]==22
    assert result["verified_candidates"]==(7 if scenario=="all_open" else 5), rows
    assert result["external_requests"]==len(calls)==(22 if scenario=="all_open" else 19)
    assert all("link" in row for row in rows.values() if row["verified"])
    assert all("link" not in row for row in rows.values() if not row["verified"])
    if scenario=="throttle_and_undated":assert GEM_API not in calls and BREEZY_APPLY not in calls


@pytest.mark.parametrize("scopes",[["personio|attacker.example|US"],["gem|gem-fixture|PL"],["workable|unapproved|US"],
    ["pinpoint|a|US","pinpoint|b|US"],[],["recruitee|abc@evil.com|US"]])
def test_invalid_scope_has_no_http(scopes):
    with pytest.raises(ValueError):evidence.run_evidence(scopes,client_factory=lambda **_:pytest.fail("HTTP must not be created"))


def test_remote_environment_is_refused_before_any_client(monkeypatch):
    monkeypatch.setenv("TURSO_DATABASE_URL","libsql://fixture.invalid")
    with pytest.raises(ValueError,match="remote database"):evidence.run_evidence(SCOPES,client_factory=lambda **_:pytest.fail("HTTP must not be created"))


def test_existing_workflow_mode_exclusive_and_no_secrets():
    text=Path(".github/workflows/review-source-search.yml").read_text()
    assert 'optional_publication_scopes:' in text and "default: \"\"" in text
    step=text.split("- name: Check exact optional employer publication",1)[1].split("- name: Search public sources",1)[0]
    assert "secrets." not in step and "python -m validation.optional_publication_evidence" in step
    assert 'Choose only one isolated validation mode.' in step
    assert text.count("inputs.optional_publication_scopes == ''")==2


def test_redirect_does_not_access_an_unapproved_host(monkeypatch):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    calls=[]
    def respond(req):
        calls.append(str(req.url))
        if str(req.url)==GEM_FEED:return httpx.Response(200,json=[GEM_PAYLOAD])
        if str(req.url)==GEM_API:return httpx.Response(302,headers={"Location":"https://unapproved.example/form"})
        pytest.fail("unexpected request")
    result=evidence.run_evidence(["gem|gem-fixture|US"],now=NOW,
        client_factory=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(respond),**kwargs))
    assert calls==[GEM_FEED,GEM_API]
    assert result["verified_candidates"]==0 and result["external_requests"]==2


def test_mixed_workflow_inputs_rejected_before_any_probe():
    import os
    import subprocess
    from textwrap import dedent
    text=Path(".github/workflows/review-source-search.yml").read_text()
    step=text.split("- name: Check exact optional employer publication",1)[1].split("- name: Search public sources",1)[0]
    script=dedent(step.split("run: |",1)[1])
    result=subprocess.run(["bash","-e","-c",script],env={**os.environ,"SCOPES":"gem|gem-fixture|US",
        "HEADCOUNT_CHECK":"true","FORM_CHECK":"false","EUROPE_REHEARSAL":"","KNOWN_BOARD_REVIEW":"false","BOARD_URLS":""},capture_output=True,check=False)
    assert result.returncode==2
    assert b"Choose only one isolated validation mode" in result.stderr


def test_optional_summary_only_exposes_proven_public_links(tmp_path,monkeypatch,capsys):
    import json
    import runpy
    import sys
    text=Path(".github/workflows/review-source-search.yml").read_text()
    step=text.split("- name: Check exact optional employer publication",1)[1].split("- name: Search public sources",1)[0]
    script=step.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY"\n',1)[1].split("\n          PY",1)[0]
    summary=tmp_path/"summary.py"
    summary.write_text("\n".join(line[10:] for line in script.splitlines()))
    report=tmp_path/"report.json"
    report.write_text(json.dumps({"verified_candidates":1,"external_requests":4,"request_cap":6,
        "matching_hints":5,"attempted_candidates":2,"unattempted_hints":3,"definitely_ineligible":0,"evidence_held":1,"boards":[
        {"provider":"gem","board":"fixture","country":"US","status":"employer_publication_verified","requests":3,"matching_hints":1,"verified":True,
         "title":"<unsafe> [label](https://not-a-job.example)","link":"https://jobs.gem.com/fixture/post_001",
         "attempted_candidates":1,"unattempted_hints":0,"definitely_ineligible":0,"evidence_held":0},
        {"provider":"breezy","board":"fixture","country":"US","status":"held","requests":1,
         "matching_hints":4,"verified":False,"link":"https://unproven.example/never",
         "title":"PRIVATE-UNPROVEN-TITLE","provider_posting_id":"PRIVATE-UNPROVEN-ID",
         "first_failure":"publication_time_unproven","attempted_candidates":1,"unattempted_hints":3,
         "definitely_ineligible":0,"evidence_held":1}]}))
    monkeypatch.setattr(sys,"argv",["summary",str(report)])
    runpy.run_path(str(summary))
    out=capsys.readouterr().out
    assert "<code>&lt;unsafe&gt;" in out and "https://jobs.gem.com/fixture/post_001" in out
    assert "unproven.example" not in out and "PRIVATE-UNPROVEN" not in out
    assert "exact candidates attempted: 2; not attempted: 3" in out
    assert "Attempt outcomes: 1 verified; 0 definitely ineligible; 1 held for evidence." in out
    assert "First gate: publication_time_unproven" in out


@pytest.mark.parametrize("separator", [";", "\n"])
def test_dispatch_scope_separator_preserves_exact_request_plan(tmp_path, separator):
    import os
    import subprocess
    from textwrap import dedent

    scopes = ["pinpoint|grasshopper|US", "breezy|climavision|US", "gem|fabrichealth|US",
              "teamtailor|bunnynet|PL", "personio|polarise.jobs.personio.de|DE",
              "recruitee|skycellag|PL", "workable|flosum|US"]
    text = Path(".github/workflows/review-source-search.yml").read_text()
    step = text.split("- name: Check exact optional employer publication", 1)[1].split("- name: Search public sources", 1)[0]
    script = dedent(step.split("run: |", 1)[1]).split('python - "$report"', 1)[0]
    fake = tmp_path / "python"
    fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$CAPTURE"\n')
    fake.chmod(0o755)
    capture = tmp_path / "args"
    result = subprocess.run(["bash", "-e", "-c", script], env={**os.environ, "SCOPES":separator.join(scopes),
        "HEADCOUNT_CHECK":"false", "FORM_CHECK":"false", "EUROPE_REHEARSAL":"", "KNOWN_BOARD_REVIEW":"false",
        "BOARD_URLS":"", "CAPTURE":str(capture), "PATH":f"{tmp_path}:{os.environ['PATH']}"}, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    args = capture.read_text().splitlines()
    assert args == ["-m", "validation.optional_publication_evidence", *[value for scope in scopes for value in ("--scope", scope)]]
    plan = evidence.parse_scopes(args[3::2])
    assert len(plan) == 7 and sum(scope.cap for scope in plan) == 22


def test_public_board_cookie_does_not_starve_exact_pinpoint_proof(monkeypatch):
    monkeypatch.setattr(evidence, "load_us_brief", lambda: US_BRIEF)
    calls = []

    def respond(req):
        calls.append(str(req.url))
        assert "cookie" not in req.headers and "authorization" not in req.headers
        if str(req.url) == PIN_FEED:
            return httpx.Response(200, headers={"Set-Cookie": "anonymous_session=fixture; Path=/; Secure"},
                json={"data":[{"path":f"/en/postings/{PIN_POST}", "url":PIN_URL, "title":PIN_DETAIL["title"],
                "job":{"id":"123"}, "workplace_type":"remote"}]})
        if str(req.url) == PIN_URL:
            response = pin_page({**PIN_DETAIL, "hiringOrganization":{"name":"Fixture"}}, link=PIN_APPLY)
            response.headers["Set-Cookie"] = "another_anonymous_session=fixture; Path=/; Secure"
            return response
        if str(req.url) == PIN_APPLY:
            return httpx.Response(200, text=PIN_FORM, headers={"content-type":"text/html"})
        pytest.fail("unexpected request")

    result = evidence.run_evidence([f"pinpoint|{PIN_BOARD}|US"], now=NOW,
        client_factory=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(respond), **kwargs))
    assert calls == [PIN_FEED, PIN_URL, PIN_APPLY], result
    assert result["verified_candidates"] == 1 and result["external_requests"] == 3
    assert result["boards"][0]["http_statuses"] == [200, 200, 200]
    assert result["boards"][0]["request_holds"] == []


def test_scoped_stateless_cookie_jar_preserves_prior_session_and_explicit_headers():
    from job_scout.scoped_provider_requests import public_stateless_cookies
    with httpx.Client() as client:
        client.cookies.set("prior", "unrelated", domain="example.test", path="/")
        with public_stateless_cookies(client):
            assert not client.cookies
            with pytest.raises(RuntimeError), public_stateless_cookies(client):
                raise RuntimeError("simulated failure")
            assert not client.cookies
        assert client.cookies.get("prior", domain="example.test", path="/") == "unrelated"
    calls = []
    def denied(req):
        calls.append(req)
        pytest.fail("explicit credential must be held before transport")
    for header in ({"Cookie":"explicit=fixture"}, {"Authorization":"Bearer fixture"}):
        result = evidence.run_evidence([f"pinpoint|{PIN_BOARD}|US"], now=NOW,
            client_factory=lambda header=header, **kwargs:httpx.Client(headers=header, transport=httpx.MockTransport(denied), **kwargs))
        assert result["external_requests"] == 0 and result["verified_candidates"] == 0
        assert result["boards"][0]["request_holds"] == ["credential_header"]
        assert result["boards"][0]["http_statuses"] == []
    assert calls == []


@pytest.mark.parametrize(("scenario","reason","ineligible","held","requests"), [
    ("undated", "publication_time_unproven", 0, 1, 2),
    ("stale", "stale_publication", 1, 0, 2),
    ("hybrid", "explicit_nonremote", 1, 0, 2),
    ("wrong_country", "explicit_wrong_country", 1, 0, 2),
    ("form_404", "exact_form_not_found", 0, 1, 3),
    ("form_410", "form_closed_signal", 1, 0, 3),
    ("good", None, 0, 0, 3),
])
def test_breezy_four_hints_one_attempt_truthful_first_failure(monkeypatch, scenario, reason, ineligible, held, requests):
    from datetime import timedelta

    monkeypatch.setattr(evidence, "load_us_brief", lambda: US_BRIEF)
    calls=[]
    extra_ids=["1abc12345678","2abc12345678","3abc12345678"]

    def respond(req):
        url=str(req.url)
        calls.append(url)
        if url==BREEZY_FEED:
            return httpx.Response(200,json=[
                {"id":post,"friendly_id":post+"-software-engineer","name":"Senior Software Engineer",
                 "locations":[{"is_remote":True}]}
                for post in [BREEZY_POST,*extra_ids]
            ])
        if url==BREEZY_URL:
            detail={**BREEZY_DETAIL,"hiringOrganization":{"name":"Breezy Fixture"},
                    "jobLocation":{"address":{"addressCountry":"US"}},
                    "applicantLocationRequirements":{"@type":"Country","name":"United States"}}
            if scenario=="undated":detail.pop("datePosted")
            if scenario=="stale":detail["datePosted"]=(NOW-timedelta(hours=73)).isoformat()
            if scenario=="hybrid":detail["jobLocationType"]="HYBRID"
            if scenario=="wrong_country":detail["applicantLocationRequirements"]={"@type":"Country","name":"Poland"}
            return breezy_page(detail,link=BREEZY_APPLY)
        if url==BREEZY_APPLY:
            return httpx.Response({"form_404":404,"form_410":410}.get(scenario,200),
                                  text=FORM,headers={"content-type":"text/html"})
        pytest.fail("unattempted candidate was requested")

    result=evidence.run_evidence([f"breezy|{BREEZY_BOARD}|US"],now=NOW,
        client_factory=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(respond),**kwargs))
    row=result["boards"][0]
    assert result["request_cap"]==3 and result["external_requests"]==requests==len(calls)
    assert row["matching_hints"]==4 and row["attempted_candidates"]==1 and row["unattempted_hints"]==3
    assert row["first_failure"]==reason and row["definitely_ineligible"]==ineligible and row["evidence_held"]==held
    assert row["verified"]==(scenario=="good")
    assert result["attempted_candidates"]==result["verified_candidates"]+result["definitely_ineligible"]+result["evidence_held"]
    assert all(post not in str(result) for post in extra_ids)
    if not row["verified"]:assert "link" not in row and "title" not in row


@pytest.mark.parametrize(("age","reason","held","ineligible"), [
    (73,"stale_publication",0,1), (1,None,0,0),
])
def test_personio_first_failure_preserves_exact_proof(monkeypatch, age, reason, held, ineligible):
    monkeypatch.setattr(evidence, "load_us_brief", lambda: US_BRIEF)
    calls=[]

    def response(req):
        url=str(req.url)
        calls.append(url)
        if url==PERSONIO_FEED:
            return httpx.Response(200,text="<workzag-jobs><position><id>1234567</id><name>Senior Software Engineer</name></position></workzag-jobs>")
        if url==PERSONIO_URL:return personio_page(age=age,country="US")
        if url==PERSONIO_APPLY:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        pytest.fail("unexpected request")

    result=evidence.run_evidence([f"personio|{PERSONIO_BOARD}|US"],now=NOW,
        client_factory=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(response),**kwargs))
    row=result["boards"][0]
    assert row["first_failure"]==reason and row["evidence_held"]==held and row["definitely_ineligible"]==ineligible
    assert row["attempted_candidates"]==1 and row["unattempted_hints"]==0
    assert len(calls)==(2 if age==73 else 3)
