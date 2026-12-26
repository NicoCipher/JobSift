import socket
import threading
import time
import unittest

from job_scout.neon_counted_relay import (
    CountedOperationRelay,
    RelayHeld,
    RelayTarget,
    loopback_tls_parameters,
)

TARGET = RelayTarget("fictional.example.invalid", 5432)


class SendLimit:
    def __init__(self, inner, *, fail=False):
        self.inner = inner
        self.fail = fail
        self.sends = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def send(self, data):
        self.sends += 1
        if self.fail:
            raise OSError("private-canary")
        return self.inner.send(data[:2])


def drain(peer):
    chunks = []
    while True:
        chunk = peer.recv(65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


class CountedRelayTests(unittest.TestCase):
    def pair(self, *, fail_send=False):
        client, local = socket.socketpair()
        remote, server = socket.socketpair()
        for item in (client, local, remote, server):
            self.addCleanup(item.close)
            item.settimeout(2)
        return client, local, SendLimit(remote, fail=fail_send), server

    def operation(self, dial, *, ceiling=100, deadline=None):
        return CountedOperationRelay(
            target=TARGET, ceiling=ceiling,
            deadline=time.monotonic() + 2 if deadline is None else deadline, dial=dial,
        )

    def threaded(self, operation, local):
        outcomes = []

        def call():
            try:
                operation.relay(local, target=TARGET)
                outcomes.append("completed")
            except RelayHeld as error:
                outcomes.append(str(error))

        thread = threading.Thread(target=call)
        thread.start()
        self.addCleanup(thread.join, 3)
        return thread, outcomes

    def roundtrip(self, operation, pair, left=b"opaque-request", right=b"opaque-reply"):
        client, local, remote, server = pair
        client.sendall(left)
        server.sendall(right)
        client.shutdown(socket.SHUT_WR)
        server.shutdown(socket.SHUT_WR)
        thread, outcomes = self.threaded(operation, local)
        self.assertEqual(drain(server), left)
        self.assertEqual(drain(client), right)
        thread.join(3)
        self.assertEqual(outcomes, ["completed"])
        self.assertGreater(remote.sends, 1)

    def test_four_serial_pairs_same_budget_partial_writes(self):
        pairs = [self.pair() for _ in range(5)]
        dials = []

        def dial(target, timeout):
            self.assertEqual(target, TARGET)
            self.assertGreater(timeout, 0)
            remote = pairs[len(dials)][2]
            dials.append(target)
            return remote

        with self.operation(dial, ceiling=200) as operation:
            for i in range(4):
                self.roundtrip(operation, pairs[i])
            self.assertEqual(operation.counters, (4, 56, 48))
            with self.assertRaisesRegex(RelayHeld, "^operation transport held$"):
                operation.relay(pairs[4][1], target=TARGET)
            self.assertEqual(len(dials), 4)
            self.assertTrue(operation.held)

    def test_cap_across_pairs_no_forward_after_exact_bound(self):
        first, second = self.pair(), self.pair()
        dials = iter((first[2], second[2]))
        operation = self.operation(lambda *_: next(dials), ceiling=12)
        self.roundtrip(operation, first, left=b"abcd", right=b"xy")
        second[0].sendall(b"1234567890")
        thread, outcomes = self.threaded(operation, second[1])
        thread.join(3)
        self.assertEqual(outcomes, ["operation transport held"])
        self.assertEqual(operation.counters, (2, 10, 2))
        self.assertEqual(drain(second[3]), b"")
        self.assertTrue(operation.held)
        with self.assertRaises(RelayHeld):
            operation.relay(self.pair()[1], target=TARGET)
        self.assertEqual(operation.counters, (2, 10, 2))

    def test_failed_forward_still_counts_read_no_refund(self):
        client, local, remote, _ = self.pair(fail_send=True)
        client.sendall(b"abcdef")
        operation = self.operation(lambda *_: remote)
        thread, outcomes = self.threaded(operation, local)
        thread.join(3)
        self.assertEqual(outcomes, ["operation transport held"])
        self.assertEqual(operation.counters, (1, 6, 0))
        self.assertTrue(operation.held)

    def test_bad_target_and_expired_operation_no_dial(self):
        for target, deadline in (
            (RelayTarget("other.example.invalid", 5432), None),
            (RelayTarget(TARGET.host, 5433), None),
            (TARGET, time.monotonic() - 1),
        ):
            calls = []
            operation = self.operation(lambda *args, calls=calls: calls.append(args), deadline=deadline)
            with self.assertRaises(RelayHeld):
                operation.relay(self.pair()[1], target=target)
            self.assertEqual(calls, [])
            self.assertEqual(operation.counters, (0, 0, 0))

    def test_failed_dial_charge_attempt_and_never_reopens(self):
        calls = []

        def dial(*args):
            calls.append(args)
            raise OSError("private-host")

        operation = self.operation(dial)
        for _ in range(2):
            with self.assertRaisesRegex(RelayHeld, "^operation transport held$"):
                operation.relay(self.pair()[1], target=TARGET)
        self.assertEqual(len(calls), 1)
        self.assertEqual(operation.counters, (1, 0, 0))

    def test_concurrent_pair_terminal_without_second_dial(self):
        first, second = self.pair(), self.pair()
        started = threading.Event()
        calls = []

        def dial(*args):
            calls.append(args)
            started.set()
            return first[2]

        operation = self.operation(dial)
        thread, outcomes = self.threaded(operation, first[1])
        self.assertTrue(started.wait(1))
        with self.assertRaises(RelayHeld):
            operation.relay(second[1], target=TARGET)
        thread.join(3)
        self.assertEqual(outcomes, ["operation transport held"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(first[1].fileno(), -1)
        self.assertEqual(first[2].fileno(), -1)

    def test_close_before_locked_admission_never_dials(self):
        self._hold_before_admission(close=True)

    def test_concurrent_rejection_before_locked_admission_never_dials(self):
        self._hold_before_admission(close=False)

    def _hold_before_admission(self, *, close):
        first, second = self.pair(), self.pair()
        reading, resume = threading.Event(), threading.Event()
        calls = []

        def clock():
            reading.set()
            self.assertTrue(resume.wait(2))
            return 1.0

        def dial(*args):
            calls.append(args)
            return first[2]

        operation = CountedOperationRelay(target=TARGET, ceiling=100, deadline=10.0, dial=dial, clock=clock)
        thread, outcomes = self.threaded(operation, first[1])
        try:
            self.assertTrue(reading.wait(1))
            if close:
                operation.close()
            else:
                with self.assertRaises(RelayHeld):
                    operation.relay(second[1], target=TARGET)
                self.assertEqual(second[1].fileno(), -1)
        finally:
            resume.set()
        thread.join(3)
        self.assertEqual(outcomes, ["operation transport held"])
        self.assertEqual(calls, [])
        self.assertEqual(operation.counters, (0, 0, 0))
        self.assertEqual(first[1].fileno(), -1)
        self.assertTrue(operation.held)

    def test_fresh_deadline_at_locked_admission_prevents_stale_permit(self):
        pair = self.pair()
        samples = iter((1.0, 10.0))
        calls = []

        def dial(*args):
            calls.append(args)
            return pair[2]

        operation = CountedOperationRelay(target=TARGET, ceiling=100, deadline=10.0,
                                          dial=dial, clock=lambda: next(samples))
        with self.assertRaises(RelayHeld):
            operation.relay(pair[1], target=TARGET)
        self.assertEqual(calls, [])
        self.assertEqual(operation.counters, (0, 0, 0))

    def test_idle_deadline_and_context_cleanup(self):
        first = self.pair()
        operation = self.operation(lambda *_: first[2], deadline=time.monotonic() + 0.05)
        thread, outcomes = self.threaded(operation, first[1])
        thread.join(3)
        self.assertEqual(outcomes, ["operation transport held"])
        self.assertEqual(first[1].fileno(), -1)
        self.assertEqual(first[2].fileno(), -1)
        second = self.pair()
        operation = self.operation(lambda *_: second[2])
        with operation:
            thread, outcomes = self.threaded(operation, second[1])
        thread.join(3)
        self.assertEqual(outcomes, ["operation transport held"])
        self.assertEqual(second[1].fileno(), -1)

    def test_tls_overrides_no_retry_or_ambient_target(self):
        self.assertEqual(
            loopback_tls_parameters(TARGET, local_port=41235, ca_file="/synthetic/ca.pem"),
            {
                "host": TARGET.host, "hostaddr": "127.0.0.1", "port": 41235,
                "sslmode": "verify-full", "sslrootcert": "/synthetic/ca.pem",
                "gssencmode": "disable",
            },
        )
        for bad_host in ("another,host", "host?sslmode=disable", "https://host", ""):
            with self.assertRaises(RelayHeld):
                RelayTarget(bad_host, 5432)
        with self.assertRaises(RelayHeld):
            loopback_tls_parameters(TARGET, local_port=0, ca_file="/synthetic/ca.pem")


if __name__ == "__main__":
    unittest.main()
