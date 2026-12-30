"""Structure-only single GET and workflow exclusivity, all disposable."""
import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import httpx
import pytest
from test_headcountlabs_verify import US_BRIEF

from job_scout.breezy_private_review import _BreezyVisibilityPage
from validation import breezy_identity_structure as evidence

URL = evidence._POSTING_URL
POST = "47b87be84870"


def markup(detail, canonical=""):
    return ('<script type="application/ld+json">'
            + json.dumps({"@type": "JobPosting", "title": "PRIVATE_TITLE", **detail})
            + '</script>' + canonical + '<a href="' + URL + '/apply">PRIVATE-ANCHOR</a>')


@pytest.mark.parametrize("detail,canonical,identifier,structured_url,canonical_kind,passes",[
    ({"identifier":{"value":POST}}, "", "exact","absent","absent",True),
    ({"url":URL}, f'<link rel="CANONICAL alternate" href="{URL}">', "absent","exact","exact",True),
    ({}, "", "absent","absent","absent",False),
    ({"identifier":"PRIVATE_ID","url":URL},"","non_object","exact","absent",False),
    ({"identifier":{"value":123},"url":URL},"","value_missing_or_non_string","exact","absent",False),
    ({"identifier":{"value":"PRIVATE_ID"},"url":URL},"","different_value","exact","absent",False),
    ({"identifier":{"value":POST},"url":URL+"-alternate"},"","exact","same_coordinate_different_url","absent",False),
    ({"identifier":{"value":POST},"url":"https://other.example/private"},"","exact","foreign_origin","absent",False),
    ({"identifier":{"value":POST},"url":123},"","exact","non_string","absent",False),
    ({"identifier":{"value":POST},"url":URL.replace(POST,"aaaaaaaaaaaa")},"","exact","different_coordinate","absent",False),
    ({"identifier":{"value":POST}},f'<link rel="CANONICAL alternate" href="{URL}-alternate">',"exact","absent","same_coordinate_different_url",False),
    ({"identifier":{"value":POST}},'<link rel="canonical">',"exact","absent","missing_href",False),
    ({"identifier":{"value":POST}},f'<link rel="canonical" href="{URL}">'*2,"exact","absent","multiple",False),
    ({"identifier":{"value":POST},"url":URL+"?source=jobfair"}, f'<link rel="canonical" href="{URL}">',"exact","documented_tracking_url","exact",True),
    ({"url":URL+"?source=jobfair"},f'<link rel="canonical" href="{URL}">',"absent","documented_tracking_url","exact",False),
    ({"identifier":{"value":POST},"url":URL+"?source=jobfair"},"","exact","documented_tracking_url","absent",False),
    ({"identifier":{"value":POST},"url":URL+"?source=jobfair"},f'<link rel="canonical" href="{URL}?source=jobfair">',"exact","documented_tracking_url","documented_tracking_url",False),
    ({"identifier":{"value":POST},"url":URL+"?source=jobfair&source=two"},f'<link rel="canonical" href="{URL}">',"exact","same_host_unsupported_url","exact",False),
    ({"identifier":{"value":POST},"url":URL+"?source=%6aobfair"},f'<link rel="canonical" href="{URL}">',"exact","same_host_unsupported_url","exact",False),
    ({"identifier":{"value":POST},"url":URL.split(".hr",1)[1]},f'<link rel="canonical" href="{URL}">',"exact","relative_url","exact",False),
])
def test_fixed_structural_only(monkeypatch,detail,canonical,identifier,structured_url,canonical_kind,passes):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    calls=[]
    def respond(request):
        calls.append((request.method,str(request.url)))
        assert request.headers.get("accept-encoding")=="identity"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx.Response(200,text=markup(detail,canonical),headers={"content-type":"text/html","Set-Cookie":"secret=secret"})
    def factory(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False and kwargs["auth"] is None
        return httpx.Client(transport=httpx.MockTransport(respond),**kwargs)
    report=evidence.run_identity_structure(client_factory=factory)
    assert calls==[("GET",URL)]
    assert report=={"mode":"breezy_identity_structure","request_cap":1,"production_writes":False,
                    "external_requests":1,"status":"structure_observed","structure":{
        "structured_job_count":"one","structured_job_complete":True,"document_has_base":False,
        "canonical":canonical_kind,"identifier":identifier,"structured_url":structured_url,
        "identity_gate_passes":passes}}
    assert all(secret not in json.dumps(report) for secret in (URL,POST,"PRIVATE","secret=","<script"))


@pytest.mark.parametrize("status,headers,body,reason",[
    (302,{"Location":"https://private.example/form"},"","response_contract_unproven"),
    (429,{},"","provider_retry"),
    (200,{"Retry-After":"5"},"","provider_retry"),
    (410,{},"","exact_posting_gone"),
    (200,{"Content-Encoding":"gzip"},"","response_contract_unproven"),
    (200,{"Content-Length":"2000001"},"","response_contract_unproven"),
    (200,{},'<script type="application/ld+json">{ broken</script>',"response_parse_unproven"),
    (200,{},markup({"url":URL})+'<link rel="CANONICAL" rel="alternate">',"response_parse_unproven"),
])
def test_denied_payload_no_retry_or_form(monkeypatch,status,headers,body,reason):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    calls=[]
    def respond(request):
        calls.append(str(request.url))
        # Bypass decoding errors when deliberately returning invalid metadata.
        return httpx.Response(status,content=body.encode(),headers={"Content-Type":"text/html",**headers})
    report=evidence.run_identity_structure(client_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(respond),**kw))
    assert calls==[URL] and report["external_requests"]==1
    assert report["first_failure"]==reason and "structure" not in report


def test_no_job_and_multiple_job_structure():
    for source,count in [("<html></html>","none"),(markup({"url":URL})*2,"multiple")]:
        page=_BreezyVisibilityPage()
        page.feed(source);page.close()
        report=evidence.describe_structure(page,URL)
        assert report["structured_job_count"]==count and not report["identity_gate_passes"]
        assert report["identifier"]==report["structured_url"]=="not_evaluated"


def test_remote_environment_refused(monkeypatch):
    monkeypatch.setenv("NEON_DATABASE_URL","postgresql://fixture.invalid")
    with pytest.raises(ValueError):
        evidence.run_identity_structure(client_factory=lambda **_:pytest.fail("HTTP client must not be created"))


@pytest.mark.parametrize("conflict",[
    {}, {"SCOPES":"breezy|other|US"}, {"BOARD_URLS":"https://other.example"},
    {"HEADCOUNT_CHECK":"true"}, {"FORM_CHECK":"true"}, {"INDEX_CHECK":"true"},
    {"KREATIVE_FOUR":"true"}, {"KNOWN_BOARD_REVIEW":"true"}, {"EUROPE_REHEARSAL":"DE"},
])
def test_workflow_exclusive_before_python(tmp_path,conflict):
    text=Path(".github/workflows/review-source-search.yml").read_text()
    assert "optional_publication_kreative_identity:" in text
    assert text.count("inputs.optional_publication_kreative_identity != true")==4
    # Inspect only the existing review job. The separate protected source
    # job has its own credentials and cannot run alongside this diagnostic.
    review, protected = text.split("\n  first_journal_preflight:", 1)
    assert "inputs.headcount_journal_first != true" in review
    assert "inputs.headcount_journal_first == true" in protected
    # End at the next workflow step, not the end of the review job.
    step=review.split("- name: Inspect fixed Breezy identity structure",1)[1].split("\n      - name:",1)[0]
    assert "secrets." not in step and "inputs.optional_publication_kreative_identity == true" in step
    script=dedent(step.split("run: |",1)[1])
    fake=tmp_path/"python"
    fake.write_text('#!/bin/bash\nprintf "%s\n" "$@" > "$CAPTURE"\n')
    fake.chmod(0o755)
    capture=tmp_path/"args"
    result=subprocess.run(["bash","-e","-c",script],env={**os.environ,"HEADCOUNT_CHECK":"false",
        "FORM_CHECK":"false","INDEX_CHECK":"false","KREATIVE_FOUR":"false","KNOWN_BOARD_REVIEW":"false",
        "BOARD_URLS":"","SCOPES":"","EUROPE_REHEARSAL":"","CAPTURE":str(capture),
        "GITHUB_STEP_SUMMARY":str(tmp_path/"summary"),"PATH":f"{tmp_path}:{os.environ['PATH']}",**conflict},
        capture_output=True,check=False)
    if conflict:
        assert result.returncode==2 and not capture.exists()
    else:
        assert result.returncode==0
        assert capture.read_text().splitlines()==["-m","validation.breezy_identity_structure","--fixed-kreative-identity"]


def test_transport_failure_does_not_retry(monkeypatch):
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    calls=[]
    def respond(request):
        calls.append(str(request.url))
        raise httpx.ConnectError("PRIVATE-ERROR",request=request)
    report=evidence.run_identity_structure(client_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(respond),**kw))
    assert calls==[URL] and report["external_requests"]==1
    assert report["first_failure"]=="transport_retry" and "PRIVATE-ERROR" not in json.dumps(report)


def test_structure_mode_never_evaluates_publication_or_touches_storage(monkeypatch):
    from job_scout import breezy_private_review as observer
    monkeypatch.setattr(evidence,"load_us_brief",lambda:US_BRIEF)
    monkeypatch.setattr(observer,"_typed_observation",lambda *_,**__:pytest.fail("Do not evaluate eligibility"))
    monkeypatch.setattr(observer,"create_repository",lambda *_,**__:pytest.fail("Do not open a repository"))
    calls=[]
    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(200,text=markup({"url":URL}),headers={"content-type":"text/html"})
    report=evidence.run_identity_structure(client_factory=lambda **kw:httpx.Client(transport=httpx.MockTransport(respond),**kw))
    assert calls==[URL] and report["structure"]["identity_gate_passes"] is True
    assert "verified" not in report and report["production_writes"] is False


@pytest.mark.parametrize("suffix",[
    "?source=", "?source=job fair", "?source=job+fair", "?source=%61",
    "?source=one&source=two", "?source=one&other=two", "?source=one#fragment",
    "?SOURCE=jobfair", "?source=jobfair\n", "?source=é", "?source="+"x"*65,
    "?source=jobfair/", "?source=jobfair?", "/?source=jobfair",
])
def test_only_one_bounded_literal_documented_source_token(suffix):
    from job_scout.breezy_identity import is_documented_breezy_tracking_url
    assert not is_documented_breezy_tracking_url(URL+suffix,URL)


@pytest.mark.parametrize("other",[
    URL.replace("https://","http://"), URL.replace(".hr/",".hr:443/"),
    URL.replace("https://","https://owner@"), URL.replace("kreative-technologies-llc","foreign"),
    URL.replace(POST,"a"*12), URL+"-alternate", URL.split(".hr",1)[1], "//"+URL.split("//",1)[1],
])
def test_tracked_url_must_be_literal_same_absolute_route(other):
    from job_scout.breezy_identity import is_documented_breezy_tracking_url
    assert not is_documented_breezy_tracking_url(other+"?source=jobfair",URL)


def test_tracked_base_is_not_admitted():
    page=_BreezyVisibilityPage()
    page.feed(markup({"identifier":{"value":POST},"url":URL+"?source=jobfair"},
                     f'<link rel="canonical" href="{URL}"><base href="https://foreign.example/">'))
    page.close()
    report=evidence.describe_structure(page,URL)
    assert report["document_has_base"] is True
    assert report["structured_url"]=="documented_tracking_url"
    assert not report["identity_gate_passes"]


def test_documented_tracking_gate_requires_exact_independent_identifier_and_canonical():
    from job_scout.breezy_identity import breezy_structured_identity_matches
    tracked=URL+"?source="+"a"*64
    assert breezy_structured_identity_matches({"value":POST},tracked,[URL],url=URL)
    for identifier,canonical in [
        (None,[URL]),({"value":"aaaaaaaaaaaa"},[URL]),({"value":POST},[]),
        ({"value":POST},[URL+"-other"]),({"value":POST},[URL,URL]),({"value":POST},[tracked]),
    ]:
        assert not breezy_structured_identity_matches(identifier,tracked,canonical,url=URL)
