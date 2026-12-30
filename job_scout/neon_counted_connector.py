"""Dormant operation adapter: one counted TCP relay, native loopback only.

The protected launcher must independently authenticate the database binding,
CA, operation reservation, driver and upstream dialer. This module installs no
issuer, credential loader, live dialer or driver. Its only native driver call
uses explicit parameters (never the originating connection string). It is
not an egress sandbox or a guarantee of provider-billed bytes.
"""

import math
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from job_scout.neon_counted_relay import (
    CountedOperationRelay,
    RelayHeld,
    RelayTarget,
    loopback_tls_parameters,
)


def _hold():
    raise RelayHeld("operation transport held") from None


def _text(value):
    return type(value) is str and bool(value) and value == value.strip() and not any(
        ord(character) < 32 or ord(character) == 127 for character in value
    )


def _decode(value):
    if not _text(value) or re.search(r"%(?![0-9a-fA-F]{2})", value):
        _hold()
    result = unquote(value, errors="strict")
    if not _text(result):
        _hold()
    return result


@dataclass(frozen=True)
class CountedDatabaseBinding:
    """Independent protected pin; inputs never come from the untrusted caller."""

    target: RelayTarget
    database: str = field(repr=False)
    role: str = field(repr=False)
    database_url: str = field(repr=False)
    ca_file: str = field(repr=False)

    def driver_parameters(self):
        try:
            if (type(self.target) is not RelayTarget or self.target.port != 5432
                    or "-pooler" in self.target.host.casefold()
                    or not all(_text(value) for value in (self.database, self.role, self.database_url, self.ca_file))
                    or not Path(self.ca_file).is_absolute() or not Path(self.ca_file).is_file()):
                _hold()
            uri = urlsplit(self.database_url)
            if (uri.scheme not in {"postgresql", "postgres"} or uri.hostname != self.target.host
                    or uri.port not in {None, self.target.port} or uri.fragment
                    or _decode(uri.username) != self.role or _decode(uri.path[1:]) != self.database
                    or uri.path.count("/") != 1 or not uri.password):
                _hold()
            options = parse_qsl(uri.query, keep_blank_values=True, strict_parsing=True)
            if len(dict(options)) != len(options) or set(dict(options)) - {"sslmode", "channel_binding"}:
                _hold()
            opts = dict(options)
            if (opts.get("sslmode", "verify-full") not in {"require", "verify-full"}
                    or opts.get("channel_binding", "prefer") not in {"prefer", "require"}):
                _hold()
            return {"dbname": self.database, "user": self.role, "password": _decode(uri.password),
                    "channel_binding": opts.get("channel_binding", "prefer")}
        except Exception:  # noqa: BLE001 - Never expose private DSN, role, or CA parsing errors.
            _hold()


class _CountedNativeTransport:
    """Internal byte-counted native transport; no admission authority."""

    def __init__(self, *, binding, ceiling, deadline, dial, driver, clock=time.monotonic):
        if type(binding) is not CountedDatabaseBinding or not callable(driver):
            _hold()
        self._binding = binding
        self._bound = False
        self._driver = driver
        self._deadline = deadline
        self._clock = clock
        self._relay = CountedOperationRelay(target=binding.target, ceiling=ceiling,
                                           deadline=deadline, dial=dial, clock=clock)
        self._lock = threading.Lock()
        self._active = False
        self._closed = False
        self._thread = None
        self._listener = None
        self._failed = False

    @property
    def counters(self):
        return self._relay.counters

    def __enter__(self):
        if not self._bound or self._active or self._closed:
            _hold()
        self._active = True
        return self

    def _remaining(self):
        remaining = self._deadline - self._clock()
        if not math.isfinite(remaining) or remaining <= 0 or self._relay.held or self._failed or self._closed:
            _hold()
        return remaining

    def _join_previous(self):
        if self._thread is not None:
            self._thread.join(timeout=self._remaining())
            if self._thread.is_alive() or self._failed or self._relay.held:
                _hold()
            self._thread = None

    def _serve(self, listener):
        try:
            accepted, address = listener.accept()
            if address[0] != "127.0.0.1":
                accepted.close()
                _hold()
            listener.close()
            self._relay.relay(accepted, target=self._binding.target)
        except Exception:  # noqa: BLE001 - Collapse transport exceptions to a terminal relay failure.
            self._failed = True
            self._relay.close()
        finally:
            listener.close()

    def __call__(self, *, site, database_url, **kwargs):
        if not self._lock.acquire(blocking=False):
            self._failed = True
            self._relay.close()
            _hold()
        try:
            if (not self._active or self._closed or type(site) is not str or site != "repository"
                    or type(database_url) is not str or database_url != self._binding.database_url
                    or set(kwargs) != {"row_factory", "autocommit", "connect_timeout"}
                    or kwargs["autocommit"] is not False or type(kwargs["connect_timeout"]) is not int
                    or kwargs["connect_timeout"] != 5 or not callable(kwargs["row_factory"])
                    or any(name.startswith("PG") for name in os.environ)):
                _hold()
            self._join_previous()
            if self._relay.counters[0] >= 4:
                _hold()
            # Validate all credential container fields before local listener or driver.
            params = self._binding.driver_parameters()
            remaining = self._remaining()
            # libpq accepts whole seconds; never exceed remaining authority.
            timeout = min(kwargs["connect_timeout"], int(remaining))
            if timeout < 2:  # libpq implicitly enforces a 2s minimum.
                _hold()
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._listener = listener
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(timeout)
            params.update(loopback_tls_parameters(self._binding.target,
                                                  local_port=listener.getsockname()[1],
                                                  ca_file=self._binding.ca_file))
            params.update(row_factory=kwargs["row_factory"], autocommit=False, connect_timeout=timeout,
                          sslcertmode="disable", passfile=os.devnull, sslnegotiation="postgres")
            self._thread = threading.Thread(target=self._serve, args=(listener,), daemon=True)
            self._thread.start()
            raw = self._driver(**params)  # No connection string or legacy callable is passed.
            if raw is None or self._failed or self._relay.held:
                if raw is not None:
                    raw.close()
                _hold()
            return raw
        except Exception:  # noqa: BLE001 - Close the operation and suppress native private connection details.
            self.close()
            _hold()
        finally:
            self._lock.release()

    def close(self):
        self._closed = True
        self._active = False
        self._relay.close()
        if self._listener is not None:
            try:
                self._listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._listener.close()
        if self._thread is not None:
            # A terminal close prevents further admission but cannot revoke a
            # dial already debited by the relay. Wait out its original bounded
            # operation deadline, not an unrelated fixed cleanup timeout.
            remaining = self._deadline - self._clock()
            timeout = max(0, remaining) if math.isfinite(remaining) else 0
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                # An injected dialer that violated its bound is unconfirmed.
                # Keep the worker reference and terminal state; never retry or
                # report a clean close. Python cannot forcibly stop a thread.
                self._failed = True
                raise RelayHeld("operation transport cleanup unconfirmed") from None
            self._thread = None

    def __exit__(self, exception_type, *_):
        try:
            # A successful operation must actually finish its last pair.
            # Cancellation and failed transport never become success.
            if exception_type is None:
                self._join_previous()
        finally:
            self.close()


class CountedPostgresConnector(_CountedNativeTransport):
    """Callable/context manager supplied only by the trusted launcher.

    One physical loopback listener per driver connect, one upstream dial per
    admitted relay pair, one aggregate byte limit/deadline for all pairs. No
    raw DSN, direct/pool fallback, ambient PG options, or retry. The trusted
    injected synchronous driver must be native libpq 17+ and must not pool,
    retry or interpret these explicit parameters differently.
    """

    def __init__(self, *, binding, reservation, deadline, dial, driver, clock=time.monotonic):
        from job_scout.neon_guarded_schedule import ConsumedScheduleReservation

        if (type(reservation) is not ConsumedScheduleReservation
                or reservation.state != "consumed"):
            _hold()
        self._reservation = reservation
        super().__init__(binding=binding, ceiling=reservation.reserved_bytes,
                         deadline=deadline, dial=dial, driver=driver, clock=clock)

    def bind(self, expected, reservation, at):
        # Invoked only by the existing CLI after the authority result passed
        # its exact preconnection checks. No independent grant is created here.
        left = (expected.operation_deadline - at).total_seconds()
        remaining = self._deadline - self._clock()
        if (self._bound or self._active or self._closed or reservation != self._reservation
                or expected != reservation.envelope or reservation.reserved_bytes != expected.operation_ceiling_bytes
                or not math.isfinite(remaining) or not 0 < remaining <= left):
            _hold()
        self._bound = True

