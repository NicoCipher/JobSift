"""Offline synthetic proof of the temporary branch-only schema workflow."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import httpx
import pytest

from validation.protected_index_fixture_contract.branch_schema_reader import schema_plan
from validation.protected_index_fixture_contract.branch_schema_summary import validate_summary
from validation.protected_index_fixture_contract.direct_schema_once import run_fixture

WORKFLOW=Path(".github/workflows/review-source-search.yml")
BRANCH="diagnostic/keyless-source-shape-once-dec25"
SHA="a"*40


def run_blocks():
    raw=WORKFLOW.read_text()
    blocks=re.findall(r"^        run: \|\n((?:          .*\n)+)",raw,re.MULTILINE)
    assert len(blocks)==2
    return tuple(dedent(b) for b in blocks)


def base_env():
    return {**os.environ,"GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_RUN_ATTEMPT":"1",
        "GITHUB_REPOSITORY":"NicoCipher/JobSift","GITHUB_REPOSITORY_ID":"1356268330",
        "GITHUB_REF":"refs/heads/"+BRANCH,
        "GITHUB_WORKFLOW_REF":"NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/"+BRANCH,
        "GITHUB_SHA":SHA,"GITHUB_WORKFLOW_SHA":SHA,"EXPECTED_SHA":SHA,"SOURCE":"yubhub_schema"}


@pytest.mark.parametrize("bad",[{"SOURCE":"none"},{"GITHUB_RUN_ATTEMPT":"2"},{"GITHUB_REF":"refs/heads/main"},
    {"EXPECTED_SHA":"b"*40},{"GITHUB_EVENT_NAME":"pull_request"},{"GITHUB_WORKFLOW_SHA":"b"*40}])
def test_actual_preflight_shell_holds_without_source(bad):
    guard,source=run_blocks()
    assert subprocess.run(["bash","-n","-c",guard],check=False).returncode==0
    assert subprocess.run(["bash","-n","-c",source],check=False).returncode==0
    r=subprocess.run(["bash","-eu","-c",guard],check=False,env={**base_env(),**bad},capture_output=True,text=True)
    assert r.returncode==2 and r.stdout=="" and r.stderr=="Schema test held.\n"


@pytest.mark.parametrize("operation",["pegel_schema","yubhub_schema"])
def test_exact_reader_one_get_and_branch_shell_summary_only(tmp_path,operation):
    plan=schema_plan(operation)
    calls=[]
    def handler(req):
        calls.append(req)
        assert req.url==plan.url and req.method=="GET"
        job={"id":"private-CANARY","atsUrl":"https://private.invalid","source_url":"https://private.invalid"}
        if operation=="yubhub_schema":
            return httpx.Response(200,json={"data":{"jobs":[job]}})
        return httpx.Response(200,json={"data":[job],"publicationEligibilityVersion":1,
            "pagination":{"page":1,"pageSize":12,"totalCount":1,"totalPages":1}})
    report=run_fixture(operation,httpx.MockTransport(handler))
    assert report["index_requests"]==len(calls)==1 and report["employer_requests"]==0
    # Shell fixture supplies the safe diagnostic result, never actual HTTP.
    report["mode"]="direct_shape_only"
    assert validate_summary(operation,json.dumps(report).encode(),0)==report
    assert "CANARY" not in json.dumps(report) and "private.invalid" not in json.dumps(report)
    with pytest.raises(ValueError):
        validate_summary(operation,json.dumps({**report,"private_url":"private-CANARY"}).encode(),0)
    with pytest.raises(ValueError):
        validate_summary(operation,json.dumps({**report,"partial_shape_counts":{"private-CANARY":1}}).encode(),0)
    calls_file=tmp_path/"calls"
    summary=tmp_path/"summary"
    fake_python=tmp_path/"python"
    fake_git=tmp_path/"git"
    fake_git.write_text("#!/bin/bash\nprintf '%s\\n' '"+SHA+"'\n")
    fake_git.chmod(0o755)
    payload=json.dumps(report)
    # Exact source shell invokes fake Python with sterile three-key env; the
    # second invocation delegates the real local summary validator only.
    fake_python.write_text(f"""#!/bin/bash
set -eu
if [[ "$2" == "validation.protected_index_fixture_contract.direct_schema_once" ]]; then
  [[ "$3" == "--source" && "$4" == "{operation}" && "$5" == "--execute-direct-one-shot" ]]
  printf 'one\\n' >> '{calls_file}'
  printf '%s\\n' '{payload}'
else
  exec '{sys.executable}' "$@"
fi
""")
    fake_python.chmod(0o755)
    guard,source=run_blocks()
    env={**base_env(),"SOURCE":operation,"PATH":f"{tmp_path}:{os.defpath}","GITHUB_STEP_SUMMARY":str(summary)}
    assert subprocess.run(["bash","-eu","-c",guard],env=env,check=False).returncode==0
    r=subprocess.run(["bash","-eu","-c",source],check=False,env=env,capture_output=True,text=True)
    assert r.returncode==0 and r.stdout==r.stderr==""
    assert calls_file.read_text()=="one\n"
    assert "CANARY" not in summary.read_text() and "private.invalid" not in summary.read_text()
    assert '"employer_requests": 0' in summary.read_text()


def test_branch_file_has_no_existing_source_steps_secrets_artifacts_or_schedule():
    raw=WORKFLOW.read_text()
    assert raw.count("workflow_dispatch:")==1
    assert "schedule:" not in raw and "pull_request:" not in raw
    assert "secrets." not in raw and "upload-artifact" not in raw and "HEADCOUNTLABS_API_KEY" not in raw
    assert "persist-credentials: false" in raw and "contents: read" in raw
    assert "default: none" in raw and raw.count("--execute-direct-one-shot")==1


@pytest.mark.parametrize("patch,child_rc",[
    ({"index_requests":0,"raw_records":0,"partial_shape_counts":{}},0),
    ({"raw_records":0},0),({"raw_count_confirmed":False},0),
    ({"partial_shape_counts":{"object":1}},0),
    ({"partial_shape_counts":{}},0),
    ({},3),({"status":"empty_schema_observation"},0),
    ({"status":"record_overrun"},3),({"status":"rate_limited"},3),
])
def test_impossible_positive_or_held_aggregate_rejected(patch,child_rc):
    plan=schema_plan("yubhub_schema")
    with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(200,json={"data":{"jobs":[{}]}})),trust_env=False) as client:
        from validation.protected_index_fixture_contract.branch_schema_reader import _observe_once
        valid=_observe_once(plan,client,mode="direct_shape_only")
    assert validate_summary("yubhub_schema",json.dumps(valid).encode(),0)==valid
    with pytest.raises(ValueError):
        validate_summary("yubhub_schema",json.dumps({**valid,**patch}).encode(),child_rc)


@pytest.mark.parametrize("child_rc,expected_exit",[(0,3),(7,7),(124,124)])
def test_actual_source_shell_preserves_failed_child_rc_when_summary_held(tmp_path,child_rc,expected_exit):
    report_file=tmp_path/"summary"
    fake_python=tmp_path/"python"
    fake_git=tmp_path/"git"
    fake_git.write_text("#!/bin/bash\nprintf '%s\n' '"+SHA+"'\n")
    fake_git.chmod(0o755)
    fake_python.write_text(f"""#!/bin/bash
set -eu
if [[ "$2" == "validation.protected_index_fixture_contract.direct_schema_once" ]]; then
  printf 'bad-private-canary'
  exit {child_rc}
else
  exec '{sys.executable}' "$@"
fi
""")
    fake_python.chmod(0o755)
    _,source=run_blocks()
    env={**base_env(),"PATH":f"{tmp_path}:{os.defpath}","GITHUB_STEP_SUMMARY":str(report_file)}
    r=subprocess.run(["bash","-eu","-c",source],check=False,env=env,capture_output=True,text=True)
    assert r.returncode==expected_exit
    assert "canary" not in report_file.read_text() and "canary" not in r.stderr


@pytest.mark.parametrize("status,attempts,known,raw,rc",[
    ("empty_schema_observation",1,True,0,0),("record_overrun",1,True,11,3),
    ("index_response_held",1,False,0,3),("authority_held",0,True,0,2),
])
def test_coherent_empty_overrun_and_held_statuses_preserved(status,attempts,known,raw,rc):
    from validation.protected_index_fixture_contract.branch_schema_reader import _report
    plan=schema_plan("yubhub_schema")
    report=_report(plan,"held" if status=="authority_held" else "direct_shape_only",status,
        attempts=attempts,known=known,raw=raw)
    assert validate_summary("yubhub_schema",json.dumps(report).encode(),rc)==report


@pytest.mark.parametrize("operation,query_name,cap,counts",[
    ("yubhub_schema","perPage",10,(0,1,10,11)),
    ("pegel_schema","pageSize",12,(0,1,12,13)),
])
def test_fixed_source_caps_raw_accounting_and_summary(operation,query_name,cap,counts):
    plan=schema_plan(operation)
    assert plan.records==cap and plan.url.params[query_name]==str(cap)
    for count in counts:
        calls=[]
        def handler(req):
            calls.append(req)
            assert req.url==plan.url and req.method=="GET"
            rows=[{"id":"CANARY","source_url":"https://private.invalid"}]*count
            if operation=="yubhub_schema":
                return httpx.Response(200,json={"data":{"jobs":rows}})
            return httpx.Response(200,json={"data":rows,"publicationEligibilityVersion":1,
                "pagination":{"page":1,"pageSize":cap,"totalCount":count,"totalPages":int(count>0)}})
        report=run_fixture(operation,httpx.MockTransport(handler))
        assert len(calls)==report["index_requests"]==1
        assert report["employer_requests"]==0 and report["record_cap"]==cap
        assert report["raw_records"]==count and report["raw_count_confirmed"] is True
        expected="record_overrun" if count>cap else ("partial_schema_observed" if count else "empty_schema_observation")
        assert report["status"]==expected
        if count>cap:
            assert report["partial_shape_counts"]=={}
        else:
            assert report["partial_shape_counts"].get("object",0)==count
        report["mode"]="direct_shape_only"
        rc=3 if count>cap else 0
        assert validate_summary(operation,json.dumps(report).encode(),rc)==report
        assert "CANARY" not in json.dumps(report) and "private.invalid" not in json.dumps(report)
        with pytest.raises(ValueError):
            validate_summary(operation,json.dumps({**report,"record_cap":cap+1}).encode(),rc)
