"""Synthetic-only credential verification and strict owner admission."""
import base64
import hashlib
import io
import json
import re
import zipfile
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from job_scout import credential_preflight as c
from job_scout import index_recurring_standing_scope as standing
from job_scout.headcount_self_service_scope import seal_policy_record
from job_scout.headcount_standing_setup import _canonical

NOW = datetime(2026, 12, 28, 22, 30, tzinfo=UTC)
HEAD = "b"*40
RUN = 1234


def _pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def _pin(key):
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(hashlib.sha256(public).digest()).hexdigest()


def test_pem_comparator_is_only_boolean_status():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    foreign = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pin = _pin(key)
    assert c._pem_status(_pem(key),pin) == "PASS"
    assert c._pem_status(_pem(foreign),pin) == "MISMATCH"
    assert c._pem_status("",pin) == "HELD"
    assert c._pem_status("bad",pin) == "HELD"
    assert c._pem_status(_pem(ec.generate_private_key(ec.SECP256R1())),pin) == "HELD"
    assert c._pem_status(_pem(rsa.generate_private_key(public_exponent=65537,key_size=1024)),pin) == "HELD"


def _dummy_archive(key, head, inconsistent=False):
    cost={"version":"jobsift-standing-free-only-v1","source_config_sha256":"1"*64,
          "account_binding":"2"*64,"issued_at":NOW.isoformat(),"expires_at":(NOW+timedelta(days=1)).isoformat()}
    source={k:None for k in standing._SOURCE_FREE_FIELDS}
    source.update(version="jobsift-recurring-source-only-standing-free-v1",approved_head=head,
                  source_config_sha256="3"*64 if inconsistent else cost["source_config_sha256"],
                  account_binding=cost["account_binding"],issued_at=cost["issued_at"],expires_at=cost["expires_at"],
                  free_only_policy_sha256=hashlib.sha256(_canonical(cost).encode()).hexdigest())
    bundle={"version":"jobsift-standing-free-only-setup-bundle-v1","approved_head":head,
            "source_policy":source,"free_only_policy":cost}
    envelope=seal_policy_record(bundle,checkpoint_key=key,source_head=head)
    out=io.BytesIO()
    with zipfile.ZipFile(out,"w") as z:
        z.writestr("jobsift-standing-free-only.enc",envelope)
        z.writestr("jobsift-standing-free-only.sha256",hashlib.sha256(envelope.encode()).hexdigest())
    return out.getvalue()


def test_aead_status_exact_archive_and_original_key_only():
    key=b"\x12"*32
    head="a"*40
    archive=_dummy_archive(key,head)
    original=c.ORIGINAL|{"setup_head":head,"setup_archive_sha256":hashlib.sha256(archive).hexdigest()}
    with patch.object(c,"ORIGINAL",original):
        enc=base64.b64encode(key).decode()
        assert c._aead_status(archive,enc) == "PASS"
        assert c._aead_status(archive,base64.b64encode(b"\x13"*32).decode()) == "HELD"
        assert c._aead_status(archive+b"x",enc) == "HELD"
        assert c._aead_status(archive,"malformed") == "HELD"
    with patch.object(c,"ORIGINAL",original|{"setup_head":"c"*40}):
        assert c._aead_status(archive,enc) == "HELD"
    bad=_dummy_archive(key,head,inconsistent=True)
    with patch.object(c,"ORIGINAL",original|{"setup_archive_sha256":hashlib.sha256(bad).hexdigest()}):
        assert c._aead_status(bad,enc) == "HELD"


def _fixture(tmp_path, job):
    event=tmp_path/"event.json"
    event.write_text(json.dumps({"inputs":{"check":job,"expected_head":HEAD,
                    "writer_fingerprint_pin":"d"*64 if job=="writer-pem" else ""}}))
    env={"GITHUB_JOB":job,"GITHUB_EVENT_PATH":str(event),"GITHUB_SHA":HEAD,"GITHUB_WORKFLOW_SHA":HEAD,
         "GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_REPOSITORY":c.REPOSITORY,
         "GITHUB_REPOSITORY_ID":str(c.REPOSITORY_ID),"GITHUB_REPOSITORY_OWNER_ID":str(c.OWNER_ID),
         "GITHUB_ACTOR_ID":str(c.OWNER_ID),"GITHUB_ACTOR":"NicoCipher","GITHUB_TRIGGERING_ACTOR":"NicoCipher",
         "GITHUB_REF":"refs/heads/main","GITHUB_RUN_ATTEMPT":"1",
         "GITHUB_WORKFLOW_REF":f"{c.REPOSITORY}/{c.WORKFLOW}@refs/heads/main",
         "GITHUB_RUN_ID":str(RUN),"GITHUB_TOKEN":"fixture-read-token",
         "CHECK_RECURRING_ENABLED":"","CHECK_TRANSFER_GUARD":"true"}
    env["CHECK_PEM" if job=="writer-pem" else "CHECK_AEAD"]="synthetic-never-logged"
    current={"id":RUN,"run_attempt":1,"event":"workflow_dispatch","head_branch":"main","path":c.WORKFLOW,
             "head_sha":HEAD,"status":"in_progress","repository":{"id":c.REPOSITORY_ID},
             "head_repository":{"id":c.REPOSITORY_ID},"actor":{"id":c.OWNER_ID},
             "triggering_actor":{"id":c.OWNER_ID},"created_at":(NOW-timedelta(minutes=1)).isoformat()}
    ref={"ref":"refs/heads/main","object":{"sha":HEAD}}
    jobs={"total_count":1,"jobs":[{"name":c._JOB_NAMES[job],"status":"in_progress","run_id":RUN,
                                    "run_attempt":1,"head_sha":HEAD}]}
    approvals=[{"state":"approved","user":{"id":c.OWNER_ID},
                "environments":[{"id":c.ORIGINAL_ENV_ID,"name":c.ORIGINAL_ENV}]}]
    original={"id":c.ORIGINAL["setup_run_id"],"run_attempt":1,"event":"workflow_dispatch",
              "head_branch":"main","path":".github/workflows/review-source-search.yml",
              "head_sha":c.ORIGINAL["setup_head"],"status":"completed","conclusion":"success",
              "repository":{"id":c.REPOSITORY_ID},"head_repository":{"id":c.REPOSITORY_ID},
              "actor":{"id":c.OWNER_ID},"triggering_actor":{"id":c.OWNER_ID},
              "created_at":(NOW-timedelta(hours=3)).isoformat(),"updated_at":(NOW-timedelta(hours=2)).isoformat()}
    artifact={"id":c.ORIGINAL["setup_artifact_id"],"name":"jobsift-standing-free-only-setup",
              "digest":"sha256:"+c.ORIGINAL["setup_archive_sha256"],"expired":False,"size_in_bytes":2893,
              "created_at":(NOW-timedelta(hours=2,minutes=1)).isoformat(),
              "workflow_run":{"id":c.ORIGINAL["setup_run_id"],"repository_id":c.REPOSITORY_ID,
                    "head_repository_id":c.REPOSITORY_ID,"head_branch":"main","head_sha":c.ORIGINAL["setup_head"]}}
    records=[current,ref,jobs]+([approvals,original,artifact] if job=="original-aead" else [])
    return env,records,event


@pytest.mark.parametrize("job",["writer-pem","original-aead"])
@pytest.mark.parametrize("case",["good","wrong-owner","wrong-head","rerun","wrong-job","extra-key","wrong-context","wrong-ref","source-active","guard-off"])
def test_check_only_after_exact_owner_and_job_context(tmp_path,job,case):
    env,records,_event=_fixture(tmp_path,job)
    if case=="wrong-owner":env["GITHUB_ACTOR_ID"]="1"
    if case=="wrong-head":env["GITHUB_SHA"]="c"*40
    if case=="rerun":env["GITHUB_RUN_ATTEMPT"]="2"
    if case=="wrong-job":records[2]["jobs"][0]["name"]="other"
    if case=="extra-key":env["HEADCOUNTLABS_API_KEY"]="fixture-unused"
    if case=="wrong-context":env["GITHUB_WORKFLOW_REF"]="other"
    if case=="wrong-ref":records[1]["object"]["sha"]="c"*40
    if case=="source-active":env["CHECK_RECURRING_ENABLED"]="true"
    if case=="guard-off":env["CHECK_TRANSFER_GUARD"]="false"
    with patch.object(c,"_api",side_effect=records) as api, \
         patch.object(c,"verify_source_checkout",return_value=HEAD), \
         patch.object(c,"read_runtime_environment_metadata",return_value="fixture"), \
         patch.object(c,"_download_exact_archive",return_value=b"fixture-only") as down, \
         patch.object(c,"_aead_status",return_value="PASS") as aead, \
         patch.object(c,"_pem_status",return_value="PASS") as pem:
        result=c.run_check(env,client=None,clock=lambda:NOW)
        assert result==("PASS" if case=="good" else "HELD")
        assert pem.call_count==int(case=="good" and job=="writer-pem")
        assert aead.call_count==down.call_count==int(case=="good" and job=="original-aead")
        assert all(call.args[2]=="GET" for call in api.call_args_list)


@pytest.mark.parametrize("case",["approval","origin","expired","digest","artifact-id","source-owner","source-rerun","source-status","size"])
def test_original_archive_requires_exact_protected_provenance(tmp_path,case):
    env,records,_event=_fixture(tmp_path,"original-aead")
    if case=="approval":records[3][0]["state"]="rejected"
    if case=="origin":records[5]["workflow_run"]["head_branch"]="other"
    if case=="expired":records[5]["expired"]=True
    if case=="digest":records[5]["digest"]="sha256:"+"0"*64
    if case=="artifact-id":records[5]["id"]=1
    if case=="source-owner":records[4]["actor"]["id"]=1
    if case=="source-rerun":records[4]["run_attempt"]=2
    if case=="source-status":records[4]["conclusion"]="failure"
    if case=="size":records[5]["size_in_bytes"]=1
    with patch.object(c,"_api",side_effect=records), \
         patch.object(c,"verify_source_checkout",return_value=HEAD), \
         patch.object(c,"_download_exact_archive") as down, patch.object(c,"_aead_status") as decrypt:
        assert c.run_check(env,client=None,clock=lambda:NOW) == "HELD"
        down.assert_not_called()
        decrypt.assert_not_called()


def test_workflow_has_no_credential_transfer_or_source_job():
    from pathlib import Path
    p=Path(__file__).resolve().parents[1]/".github/workflows/credential-preflight.yml"
    raw=p.read_text()
    header,jobs_body=raw.split("\njobs:\n",1)
    assert re.findall(r"(?m)^  (\S[^:\n]*):[ \t]*$",jobs_body)==["writer-pem","original-aead"]
    permissions=header.split("\npermissions:\n",1)[1].split("\nconcurrency:\n",1)[0]
    assert permissions=="  actions: read\n  contents: read"
    assert "schedule" not in raw and "pull_request" not in raw
    assert raw.count("secrets.")==2
    assert raw.count("environment: ")==2
    header,writer=raw.split("  writer-pem:\n",1)
    writer,aead=writer.split("  original-aead:\n",1)
    assert header.endswith("jobs:\n")
    for name,job,secret in (
        ("CHECK_PEM",writer,"JOBSIFT_INDEX_WRITER_APP_PEM"),
        ("CHECK_AEAD",aead,"JOBSIFT_INDEX_JOURNAL_AEAD_KEY"),
    ):
        assert job.count("run: python -I -m job_scout.credential_preflight")==1
        assert job.count("persist-credentials: false")==1
        assert ("      - uses: actions/checkout@v4\n"
                "        with:\n"
                "          ref: ${{ github.sha }}\n"
                "          persist-credentials: false\n") in job
        assert job.count("secrets.")==1
        terminal=job.rsplit("        env:\n",1)[1]
        env_block,command=terminal.split("        run:",1)
        assert command.strip()=="python -I -m job_scout.credential_preflight"
        assert {line.strip().split(":",1)[0] for line in env_block.splitlines()}=={
            "GITHUB_TOKEN","JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD","CHECK_RECURRING_ENABLED","CHECK_TRANSFER_GUARD",name}
        assert "          "+name+": ${{ secrets."+secret+" }}" in env_block
        assert not any(k in job for k in ("HEADCOUNTLABS_API_KEY","NEON_DATABASE_URL","GOOGLE_SERVICE_ACCOUNT_JSON"))
