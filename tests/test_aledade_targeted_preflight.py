"""Exact protected one-shot topology and no-network invocation preflight."""
from __future__ import annotations

import base64
import re
import subprocess
import sys
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/review-source-search.yml"
TEXT = WORKFLOW.read_text()
SCRIPTS = tuple("\n".join(line[10:] for line in body.splitlines())
                for body in re.findall(r"          python3 -I - <<'PY'\n(.*?)\n          PY", TEXT, re.S))
REF = "refs/heads/diagnostic/aledade-targeted-proof-once-dec27"
SHA = "a" * 40
ENV = {
    "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REPOSITORY": "NicoCipher/JobSift", "GITHUB_REPOSITORY_ID": "1356268330",
    "GITHUB_REPOSITORY_OWNER": "NicoCipher", "GITHUB_REPOSITORY_OWNER_ID": "155632225",
    "GITHUB_ACTOR_ID": "155632225", "GITHUB_ACTOR": "NicoCipher", "TRIGGER_ACTOR": "NicoCipher",
    "GITHUB_REF": REF, "GITHUB_WORKFLOW_REF": "NicoCipher/JobSift/.github/workflows/review-source-search.yml@" + REF,
    "GITHUB_JOB": "preflight", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "123",
    "GITHUB_SHA": SHA, "GITHUB_WORKFLOW_SHA": SHA, "EXPECTED_SHA": SHA,
    "PRIVATE_RECIPIENT": base64.urlsafe_b64encode(b"\x02" * 32).decode().rstrip("="),
}


def run_script(index, env):
    guard = (
        "import sys,time\n"
        "def deny_network(event,args):\n"
        "    if event.startswith(('socket.', 'subprocess.')):\n"
        "        raise AssertionError('network/process denied')\n"
        "def check_wait(seconds):\n"
        "    assert seconds == 120\n"
        "    print('synthetic wait validated')\n"
        "sys.addaudithook(deny_network)\n"
        "time.sleep=check_wait\n"
    )
    return subprocess.run([sys.executable, "-I", "-c", guard + SCRIPTS[index]],
                          env=env, capture_output=True, text=True, timeout=5, check=False)


class ProtectedPreflightTests(unittest.TestCase):
    def test_exact_public_invocation(self):
        result = run_script(0, ENV)
        assert result.returncode == 0 and result.stderr == ""
        assert "synthetic wait validated" in result.stdout
        for key in ENV:
            with self.subTest(key=key):
                result = run_script(0, {name: value for name, value in ENV.items() if name != key})
                assert (result.returncode, result.stdout, result.stderr) == (
                    3, "Bounded proof preflight held.\n", "",
                )
        for key in ("GITHUB_RUN_ATTEMPT", "GITHUB_REPOSITORY_ID", "GITHUB_ACTOR_ID",
                    "GITHUB_REPOSITORY_OWNER_ID", "GITHUB_WORKFLOW_REF", "EXPECTED_SHA",
                    "PRIVATE_RECIPIENT", "GITHUB_REF"):
            with self.subTest(key=key):
                result = run_script(0, {**ENV, key: "bad-fixture"})
                assert (result.returncode, result.stdout, result.stderr) == (
                    3, "Bounded proof preflight held.\n", "",
                )

    def test_protected_pin_must_exist_before_any_setup(self):
        expected = {**ENV, "EXPECTED_SHA": SHA, "GITHUB_JOB": "proof"}
        early = run_script(1, expected)
        assert (early.returncode, early.stdout, early.stderr) == (3, "Bounded proof held before setup.\n", "")
        wrong = run_script(1, {**expected, "APPROVED_RUN_ID": "124"})
        assert (wrong.returncode, wrong.stdout, wrong.stderr) == (3, "Bounded proof held before setup.\n", "")
        exact = run_script(1, {**expected, "APPROVED_RUN_ID": "123"})
        assert (exact.returncode, exact.stdout, exact.stderr) == (0, "", "")

    def test_proof_gate_depends_on_credential_free_preflight(self):
        preflight, proof = TEXT.split("  preflight:", 1)[1].split("\n  proof:", 1)
        assert "permissions: {}" in preflight and "environment:" not in preflight
        assert "secrets." not in preflight and "vars." not in preflight
        assert "checkout" not in preflight and "pip " not in preflight
        assert "HEADCOUNTLABS_API_KEY" not in preflight and "NEON" not in preflight
        assert "GOOGLE" not in preflight and "time.sleep(120)" in preflight
        assert "needs: preflight" in proof and "needs.preflight.result == 'success'" in proof
        assert proof.index("Verify exact saved protected run pin") < proof.index("actions/checkout")
        assert proof.index("Verify exact saved protected run pin") < proof.index("env -i")
        assert "HEADCOUNTLABS_API_KEY" not in proof
        assert "job_scout.aledade_targeted_hosted" in proof
        assert "NEON" not in proof and "GOOGLE" not in proof
        assert proof.count("actions/upload-artifact@v4") == 1
