"""The isolated index evidence mode exercises public exact-job verification without production state."""
from datetime import timedelta

import httpx
import pytest
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_optional_publication_evidence import (
    ANCHOR,
    BREEZY_APPLY,
    BREEZY_DETAIL,
    BREEZY_POST,
    BREEZY_URL,
    FORM,
    GEM_API,
    GEM_FORM,
    GEM_PAYLOAD,
    GEM_URL,
    PERSONIO_APPLY,
    PERSONIO_URL,
    PIN_APPLY,
    PIN_DETAIL,
    PIN_FORM,
    PIN_POST,
    PIN_URL,
    REC_APPLY,
    REC_FORM,
    REC_URL,
    TT_APPLY,
    TT_DETAIL,
    TT_FORM,
    TT_URL,
    WK_DETAIL,
    WK_URL,
    WK_WIDGET,
    Fixture,
    breezy_page,
    personio_page,
    pin_page,
    rec_page,
    tt_page,
)
from test_personio_private_review import record as personio_record
from test_teamtailor_private_review import POST as TT_POST

from validation import indexed_optional_evidence as evidence


@pytest.mark.parametrize("scenario", ["all", "pinpoint_throttle", "monthly_floor", "bounded", "index_partial", "targeted", "targeted_partial"])
def test_actual_index_discovery_optional_exact_verification(monkeypatch,scenario):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    monkeypatch.setattr("job_scout.headcountlabs.time.sleep",lambda _duration:None)
    records=[]
    for provider,url,post,apply,title in [
        ("breezy",BREEZY_URL,BREEZY_POST,BREEZY_APPLY,"Senior Software Engineer"),
        ("gem",GEM_URL,"post_001",GEM_URL,"Senior Software Engineer"),
        ("pinpoint",PIN_URL,PIN_POST,PIN_APPLY,"Senior Software Engineer"),
        ("teamtailor",TT_URL,TT_POST,TT_APPLY,"Senior Software Engineer"),
        ("recruitee",REC_URL,"2886556",REC_APPLY,"Full-Stack Software Engineer"),
        ("workable",WK_URL,"WORKABLE001",WK_URL+"/apply","Senior Software Engineer")]:
        row=_hcl_record("indexed-"+provider,url,provider,country="US",source_posting_id=post,title=title)
        row["postings"][0]["application_url"]["value"]=apply
        records.append(row)
    records.append(personio_record(country="US"))
    # Unrecognized URL and a core ATS are counted as leads, never optional employer requests.
    records.append(_hcl_record("foreign","https://unapproved.example/listing","pinpoint",source_posting_id=PIN_POST))
    records.append(_hcl_record("native","https://job-boards.greenhouse.io/acme/jobs/5248485007","greenhouse"))
    eu_url=TT_URL.replace("teamtailor-fixture.teamtailor.com","teamtailor-eu-fixture.teamtailor.com")
    eu_apply=eu_url+"/applications/new"
    eu_record=_hcl_record("indexed-eu",eu_url,"teamtailor",country="PL",source_posting_id=TT_POST)
    eu_record["postings"][0]["application_url"]["value"]=eu_apply
    eu_records=[eu_record]
    if scenario=="bounded":
        for i in range(60):
            records.append(_hcl_record(f"extra-us-{i}",f"https://job-boards.greenhouse.io/acme/jobs/{7000000+i}","greenhouse"))
            eu_records.append(_hcl_record(f"extra-eu-{i}",f"https://job-boards.greenhouse.io/acme/jobs/{8000000+i}","greenhouse",country="PL"))
    calls=[];hcl_calls=[];fixture=Fixture()
    def hcl_handler(req):
        hcl_calls.append(str(req.url));assert req.method=="GET"
        if req.url.path=="/v1/usage/analytics":
            headers={"X-Data-Records-Limit":"100000","X-Data-Records-Remaining":"10000"} if scenario=="monthly_floor" else {}
            return httpx.Response(200,json={"data":[]},headers=headers)
        country=req.url.params["country"]
        assert country in {"US","DE,GB,PL"}
        selected=records if country=="US" else eu_records
        if scenario in {"targeted","targeted_partial"}:
            assert req.url.path=="/v1/jobs" and req.url.params["title"]=="software engineer"
            assert "title_advanced" not in req.url.params
            provider=req.url.params["source"]
            selected=[record for record in selected if any(p["source"]==provider for p in record["postings"])]
            if scenario=="targeted_partial" and country!="US":return httpx.Response(429,headers={"Retry-After":"60"},json={})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":len(selected)})
        if scenario=="index_partial" and country!="US":return httpx.Response(429,headers={"Retry-After":"60"},json={})
        assert req.url.path=="/v1/jobs"
        limit=int(req.url.params["limit"])
        page=selected[:limit]
        return httpx.Response(200,json={"data":page,"next_cursor":"next" if len(selected)>limit else None},headers={"X-Data-Records-Charged":str(len(page))})
    def respond(req):
        url=str(req.url);calls.append(url);assert req.method=="GET"
        assert "authorization" not in req.headers and "cookie" not in req.headers
        if url==PIN_URL:
            if scenario=="pinpoint_throttle":return httpx.Response(429,headers={"Retry-After":"60"})
            res=pin_page({**PIN_DETAIL,"hiringOrganization":{"name":"Pinpoint Fixture"}},link=PIN_APPLY)
            res.headers["Set-Cookie"]="public=fixture; Path=/; Secure"
            return res
        if url==PIN_APPLY:return httpx.Response(200,text=PIN_FORM,headers={"content-type":"text/html"})
        if url==GEM_API:return httpx.Response(200,json=GEM_PAYLOAD)
        if url==GEM_URL:return httpx.Response(200,text=GEM_FORM,headers={"content-type":"text/html"})
        if url==TT_URL:return tt_page({**TT_DETAIL,"identifier":{**TT_DETAIL["identifier"],"name":"Teamtailor Fixture"},"hiringOrganization":{"name":"Teamtailor Fixture"}},extra=ANCHOR)
        if url==TT_APPLY:return httpx.Response(200,text=TT_FORM,headers={"content-type":"text/html"})
        if url==eu_url:return tt_page({**TT_DETAIL,"applicantLocationRequirements":{"@type":"Country","name":"Poland"},"jobLocation":[{"address":{"addressCountry":"PL"}}]},extra=f'<a href="{eu_apply}">Apply</a>')
        if url==eu_apply:return httpx.Response(200,text=TT_FORM,headers={"content-type":"text/html"})
        if url in {REC_URL,REC_APPLY}:return httpx.Response(200,text=rec_page(day=(NOW-timedelta(days=1)).date().isoformat(),extra=REC_FORM if url==REC_APPLY else "",detail_changes={"applicantLocationRequirements":[{"@type":"Country","name":"United States"}],"description":"<p>Build commerce software. Fully remote in United States.</p>"}),headers={"content-type":"text/html"})
        if url==PERSONIO_URL:return personio_page(age=1,country="US")
        if url==PERSONIO_APPLY:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        if url==BREEZY_URL:return breezy_page({**BREEZY_DETAIL,"hiringOrganization":{"name":"Breezy Fixture"},"jobLocation":{"address":{"addressCountry":"US"}},"applicantLocationRequirements":{"@type":"Country","name":"United States"}},link=BREEZY_APPLY)
        if url==BREEZY_APPLY:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        if url in {WK_WIDGET,WK_DETAIL,WK_URL,WK_URL+"/apply"}:return fixture.handler(req)
        pytest.fail("unexpected employer request")
    with httpx.Client(transport=httpx.MockTransport(hcl_handler)) as hcl:
        result=evidence.run_indexed_evidence(api_key="jc_live_test",now=NOW,hcl_client=hcl,
            ats_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(respond),**kw),
            targeted=scenario in {"targeted","targeted_partial"})
    assert result["production_writes"] is False and result["confirmed_deliveries"]==0
    assert result["record_cap"]==100 and result["request_cap"]==30
    assert result["external_requests"]==len(calls)<=30
    if scenario in {"monthly_floor","index_partial","targeted_partial"}:
        assert not calls and result["verified_candidates"]==0
        assert result["status"] not in {"success","bounded_complete"}
        return
    assert result["status"] in {"success","bounded_complete"},result
    if scenario=="targeted":
        assert result["api_requests_sent"]==14 and len(result["targeted_queries"])==13
        assert result["api_records_consumed"]==len(records)  # eight US non-native, one EU
        assert "greenhouse" not in result["indexed_counts"]["us"]
    else:
        assert result["api_records_consumed"]==(100 if scenario=="bounded" else len(records)+1),result
        assert result["indexed_counts"]["us"]["greenhouse"]>=1
    assert result["verified_candidates"]==(7 if scenario=="pinpoint_throttle" else 8),result
    assert len(calls)==(17 if scenario=="pinpoint_throttle" else 18)
    assert all("link" in row for row in result["providers"] if row["verified"])
    assert all("link" not in row for row in result["providers"] if not row["verified"])
    assert (PIN_APPLY in calls)==(scenario!="pinpoint_throttle")


def test_remote_config_is_held_before_api(monkeypatch):
    monkeypatch.setenv("NEON_DATABASE_URL","postgresql://fixture.invalid/never")
    with pytest.raises(ValueError,match="remote database"):
        evidence.run_indexed_evidence(api_key="jc_live_test")


def test_indexed_mode_is_exclusive_no_probe_on_conflicted_inputs():
    import os
    import subprocess
    from pathlib import Path
    from textwrap import dedent

    workflow=Path(".github/workflows/review-source-search.yml").read_text()
    assert workflow.count("inputs.headcountlabs_optional_index_check != true")==3
    step=workflow.split("- name: Check indexed optional employer evidence",1)[1]
    assert "HEADCOUNTLABS_API_KEY: ${{ secrets.HEADCOUNTLABS_API_KEY }}" in step
    assert "NEON_DATABASE_URL" not in step and "GOOGLE_SERVICE_ACCOUNT" not in step
    script=dedent(step.split("run: |",1)[1])
    for conflict in ({"HEADCOUNT_CHECK":"true"},{"FORM_CHECK":"true"},{"KNOWN_BOARD_REVIEW":"true"},{"BOARD_URLS":"unsafe"},{"SCOPES":"pinpoint|x|US"},{"EUROPE_REHEARSAL":"PL"}):
        env={**os.environ,"HEADCOUNT_CHECK":"false","FORM_CHECK":"false","KNOWN_BOARD_REVIEW":"false","BOARD_URLS":"","SCOPES":"","EUROPE_REHEARSAL":"",**conflict}
        result=subprocess.run(["bash","-e","-c",script],env=env,capture_output=True,check=False)
        assert result.returncode==2 and b"Choose only one isolated validation mode" in result.stderr


def test_indexed_summary_omits_unproven_links(tmp_path,monkeypatch,capsys):
    import json
    import runpy
    import sys
    from pathlib import Path

    workflow=Path(".github/workflows/review-source-search.yml").read_text()
    step=workflow.split("- name: Check indexed optional employer evidence",1)[1]
    script=step.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY"\n',1)[1].split("\n          PY",1)[0]
    summary=tmp_path/"summary.py"
    summary.write_text("\n".join(line[10:] for line in script.splitlines()))
    report=tmp_path/"report.json"
    report.write_text(json.dumps({"status":"success","verified_candidates":1,"api_records_consumed":5,"record_cap":100,"api_requests_sent":2,"external_requests":2,"request_cap":30,"attribution":"Headcount Labs","indexed_counts":{"us":{"pinpoint":2}},"providers":[
        {"region":"us","provider":"pinpoint","indexed":2,"exact_hints":2,"status":"employer_publication_verified","requests":2,"verified":True,"title":"<unsafe>","link":"https://public.example/valid"},
        {"region":"eu","provider":"teamtailor","indexed":1,"exact_hints":1,"status":"held","requests":0,"verified":False,"title":"private","link":"https://unproven.example/never"}]}))
    monkeypatch.setattr(sys,"argv",["summary",str(report)])
    runpy.run_path(str(summary))
    output=capsys.readouterr().out
    assert "&lt;unsafe&gt;" in output and "https://public.example/valid" in output
    assert "unproven.example" not in output and "private" not in output


def test_targeted_sample_shares_record_budget_across_all_scopes(monkeypatch):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    monkeypatch.setattr("job_scout.headcountlabs.time.sleep",lambda _duration:None)
    queries=[]
    def hcl(req):
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        assert req.url.path=="/v1/jobs" and "title_advanced" not in req.url.params
        country=req.url.params["country"];provider=req.url.params["source"]
        limit=int(req.url.params["limit"])
        queries.append((country,provider,limit))
        rows=[_hcl_record(f"{country}-{provider}-{i}","https://unapproved.example/job",provider,
                          country="US" if country=="US" else "PL",source_posting_id="invalid") for i in range(limit)]
        return httpx.Response(200,json={"data":rows,"next_cursor":"not-followed"},headers={"X-Data-Records-Charged":str(len(rows))})
    def forbid(_req):pytest.fail("no exact provider hint; no employer GET allowed")
    with httpx.Client(transport=httpx.MockTransport(hcl)) as client:
        result=evidence.run_indexed_evidence(api_key="jc_live_test",now=NOW,hcl_client=client,
            ats_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(forbid),**kw),targeted=True)
    assert result["api_records_consumed"]==100 and result["api_requests_sent"]==14
    assert len(queries)==13 and len({(country,provider) for country,provider,_ in queries})==13
    assert all(1<=limit<=15 for _,_,limit in queries) and sum(limit for _,_,limit in queries)==100
    assert result["verified_candidates"]==0 and result["external_requests"]==0
    assert all(row["continuation"] for row in result["targeted_queries"])
