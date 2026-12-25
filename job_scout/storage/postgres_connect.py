"""Prospective operation-scoped Postgres connection boundary.

Guard-off preserves the existing driver behavior. Guard-on never opens a
raw-driver connection unless the independently authorized, controlled
operation adapter does so. There is no production adapter, reservation store,
provider meter, wire cutoff or automatic policy/credential loader here.
"""

import os
from contextlib import contextmanager
from contextvars import ContextVar

_GUARD = "JOBSIFT_NEON_TRANSFER_GUARD"
_SITES = frozenset({
    "repository", "batch_review", "strict_review", "read_service",
    "operator_health", "pilot_attribution",
})
_adapter = ContextVar("job_scout_guarded_postgres_adapter", default=None)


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


def connect_postgres(site, database_url, *, legacy_connect=None, **kwargs):
    """Single existing-driver seam; a guard hold never falls back or retries."""

    mode = os.getenv(_GUARD)
    controlled = _adapter.get()
    if mode in {None, "false"} and controlled is None:
        # Exactly the legacy direct connection or existing health test seam.
        if legacy_connect is None:
            import psycopg

            legacy_connect = psycopg.connect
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
