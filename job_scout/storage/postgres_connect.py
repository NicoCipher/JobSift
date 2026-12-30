"""Prospective operation-scoped Postgres connection boundary.

Guard-off preserves the existing driver behavior. Guard-on never opens a
raw-driver connection unless the independently authorized, controlled
operation adapter does so. There is no production adapter, reservation store,
provider meter, wire cutoff or automatic policy/credential loader here.
"""

import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

_GUARD = "JOBSIFT_NEON_TRANSFER_GUARD"
_SITES = frozenset({
    "repository", "batch_review", "strict_review", "read_service",
    "operator_health", "pilot_attribution",
})
_adapter = ContextVar("job_scout_guarded_postgres_adapter", default=None)
_MANUAL_DISPLAY_SITE = "canonical_profile_display"
_manual_display_lock = threading.Lock()
_manual_display_consumed = threading.Event()


class NeonTransferAdmissionHeld(RuntimeError):
    """Untrusted or unavailable connection authority; fixed public reason."""


def _held():
    raise NeonTransferAdmissionHeld("Postgres transfer admission held") from None


@contextmanager
def guarded_postgres_scope(controlled_connector):
    """Bind an adapter from the prospective trusted operation launcher.

    Merely supplying a callable is NOT authentication or a reservation.
    That launcher must independently consume one durable operation envelope,
    bind the exact target/role/connection lifetime and enforce the aggregate
    transport allowance including repeated connects and recovery. Synthetic
    tests use only fake connections; no real adapter is installed by this code.
    """
    if not callable(controlled_connector) or _adapter.get() is not None:
        _held()
    token = _adapter.set(controlled_connector)
    try:
        yield
    finally:
        _adapter.reset(token)


def _validate_manual_display(database_url, manual_env, manual_clock, legacy_connect, kwargs):
    """Protected, one-shot read-only exception; no routine guard authorization.

    The real driver is reachable only from the pinned protected worker process
    environment. The already approved manual exception is not a durable
    account reservation; test-only injected connectors cannot select the
    raw driver through this path.
    """
    if database_url != "" or os.getenv(_GUARD) is not None or _adapter.get() is not None:
        _held()
    actual = legacy_connect is None
    if (actual and manual_env is not os.environ) or (not actual and manual_env is os.environ):
        _held()
    try:
        # Revalidate independently immediately before the sole native driver
        # boundary. Never trust a runner's previously assembled TLS kwargs.
        from job_scout.canonical_profile_once import _pin, _target
        from job_scout.canonical_profile_readonly import _validate
        from job_scout.operator_transport import transport_key

        now = datetime.now(UTC) if actual else manual_clock()
        hosts, scope, deadline = _pin(manual_env, now)
        _validate(scope)
        expected = _target(hosts, manual_env.get("JOBSIFT_CANONICAL_DATABASE_DSN"))
        if transport_key(manual_env.get("JOBSIFT_PROVISIONING_KEY", "")) is None:
            _held()
        if actual:
            from psycopg.rows import dict_row

            expected["row_factory"] = dict_row
        if expected != kwargs or now + timedelta(seconds=15) >= deadline:
            _held()
    except Exception:  # noqa: BLE001 - no private target/credential/authority error
        _held()
    if actual:
        with _manual_display_lock:
            if _manual_display_consumed.is_set():
                _held()
            # Debit before driver invocation, including a failed connect.
            _manual_display_consumed.set()


def _native_connect(*args, **kwargs):
    """The sole raw driver boundary; callers must establish their authority."""
    import psycopg

    return psycopg.connect(*args, **kwargs)


def connect_counted_provider_relay(**params):
    """Native driver for the already admitted one-shot RELEASE only."""
    from job_scout.neon_provider_backed_pilot import _ProviderPilotTransport

    return _connect_exact_counted_relay(_ProviderPilotTransport, params)


def connect_counted_preparation_relay(**params):
    """Native driver for the independently admitted PREPARATION only."""
    from job_scout.neon_provider_backed_preparation import _PreparationTransport

    return _connect_exact_counted_relay(_PreparationTransport, params)


def connect_counted_resume_relay(**params):
    """Native driver for the independently admitted REVIEW RESUME only."""
    from job_scout.neon_review_resume_runtime import _ResumeTransport

    return _connect_exact_counted_relay(_ResumeTransport, params)


def _connect_exact_counted_relay(expected_transport, params):
    """Exact type-bound native seam; no generic connector or fallback."""
    try:
        from job_scout.neon_counted_relay import loopback_tls_parameters
        from job_scout.neon_provider_backed_pilot import _ProviderPilotTransport
        from job_scout.neon_provider_backed_preparation import _PreparationTransport
        from job_scout.neon_review_resume_runtime import _ResumeTransport
        from job_scout.storage.countable_repository_session import (
            SequentialCountedRepositorySession,
        )

        session = _adapter.get()
        if (os.getenv(_GUARD) != "true" or type(session) is not SequentialCountedRepositorySession
                or not session._active or session._failed or not session._same_thread()
                or session._raw is not None or session._leases != 1 or session._expired()):
            _held()
        transport = session._controlled
        if (expected_transport not in {_ProviderPilotTransport,_PreparationTransport,_ResumeTransport}
                or type(transport) is not expected_transport or not transport._active
                or not transport._opened or not transport._bound or transport._closed
                or transport._failed or getattr(transport, "_native_driver_consumed", False)
                or not transport._lock.locked()
                or transport._listener is None or transport._thread is None
                or any(name.startswith("PG") for name in os.environ)):
            _held()
        address, port = transport._listener.getsockname()
        timeout = params.get("connect_timeout")
        if (address != "127.0.0.1" or type(timeout) is not int or not 2 <= timeout <= 5
                or timeout > transport._remaining()):
            _held()
        expected = transport._binding.driver_parameters()
        expected.update(loopback_tls_parameters(transport._binding.target, local_port=port,
                                                ca_file=transport._binding.ca_file))
        expected.update(row_factory=session._row_factory, autocommit=False, connect_timeout=timeout,
                        sslcertmode="disable", passfile=os.devnull, sslnegotiation="postgres")
        if expected != params:
            _held()
        # Debit before calling the native driver, even when it raises.
        transport._native_driver_consumed = True
        return _native_connect(**params)
    except Exception:  # noqa: BLE001 -- no private connection or authority errors.
        _held()


def connect_postgres(
    site, database_url, *, legacy_connect=None, manual_env=None, manual_clock=None, **kwargs,
):
    """Single existing-driver seam; a guard hold never falls back or retries."""

    mode = os.getenv(_GUARD)
    controlled = _adapter.get()
    if site == _MANUAL_DISPLAY_SITE:
        _validate_manual_display(database_url, manual_env, manual_clock, legacy_connect, kwargs)
        if os.getenv(_GUARD) is not None or _adapter.get() is not None:
            _held()
    elif manual_env is not None or manual_clock is not None:
        _held()
    if mode in {None, "false"} and controlled is None:
        # Exactly the legacy direct connection or existing health test seam.
        if legacy_connect is None:
            legacy_connect = _native_connect
        return legacy_connect(database_url, **kwargs)

    # A malformed mode or disabled flag inside an active protected operation
    # cannot silently remove the connection guard.
    if mode != "true" or type(site) is not str or site not in _SITES or not callable(controlled):
        _held()

    try:
        # No driver callable is passed. The trusted adapter owns both permit
        # checking and transport. The old injectable health connector must
        # never be an alternate driver in guarded mode.
        raw = controlled(site=site, database_url=database_url, **kwargs)
        if raw is None:
            _held()
        return raw
    except Exception:  # noqa: BLE001 -- external authority errors must not leak.
        # No credentials, connection details or arbitrary adapter errors.
        _held()
