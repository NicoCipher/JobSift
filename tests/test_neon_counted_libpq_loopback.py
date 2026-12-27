"""Real system libpq/TLS and loopback TCP; a synthetic PostgreSQL wire peer.

No database server, production DSN, external DNS or credential is used. The
peer implements only SSL negotiation, startup, one SELECT 1, and termination.
This verifies the native client transport seam, not PostgreSQL server behavior
or provider-billed bytes.
"""

import ctypes
import ctypes.util
import socket
import ssl
import struct
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from job_scout.neon_counted_relay import (
    CountedOperationRelay,
    RelayHeld,
    RelayTarget,
    loopback_tls_parameters,
)

HOST = "counted-test.invalid"
LOOPBACK = "127.0.0.1"


def recv_exact(peer, size):
    data = bytearray()
    while len(data) < size:
        part = peer.recv(size - len(data))
        if not part:
            raise EOFError
        data.extend(part)
    return bytes(data)


def message(kind, data=b""):
    return kind + struct.pack("!I", len(data) + 4) + data


def incoming(peer):
    kind = recv_exact(peer, 1)
    size = struct.unpack("!I", recv_exact(peer, 4))[0]
    if not 4 <= size <= 4096:
        raise ValueError("unexpected fixture frame")
    return kind, recv_exact(peer, size - 4)


class NativeLoopbackRelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        library = ctypes.util.find_library("pq")
        if not library:
            raise unittest.SkipTest("system libpq unavailable")
        cls.pq = ctypes.CDLL(library)
        if cls.pq.PQlibVersion() < 170000:
            raise unittest.SkipTest("libpq 17+ required for explicit client certificate disable")
        pointer = ctypes.c_void_p
        string = ctypes.c_char_p
        cls.pq.PQconnectdbParams.argtypes = [ctypes.POINTER(string), ctypes.POINTER(string), ctypes.c_int]
        cls.pq.PQconnectdbParams.restype = pointer
        for name in ("PQstatus", "PQsslInUse"):
            getattr(cls.pq, name).argtypes = [pointer]
            getattr(cls.pq, name).restype = ctypes.c_int
        cls.pq.PQfinish.argtypes = [pointer]
        cls.pq.PQfinish.restype = None
        cls.pq.PQexec.argtypes = [pointer, string]
        cls.pq.PQexec.restype = pointer
        cls.pq.PQresultStatus.argtypes = [pointer]
        cls.pq.PQresultStatus.restype = ctypes.c_int
        cls.pq.PQgetvalue.argtypes = [pointer, ctypes.c_int, ctypes.c_int]
        cls.pq.PQgetvalue.restype = string
        cls.pq.PQclear.argtypes = [pointer]
        cls.pq.PQclear.restype = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
        now = datetime.now(UTC)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1))
                .not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        self.ca = path / "fixture-ca.pem"
        self.ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file = path / "fixture-key.pem"
        key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                             serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(str(self.ca), str(key_file))

    def listener(self):
        peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(peer.close)
        peer.bind((LOOPBACK, 0))
        peer.listen(1)
        peer.settimeout(4)
        return peer

    def connect(self, port, host=HOST):
        args = loopback_tls_parameters(RelayTarget(host, 5432), local_port=port, ca_file=str(self.ca))
        args.update(user="synthetic", password="synthetic", dbname="synthetic",
                    connect_timeout="4", sslcertmode="disable")
        data = {key.encode(): str(value).encode() for key, value in args.items()}
        keys = (ctypes.c_char_p * (len(data) + 1))(*data, None)
        values = (ctypes.c_char_p * (len(data) + 1))(*data.values(), None)
        return self.pq.PQconnectdbParams(keys, values, 0)

    def roundtrip(self, operation, upstream, dials, *, hostname=HOST, expect_ok=True):
        local = self.listener()
        events, outcomes = [], []

        def serve():
            try:
                raw, _ = upstream.accept()
                with raw:
                    raw.settimeout(4)
                    if recv_exact(raw, 8) != struct.pack("!II", 8, 80877103):
                        raise ValueError("SSL negotiation required")
                    raw.sendall(b"S")
                    with self.context.wrap_socket(raw, server_side=True) as tls:
                        events.append("tls")
                        size = struct.unpack("!I", recv_exact(tls, 4))[0]
                        if not 8 <= size <= 4096:
                            raise ValueError("invalid startup")
                        startup = recv_exact(tls, size - 4)
                        if startup[:4] != struct.pack("!I", 196608):
                            raise ValueError("invalid protocol")
                        events.append("startup")
                        tls.sendall(message(b"R", struct.pack("!I", 0)) +
                                    message(b"S", b"server_version\x0017.12\x00") +
                                    message(b"K", struct.pack("!II", 1, 2)) + message(b"Z", b"I"))
                        if incoming(tls) != (b"Q", b"SELECT 1\x00"):
                            raise ValueError("invalid query")
                        events.append("query")
                        columns = struct.pack("!H", 1) + b"one\x00" + struct.pack("!IHIhih", 0, 0, 23, 4, -1, 0)
                        row = struct.pack("!HI", 1, 1) + b"1"
                        tls.sendall(message(b"T", columns) + message(b"D", row) +
                                    message(b"C", b"SELECT 1\x00") + message(b"Z", b"I"))
                        if incoming(tls) != (b"X", b""):
                            raise ValueError("invalid termination")
                        events.append("finished")
                        if tls.recv(1) != b"":
                            raise ValueError("unexpected trailing plaintext")
            except (OSError, EOFError, ValueError):
                events.append("peer-held")

        def bridge():
            try:
                accepted, _ = local.accept()
                operation.relay(accepted, target=RelayTarget(HOST, 5432))
                outcomes.append("done")
            except RelayHeld:
                outcomes.append("held")

        backend = threading.Thread(target=serve, daemon=True)
        relay = threading.Thread(target=bridge, daemon=True)
        backend.start()
        relay.start()
        conn = self.connect(local.getsockname()[1], hostname)
        self.assertTrue(conn)
        try:
            if expect_ok:
                self.assertEqual(self.pq.PQstatus(conn), 0)
                self.assertEqual(self.pq.PQsslInUse(conn), 1)
                result = self.pq.PQexec(conn, b"SELECT 1")
                self.assertTrue(result)
                try:
                    self.assertEqual(self.pq.PQresultStatus(result), 2)
                    self.assertEqual(self.pq.PQgetvalue(result, 0, 0), b"1")
                finally:
                    self.pq.PQclear(result)
            else:
                self.assertNotEqual(self.pq.PQstatus(conn), 0)
        finally:
            self.pq.PQfinish(conn)
            backend.join(5)
            relay.join(5)
        self.assertFalse(backend.is_alive())
        self.assertFalse(relay.is_alive())
        if expect_ok:
            self.assertEqual(events, ["tls", "startup", "query", "finished"])
            self.assertEqual(outcomes, ["done"])
        else:
            self.assertNotIn("startup", events)
        self.assertTrue(dials)

    def operation(self, upstream, *, ceiling):
        target = RelayTarget(HOST, 5432)
        dials = []

        def dial(observed, timeout):
            self.assertEqual(observed, target)
            dials.append(observed)
            # Never resolve the artificial hostname or connect off loopback.
            return socket.create_connection((LOOPBACK, upstream.getsockname()[1]), timeout=timeout)

        return CountedOperationRelay(target=target, ceiling=ceiling, deadline=time.monotonic() + 15, dial=dial), dials

    def test_native_tls_two_serial_queries_and_wrong_hostname(self):
        upstream = self.listener()
        operation, dials = self.operation(upstream, ceiling=100000)
        self.roundtrip(operation, upstream, dials)
        first = operation.counters
        self.roundtrip(operation, upstream, dials)
        second = operation.counters
        self.assertEqual(first[0], 1)
        self.assertEqual(second[0], 2)
        self.assertGreater(first[1], 200)
        self.assertGreater(first[2], 1000)
        self.assertGreater(second[1], first[1])
        self.assertGreater(second[2], first[2])
        self.roundtrip(operation, upstream, dials, hostname="wrong.invalid", expect_ok=False)
        self.assertEqual(len(dials), 3)
        self.assertEqual(operation.counters[0], 3)

    def test_native_client_close_before_admission_never_dials(self):
        upstream = self.listener()
        local = self.listener()
        operation, dials = self.operation(upstream, ceiling=100000)
        operation.close()
        outcomes = []

        def bridge():
            accepted, _ = local.accept()
            try:
                operation.relay(accepted, target=RelayTarget(HOST, 5432))
            except RelayHeld:
                outcomes.append("held")

        thread = threading.Thread(target=bridge, daemon=True)
        thread.start()
        conn = self.connect(local.getsockname()[1])
        self.assertTrue(conn)
        try:
            self.assertNotEqual(self.pq.PQstatus(conn), 0)
        finally:
            self.pq.PQfinish(conn)
            thread.join(5)
        self.assertEqual(outcomes, ["held"])
        self.assertEqual(dials, [])
        self.assertEqual(operation.counters, (0, 0, 0))

    def test_native_tls_exhaustion_never_redials(self):
        upstream = self.listener()
        operation, dials = self.operation(upstream, ceiling=9)
        self.roundtrip(operation, upstream, dials, expect_ok=False)
        self.assertTrue(operation.held)
        self.assertEqual(sum(operation.counters[1:]), 9)
        left, right = socket.socketpair()
        with right, self.assertRaises(RelayHeld):
            operation.relay(left, target=RelayTarget(HOST, 5432))
        self.assertEqual(len(dials), 1)
        self.assertEqual(left.fileno(), -1)


if __name__ == "__main__":
    unittest.main()
