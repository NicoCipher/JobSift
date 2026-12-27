"""Prospective transport core; no listener, live dialer or authority is installed.

An independently authorized launcher must own the disposable loopback listener,
native libpq TLS settings and pinned upstream dialer, and reserve the whole
operation before constructing this object. The dialer must enforce the given
timeout, exact target and one physical connection (no fallback/retry/DNS
expansion). This core counts application-observed TCP receives in both
directions, not provider metering: kernel read-ahead, in-flight bytes and other
consumers require conservative external allowance. It is not an egress sandbox.
"""

import math
import re
import select
import threading
import time
from dataclasses import dataclass, field

from job_scout.neon_transfer_budget import TRANSFER_CEILING_BYTES

_CHUNK = 65536
_POLL = 0.1


class RelayHeld(RuntimeError):
    """Redacted terminal hold, never a raw socket error or connection target."""


def _hold():
    raise RelayHeld("operation transport held") from None


def _port(value):
    return type(value) is int and 0 < value <= 65535


@dataclass(frozen=True)
class RelayTarget:
    host: str = field(repr=False)
    port: int

    def __post_init__(self):
        if (
            type(self.host) is not str
            or len(self.host) > 253
            or not all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in self.host.split(".")
            )
            or not _port(self.port)
        ):
            _hold()


def loopback_tls_parameters(target, *, local_port, ca_file):
    """Only transport-related libpq overrides; no DSN/credentials or live call.

    The trusted launcher must validate the CA and replace (not merge blindly)
    any conflicting ambient DSN/service options. The ephemeral listener is
    bound to 127.0.0.1; original host remains the TLS verification name.
    """
    if (
        type(target) is not RelayTarget
        or not _port(local_port)
        or type(ca_file) is not str
        or not ca_file.startswith("/")
        or ca_file.strip() != ca_file
        or "\x00" in ca_file
    ):
        _hold()
    return {
        "host": target.host,
        "hostaddr": "127.0.0.1",
        "port": local_port,
        "sslmode": "verify-full",
        "sslrootcert": ca_file,
        "gssencmode": "disable",
    }


class CountedOperationRelay:
    """One operation, at most four sequential pairs and one aggregate cap.

    dial(target, timeout) is a trusted injected adapter, not a caller permit.
    No live adapter is provided. Any uncertainty permanently holds this
    operation; a caller cannot refund bytes or reopen a failed operation.
    """

    def __init__(self, *, target, ceiling, deadline, dial, clock=time.monotonic):
        if (
            type(target) is not RelayTarget
            or type(ceiling) is not int
            or not 0 < ceiling <= TRANSFER_CEILING_BYTES
            or type(deadline) not in (float, int)
            or not math.isfinite(deadline)
            or not callable(dial)
            or not callable(clock)
        ):
            _hold()
        self._target = target
        self._ceiling = ceiling
        self._deadline = deadline
        self._dial = dial
        self._clock = clock
        self._lock = threading.Lock()
        self._pair_lock = threading.Lock()
        self._failed = False
        self._closed = False
        self._attempts = 0
        self._received = [0, 0]

    @property
    def counters(self):
        with self._lock:
            return self._attempts, *self._received

    @property
    def held(self):
        with self._lock:
            return self._failed

    def _fail(self):
        with self._lock:
            self._failed = True
        _hold()

    def _time_left(self):
        remaining = self._deadline - self._clock()
        with self._lock:
            if self._failed or self._closed or not math.isfinite(remaining) or remaining <= 0:
                self._failed = True
                _hold()
        return remaining

    def _admit_pair(self):
        # Preflight samples without owning the state lock, allowing a
        # concurrent close/hold to take effect before admission.
        self._time_left()
        with self._lock:
            if (self._failed or self._closed or self._attempts >= 4
                    or sum(self._received) >= self._ceiling):
                self._failed = True
                _hold()
            # Fresh trusted monotonic sample under the same lock as terminal
            # state and attempt accounting. The injected clock must be a
            # non-reentrant clock (not an operation callback).
            remaining = self._deadline - self._clock()
            if not math.isfinite(remaining) or remaining <= 0:
                self._failed = True
                _hold()
            # Linearization: this one debit authorizes one dial. If close
            # or failure already won the lock, there is no debit or dial.
            # A close after this point cannot refund the admitted attempt.
            self._attempts += 1
            return remaining

    @staticmethod
    def _close(socket):
        if socket is not None:
            try:
                socket.close()
            except Exception:  # noqa: BLE001, S110 -- cleanup is best effort; no raw socket error logging.
                pass

    def close(self):
        with self._lock:
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def relay(self, local, *, target):
        """Consume one pair; close both sockets on every exit, never retry."""
        remote = None
        acquired = self._pair_lock.acquire(blocking=False)
        try:
            if not acquired or type(target) is not RelayTarget or target != self._target:
                self._fail()
            timeout = self._admit_pair()
            remote = self._dial(self._target, timeout)
            self._time_left()
            self._pump(local, remote)
        except BaseException:  # noqa: BLE001 -- all abnormal exits hold; preserve cleanup/redaction.
            self._fail()
        finally:
            self._close(local)
            self._close(remote)
            if acquired:
                self._pair_lock.release()

    def _pump(self, local, remote):
        sockets = (local, remote)
        for socket in sockets:
            socket.setblocking(False)
        pending = [bytearray(), bytearray()]
        ended = [False, False]
        shutdown = [False, False]
        while True:
            timeout = self._time_left()
            for i in range(2):
                if ended[i] and not pending[i] and not shutdown[i]:
                    sockets[1 - i].shutdown(1)
                    shutdown[i] = True
            if all(shutdown):
                return
            reads = [sockets[i] for i in range(2) if not ended[i] and not pending[i]]
            writes = [sockets[1 - i] for i in range(2) if pending[i]]
            readable, writable, errors = select.select(
                reads, writes, list(sockets), min(timeout, _POLL)
            )
            self._time_left()
            if errors:
                self._fail()
            for i in range(2):
                if sockets[i] in readable:
                    self._time_left()
                    with self._lock:
                        size = min(_CHUNK, self._ceiling - sum(self._received))
                    if size <= 0:
                        self._fail()
                    try:
                        chunk = sockets[i].recv(size)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        ended[i] = True
                    else:
                        # Account actual reads before any attempt to forward.
                        with self._lock:
                            self._received[i] += len(chunk)
                            exhausted = sum(self._received) >= self._ceiling
                        if exhausted or len(chunk) > size:
                            self._fail()
                        pending[i].extend(chunk)
                if sockets[1 - i] in writable and pending[i]:
                    self._time_left()
                    try:
                        sent = sockets[1 - i].send(pending[i])
                    except BlockingIOError:
                        continue
                    if not 0 < sent <= len(pending[i]):
                        self._fail()
                    del pending[i][:sent]
