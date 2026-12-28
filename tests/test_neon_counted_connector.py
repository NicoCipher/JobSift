"""Actual scoped connector seam and native libpq synthetic TLS, loopback only."""

import ctypes
import os
import ssl
import struct
import sys
import threading
import time
import types
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import test_neon_counted_libpq_loopback as native
from test_neon_shared_transfer_journal import EVIDENCE, NOW, SCHEDULE

from job_scout.neon_counted_connector import CountedDatabaseBinding, CountedPostgresConnector
from job_scout.neon_counted_relay import RelayHeld, RelayTarget
from job_scout.neon_guarded_schedule import (
    ConsumedScheduleReservation,
    GuardedScheduleLauncher,
    ScheduleAdmissionHeld,
    guarded_schedule_cli_prepare,
)
from job_scout.storage.postgres_connect import NeonTransferAdmissionHeld, connect_postgres
from job_scout.storage.sqlite import SQLiteRepository

DSN = f"postgresql://synthetic:fake@{native.HOST}/fixture?sslmode=require"
TARGET = RelayTarget(native.HOST, 5432)


def row_factory(*_):
    raise AssertionError("not a psycopg driver")


class NativeConnection:
    def __init__(self, pq, pointer):
        self.pq, self.pointer = pq, pointer

    @property
    def closed(self):
        return self.pointer is None

    @property
    def broken(self):
        return self.closed or self.pq.PQstatus(self.pointer) != 0

    @property
    def info(self):
        return types.SimpleNamespace(transaction_status=self.pq.PQtransactionStatus(self.pointer))

    def close(self):
        self.pq.PQfinish(self.pointer)
        self.pointer = None


class CountedConnectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        native.NativeLoopbackRelayTests.setUpClass.__func__(cls)
        cls.pq.PQtransactionStatus.argtypes = [ctypes.c_void_p]
        cls.pq.PQtransactionStatus.restype = ctypes.c_int

    def setUp(self):
        native.NativeLoopbackRelayTests.setUp(self)
        env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
        env["JOBSIFT_NEON_TRANSFER_GUARD"] = "true"
        scope = patch.dict(os.environ, env, clear=True)
        scope.start()
        self.addCleanup(scope.stop)
        self.scope = replace(SCHEDULE, operation_ceiling_bytes=100000)
        self.binding = CountedDatabaseBinding(TARGET, "fixture", "synthetic", DSN, str(self.ca))
        self.reservation = ConsumedScheduleReservation(self.scope, EVIDENCE, str(uuid4()),
                                                       "b" * 64, NOW, 100000, "consumed")
        self.driver_calls, self.dials, self.events = [], [], []

    listener = native.NativeLoopbackRelayTests.listener

    def driver(self, **kwargs):
        self.driver_calls.append(set(kwargs))
        self.assertEqual(kwargs.pop("row_factory"), row_factory)
        self.assertIs(kwargs.pop("autocommit"), False)
        self.assertEqual(kwargs["host"], native.HOST)
        self.assertEqual(kwargs["hostaddr"], native.LOOPBACK)
        self.assertEqual(kwargs["sslmode"], "verify-full")
        self.assertEqual(kwargs["dbname"], "fixture")
        self.assertEqual(kwargs["user"], "synthetic")
        self.assertEqual(kwargs["sslcertmode"], "disable")
        self.assertEqual(kwargs["passfile"], os.devnull)
        data = {key.encode(): str(value).encode() for key, value in kwargs.items()}
        keys = (ctypes.c_char_p * (len(data) + 1))(*data, None)
        values = (ctypes.c_char_p * (len(data) + 1))(*data.values(), None)
        conn = self.pq.PQconnectdbParams(keys, values, 0)
        if not conn or self.pq.PQstatus(conn) != 0:
            if conn:
                self.pq.PQfinish(conn)
            raise RuntimeError("synthetic native connection failed")
        self.assertEqual(self.pq.PQsslInUse(conn), 1)
        return NativeConnection(self.pq, conn)

    def backend(self, *, allow_cancellation=False):
        import socket

        upstream = self.listener()

        def serve():
            ready_sent = False
            try:
                raw, _ = upstream.accept()
                with raw:
                    raw.settimeout(4)
                    if native.recv_exact(raw, 8) != struct.pack("!II", 8, 80877103):
                        raise ValueError("SSL required")
                    raw.sendall(b"S")
                    with self.context.wrap_socket(raw, server_side=True) as tls:
                        size = struct.unpack("!I", native.recv_exact(tls, 4))[0]
                        if not 8 <= size <= 4096:
                            raise ValueError("bad startup size")
                        if not native.recv_exact(tls, size - 4).startswith(struct.pack("!I", 196608)):
                            raise ValueError("bad startup protocol")
                        self.events.append("startup")
                        tls.sendall(native.message(b"R", struct.pack("!I", 0)) +
                                    native.message(b"S", b"server_version\x0017.12\x00") +
                                    native.message(b"Z", b"I"))
                        ready_sent = True
                        if native.incoming(tls) != (b"X", b"") or tls.recv(1) != b"":
                            raise ValueError("bad termination")
                        self.events.append("finished")
            except (EOFError, ConnectionResetError, ssl.SSLEOFError):
                self.events.append("cancelled" if allow_cancellation and ready_sent else "held")
            except (OSError, ValueError):
                # A timeout or malformed wire frame is never clean cancellation.
                self.events.append("held")

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)

        def dial(target, timeout):
            self.assertEqual(target, TARGET)
            self.dials.append(target)
            return socket.create_connection((native.LOOPBACK, upstream.getsockname()[1]), timeout=timeout)

        return dial, thread

    def connector(self, *, dial=None, binding=None, reservation=None):
        def denied(*_):
            self.fail("unexpected physical dial")
        return CountedPostgresConnector(binding=binding or self.binding,
                                        reservation=reservation or self.reservation,
                                        deadline=time.monotonic() + 15,
                                        dial=dial or denied, driver=self.driver)

    def execute(self, connector_factory, *, receipt=True, repository_factory, clock=lambda: NOW):
        # Use real scheduler CLI admission and existing repository connector.
        # Local runner has no psycopg package, so only its rows import is shimmed;
        # the driver itself is actual libpq. Nothing calls psycopg.connect.
        rows = types.ModuleType("psycopg.rows")
        rows.dict_row = row_factory
        package = types.ModuleType("psycopg")
        package.rows = rows
        launcher = GuardedScheduleLauncher(self.scope, DSN, clock,
                                           lambda *_: self.reservation if receipt else None,
                                           connector_factory)
        with patch.dict(sys.modules, {"psycopg": package, "psycopg.rows": rows}):
            return guarded_schedule_cli_prepare(launcher=launcher, database_url=DSN,
                                                max_lag_hours=24, check_auto_proof_receipts=False,
                                                repository_factory=repository_factory)

    def test_actual_scheduler_guard_to_native_tls_adapter(self):
        dial, peer = self.backend()
        adapter = self.connector(dial=dial)
        with TemporaryDirectory() as temp:
            repo = SQLiteRepository(Path(temp) / "fixture.db")

            def factory(_scope):
                for _ in range(5):
                    logical = connect_postgres("repository", DSN, row_factory=row_factory,
                                               autocommit=False, connect_timeout=5)
                    logical.close()
                return repo

            self.execute(lambda *_: adapter, repository_factory=factory)
        peer.join(5)
        self.assertEqual(self.events, ["startup", "finished"])
        self.assertEqual(len(self.dials), 1)
        self.assertEqual(len(self.driver_calls), 1)
        self.assertEqual(adapter.counters[0], 1)
        self.assertGreater(sum(adapter.counters[1:]), 1000)
        with self.assertRaises(NeonTransferAdmissionHeld):
            connect_postgres("repository", DSN, legacy_connect=lambda *_: self.fail("direct bypass"))
        self.assertEqual(len(self.dials), 1)

    def test_preparation_exact_native_seam_reuses_one_physical_tls_connection(self):
        from test_neon_provider_backed_preparation_receipt import fixture

        from job_scout.neon_provider_backed_preparation import (
            ConsumedProviderPreparation,
            _PreparationTransport,
        )
        from job_scout.storage import postgres_connect as seam
        from job_scout.storage.countable_repository_session import (
            SequentialCountedRepositorySession,
        )

        scope,approval,_,_,_=fixture("append_one")
        receipt=ConsumedProviderPreparation(scope,"b"*64,NOW,approval.reservation_id)
        dial,peer=self.backend()
        def stage_driver(**params):
            with self.assertRaises(NeonTransferAdmissionHeld):
                seam.connect_counted_provider_relay(**params)
            with self.assertRaises(NeonTransferAdmissionHeld):
                seam.connect_counted_resume_relay(**params)
            return seam.connect_counted_preparation_relay(**params)
        transport=_PreparationTransport(binding=self.binding,scope=scope,receipt=receipt,
            deadline=time.monotonic()+15,dial=dial,driver=stage_driver,clock=time.monotonic)
        session=SequentialCountedRepositorySession(controlled_connector=transport,database_url=DSN,
            row_factory=row_factory,clock=lambda:NOW,deadline=NOW+timedelta(minutes=1),max_leases=2)
        with patch.object(seam,"_native_connect",self.driver),transport,session:
            for _ in range(2):
                logical=connect_postgres("repository",DSN,row_factory=row_factory,autocommit=False,connect_timeout=5)
                logical.close()
            self.assertEqual(session._leases,2)
        peer.join(5)
        self.assertEqual(self.events,["startup","finished"])
        self.assertEqual(len(self.dials),1)
        self.assertEqual(len(self.driver_calls),1)
        self.assertEqual(transport.counters[0],1)
        self.assertGreater(sum(transport.counters[1:]),1000)

    def test_resume_exact_native_seam_rejects_other_scopes_and_uses_one_tls_connection(self):
        from test_neon_review_resume_runtime import fixture

        from job_scout.neon_review_resume_runtime import ConsumedResume, _ResumeTransport
        from job_scout.storage import postgres_connect as seam
        from job_scout.storage.countable_repository_session import (
            SequentialCountedRepositorySession,
        )

        scope,approval,_,_,_,_=fixture()
        receipt=ConsumedResume(scope,"b"*64,NOW,approval.reservation_id)
        dial,peer=self.backend()
        def resume_driver(**params):
            with self.assertRaises(NeonTransferAdmissionHeld):
                seam.connect_counted_provider_relay(**params)
            with self.assertRaises(NeonTransferAdmissionHeld):
                seam.connect_counted_preparation_relay(**params)
            return seam.connect_counted_resume_relay(**params)
        transport=_ResumeTransport(binding=self.binding,scope=scope,receipt=receipt,
            deadline=time.monotonic()+15,dial=dial,driver=resume_driver,clock=time.monotonic)
        session=SequentialCountedRepositorySession(controlled_connector=transport,database_url=DSN,
            row_factory=row_factory,clock=lambda:NOW,deadline=NOW+timedelta(minutes=1),max_leases=2)
        with patch.object(seam,"_native_connect",self.driver),transport,session:
            for _ in range(2):
                logical=connect_postgres("repository",DSN,row_factory=row_factory,autocommit=False,connect_timeout=5)
                logical.close()
            self.assertEqual(session._leases,2)
        peer.join(5)
        self.assertEqual(self.events,["startup","finished"])
        self.assertEqual(len(self.dials),1)
        self.assertEqual(len(self.driver_calls),1)
        self.assertEqual(transport.counters[0],1)
        self.assertGreater(sum(transport.counters[1:]),1000)

    def test_scheduler_ninth_lease_holds_without_reconnect(self):
        dial, peer = self.backend(allow_cancellation=True)
        adapter = self.connector(dial=dial)

        def factory(_scope):
            for _ in range(9):
                logical = connect_postgres("repository", DSN, row_factory=row_factory,
                                           autocommit=False, connect_timeout=5)
                logical.close()
            self.fail("ninth lease should hold")

        with self.assertRaises(ScheduleAdmissionHeld):
            self.execute(lambda *_: adapter, repository_factory=factory)
        peer.join(5)
        self.assertEqual(len(self.dials), 1)
        self.assertEqual(len(self.driver_calls), 1)
        # On a rejected lease the counted relay is intentionally cancelled;
        # libpq's shutdown frame may or may not reach the peer first.
        self.assertFalse(peer.is_alive())
        self.assertIn(self.events, (["startup", "finished"], ["startup", "cancelled"]))
        self.assertEqual(adapter.counters[0], 1)
        self.assertLessEqual(sum(adapter.counters[1:]), self.reservation.reserved_bytes)
        with self.assertRaises(RelayHeld), adapter:
            self.fail("rejected operation reopened")
        self.assertEqual(len(self.dials), 1)
        self.assertEqual(len(self.driver_calls), 1)

    def test_scheduler_regressed_clock_holds_reused_session(self):
        dial, peer = self.backend(allow_cancellation=True)
        adapter = self.connector(dial=dial)
        moment = [NOW]

        def factory(_scope):
            logical = connect_postgres("repository", DSN, row_factory=row_factory,
                                       autocommit=False, connect_timeout=5)
            logical.close()
            moment[0] = NOW - timedelta(seconds=1)
            connect_postgres("repository", DSN, row_factory=row_factory,
                             autocommit=False, connect_timeout=5)
            self.fail("clock regression should hold")

        with self.assertRaises(ScheduleAdmissionHeld):
            self.execute(lambda *_: adapter, repository_factory=factory, clock=lambda: moment[0])
        peer.join(5)
        self.assertEqual(len(self.dials), 1)
        self.assertEqual(len(self.driver_calls), 1)
        # On a rejected lease the counted relay is intentionally cancelled;
        # libpq's shutdown frame may or may not reach the peer first.
        self.assertFalse(peer.is_alive())
        self.assertIn(self.events, (["startup", "finished"], ["startup", "cancelled"]))
        self.assertEqual(adapter.counters[0], 1)
        self.assertLessEqual(sum(adapter.counters[1:]), self.reservation.reserved_bytes)
        with self.assertRaises(RelayHeld), adapter:
            self.fail("rejected operation reopened")
        self.assertEqual(len(self.dials), 1)
        self.assertEqual(len(self.driver_calls), 1)

    def test_direct_adapter_aggregates_two_native_connections(self):
        first_dial, first_peer = self.backend()
        second_dial, second_peer = self.backend()
        dialers = iter((first_dial, second_dial))
        adapter = self.connector(dial=lambda *args: next(dialers)(*args))
        counts = []
        adapter.bind(self.scope, self.reservation, NOW)
        with adapter:
            for _ in range(2):
                raw = adapter(site="repository", database_url=DSN, row_factory=row_factory,
                              autocommit=False, connect_timeout=5)
                raw.close()
                counts.append(adapter.counters)
        first_peer.join(5)
        second_peer.join(5)
        self.assertEqual(self.events, ["startup", "finished", "startup", "finished"])
        self.assertEqual(len(self.dials), 2)
        self.assertEqual(len(self.driver_calls), 2)
        self.assertEqual(adapter.counters[0], 2)
        self.assertGreater(sum(adapter.counters[1:]), sum(counts[0][1:]))
        self.assertGreater(sum(adapter.counters[1:]), 1000)

    def test_unknown_receipt_never_constructs_or_dials(self):
        def denied(*_):
            self.fail("unknown reservation reached factory")
        with self.assertRaises(ScheduleAdmissionHeld):
            self.execute(denied, receipt=False, repository_factory=denied)
        self.assertFalse(self.driver_calls)
        self.assertFalse(self.dials)

    def test_ambient_and_target_options_hold_before_driver(self):
        for value in (DSN.replace(native.HOST, "foreign.invalid"), DSN + "&hostaddr=127.0.0.2",
                      DSN + "&sslmode=verify-full", DSN.replace("/fixture", "/other"),
                      DSN.replace("synthetic:fake", "wrong:fake")):
            with self.subTest(value=value):
                altered = replace(self.binding, database_url=value)
                with self.assertRaises(RelayHeld):
                    altered.driver_parameters()
        for mode in ("PGHOSTADDR", "PGSERVICE", "PGSSLCERT"):
            adapter = self.connector()
            with patch.dict(os.environ, {mode: "fixture-foreign"}):
                adapter.bind(self.scope, self.reservation, NOW)
                with adapter, self.assertRaises(RelayHeld):
                    adapter(site="repository", database_url=DSN, row_factory=row_factory,
                            autocommit=False, connect_timeout=5)
            self.assertEqual(adapter.counters, (0, 0, 0))
        self.assertFalse(self.dials)
        self.assertFalse(self.driver_calls)

    def test_failed_native_bootstrap_is_terminal_no_retry(self):
        dial, peer = self.backend()
        scope = replace(self.scope, operation_ceiling_bytes=9)
        receipt = replace(self.reservation, envelope=scope, reserved_bytes=9)
        adapter = self.connector(dial=dial, reservation=receipt)
        adapter.bind(scope, receipt, NOW)
        with self.assertRaises(RelayHeld), adapter:
            adapter(site="repository", database_url=DSN, row_factory=row_factory,
                    autocommit=False, connect_timeout=5)
        peer.join(5)
        self.assertEqual(adapter.counters, (1, 8, 1))
        with self.assertRaises(RelayHeld):
            adapter(site="repository", database_url=DSN, row_factory=row_factory,
                    autocommit=False, connect_timeout=5)
        self.assertEqual(len(self.driver_calls), 1)
        self.assertEqual(len(self.dials), 1)

    def test_driver_failure_waits_for_admitted_bounded_dial(self):
        import socket

        entered, release = threading.Event(), threading.Event()
        worker = []

        def dial(target, timeout):
            self.assertEqual(target, TARGET)
            self.assertGreater(timeout, 3)
            worker.append(threading.current_thread())
            entered.set()
            if not release.wait(4):
                self.fail("fixture dial not released")
            # No real upstream dial is necessary to prove the cleanup race.
            raise OSError("synthetic dial ended")

        def driver(**kwargs):
            with socket.create_connection((native.LOOPBACK, kwargs["port"]), timeout=2):
                self.assertTrue(entered.wait(1))
            raise RuntimeError("synthetic driver failed")

        adapter = CountedPostgresConnector(binding=self.binding, reservation=self.reservation,
                                           deadline=time.monotonic() + 10, dial=dial, driver=driver)
        adapter.bind(self.scope, self.reservation, NOW)
        timer = threading.Timer(3, release.set)
        timer.start()
        try:
            with self.assertRaises(RelayHeld), adapter:
                adapter(site="repository", database_url=DSN, row_factory=row_factory,
                        autocommit=False, connect_timeout=5)
            self.assertEqual(len(worker), 1)
            self.assertFalse(worker[0].is_alive(), "admitted dial outlived terminal return")
            self.assertEqual(adapter.counters, (1, 0, 0))
            with self.assertRaises(RelayHeld):
                adapter(site="repository", database_url=DSN, row_factory=row_factory,
                        autocommit=False, connect_timeout=5)
        finally:
            release.set()
            timer.cancel()
            timer.join()
            for item in worker:
                item.join(5)

    def test_dial_past_deadline_is_unconfirmed_not_clean_or_reusable(self):
        import socket

        entered, release = threading.Event(), threading.Event()
        clock = [1.0]
        worker = []

        def dial(_target, _timeout):
            worker.append(threading.current_thread())
            entered.set()
            release.wait(5)
            raise OSError("synthetic violating adapter")

        def driver(**kwargs):
            with socket.create_connection((native.LOOPBACK, kwargs["port"]), timeout=2):
                self.assertTrue(entered.wait(1))
            clock[0] = 11.0
            raise OSError("synthetic native failure")

        adapter = CountedPostgresConnector(binding=self.binding, reservation=self.reservation,
                                           deadline=10.0, dial=dial, driver=driver, clock=lambda: clock[0])
        adapter.bind(self.scope, self.reservation, NOW)
        try:
            with self.assertRaisesRegex(RelayHeld, "^operation transport cleanup unconfirmed$"), adapter:
                adapter(site="repository", database_url=DSN, row_factory=row_factory,
                        autocommit=False, connect_timeout=5)
            self.assertEqual(len(worker), 1)
            self.assertTrue(worker[0].is_alive())
            self.assertIs(adapter._thread, worker[0])
            self.assertEqual(adapter.counters, (1, 0, 0))
            with self.assertRaises(RelayHeld), adapter:
                self.fail("terminal operation reopened")
        finally:
            release.set()
            for item in worker:
                item.join(5)
            adapter.close()
        self.assertEqual(adapter.counters, (1, 0, 0))

    def test_unbound_and_foreign_reservation_cannot_use_adapter(self):
        adapter = self.connector()
        with self.assertRaises(RelayHeld), adapter:
            self.fail("unbound")
        with self.assertRaises(RelayHeld):
            adapter.bind(self.scope, replace(self.reservation, reservation_id=str(uuid4())), NOW)
        with self.assertRaises(RelayHeld):
            adapter.bind(self.scope, self.reservation, self.scope.operation_deadline - timedelta(seconds=1))
        self.assertFalse(self.driver_calls)
        self.assertFalse(self.dials)
