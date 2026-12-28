"""Synthetic local workflow-code tests only; never dispatch/upload an artifact."""
from __future__ import annotations

import hashlib
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from job_scout import private_link_report as crypto

WORKFLOW = Path(".github/workflows/review-source-search.yml").read_text(encoding="utf-8")
RUN = 987654321
SYNTHETIC_LINK = "https://jobs.smartrecruiters.com/Synthetic/700000000100-synthetic-role/apply"
CONTEXT = {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": str(RUN), "GITHUB_RUN_ATTEMPT": "1",
           "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "NicoCipher/JobSift",
           "GITHUB_REPOSITORY_ID": "1356268330", "GITHUB_REPOSITORY_OWNER": "NicoCipher", "GITHUB_WORKFLOW": "Review source search",
           "GITHUB_WORKFLOW_REF": "NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main",
           "GITHUB_SHA": "a"*40, "GITHUB_WORKFLOW_SHA": "a"*40}
MODES = {"KNOWN_BOARD_REVIEW": "false", "BOARD_URLS": "", "USAGE_DIAGNOSTIC": "false", "HEADCOUNT_CHECK": "true",
         "EUROPE_REHEARSAL": "DE", "INDEX_CHECK": "false", "SCOPES": "", "KREATIVE_FOUR": "false", "KREATIVE_IDENTITY": "false"}


def preflight_script():
    step = WORKFLOW.split("      - name: Validate isolated private link report input", 1)[1].split("      - name:", 1)[0]
    assert "HEADCOUNTLABS_API_KEY" not in step and "secrets." not in step
    return dedent(step.split("        run: |\n", 1)[1])


@pytest.mark.parametrize("changes,expected", [({}, 0), ({"PRIVATE_RECIPIENT": "A"*43}, 2), ({"HEADCOUNT_CHECK": "false"}, 2),
    ({"EUROPE_REHEARSAL": ""}, 2), ({"KNOWN_BOARD_REVIEW": "true"}, 2), ({"BOARD_URLS": "synthetic"}, 2),
    ({"USAGE_DIAGNOSTIC": "true"}, 2), ({"INDEX_CHECK": "true"}, 2), ({"SCOPES": "synthetic"}, 2),
    ({"KREATIVE_FOUR": "true"}, 2), ({"KREATIVE_IDENTITY": "true"}, 2), ({"GITHUB_RUN_ATTEMPT": "2"}, 2),
    ({"GITHUB_WORKFLOW_REF": "foreign"}, 2), ({"JOBSIFT_PERSISTENCE_BACKEND": "postgres"}, 2),
    ({"NEON_DATABASE_URL": "SYNTHETIC-DO-NOT-ECHO"}, 2), ({"GOOGLE_SERVICE_ACCOUNT_JSON": "SYNTHETIC-DO-NOT-ECHO"}, 2),
])
def test_local_exact_preflight_script_without_credentials_or_requests(changes, expected):
    key = crypto.generate_recipient_key()
    # Deliberately clean child environment; no legitimate provider secret is
    # inherited, no source/network/artifact command is invoked in this step.
    env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + "/usr/bin:/bin", "PYTHONPATH": os.getcwd(),
           **CONTEXT, **MODES, "PRIVATE_RECIPIENT": crypto.recipient_public_key(key), **changes}
    result = subprocess.run(["bash", "-c", preflight_script()], env=env, capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == expected
    assert "SYNTHETIC-DO-NOT-ECHO" not in result.stdout + result.stderr and env["PRIVATE_RECIPIENT"] not in result.stdout + result.stderr


def actual_summary(tmp_path, monkeypatch, report):
    path = tmp_path / "aggregate.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    script = WORKFLOW.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY"', 1)[1].split("\n", 1)[1].split("\n          PY", 1)[0]
    summary = tmp_path / "summary.py"
    summary.write_text("\n".join(line[10:] for line in script.splitlines()), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["summary", str(path)])
    runpy.run_path(str(summary))  # local summary only; no upload action execution


def setup_summary(tmp_path, monkeypatch, key):
    for name in (*crypto._PRIVATE_FORBIDDEN_ENV, "JOBSIFT_PERSISTENCE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {**CONTEXT, "PRIVATE_RECIPIENT": crypto.recipient_public_key(key), "RUNNER_TEMP": str(tmp_path),
                        "GITHUB_OUTPUT": str(tmp_path / "outputs.txt")}.items():
        monkeypatch.setenv(name, value)
    return tmp_path / "jobsift-private-link-report.enc", tmp_path / "outputs.txt"


def aggregate(status, *, reason=None, state="sealed", rows=1):
    return {"mode": "headcountlabs_dual_region_rehearsal", "status": status, "reason": reason, "production_writes": False,
            "private_report_status": state, "private_report_rows": rows, "regions": {"us": {"eligible_review_count": rows,
                "application_proofs": {"visible_application_controls": rows}, "application_proof_postings": [{"posting_id": "PRIVATE_ID"}]}},
            "jobs": [{"official_url": SYNTHETIC_LINK, "title": "DO-NOT-PRINT"}]}


def ciphertext(key, run=RUN):
    return crypto.seal_private_link_report(crypto.recipient_public_key(key), (
        crypto.PrivateLinkRow("smartrecruiters", "us", SYNTHETIC_LINK, "employer_verified", True),
    ), run_id=run, attempt=1)


@pytest.mark.parametrize("status,reason,exit_code", [("success", None, 0), ("bounded_complete", None, 0),
    ("partial", "employer_verification_incomplete", 3)])
def test_fake_workflow_summary_only_readies_structural_ciphertext_and_keeps_partial_failure(tmp_path, monkeypatch, capsys, status, reason, exit_code):
    key = crypto.generate_recipient_key()
    encrypted, outputs = setup_summary(tmp_path, monkeypatch, key)
    encrypted.write_bytes(ciphertext(key))
    with pytest.raises(SystemExit) as end:
        actual_summary(tmp_path, monkeypatch, aggregate(status, reason=reason))
    assert end.value.code == exit_code
    assert outputs.read_text() == "private_report_ready=true\n"
    out = capsys.readouterr().out
    assert "Private encrypted report: sealed; rows 1" in out
    assert SYNTHETIC_LINK not in out and "DO-NOT-PRINT" not in out and "PRIVATE_ID" not in out


@pytest.mark.parametrize("kind", ["missing", "plaintext", "wrong_context", "wrong_recipient", "unknown_partial", "zero_rows", "oversize", "symlink"])
def test_fake_workflow_summary_invalid_output_never_readies_artifact(tmp_path, monkeypatch, capsys, kind):
    key = crypto.generate_recipient_key()
    encrypted, outputs = setup_summary(tmp_path, monkeypatch, key)
    report = aggregate("success")
    if kind == "plaintext":
        encrypted.write_text(SYNTHETIC_LINK)
    elif kind == "wrong_context":
        encrypted.write_bytes(ciphertext(key, RUN+1))
    elif kind == "wrong_recipient":
        encrypted.write_bytes(ciphertext(crypto.generate_recipient_key()))
    elif kind == "unknown_partial":
        encrypted.write_bytes(ciphertext(key))
        report.update(status="partial", reason="network_error")
    elif kind == "zero_rows":
        encrypted.write_bytes(ciphertext(key))
        report["private_report_rows"] = 0
    elif kind == "oversize":
        encrypted.write_bytes(b"x" * (crypto.MAX_ENVELOPE_BYTES + 1))
    elif kind == "symlink":
        other = tmp_path / "other.enc"
        other.write_bytes(ciphertext(key))
        encrypted.symlink_to(other)
    with pytest.raises((SystemExit, ValueError)):
        actual_summary(tmp_path, monkeypatch, report)
    assert not outputs.exists()
    assert SYNTHETIC_LINK not in capsys.readouterr().out


def test_withheld_and_default_no_upload_readiness(tmp_path, monkeypatch, capsys):
    key = crypto.generate_recipient_key()
    _, outputs = setup_summary(tmp_path, monkeypatch, key)
    with pytest.raises(SystemExit) as end:
        actual_summary(tmp_path, monkeypatch, aggregate("success", state="withheld", rows=0))
    assert end.value.code == 0 and not outputs.exists()
    monkeypatch.setenv("PRIVATE_RECIPIENT", "")
    with pytest.raises(SystemExit) as end:
        actual_summary(tmp_path, monkeypatch, aggregate("success"))
    assert end.value.code == 0 and not outputs.exists()
    assert SYNTHETIC_LINK not in capsys.readouterr().out


def test_workflow_code_only_fixed_ciphertext_one_day_no_scope_expansion():
    private_input = WORKFLOW.split("      private_link_report_recipient:", 1)[1].split("      headcountlabs_form_check:", 1)[0]
    assert 'default: ""' in private_input and "PUBLIC key" in private_input
    assert WORKFLOW.index("Validate isolated private link report input") < WORKFLOW.index("HEADCOUNTLABS_API_KEY: ${{ secrets.HEADCOUNTLABS_API_KEY }}")
    assert "  contents: read" in WORKFLOW and "actions: write" not in WORKFLOW
    step = WORKFLOW.split("      - name: Preserve private ciphertext only", 1)[1].split("      - name:", 1)[0]
    assert "!cancelled()" in step and "steps.headcount_job_check.outputs.private_report_ready == 'true'" in step
    assert "name: jobsift-private-link-report-${{ github.run_id }}-${{ github.run_attempt }}" in step
    assert "path: ${{ runner.temp }}/jobsift-private-link-report.enc" in step
    assert "retention-days: 1" in step and "if-no-files-found: error" in step
    assert "--max-records 25" in WORKFLOW and "--max-employer-requests 15" in WORKFLOW
    assert "NEON_DATABASE_URL" not in WORKFLOW and "GOOGLE_SERVICE_ACCOUNT_JSON" not in WORKFLOW

def test_hosted_recipient_argument_preserves_leading_hyphen(tmp_path):
    key = X25519PrivateKey.from_private_bytes(hashlib.sha256(b"synthetic-hyphen-key-6").digest())
    recipient = crypto.recipient_public_key(key)
    assert recipient.startswith("-")
    step = WORKFLOW.split("      - name: Check Headcount Labs job-level auth", 1)[1]
    script = dedent(step.split("        run: |\n", 1)[1].split("      - name:", 1)[0])
    script = script.split('python - "$report"', 1)[0]
    # Execute only the real shell's argument construction with a harmless
    # local substitute. Check the exact token without printing any argument.
    fake = tmp_path / "python"
    fake.write_text("""#!/bin/bash
found=0
for arg in "$@"; do
    if [[ "$arg" == "--private-report-recipient=$PRIVATE_RECIPIENT" ]]; then
        found=$((found + 1))
    elif [[ "$arg" == "--private-report-recipient" || "$arg" == "$PRIVATE_RECIPIENT" ]]; then
        exit 9
    fi
done
[[ "$found" == 1 ]] || exit 9
exit 7
""")
    fake.chmod(0o700)
    env = {
        "PATH": str(tmp_path) + os.pathsep + "/usr/bin:/bin",
        "TMPDIR": str(tmp_path), "RUNNER_TEMP": str(tmp_path),
        "EUROPE_REHEARSAL": "DE", "FORM_CHECK": "true",
        "PRIVATE_RECIPIENT": recipient,
    }
    outcome = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False, timeout=10)
    assert outcome.returncode == 7
    assert outcome.stdout == ""
    assert outcome.stderr.strip() == "Isolated Headcount diagnostic failed before summary."
    assert recipient not in outcome.stdout + outcome.stderr


def observed_malformed_peer_aggregate():
    return {
        "mode": "headcountlabs_dual_region_rehearsal", "status": "partial",
        "reason": "employer_verification_incomplete", "discovery_status": "partial",
        "production_writes": False, "private_report_status": "withheld", "private_report_rows": 0,
        "api_requests_sent": 5, "api_records_consumed": 24, "monthly_records_used": 229,
        "monthly_record_cap": 90000, "employer_requests_sent": 7, "employer_request_cap": 15,
        "europe_rehearsal_countries": ["DE", "GB", "PL"],
        "regions": {
            "us": {"indexed_leads": 12, "employer_requests_sent": 4, "verified_at_employer": 4,
                   "eligible_review_count": 1, "search_status": "partial", "search_stop_reason": "quota_or_run_record_cap",
                   "deferred_counts": {"deferred_no_single_posting_api": 2},
                   "dispositions": {"deferred_no_single_posting_api": 2, "rejected_brief": 2,
                                    "rejected_role_miss": 3, "rejected_stale": 1, "rejected_unsupported_source": 3,
                                    "selected_for_review": 1}, "application_proofs": {"exact_form_route_unproven": 1}},
            "eu": {"indexed_leads": 12, "employer_requests_sent": 3, "verified_at_employer": 2,
                   "eligible_review_count": 0, "search_status": "partial", "search_stop_reason": "quota_or_run_record_cap",
                   "deferred_counts": {"deferred_no_single_posting_api": 5},
                   "dispositions": {"deferred_no_single_posting_api": 5, "failed_malformed_response": 1,
                                    "rejected_role_miss": 1, "rejected_stale": 2, "rejected_unsupported_source": 3},
                   "application_proofs": {}},
        },
    }


@pytest.mark.parametrize("scenario", ["observed_malformed_peer", "controlled_partial", "malformed_summary", "success"])
def test_actual_hosted_shell_distinguishes_complete_partial_summary_from_parser_failure(tmp_path, scenario):
    # No source CLI or calls: exact workflow shell uses a local producer stub,
    # then executes its genuine summary Python and exit handling.
    step = WORKFLOW.split("      - name: Check Headcount Labs job-level auth", 1)[1]
    script = dedent(step.split("        run: |\n", 1)[1].split("      - name:", 1)[0])
    key = X25519PrivateKey.from_private_bytes(bytes(range(32)))
    recipient = crypto.recipient_public_key(key)
    raw = tmp_path / "synthetic-aggregate.json"
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    if scenario == "malformed_summary":
        raw.write_text("synthetic-PRIVATE-RAW-NOT-JSON")
    elif scenario == "observed_malformed_peer":
        raw.write_text(json.dumps(observed_malformed_peer_aggregate()))
    else:
        status = "partial" if scenario == "controlled_partial" else "success"
        raw.write_text(json.dumps(aggregate(status, reason="employer_verification_incomplete" if status=="partial" else None)))
        (tmp_path/"jobsift-private-link-report.enc").write_bytes(ciphertext(key))
    fake = tmp_path / "python"
    fake.write_text("""#!/bin/bash
if [[ "$1" == "-m" && "$2" == "job_scout.headcountlabs_verify" ]]; then
  while (($#)); do
    if [[ "$1" == "--output" ]]; then cp "$SYNTHETIC_REPORT" "$2"; exit $?; fi
    shift
  done
  exit 9
fi
exec "$REAL_PYTHON" "$@"
""")
    fake.chmod(0o700)
    env = {"PATH": str(tmp_path)+os.pathsep+"/usr/bin:/bin", "PYTHONPATH": os.getcwd(),
           "REAL_PYTHON": sys.executable, "SYNTHETIC_REPORT": str(raw), "TMPDIR": str(tmp_path),
           "RUNNER_TEMP": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output),
           "EUROPE_REHEARSAL": "DE,PL,GB", "FORM_CHECK": "true", "PRIVATE_RECIPIENT": recipient, **CONTEXT}
    result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == (0 if scenario=="success" else 1)
    assert result.stdout == "" and recipient not in result.stderr and SYNTHETIC_LINK not in result.stderr
    if scenario == "malformed_summary":
        assert result.stderr.strip() == "Isolated summary incomplete."
        assert not output.exists()
    elif scenario == "success":
        assert result.stderr == "" and output.read_text() == "private_report_ready=true\n"
    else:
        assert result.stderr.strip() == "Isolated Headcount diagnostic incomplete; aggregate summary available."
        if scenario=="observed_malformed_peer":
            assert not output.exists()
            text=summary.read_text()
            assert "Private encrypted report: withheld; rows 0" in text
            assert "'failed_malformed_response': 1" in text and "API records consumed: 24" in text
            assert "Shared employer requests: 7 / 15" in text and "Production writes: False" in text
        else:
            assert output.read_text() == "private_report_ready=true\n"
    assert SYNTHETIC_LINK not in summary.read_text() and "synthetic-PRIVATE-RAW-NOT-JSON" not in summary.read_text()


@pytest.mark.parametrize("changes,expected", [({},0), ({"HEADCOUNT_CHECK":"true"},2),
    ({"EUROPE_REHEARSAL":"DE"},2), ({"GITHUB_ACTOR_ID":"1"},2),
    ({"FORM_CHECK":"true"},2), ({"KNOWN_BOARD_REVIEW":"true"},2)])
def test_optional_private_mode_exclusive_first_owner_preflight(changes,expected):
    key=crypto.generate_recipient_key()
    env={"PATH":str(Path(sys.executable).parent)+os.pathsep+"/usr/bin:/bin","PYTHONPATH":os.getcwd(),
         **CONTEXT,**MODES,"HEADCOUNT_CHECK":"false","EUROPE_REHEARSAL":"","SCOPES":"gem|fixture|US",
         "GITHUB_ACTOR_ID":"155632225","GITHUB_ACTOR":"NicoCipher","GITHUB_TRIGGERING_ACTOR":"NicoCipher",
         "PRIVATE_RECIPIENT":crypto.recipient_public_key(key),**changes}
    result=subprocess.run(["bash","-c",preflight_script()],env=env,capture_output=True,text=True,check=False,timeout=10)
    assert result.returncode==expected
    assert env["PRIVATE_RECIPIENT"] not in result.stdout+result.stderr


@pytest.mark.parametrize("state",["sealed","review_only","no_verified_rows","bad_cipher","bad_counts"])
def test_optional_workflow_summary_readies_only_exact_ciphertext(tmp_path,monkeypatch,capsys,state):
    key=crypto.generate_recipient_key()
    _,outputs=setup_summary(tmp_path,monkeypatch,key)
    path=tmp_path/"jobsift-optional-private-link-report.enc"
    count=0 if state in {"no_verified_rows","review_only"} else 1
    review=1 if state in {"review_only","bad_counts"} else 0
    report={"verified_candidates":count,"external_requests":3,"request_cap":3,"private_report_rows":count+review,
        "private_report_verified_rows":count,"private_report_review_rows":review,
        "private_report_status":"no_verified_rows" if state=="no_verified_rows" else "sealed","boards":[]}
    if state=="bad_counts": report["private_report_rows"]=1
    if state in {"sealed","bad_counts"}:path.write_bytes(ciphertext(key))
    elif state=="review_only":path.write_bytes(crypto.seal_private_link_report(crypto.recipient_public_key(key),(
        crypto.PrivateLinkRow("smartrecruiters","us",SYNTHETIC_LINK,"review",False),),run_id=RUN,attempt=1))
    elif state=="bad_cipher":path.write_text(SYNTHETIC_LINK)
    report_file=tmp_path/"aggregate.json";report_file.write_text(json.dumps(report))
    step=WORKFLOW.split("- name: Check exact optional employer publication",1)[1].split("- name: Search public sources",1)[0]
    script=step.split('python - "$report" <<\'PY\' >> "$GITHUB_STEP_SUMMARY" 2>/dev/null || { rc=$?; echo "Isolated summary incomplete." >&2; exit "$rc"; }\n',1)[1].split("\n          PY",1)[0]
    summary=tmp_path/"optional_summary.py";summary.write_text("\n".join(line[10:] for line in script.splitlines()))
    monkeypatch.setattr(sys,"argv",["summary",str(report_file)])
    if state in {"bad_cipher","bad_counts"}:
        with pytest.raises(ValueError):runpy.run_path(str(summary))
    else:runpy.run_path(str(summary))
    if state in {"sealed","review_only"}:assert outputs.read_text()=="optional_private_ready=true\n"
    else:assert not outputs.exists()
    assert SYNTHETIC_LINK not in capsys.readouterr().out
