"""Actual schedule-prepare CLI using only a synthetic operation launcher."""
import sys
from dataclasses import replace
from datetime import timedelta

import psycopg
import pytest
from psycopg.rows import dict_row
from test_neon_guarded_schedule import SCOPE as PRECONNECT_SCOPE
from test_neon_guarded_schedule import FakeAuthority
from test_neon_transfer_budget import EVIDENCE, NOW
from test_postgres_connector_seam import DSN, GUARD, FakeRaw

from job_scout import inventory_refresh
from job_scout.github_run_authority import _REPOSITORY_ID
from job_scout.neon_guarded_schedule import GuardedScheduleLauncher
from job_scout.storage.postgres_connect import connect_postgres
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore

SCOPE = replace(PRECONNECT_SCOPE, repository_id=str(_REPOSITORY_ID))


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "postgres")
    monkeypatch.setenv("NEON_DATABASE_URL", DSN)
    monkeypatch.setenv(GUARD, "true")

    def forbidden(*_args, **_kwargs):
        pytest.fail("Legacy raw driver bypass")

    monkeypatch.setattr(psycopg, "connect", forbidden)


def cli_args(tmp_path, *, max_lag=24, proof=False):
    return [
        "fixture", "schedule-prepare", "--database", str(tmp_path / "unused.db"),
        "--output", str(tmp_path / "decision.json"),
        "--recovery-output", str(tmp_path / "recovery.json"),
        "--max-lag-hours", str(max_lag),
        *(["--check-auto-proof-receipts"] if proof else []),
    ]


class SchedulerRaw(FakeRaw):
    def fetchone(self):
        if "last_completed_cohort FROM inventory_refresh_schedule_state" in self.statement:
            return {"last_completed_cohort": InventoryRefreshScheduleStore.cohort_for(NOW) - 1}
        return super().fetchone()


class SyntheticLauncher:
    """One-process fake receipt/driver; never a hosted or wire-budget authority."""

    def __init__(self, *, expected=SCOPE, evidence=None):
        self.authority = FakeAuthority(
            expected, evidence=evidence or replace(EVIDENCE, used_bytes=0, outstanding_bytes=0),
        )
        self.now = NOW
        self.expected = expected
        self.factory_calls = []
        self.connections = []

    def controlled_connector_factory(self, expected, reservation):
        assert expected == self.expected == reservation.envelope
        assert self.authority.consumed
        self.factory_calls.append(reservation)

        def connect(*, site, database_url, **kwargs):
            assert site == "repository" and database_url == DSN
            assert kwargs == {"row_factory": dict_row, "autocommit": False, "connect_timeout": 5}
            raw = SchedulerRaw()
            self.connections.append((reservation.reservation_id, raw))
            return raw

        return connect

    def launcher(self, **changes):
        return replace(GuardedScheduleLauncher(
            self.expected, DSN, lambda: self.now, self.authority.consume_once,
            self.controlled_connector_factory,
        ), **changes)


def assert_failed(monkeypatch, capsys, tmp_path, launcher, *, args=None):
    monkeypatch.setattr(sys, "argv", args or cli_args(tmp_path))
    with pytest.raises(SystemExit) as failure:
        inventory_refresh.main(guarded_schedule_authority=launcher)
    assert failure.value.code == 2
    output = capsys.readouterr()
    assert ("schedule" in output.err and "admission held" in output.err) or "reserved scheduler operation failed" in output.err
    assert DSN not in output.err + output.out and "private-canary" not in output.err + output.out
    assert not (tmp_path / "decision.json").exists()
    assert not (tmp_path / "recovery.json").exists()


def test_actual_cli_multiple_connections_under_exact_one_consumed_reservation(monkeypatch, tmp_path, capsys):
    import json

    fixture = SyntheticLauncher()
    monkeypatch.setattr(sys, "argv", cli_args(tmp_path))
    inventory_refresh.main(guarded_schedule_authority=fixture.launcher())
    assert fixture.authority.calls == len(fixture.authority.consumed) == len(fixture.factory_calls) == 1
    assert len(fixture.connections) == 4  # constructor, schedule store, recovery, due decision
    assert {receipt for receipt, _ in fixture.connections} == {fixture.factory_calls[0].reservation_id}
    assert all(raw.events[-2:] == [("commit",), ("close",)] for _, raw in fixture.connections)
    payload = json.loads((tmp_path / "decision.json").read_text())
    assert json.loads(capsys.readouterr().out) == payload
    assert payload["should_run"] and payload["cohort"] == InventoryRefreshScheduleStore.cohort_for(NOW)
    assert json.loads((tmp_path / "recovery.json").read_text())["reason"] == "within_lag_limit"
    # Replayed operation cannot acquire a second adapter or connection.
    (tmp_path / "decision.json").unlink()
    (tmp_path / "recovery.json").unlink()
    assert_failed(monkeypatch, capsys, tmp_path, fixture.launcher())
    assert len(fixture.connections) == 4 and len(fixture.factory_calls) == 1
    # Bound context is gone even after successful operation.
    with pytest.raises(RuntimeError, match="Postgres transfer admission held"):
        connect_postgres("repository", DSN)


@pytest.mark.parametrize("case", [
    "absent", "invalid_mode", "disabled_mode", "backend", "missing_target", "wrong_target",
    "wrong_lag", "wrong_proof", "wrong_operation", "foreign_attempt", "foreign_workflow", "foreign_repository",
    "stale_meter", "expired_scope", "bad_ack", "no_factory",
])
def test_cli_rejects_unavailable_or_mismatched_authority_before_factory(monkeypatch, tmp_path, capsys, case):
    fixture = SyntheticLauncher()
    launcher = fixture.launcher()
    args = cli_args(tmp_path)
    if case == "absent":
        launcher = None
    elif case == "invalid_mode":
        monkeypatch.setenv(GUARD, "unknown")
    elif case == "disabled_mode":
        monkeypatch.setenv(GUARD, "false")
    elif case == "backend":
        monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite")
    elif case == "missing_target":
        monkeypatch.delenv("NEON_DATABASE_URL")
    elif case == "wrong_target":
        monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://synthetic.invalid/other")
    elif case == "wrong_lag":
        args = cli_args(tmp_path, max_lag=25)
    elif case == "wrong_proof":
        args = cli_args(tmp_path, proof=True)
    elif case == "wrong_operation":
        launcher = fixture.launcher(expected=replace(SCOPE, operation="promotion"))
    elif case == "foreign_attempt":
        launcher = fixture.launcher(expected=replace(SCOPE, run_attempt=2))
    elif case == "foreign_workflow":
        launcher = fixture.launcher(expected=replace(SCOPE, workflow_path=".github/workflows/other.yml"))
    elif case == "foreign_repository":
        launcher = fixture.launcher(expected=replace(SCOPE, repository_id="12345"))
    elif case == "stale_meter":
        fixture.authority.evidence = replace(EVIDENCE, metadata_updated_at=NOW - timedelta(hours=1))
    elif case == "expired_scope":
        fixture.now = SCOPE.operation_deadline
    elif case == "bad_ack":
        def wrong_receipt(scope, now):
            receipt = fixture.authority.consume_once(scope, now)
            return replace(receipt, reserved_bytes=receipt.reserved_bytes - 1)
        launcher = fixture.launcher(consume_once=wrong_receipt)
    elif case == "no_factory":
        launcher = fixture.launcher(controlled_connector_factory=None)

    def forbidden(*_a, **_k):
        pytest.fail("Repository factory invoked under invalid operation")

    monkeypatch.setattr(inventory_refresh, "create_repository", forbidden)
    assert_failed(monkeypatch, capsys, tmp_path, launcher, args=args)
    assert not fixture.factory_calls and not fixture.connections


@pytest.mark.parametrize("case", ["role", "target", "autocommit", "timeout", "expired", "regressed"])
def test_bound_connection_rejects_changed_scope_before_controlled_driver(monkeypatch, tmp_path, capsys, case):
    fixture = SyntheticLauncher()

    def attempt_wrong_connect(*_a, **_k):
        site, target = "repository", DSN
        kwargs = {"row_factory": dict_row, "autocommit": False, "connect_timeout": 5}
        if case == "role":
            site = "read_service"
        elif case == "target":
            target = "postgresql://synthetic.invalid/other"
        elif case == "autocommit":
            kwargs["autocommit"] = 0  # Bool-shaped numeric cannot borrow authority.
        elif case == "timeout":
            kwargs["connect_timeout"] = 5.0
        elif case == "expired":
            fixture.now = SCOPE.operation_deadline
        elif case == "regressed":
            fixture.now -= timedelta(seconds=1)
        return connect_postgres(site, target, **kwargs)

    monkeypatch.setattr(inventory_refresh, "create_repository", attempt_wrong_connect)
    assert_failed(monkeypatch, capsys, tmp_path, fixture.launcher())
    assert len(fixture.authority.consumed) == 1
    assert len(fixture.factory_calls) == 1
    assert not fixture.connections
    assert_failed(monkeypatch, capsys, tmp_path, fixture.launcher())
    assert not fixture.connections  # uncertain reserved debit never released/retried


def test_other_cli_command_cannot_borrow_schedule_launcher(monkeypatch, tmp_path, capsys):
    fixture = SyntheticLauncher()
    args = ["fixture", "schedule-next", "--database", str(tmp_path / "unused.db"),
            "--output", str(tmp_path / "decision.json")]
    assert_failed(monkeypatch, capsys, tmp_path, fixture.launcher(), args=args)
    assert not fixture.authority.calls and not fixture.factory_calls and not fixture.connections


def test_guard_off_actual_cli_retains_existing_repository_path(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv(GUARD)
    calls = []

    def driver(url, **kwargs):
        assert url == DSN and kwargs == {"row_factory": dict_row, "autocommit": False, "connect_timeout": 5}
        calls.append(url)
        # Existing actual default-off schedule semantics use actual invocation time.
        raw = SchedulerRaw()
        raw.fetchone = lambda: (
            {"last_completed_cohort": 10**8}
            if "last_completed_cohort FROM inventory_refresh_schedule_state" in raw.statement
            else SchedulerRaw.fetchone(raw)
        )
        return raw

    monkeypatch.setattr(psycopg, "connect", driver)
    monkeypatch.setattr(sys, "argv", cli_args(tmp_path))
    inventory_refresh.main()
    assert len(calls) == 4
    assert '"should_run": false' in capsys.readouterr().out



def test_expiry_after_first_connection_keeps_whole_reservation_and_holds_later_calls(monkeypatch, tmp_path, capsys):
    fixture = SyntheticLauncher()
    original_factory = fixture.controlled_connector_factory

    def factory(expected, reservation):
        original = original_factory(expected, reservation)
        def connect(**kwargs):
            raw = original(**kwargs)
            fixture.now = SCOPE.operation_deadline
            return raw
        return connect

    launcher = fixture.launcher(controlled_connector_factory=factory)
    assert_failed(monkeypatch, capsys, tmp_path, launcher)
    assert fixture.authority.calls == len(fixture.authority.consumed) == len(fixture.factory_calls) == 1
    assert len(fixture.connections) == 1
    # Constructor completed safely, next connection was denied; no refund.
    assert fixture.connections[0][1].events[-2:] == [("commit",), ("close",)]
    assert_failed(monkeypatch, capsys, tmp_path, launcher)
    assert len(fixture.connections) == 1
