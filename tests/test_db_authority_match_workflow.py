"""Exact embedded workflow scripts, synthetic URI/pins only: no network."""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/operator-client-provision.yml"
TEXT = WORKFLOW.read_text()
SCRIPTS = tuple(
    "\n".join(line[10:] for line in body.splitlines())
    for body in re.findall(r"          python3 -I - <<'PY'\n(.*?)\n          PY", TEXT, re.S)
)
DIRECT = "direct.fixture.invalid"
POOLER = "pooler.fixture.invalid"
PINS = {
    "DIRECT_HOST_SHA256": hashlib.sha256(DIRECT.encode()).hexdigest(),
    "POOLER_HOST_SHA256": hashlib.sha256(POOLER.encode()).hexdigest(),
}
SHA = "a" * 40
GUARD = {
    "APPROVED_SHA": SHA, "GITHUB_SHA": SHA, "GITHUB_WORKFLOW_SHA": SHA,
    "APPROVED_RUN_ID": "123", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_REPOSITORY": "NicoCipher/JobSift", "GITHUB_REPOSITORY_OWNER": "NicoCipher",
    "GITHUB_REPOSITORY_ID": "1356268330", "GITHUB_REPOSITORY_OWNER_ID": "155632225",
    "GITHUB_ACTOR_ID": "155632225",
    "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/diagnostic/db-authority-match-dec27",
    "GITHUB_WORKFLOW_REF": (
        "NicoCipher/JobSift/.github/workflows/operator-client-provision.yml@"
        "refs/heads/diagnostic/db-authority-match-dec27"
    ),
    "GITHUB_ACTOR": "NicoCipher", "TRIGGER_ACTOR": "NicoCipher", "GITHUB_JOB": "match",
}


def execute(index, env):
    # No inherited credentials, proxies, Python paths, or shared state.
    guard = (
        "import sys\n"
        "def deny_network(event, args):\n"
        "    if event.startswith(('socket.', 'subprocess.')):\n"
        "        raise AssertionError('network/process denied')\n"
        "sys.addaudithook(deny_network)\n"
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", guard + SCRIPTS[index]], env=env,
        capture_output=True, text=True, check=False, timeout=5,
    )


class AuthorityMatchWorkflowTests(unittest.TestCase):
    def test_exact_guard_required(self):
        result = execute(0, GUARD)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        for key in GUARD:
            with self.subTest(key=key):
                for wrong in ("", "synthetic-mismatch"):
                    result = execute(0, {**GUARD, key: wrong})
                    assert (result.returncode, result.stdout, result.stderr) == (3, "HELD\n", "")
                absent = {name: value for name, value in GUARD.items() if name != key}
                result = execute(0, absent)
                assert (result.returncode, result.stdout, result.stderr) == (3, "HELD\n", "")

    def check_uri(self, uri, expected, **pins):
        result = execute(1, {**PINS, **pins, "NEON_DATABASE_URL": uri})
        assert (result.returncode, result.stdout, result.stderr) == (
            3 if expected == "HELD" else 0, expected + "\n", "",
        )

    def test_exact_direct_and_pooler_pairs(self):
        for host in (DIRECT, POOLER):
            for name, expected in (("jobsift", "ORIGINAL_DB_MATCH"), ("neondb", "TEST_DB_MATCH")):
                for scheme in ("postgres", "postgresql"):
                    self.check_uri(
                        f"{scheme}://{name}_owner:synthetic%40marker@{host}:5432/{name}"
                        "?sslmode=require&channel_binding=require", expected,
                    )

    def test_unknown_mismatch_and_credential_options_held(self):
        prefix = f"postgresql://jobsift_owner:synthetic-marker@{DIRECT}"
        for uri in (
            "", f"{prefix}/neondb?sslmode=require",
            f"postgresql://neondb_owner:synthetic-marker@{DIRECT}/jobsift?sslmode=require",
            f"{prefix}/jobsift?sslmode=require&host=foreign.fixture.invalid",
            f"{prefix}/jobsift?sslmode=require&dbname=neondb",
            f"{prefix}/jobsift?sslmode=require&user=neondb_owner",
            f"{prefix}/jobsift?sslmode=require&sslmode=require",
            f"{prefix}/jobsift?sslmode=require#hidden",
            f"{prefix}:5433/jobsift?sslmode=require", f"{prefix}/jobsift",
            f"{prefix}/jobsift?sslmode=disable", f"{prefix}/jobsift?sslmode=require&options=secret",
            f"{prefix}/%6aobsift?sslmode=require", f"{prefix}/jobsift?sslmode=require ",
            f"{prefix.replace(DIRECT, DIRECT + '.foreign.invalid')}/jobsift?sslmode=require",
            f"{prefix.replace(DIRECT, DIRECT + ',foreign.invalid')}/jobsift?sslmode=require",
            f"{prefix.replace('synthetic-marker','bad%XX')}/jobsift?sslmode=require",
            f"{prefix.replace('synthetic-marker','bad@identity')}/jobsift?sslmode=require",
        ):
            self.check_uri(uri, "HELD")
        self.check_uri(f"{prefix}/jobsift?sslmode=require", "HELD", DIRECT_HOST_SHA256="")
        self.check_uri(f"{prefix}/jobsift?sslmode=require", "HELD",
                       POOLER_HOST_SHA256=PINS["DIRECT_HOST_SHA256"])

    def test_workflow_is_sterile_manual_and_branch_scoped(self):
        assert len(SCRIPTS) == 2
        assert "workflow_dispatch:" in TEXT and "inputs:" not in TEXT
        assert "schedule:" not in TEXT and "pull_request:" not in TEXT
        assert "environment: jobsift-db-authority-match-dec27" in TEXT
        assert "permissions: {}" in TEXT
        assert "github.run_attempt == 1" in TEXT
        assert TEXT.count("secrets.NEON_DATABASE_URL") == 1
        assert TEXT.index("Verify protected invocation") < TEXT.index("secrets.NEON_DATABASE_URL")
        assert "uses:" not in TEXT and "curl " not in TEXT and "pip " not in TEXT
        assert "socket" not in "\n".join(SCRIPTS) and "psycopg" not in TEXT
