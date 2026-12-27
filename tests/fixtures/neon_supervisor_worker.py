"""Sterile synthetic child used exclusively by loopback supervision tests."""

import json
import os
import socket
import sys
import tempfile
import time
import types
from pathlib import Path
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from job_scout.neon_counted_connector import CountedDatabaseBinding, CountedPostgresConnector
from job_scout.neon_counted_relay import RelayTarget
from job_scout.neon_guarded_schedule import GuardedScheduleLauncher, guarded_schedule_cli_prepare
from job_scout.neon_schedule_supervisor import receive_private_handoff
from job_scout.storage.postgres_connect import connect_postgres
from job_scout.storage.sqlite import SQLiteRepository


def main():
    # All real endpoints prohibited. Native/production driver not installed.
    original = socket.socket.connect
    resolver = socket.getaddrinfo

    def connect(sock, address):
        if sock.family != socket.AF_UNIX and (type(address) is not tuple or address[0] != "127.0.0.1"):
            raise AssertionError("external denied")
        return original(sock, address)

    def resolve(host, *args, **kwargs):
        if host != "127.0.0.1":
            raise AssertionError("external DNS denied")
        return resolver(host, *args, **kwargs)

    socket.socket.connect = connect
    socket.getaddrinfo = resolve
    if any(key.startswith("PG") or "NEON" in key or "TOKEN" in key for key in os.environ):
        return 2
    raw = sys.stdin.buffer.read(16385)
    # Actual synthetic test time carried by exact stable handoff; no real provider meter.
    from datetime import datetime
    before = datetime.fromisoformat(json.loads(raw)["before"])
    expected, dsn, clock, consume_once, digest = receive_private_handoff(raw, clock=lambda: before)
    mode = sys.argv[1]
    if mode == "overflow":
        sys.stdout.buffer.write(b"x" * 4097)
        sys.stdout.buffer.flush()
        return 1
    if mode == "wrong-binding":
        digest = "f" * 64
    os.environ["JOBSIFT_NEON_TRANSFER_GUARD"] = "true"
    rows = types.ModuleType("psycopg.rows")

    def row_factory(*_):
        raise AssertionError("synthetic only")

    rows.dict_row = row_factory
    package = types.ModuleType("psycopg")
    package.rows = rows
    sys.modules["psycopg"] = package
    sys.modules["psycopg.rows"] = rows

    with tempfile.TemporaryDirectory() as directory:
        ca = Path(directory) / "unused-ca"
        ca.write_text("synthetic")
        repo = SQLiteRepository(Path(directory) / "fixture.db")
        entered = Event()

        def factory(scope, receipt):
            if mode != "stuck":
                return lambda **_: None  # SQLite success fixture needs no controlled DB handle.

            def stuck_dial(*_):
                Path(sys.argv[2]).write_text("admitted-dial-entered")
                entered.set()
                Event().wait(60)  # Deliberately violates the trusted deadline in this fixture only.

            def stuck_driver(**kwargs):
                with socket.create_connection(("127.0.0.1", kwargs["port"]), timeout=2):
                    if not entered.wait(1):
                        raise RuntimeError("not admitted")
                Event().wait(60)

            return CountedPostgresConnector(binding=CountedDatabaseBinding(
                RelayTarget("synthetic.invalid", 5432), "fixture", "synthetic", dsn, str(ca)),
                reservation=receipt, deadline=time.monotonic() + 3, dial=stuck_dial, driver=stuck_driver)

        def repository_factory(_):
            if mode == "stuck":
                # Actual protected path. No real PostgreSQL connect occurs.
                connect_postgres("repository", dsn, row_factory=row_factory, autocommit=False, connect_timeout=5)
            return repo

        launcher = GuardedScheduleLauncher(expected, dsn, clock, consume_once, factory)
        decision = guarded_schedule_cli_prepare(launcher=launcher, database_url=dsn,
                                                max_lag_hours=expected.max_lag_hours,
                                                check_auto_proof_receipts=expected.check_auto_proof_receipts,
                                                repository_factory=repository_factory)
        if consume_once(expected, before) is not None:
            return 3
        print(json.dumps({"handoff_sha256": digest, "decision": decision}, separators=(",", ":")))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
