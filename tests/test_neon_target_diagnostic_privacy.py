"""Run the embedded diagnostic with synthetic connection metadata only."""
import os
import runpy
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from types import ModuleType, SimpleNamespace

import pytest

WORKFLOW = Path(".github/workflows/diagnose-neon-target.yml")
PRIVATE = {
    "url": "postgresql://role-ZZ:password-ZZ@secret-host-ZZ.example/private-db-ZZ",
    "host": "secret-host-ZZ.example", "dbname": "private-db-ZZ", "role": "role-ZZ",
    "schema": "schema-ZZ", "error": "raw-error-ZZ password-ZZ",
}


def run_diagnostic(monkeypatch, scenario, capsys, tmp_path, *, guard_mode=None):
    fake = ModuleType("psycopg")
    rows = ModuleType("psycopg.rows")
    rows.dict_row = object()
    calls = []
    row = {
        "database_name": PRIVATE["dbname"], "role_name": PRIVATE["role"],
        "current_schema": PRIVATE["schema"], "search_path": f'"{PRIVATE["role"]}",{PRIVATE["schema"]}',
        "schedule_state_table": "schedule-private-ZZ", "recovery_audit_table": None,
    }
    if scenario == "match_public":
        row.update(current_schema="public", recovery_audit_table="audit-private-ZZ")
    elif scenario == "identity_mismatch":
        row.update(database_name="different-private-db-ZZ", role_name="different-private-role-ZZ")
    elif scenario == "malformed_row":
        row = None

    class Connection:
        info = SimpleNamespace(host=PRIVATE["host"], port=5432, dbname=PRIVATE["dbname"], user=PRIVATE["role"])

        def __enter__(self):
            return self

        def __exit__(self, *_):
            if scenario == "exit_error":
                raise RuntimeError(PRIVATE["error"])
            return False

        def execute(self, query):
            calls.append("metadata")
            assert "SELECT" in query
            if scenario == "query_error":
                raise RuntimeError(PRIVATE["error"])
            return SimpleNamespace(fetchone=lambda: row)

    def connect(url, **kwargs):
        calls.append("connect")
        assert url == PRIVATE["url"]
        assert kwargs == {"connect_timeout": 10, "row_factory": rows.dict_row}
        if scenario == "connect_error":
            raise RuntimeError(PRIVATE["error"])
        return Connection()

    fake.connect = connect
    monkeypatch.setitem(sys.modules, "psycopg", fake)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows)
    monkeypatch.setenv("NEON_DATABASE_URL", PRIVATE["url"] if scenario != "missing" else "")
    guard = "JOBSIFT_NEON_TRANSFER_GUARD"
    if guard_mode is None:
        monkeypatch.delenv(guard, raising=False)
    else:
        monkeypatch.setenv(guard, guard_mode)
    held = guard_mode not in {None, "false"}
    script = WORKFLOW.read_text().split("python - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
    code = "\n".join(line[10:] for line in script.splitlines())
    diagnostic = tmp_path / "diagnostic.py"
    diagnostic.write_text(code)
    failed = held or scenario in {"connect_error", "query_error", "malformed_row", "exit_error", "missing"}
    if failed:
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(diagnostic))
        error = str(exc.value)
    else:
        runpy.run_path(str(diagnostic))
        error = ""
    captured = capsys.readouterr()
    output = captured.out + captured.err + error
    for secret in (*PRIVATE.values(), "different-private-db-ZZ", "different-private-role-ZZ",
                   "password-ZZ", "schedule-private-ZZ", "audit-private-ZZ", "5432"):
        assert secret not in output
    expected_calls = [] if held or scenario == "missing" else ["connect"] if scenario == "connect_error" else ["connect", "metadata"]
    assert calls == expected_calls
    assert os.environ["NEON_DATABASE_URL"] == (PRIVATE["url"] if scenario != "missing" else "")
    return output


@pytest.mark.parametrize("scenario", ["match_public", "default", "identity_mismatch"])
def test_connection_metadata_is_categorical(monkeypatch, capsys, scenario, tmp_path):
    output = run_diagnostic(monkeypatch, scenario, capsys, tmp_path)
    assert "connection=reachable" in output and "metadata_read=ok" in output
    agrees = "no" if scenario == "identity_mismatch" else "yes"
    assert f"database_identity_agrees={agrees}" in output and f"role_identity_agrees={agrees}" in output
    assert f"active_schema_is_public={'yes' if scenario == 'match_public' else 'no'}" in output
    assert "schedule_state_table=present" in output
    assert f"recovery_audit_table={'present' if scenario == 'match_public' else 'missing'}" in output


@pytest.mark.parametrize("scenario", ["connect_error", "query_error", "malformed_row", "exit_error", "missing"])
def test_diagnostic_failure_stays_nonzero_without_raw_error(monkeypatch, capsys, scenario, tmp_path):
    output = run_diagnostic(monkeypatch, scenario, capsys, tmp_path)
    assert "metadata_read=ok" not in output
    if scenario == "missing":
        assert "NEON_DATABASE_URL is not configured" in output
    elif scenario == "connect_error":
        assert "Neon connection diagnostic failed." in output
    else:
        assert "Neon metadata diagnostic failed." in output


@pytest.mark.parametrize("guard_mode", ["true", "", "TRUE", "unknown"])
@pytest.mark.parametrize("scenario", ["match_public", "missing"])
def test_inline_diagnostic_guard_holds_before_driver_or_target_read(monkeypatch, capsys, guard_mode, scenario, tmp_path):
    output = run_diagnostic(monkeypatch, scenario, capsys, tmp_path, guard_mode=guard_mode)
    assert output == "Postgres transfer admission held"


def test_explicit_false_preserves_default_inline_diagnostic(monkeypatch, capsys, tmp_path):
    default = run_diagnostic(monkeypatch, "match_public", capsys, tmp_path)
    assert run_diagnostic(monkeypatch, "match_public", capsys, tmp_path, guard_mode="false") == default


@pytest.mark.parametrize("guard_mode", [None, "false", "true", "", "TRUE", "unknown"])
@pytest.mark.parametrize("driver_rc", [0, 7])
def test_actual_hosted_shell_guard_holds_before_install_and_preserves_legacy_exit(tmp_path, guard_mode, driver_rc):
    shell = dedent(WORKFLOW.read_text().split("  inspect:\n", 1)[1].split("        run: |\n", 1)[1])
    fake_python = tmp_path / "python"
    fake_python.write_text("""#!/usr/bin/env bash
set -eu
case "$1" in
  -m) printf 'install\n' >> "$CALL_LOG";;
  -) printf 'inline\n' >> "$CALL_LOG"; cat >/dev/null; exit "$DRIVER_RC";;
  *) exit 99;;
esac
""")
    fake_python.chmod(0o755)
    log = tmp_path / "calls"
    env = {"PATH": f"{tmp_path}:{os.defpath}", "CALL_LOG": str(log), "DRIVER_RC": str(driver_rc),
           "NEON_DATABASE_URL": PRIVATE["url"]}
    if guard_mode is not None:
        env["JOBSIFT_NEON_TRANSFER_GUARD"] = guard_mode
    result = subprocess.run(["bash", "-eu", "-c", shell], env=env, check=False,
                            capture_output=True, text=True)
    if guard_mode in {None, "false"}:
        assert result.returncode == driver_rc
        assert log.read_text() == "install\ninline\n"
        assert result.stderr == ""
    else:
        assert result.returncode == 1
        assert not log.exists()
        assert result.stderr == "Postgres transfer admission held\n"
    assert result.stdout == ""
    assert PRIVATE["url"] not in result.stdout + result.stderr
