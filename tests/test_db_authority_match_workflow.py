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


def execute(index, env, *, fault=False):
    # No inherited credentials, proxies, Python paths, or shared state.
    guard = (
        "import sys\n"
        "def deny_network(event, args):\n"
        "    if event.startswith(('socket.', 'subprocess.')):\n"
        "        raise AssertionError('network/process denied')\n"
        "sys.addaudithook(deny_network)\n"
    )
    if fault:
        guard += (
            "import urllib.parse\n"
            "def injected_fault(*args, **kwargs):\n"
            "    raise RuntimeError('synthetic-private-canary')\n"
            "urllib.parse.urlsplit = injected_fault\n"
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
            0 if expected in {"ORIGINAL_DB_MATCH", "TEST_DB_MATCH"} else 3, expected + "\n", "",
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
        for uri, expected in (
            ("", "HELD_CONFIG_ABSENT"),
            ("   \n", "HELD_CONFIG_ABSENT"),
            (f"{prefix}/neondb?sslmode=require", "HELD_TEST_DB_ORIGINAL_ROLE"),
            (f"postgresql://neondb_owner:synthetic-marker@{DIRECT}/jobsift?sslmode=require", "HELD_ORIGINAL_DB_TEST_ROLE"),
            (f"{prefix}/jobsift?sslmode=require&host=foreign.fixture.invalid", "HELD_OPTIONS"),
            (f"{prefix}/jobsift?sslmode=require&dbname=neondb", "HELD_OPTIONS"),
            (f"{prefix}/jobsift?sslmode=require&user=neondb_owner", "HELD_OPTIONS"),
            (f"{prefix}/jobsift?sslmode=require&sslmode=require", "HELD_OPTIONS"),
            (f"{prefix}/jobsift?sslmode=require#hidden", "HELD_URI_SYNTAX"),
            (f"{prefix}:5433/jobsift?sslmode=require", "HELD_URI_SYNTAX"),
            (f"{prefix}/jobsift", "HELD_TLS"),
            (f"{prefix}/jobsift?sslmode=disable", "HELD_TLS"),
            (f"{prefix}/jobsift?sslmode=require&options=secret", "HELD_OPTIONS"),
            (f"{prefix}/%6aobsift?sslmode=require", "HELD_IDENTITY_ENCODING"),
            (f"{prefix}/jobsift?sslmode= require", "HELD_URI_SYNTAX"),
            (f"{prefix.replace(DIRECT, DIRECT + '.foreign.invalid')}/jobsift?sslmode=require", "HELD_HOST_MISMATCH"),
            (f"{prefix.replace(DIRECT, DIRECT + ',foreign.invalid')}/jobsift?sslmode=require", "HELD_URI_SYNTAX"),
            (f"{prefix.replace('synthetic-marker','bad%XX')}/jobsift?sslmode=require", "HELD_URI_SYNTAX"),
            (f"{prefix.replace('synthetic-marker','bad@identity')}/jobsift?sslmode=require", "HELD_URI_SYNTAX"),
        ):
            self.check_uri(uri, expected)
        valid = f"{prefix}/jobsift?sslmode=require"
        self.check_uri(valid, "HELD_PIN_ABSENT", DIRECT_HOST_SHA256="")
        self.check_uri(valid, "HELD_PIN_INVALID", POOLER_HOST_SHA256=PINS["DIRECT_HOST_SHA256"])
        self.check_uri(valid, "HELD_PIN_INVALID", POOLER_HOST_SHA256="synthetic-marker")
        self.check_uri("  \r\n" + valid + "\n\t", "ORIGINAL_DB_MATCH")

    def test_known_host_and_tls_precede_role_classification(self):
        for host in (DIRECT, POOLER):
            for name, role, expected in (
                ("jobsift", "neondb_owner", "HELD_ORIGINAL_DB_TEST_ROLE"),
                ("neondb", "jobsift_owner", "HELD_TEST_DB_ORIGINAL_ROLE"),
                ("jobsift", "other_fixture", "HELD_ORIGINAL_DB_OTHER_ROLE"),
                ("neondb", "other_fixture", "HELD_TEST_DB_OTHER_ROLE"),
                ("other_fixture", "jobsift_owner", "HELD_OTHER_DB"),
                ("other_fixture", "other_fixture", "HELD_OTHER_DB"),
                ("jobsift", "%6aobsift_owner", "HELD_IDENTITY_ENCODING"),
                ("%6aobsift", "jobsift_owner", "HELD_IDENTITY_ENCODING"),
            ):
                base = f"postgresql://{role}:synthetic-marker@{host}/{name}"
                self.check_uri(base + "?sslmode=require", expected)
                self.check_uri(base + "?sslmode=disable", "HELD_TLS")
                self.check_uri(base + "?sslmode=require&dbname=neondb", "HELD_OPTIONS")
                self.check_uri(base.replace(host, "foreign.fixture.invalid") + "?sslmode=require",
                               "HELD_HOST_MISMATCH")

    def test_unknown_exception_is_static_and_has_no_leak(self):
        result = execute(1, {**PINS, "NEON_DATABASE_URL":
                              f"postgresql://jobsift_owner:synthetic-marker@{DIRECT}/jobsift?sslmode=require"},
                         fault=True)
        assert (result.returncode, result.stdout, result.stderr) == (3, "HELD_UNKNOWN\n", "")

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
