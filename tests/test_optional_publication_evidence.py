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

from job_scout import private_link_report as crypto
from validation import optional_publication_evidence as evidence

SCOPES=[f"pinpoint|{PIN_BOARD}|US","gem|gem-fixture|US",f"teamtailor|{TT_BOARD}|US",
        f"recruitee|{REC_BOARD}|PL",f"personio|{PERSONIO_BOARD}|US",f"breezy|{BREEZY_BOARD}|US","workable|flosum|US"]
TT_FEED=f"https://{TT_BOARD}.teamtailor.com/jobs.rss"
PERSONIO_FEED=f"https://{PERSONIO_BOARD}/xml?language=en"
BREEZY_FEED=f"https://{BREEZY_BOARD}.breezy.hr/json"


def private_context(tmp_path):
    return {"GITHUB_ACTIONS":"true", "GITHUB_RUN_ID":"123456", "GITHUB_RUN_ATTEMPT":"1",
        "GITHUB_EVENT_NAME":"workflow_dispatch", "GITHUB_REF":"refs/heads/main",
        "GITHUB_REPOSITORY":"NicoCipher/JobSift", "GITHUB_REPOSITORY_ID":"1356268330",
        "GITHUB_REPOSITORY_OWNER":"NicoCipher", "GITHUB_WORKFLOW":"Review source search",
        "GITHUB_WORKFLOW_REF":"NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main",
        "GITHUB_SHA":"a"*40, "GITHUB_WORKFLOW_SHA":"a"*40, "GITHUB_ACTOR_ID":"155632225",
        "GITHUB_ACTOR":"NicoCipher", "GITHUB_TRIGGERING_ACTOR":"NicoCipher", "RUNNER_TEMP":str(tmp_path)}


@pytest.mark.parametrize("private",[False,True])
@pytest.mark.parametrize("scenario",["all_open","throttle_and_undated","closed_banner"])
def test_exact_all_seven_official_provider_probes_no_staged_records(monkeypatch,scenario,private,tmp_path):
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
    def with_banner(req):
        response = respond(req)
        if scenario == "closed_banner" and str(req.url) in {
            PIN_APPLY, GEM_URL, TT_APPLY, REC_APPLY, PERSONIO_APPLY, BREEZY_APPLY, WK_URL+"/apply",
        }:
            return httpx.Response(200, text=response.text + "<p>This position has been <b>filled</b>.</p>",
                                  headers={"content-type":"text/html"})
        return response

    def client(**kwargs):return httpx.Client(transport=httpx.MockTransport(with_banner),**kwargs)
    private_args={}
    if private:
        key=crypto.generate_recipient_key()
        path=tmp_path/"jobsift-optional-private-link-report.enc"
        private_args={"private_recipient":crypto.recipient_public_key(key),"private_output":str(path),
                      "private_env":private_context(tmp_path)}
    result=evidence.run_evidence(SCOPES,now=NOW,client_factory=client,**private_args)
    rows={row["provider"]:row for row in result["boards"]}
    assert result["production_writes"] is False and result["confirmed_deliveries"]==0
    assert result["request_cap"]==22
    assert result["verified_candidates"]=={"all_open":7,"throttle_and_undated":5,"closed_banner":0}[scenario], rows
    assert result["external_requests"]==len(calls)==(19 if scenario=="throttle_and_undated" else 22)
    if private:
        assert all("link" not in row and "title" not in row for row in rows.values())
        if result["verified_candidates"]:
            assert result["private_report_status"]=="sealed"
            encrypted=path.read_bytes()
            assert GEM_URL.encode() not in encrypted and TT_APPLY.encode() not in encrypted
            opened=crypto.open_private_link_report(key,encrypted,run_id=123456,attempt=1)
            verified=[row for row in opened if row.disposition=="employer_verified"]
            review=[row for row in opened if row.disposition=="review"]
            assert len(verified)==result["verified_candidates"]==result["private_report_verified_rows"]
            assert len(review)==result["private_report_review_rows"]==(1 if scenario=="throttle_and_undated" else 0)
            assert all(row.application_form_visible for row in verified)
            assert all(row.provider=="breezy" and row.url==BREEZY_URL and not row.application_form_visible for row in review)
        else:
            assert result["private_report_status"]=="no_verified_rows" and not path.exists()
    else:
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


def test_optional_summary_omits_all_candidate_details(tmp_path,monkeypatch,capsys):
    import json
    import runpy
    import sys
    text=Path(".github/workflows/review-source-search.yml").read_text()
    step=text.split("- name: Check exact optional employer publication",1)[1].split("- name: Search public sources",1)[0]
    script=step.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY" 2>/dev/null || { rc=$?; echo "Isolated summary incomplete." >&2; exit "$rc"; }\n',1)[1].split("\n          PY",1)[0]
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
    assert "unsafe" not in out and "https://jobs.gem.com/fixture/post_001" not in out
    assert "fixture" not in out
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


@pytest.mark.parametrize(("scenario","four","attempts","verified","definite","held","gets"), [
    ("open",True,4,4,0,0,9),
    ("mixed",True,4,1,1,2,7),
    ("throttle",True,2,1,0,1,4),
    ("form_throttle",True,2,1,0,1,5),
    ("retry_after_success_shape",True,2,1,0,1,5),
    ("board_throttle",True,0,0,0,0,1),
    ("open",False,1,1,0,0,3),
])
def test_exact_kreative_multiple_sample_within_hard_cap(monkeypatch, scenario, four, attempts, verified, definite, held, gets):
    import json
    from datetime import timedelta

    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    board="kreative-technologies-llc"
    origin=f"https://{board}.breezy.hr"
    posts=[f"{n:012x}" for n in range(1,6)]
    duplicate="000000000099"
    urls={post:f"{origin}/p/{post}-software-engineer" for post in posts}
    calls=[]

    def response(req):
        url=str(req.url)
        assert req.method=="GET" and "cookie" not in req.headers and "authorization" not in req.headers
        assert url not in calls
        calls.append(url)
        if url==origin+"/json":
            if scenario=="board_throttle":
                return httpx.Response(429,headers={"Retry-After":"60"})
            # Two identical provider IDs are ambiguous; the real board parser
            # removes both. Five unique matching hints remain.
            return httpx.Response(200,json=[
                {"id":post,"friendly_id":post+"-software-engineer","name":"Senior Software Engineer",
                 "locations":[{"is_remote":True}]} for post in [*posts,duplicate,duplicate]
            ])
        for n,post in enumerate(posts):
            if url==urls[post]:
                if scenario=="throttle" and n==1:
                    return httpx.Response(429,headers={"Retry-After":"60"})
                detail={**BREEZY_DETAIL,"identifier":{"value":post},
                        "hiringOrganization":{"name":"Fixture Employer"},
                        "description":f"<p>Develop distinct software module {n}. All team sessions are virtual.</p>"}
                if scenario=="mixed" and n==0:detail["datePosted"]=(NOW-timedelta(hours=73)).isoformat()
                if scenario=="mixed" and n==1:detail.pop("datePosted")
                if scenario=="mixed" and n in {0,1,3}:detail["description"]+="PRIVATE-HELD-CONTENT"
                return breezy_page(detail,link=url+"/apply")
            if url==urls[post]+"/apply":
                if scenario=="form_throttle" and n==1:
                    return httpx.Response(429,headers={"Retry-After":"60"})
                if scenario=="retry_after_success_shape" and n==1:
                    return httpx.Response(200,text=FORM,headers={"Retry-After":"60","Content-Type":"text/html"})
                return httpx.Response(404 if scenario=="mixed" and n==3 else 200,text=FORM,
                                      headers={"content-type":"text/html"})
        pytest.fail("unexpected or duplicate exact coordinate request")

    result=evidence.run_evidence([evidence.KREATIVE_SCOPE],kreative_four=four,now=NOW,
        client_factory=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(response),**kwargs))
    row=result["boards"][0]
    assert result["request_cap"]==(9 if four else 3) and result["external_requests"]==gets==len(calls)
    assert result["attempted_candidates"]==attempts==verified+definite+held
    assert result["matching_hints"]==(0 if scenario=="board_throttle" else 5)
    assert result["unattempted_hints"]==result["matching_hints"]-attempts
    assert result["verified_candidates"]==verified and result["definitely_ineligible"]==definite and result["evidence_held"]==held
    assert result["production_writes"] is False and result["confirmed_deliveries"]==0
    assert len(calls)==len(set(calls))
    if four:
        assert row["minimum_new_attempts_vs_run_13"]==max(0,attempts-1)
        assert len(row["verified_links"])==verified
        assert sum(row["first_failure_counts"].values())==definite+held
        encoded=json.dumps(result)
        assert "PRIVATE-HELD-CONTENT" not in encoded and duplicate not in encoded
        proven={item["link"] for item in row["verified_links"]}
        assert all(url not in encoded for url in urls.values() if url+"/apply" not in proven)
        if scenario=="mixed":
            assert row["first_failure_counts"]=={"stale_publication":1,"publication_time_unproven":1,"exact_form_not_found":1}
    else:
        assert "verified_links" not in row and row["verified"]


@pytest.mark.parametrize("scopes", [
    [], ["breezy|other-board|US"], ["breezy|kreative-technologies-llc|PL"],
    ["breezy|kreative-technologies-llc|US","gem|gem-fixture|US"],
])
def test_kreative_four_refuses_other_or_combined_scope_before_http(scopes):
    with pytest.raises(ValueError,match="exact Kreative"):
        evidence.run_evidence(scopes,kreative_four=True,client_factory=lambda **_:pytest.fail("HTTP must not be created"))


@pytest.mark.parametrize(("scope","index","headcount","expected"), [
    ("breezy|kreative-technologies-llc|US","false","false",0),
    ("","false","false",2),
    ("breezy|other-board|US","false","false",2),
    ("breezy|kreative-technologies-llc|US;gem|gem-fixture|US","false","false",2),
    ("breezy|kreative-technologies-llc|US","true","false",2),
    ("breezy|kreative-technologies-llc|US","false","true",2),
])
def test_workflow_explicit_kreative_mode_has_no_fallback(tmp_path,scope,index,headcount,expected):
    import os
    import subprocess
    from textwrap import dedent

    text=Path(".github/workflows/review-source-search.yml").read_text()
    assert "optional_publication_kreative_four:" in text
    assert text.count("inputs.optional_publication_kreative_four != true")==3
    step=text.split("- name: Check exact optional employer publication",1)[1].split("- name: Search public sources",1)[0]
    assert "secrets." not in step
    script=dedent(step.split("run: |",1)[1]).split('python - "$report"',1)[0]
    fake=tmp_path/"python"
    fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$CAPTURE"\n')
    fake.chmod(0o755)
    capture=tmp_path/"args"
    result=subprocess.run(["bash","-e","-c",script],env={**os.environ,"SCOPES":scope,
        "KREATIVE_FOUR":"true","INDEX_CHECK":index,"HEADCOUNT_CHECK":headcount,"FORM_CHECK":"false",
        "EUROPE_REHEARSAL":"","KNOWN_BOARD_REVIEW":"false","BOARD_URLS":"","CAPTURE":str(capture),
        "PATH":f"{tmp_path}:{os.environ['PATH']}"},capture_output=True,check=False)
    assert result.returncode==expected
    if expected==0:
        assert capture.read_text().splitlines()==["-m","validation.optional_publication_evidence",
                                               "--scope",evidence.KREATIVE_SCOPE,"--kreative-four"]
    else:
        assert not capture.exists()


def test_kreative_summary_only_aggregate_verified_counts(tmp_path,monkeypatch,capsys):
    import json
    import runpy
    import sys

    text=Path(".github/workflows/review-source-search.yml").read_text()
    step=text.split("- name: Check exact optional employer publication",1)[1].split("- name: Search public sources",1)[0]
    script=step.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY" 2>/dev/null || { rc=$?; echo "Isolated summary incomplete." >&2; exit "$rc"; }\n',1)[1].split("\n          PY",1)[0]
    summary=tmp_path/"summary.py"
    summary.write_text("\n".join(line[10:] for line in script.splitlines()))
    report=tmp_path/"report.json"
    report.write_text(json.dumps({"verified_candidates":2,"external_requests":8,"request_cap":9,
        "matching_hints":5,"attempted_candidates":4,"unattempted_hints":1,"definitely_ineligible":1,"evidence_held":1,
        "boards":[{"provider":"breezy","board":"kreative-technologies-llc","country":"US",
          "status":"bounded_sample_complete","requests":8,"matching_hints":5,"verified":True,
          "attempted_candidates":4,"unattempted_hints":1,"definitely_ineligible":1,"evidence_held":1,
          "verified_links":[{"title":"First verified role","link":"https://kreative-technologies-llc.breezy.hr/p/000000000001-role/apply"},
                            {"title":"Second verified role","link":"https://kreative-technologies-llc.breezy.hr/p/000000000002-role/apply"}],
          "first_failure_counts":{"stale_publication":1,"publication_time_unproven":1},
          "minimum_new_attempts_vs_run_13":3,"link":"https://unproven.invalid/hold","title":"PRIVATE-HELD-TITLE"}]}))
    monkeypatch.setattr(sys,"argv",["summary",str(report)])
    runpy.run_path(str(summary))
    out=capsys.readouterr().out
    assert "2 verified; 1 definitely ineligible; 1 held for evidence" in out
    assert "Minimum newly attempted vs run #13 (exact IDs from prior run were not retained): 3" in out
    assert "First verified role" not in out and "Second verified role" not in out
    assert "kreative-technologies-llc" not in out
    assert "publication_time_unproven (1)" in out and "stale_publication (1)" in out
    assert "unproven.invalid" not in out and "PRIVATE-HELD" not in out


def test_optional_private_mode_invalid_recipient_and_path_hold_before_http(tmp_path):
    key=crypto.generate_recipient_key()
    output=tmp_path / "jobsift-optional-private-link-report.enc"
    for recipient,path,env in (("A"*43,output,private_context(tmp_path)),
           (crypto.recipient_public_key(key),tmp_path/"other.enc",private_context(tmp_path)),
           (crypto.recipient_public_key(key),output,private_context(tmp_path)|{"GITHUB_ACTOR_ID":"1"})):
        with pytest.raises(ValueError):
            evidence.run_evidence(["gem|gem-fixture|US"],private_recipient=recipient,private_output=str(path),
                private_env=env,client_factory=lambda **_:pytest.fail("HTTP must not be created"))
    assert not output.exists()


def test_private_parseable_rate_limit_never_exports_candidate(tmp_path,monkeypatch):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    calls=[]
    def respond(req):
        url=str(req.url);calls.append(url)
        if url==GEM_FEED:return httpx.Response(200,json=[GEM_PAYLOAD])
        if url==GEM_API:return httpx.Response(200,json=GEM_PAYLOAD)
        if url==GEM_URL:return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html","Retry-After":"60"})
        pytest.fail("unexpected request")
    key=crypto.generate_recipient_key()
    path=tmp_path/"jobsift-optional-private-link-report.enc"
    result=evidence.run_evidence(["gem|gem-fixture|US"],now=NOW,
       client_factory=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(respond),**kwargs),
       private_recipient=crypto.recipient_public_key(key),private_output=str(path),private_env=private_context(tmp_path))
    assert calls==[GEM_FEED,GEM_API,GEM_URL]
    assert result["verified_candidates"]==0 and result["private_report_status"]=="no_verified_rows" and not path.exists()


@pytest.mark.parametrize("first_outcome",["missing_date","stale","throttle","nonremote","foreign","expired","date_only","title_mismatch"])
def test_private_review_retains_exact_board_hints_without_extra_requests(tmp_path,monkeypatch,first_outcome):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    other="fabc12345678"
    other_url=f"https://{BREEZY_BOARD}.breezy.hr/p/{other}-software-engineer"
    calls=[]
    def respond(req):
        url=str(req.url);calls.append(url)
        if url==BREEZY_FEED:
            return httpx.Response(200,json=[{"id":post,"friendly_id":post+"-software-engineer","name":"Senior Software Engineer","locations":[{"is_remote":True}]} for post in (BREEZY_POST,other)])
        if url==BREEZY_URL:
            if first_outcome=="throttle":
                return httpx.Response(429,headers={"Retry-After":"60"})
            detail={**BREEZY_DETAIL,"hiringOrganization":{"name":"Breezy Fixture"},"jobLocation":{"address":{"addressCountry":"US"}},"applicantLocationRequirements":{"@type":"Country","name":"United States"}}
            if first_outcome=="stale": detail["datePosted"]="2025-01-01T00:00:00+00:00"
            else: detail.pop("datePosted")
            if first_outcome=="nonremote": detail["jobLocationType"]="ONSITE"
            if first_outcome=="foreign": detail["applicantLocationRequirements"]={"@type":"Country","name":"Germany"}
            if first_outcome=="expired": detail["validThrough"]="2025-01-01T00:00:00+00:00"
            if first_outcome=="date_only": detail["datePosted"]="2025-01-01"
            if first_outcome=="title_mismatch": detail["title"]="Senior Backend Engineer"
            return breezy_page(detail,link=BREEZY_APPLY)
        pytest.fail("No extra verification request")
    key=crypto.generate_recipient_key()
    path=tmp_path/"jobsift-optional-private-link-report.enc"
    result=evidence.run_evidence([f"breezy|{BREEZY_BOARD}|US"],now=NOW,
        client_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(respond),**kw),
        private_recipient=crypto.recipient_public_key(key),private_output=str(path),private_env=private_context(tmp_path))
    assert calls==[BREEZY_FEED,BREEZY_URL]
    assert result["verified_candidates"]==0 and result["private_report_verified_rows"]==0
    if first_outcome!="missing_date":
        assert result["private_report_review_rows"]==0 and not path.exists()
    else:
        rows=crypto.open_private_link_report(key,path.read_bytes(),run_id=123456,attempt=1)
        # The second Breezy list hint has not proved regional geography.
        assert {row.url for row in rows}=={BREEZY_URL}
        assert result["private_report_review_rows"]==1
        assert all(row.disposition=="review" and not row.application_form_visible for row in rows)
        assert str(other_url) not in str(result)


def test_failed_outer_verified_match_never_becomes_review(tmp_path,monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    # Native Gem verifies; the independent outer matcher refuses it. Never
    # reinterpret this definitive failure as a missing-proof Review row.
    monkeypatch.setattr(evidence,"match_job",lambda *args:SimpleNamespace(decision=None))
    calls=[]
    def respond(req):
        url=str(req.url);calls.append(url)
        if url==GEM_FEED:return httpx.Response(200,json=[GEM_PAYLOAD])
        if url==GEM_API:return httpx.Response(200,json=GEM_PAYLOAD)
        if url==GEM_URL:return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html"})
        pytest.fail("unexpected employer request")
    key=crypto.generate_recipient_key();path=tmp_path/"jobsift-optional-private-link-report.enc"
    result=evidence.run_evidence(["gem|gem-fixture|US"],now=NOW,
        client_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(respond),**kw),
        private_recipient=crypto.recipient_public_key(key),private_output=str(path),private_env=private_context(tmp_path))
    assert calls==[GEM_FEED,GEM_API,GEM_URL]
    assert result["verified_candidates"]==result["private_report_review_rows"]==0
    assert not path.exists()


def test_gem_positive_list_hint_preserved_without_extra_request(tmp_path,monkeypatch):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    other={**GEM_PAYLOAD,"id":"post_002","internal_job_id":"job_002","requisition_id":"R002","absolute_url":"https://jobs.gem.com/gem-fixture/post_002"}
    foreign={**other,"id":"post_003","internal_job_id":"job_003","requisition_id":"R003","absolute_url":"https://jobs.gem.com/gem-fixture/post_003","location":{"name":"Germany - Remote"}}
    calls=[]
    def respond(req):
        url=str(req.url);calls.append(url)
        if url==GEM_FEED:return httpx.Response(200,json=[GEM_PAYLOAD,other,foreign])
        if url==GEM_API:return httpx.Response(200,json=GEM_PAYLOAD)
        if url==GEM_URL:return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html"})
        pytest.fail("No extra candidate request")
    key=crypto.generate_recipient_key();path=tmp_path/"jobsift-optional-private-link-report.enc"
    result=evidence.run_evidence(["gem|gem-fixture|US"],now=NOW,
        client_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(respond),**kw),
        private_recipient=crypto.recipient_public_key(key),private_output=str(path),private_env=private_context(tmp_path))
    assert calls==[GEM_FEED,GEM_API,GEM_URL]
    assert result["verified_candidates"]==result["private_report_verified_rows"]==result["private_report_review_rows"]==1
    rows=crypto.open_private_link_report(key,path.read_bytes(),run_id=123456,attempt=1)
    assert {(row.url,row.disposition,row.application_form_visible) for row in rows}=={
        (GEM_URL,"employer_verified",True),(other["absolute_url"],"review",False)}
