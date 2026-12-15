"""Read real role evidence on the disposable CI PostgreSQL fixture only."""

import ipaddress
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from job_scout.production_registry import sha256_json

_DATABASE = re.compile(r"masked_role_fixture_[0-9a-f]{32}")
_LOGIN = re.compile(r"mrf_(reviewer|issuer|ordinary)_[0-9a-f]{32}")
_PROBE = Path(__file__).with_name("masked_role_fixture_only.sql")
_FIELDS = (
    "exact_login", "no_powerful_membership", "no_object_ownership",
    "no_direct_access", "may_not_endorse", "can_check", "read_only_probe",
)
_IDENTITY_SQL = """
SELECT current_database() AS target_database,
       host(inet_server_addr()) AS server_ip, inet_server_port() AS server_port,
       current_setting('server_version_num')::integer AS server_version,
       current_setting('transaction_read_only') = 'on' AS read_only,
       session_user = %s::name AND current_user = %s::name AS exact_login,
       r.oid::text AS session_principal,
       r.rolcanlogin AS login_enabled,
       NOT EXISTS (
           SELECT 1 FROM pg_roles reachable
           WHERE pg_has_role(session_user, reachable.oid, 'MEMBER')
             AND (
                 reachable.rolsuper OR reachable.rolbypassrls OR reachable.rolcreaterole
                 OR reachable.rolcreatedb OR reachable.rolreplication OR reachable.rolname IN (
                     'pg_read_all_data', 'pg_write_all_data', 'pg_read_server_files',
                     'pg_write_server_files', 'pg_execute_server_program'
                 )
             )
       ) AS unprivileged,
       has_function_privilege(session_user, 'review_scope.endorse()', 'EXECUTE') AS can_endorse,
       has_table_privilege(session_user, 'review_scope.write_marker', 'UPDATE') AS can_write_marker,
       transaction_timestamp() AS observed_at
FROM pg_roles r WHERE r.rolname = session_user
"""


@dataclass(frozen=True)
class CatalogObservation:
    """Fixture evidence only; not the signed readiness receipt (#206)."""

    observed_at: datetime
    runtime_route_sha256: str
    issuer_principal_sha256: str
    preparer_principal_sha256: str
    writer_principal_sha256: str
    role_evidence: tuple[tuple[str, bool], ...]


def _only_one(cursor):
    row = cursor.fetchone()
    if row is None or cursor.fetchone() is not None:
        raise ValueError("expected one complete fixture catalog row")
    return row


def _assert_dial(conn, database, login):
    # libpq metadata is inspected before issuing SQL; actual current database,
    # server address and authenticated identity are then independently checked.
    info = conn.info
    if (
        not _DATABASE.fullmatch(database)
        or not _LOGIN.fullmatch(login)
        or info.dbname != database
        or info.host != "127.0.0.1"
        or info.hostaddr != "127.0.0.1"
        or info.port != 5432
        or info.user != login
        or conn.read_only is not True
        or conn.autocommit
    ):
        raise ValueError("expected an exact disposable loopback read-only connection")


def observe_catalog(
    *, dial, database: str, expected_backend_ip: str, issuer: str, preparer: str, writer: str,
) -> CatalogObservation:
    """Connect through the protected fixture dialer and observe, without publishing.

    The dialer may only open separately authenticated, fresh fixture connections.
    This function does not query posting rows or claim a legacy writer drain,
    complete after-image reconciliation, production identity, or authority to
    sign a release receipt. It returns no passwords, DSNs, or raw role names.
    """
    from psycopg.rows import dict_row

    if not _DATABASE.fullmatch(database):
        raise ValueError("expected fixture database")
    # The GitHub service publishes a container port to loopback. libpq
    # must dial that loopback listener; PostgreSQL itself sees its container
    # IP. Compare that backend against a separately pinned fixture route.
    backend = ipaddress.ip_address(expected_backend_ip)
    if not backend.is_private or backend.is_unspecified:
        raise ValueError("expected a private disposable fixture backend")
    expected_logins = (issuer, preparer, writer)
    if len(set(expected_logins)) != 3 or any(not _LOGIN.fullmatch(name) for name in expected_logins):
        raise ValueError("expected three named, distinct fixture principals")

    principals = []
    routes = set()
    observed_times = []
    masked = None
    for key, login in zip(("issuer", "preparer", "writer"), expected_logins, strict=True):
        with dial(key) as conn:
            _assert_dial(conn, database, login)
            with conn.cursor(row_factory=dict_row) as cursor:
                cursor.execute("SET LOCAL statement_timeout = '2s'")
                cursor.execute("SET LOCAL lock_timeout = '500ms'")
                identity = _only_one(cursor.execute(_IDENTITY_SQL, (login, login)))
                if (
                    identity["target_database"] != database
                    or not identity["server_ip"]
                    or ipaddress.ip_address(identity["server_ip"]) != backend
                    or identity["server_port"] != 5432
                    or not 160000 <= identity["server_version"] < 170000
                    or any(identity[field] is not True for field in (
                        "exact_login", "unprivileged", "login_enabled", "read_only",
                    ))
                    or identity["can_endorse"] is not (key == "issuer")
                    or identity["can_write_marker"] is not (key == "writer")
                ):
                    raise ValueError("unexpected authenticated fixture principal, privileges or server")
                routes.add((database, identity["server_ip"], identity["server_port"],
                            identity["server_version"]))
                observed_times.append(identity["observed_at"].astimezone(UTC))
                principals.append(sha256_json([
                    "fixture-catalog-principal-v1", database, identity["session_principal"],
                ]))
                if key == "preparer":
                    row = _only_one(cursor.execute(_PROBE.read_text(encoding="utf-8"), (login,)))
                    if tuple(row) != _FIELDS or any(type(row[name]) is not bool for name in _FIELDS):
                        raise ValueError("incomplete fixture privilege evidence")
                    masked = tuple(row.items())
    if len(routes) != 1 or len(set(principals)) != 3 or masked is None:
        raise ValueError("read-only fixture catalog provenance is incomplete")
    return CatalogObservation(
        min(observed_times),
        sha256_json(["fixture-postgresql-route-v1", *next(iter(routes))]),
        *principals,
        masked,
    )
