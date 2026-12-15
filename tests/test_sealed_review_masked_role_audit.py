"""Catalog-only review boundary proof against the disposable CI database."""

import secrets
from pathlib import Path
from uuid import uuid4

import pytest
from test_postgres_profile_quarantine_rehearsal import CI_SERVICE, POSTGRES_URL

pytestmark = pytest.mark.skipif(POSTGRES_URL != CI_SERVICE, reason="disposable local CI service only")
PROBE = Path("validation/sealed_review_acl_v1/masked_role_fixture_only.sql")
FIELDS = (
    "exact_login", "no_powerful_membership", "no_object_ownership", "no_direct_access",
    "may_not_endorse", "can_check", "read_only_probe",
)
SETUP = """
    CREATE SCHEMA review_scope;
    REVOKE ALL ON SCHEMA review_scope FROM PUBLIC;
    CREATE TABLE review_scope.delegation (request_id text, endorsement text);
    CREATE FUNCTION review_scope.endorse() RETURNS boolean LANGUAGE sql AS 'SELECT true';
    CREATE FUNCTION review_scope.check_endorsement() RETURNS boolean LANGUAGE sql AS 'SELECT true';
    REVOKE ALL ON FUNCTION review_scope.endorse(), review_scope.check_endorsement() FROM PUBLIC;
"""


@pytest.fixture
def separate_connections():
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    suffix = uuid4().hex
    database = f"masked_role_fixture_{suffix}"
    names = {key: f"mrf_{key}_{suffix}" for key in ("reviewer", "ordinary", "powerful")}
    passwords = {key: secrets.token_urlsafe(32) for key in ("reviewer", "ordinary")}
    dsn = make_conninfo(CI_SERVICE, dbname=database)
    created_roles = []
    created_database = False
    try:
        with psycopg.connect(CI_SERVICE, autocommit=True) as admin:
            for key, name in names.items():
                if key == "powerful":
                    statement = sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT BYPASSRLS").format(sql.Identifier(name))
                else:
                    statement = sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
                        sql.Identifier(name), sql.Literal(passwords[key]),
                    )
                admin.execute(statement)
                created_roles.append(name)
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            created_database = True
        with psycopg.connect(dsn) as admin:
            admin.execute(SETUP)
            for grant in (
                "GRANT USAGE ON SCHEMA review_scope TO {}",
                "GRANT EXECUTE ON FUNCTION review_scope.check_endorsement() TO {}",
            ):
                admin.execute(sql.SQL(grant).format(sql.Identifier(names["reviewer"])))

        def dial(key, *, read_only=True):
            conn = psycopg.connect(
                dsn if key == "admin" else make_conninfo(dsn, user=names[key], password=passwords[key]),
            )
            conn.read_only = read_only
            return conn

        yield dial, names
    finally:
        with psycopg.connect(CI_SERVICE, autocommit=True) as admin:
            if created_database:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
            for name in reversed(created_roles):
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def test_masked_probe_refuses_shared_and_privileged_connections(separate_connections):
    from psycopg import sql

    dial, names = separate_connections
    reviewer = sql.Identifier(names["reviewer"])
    powerful = sql.Identifier(names["powerful"])
    probe = PROBE.read_text(encoding="utf-8")

    def read(key="reviewer", *, pretend=False, read_only=True):
        with dial(key, read_only=read_only) as conn:
            if pretend:
                conn.execute(sql.SQL("SET LOCAL ROLE {}").format(reviewer))
            rows = conn.execute(probe, (names["reviewer"],)).fetchall()
        assert len(rows) <= 1
        if not rows:
            return None
        assert all(type(value) is bool for value in rows[0])
        return dict(zip(FIELDS, rows[0], strict=True))

    def ddl(statement, *args):
        with dial("admin", read_only=False) as conn:
            conn.execute(sql.SQL(statement).format(*args))

    positive = read()
    assert len(positive) == len(FIELDS) and all(positive.values())
    ordinary = read("ordinary")
    assert not ordinary["exact_login"] and not ordinary["can_check"]
    pooled = read("admin", pretend=True)
    assert not pooled["exact_login"] and not pooled["no_powerful_membership"]
    assert not read(read_only=False)["read_only_probe"]

    ddl("GRANT {} TO {} WITH INHERIT FALSE", powerful, reviewer)
    assert not read()["no_powerful_membership"]
    ddl("REVOKE {} FROM {}", powerful, reviewer)
    ddl("ALTER TABLE review_scope.delegation OWNER TO {}", powerful)
    ddl("GRANT {} TO {} WITH INHERIT FALSE", powerful, reviewer)
    assert not read()["no_object_ownership"]
    ddl("REVOKE {} FROM {}", powerful, reviewer)
    ddl("ALTER TABLE review_scope.delegation OWNER TO postgres")
    ddl("GRANT UPDATE (endorsement) ON review_scope.delegation TO {}", reviewer)
    assert not read()["no_direct_access"]
    ddl("REVOKE UPDATE (endorsement) ON review_scope.delegation FROM {}", reviewer)
    ddl("GRANT EXECUTE ON FUNCTION review_scope.endorse() TO PUBLIC")
    assert not read()["may_not_endorse"]
    ddl("REVOKE EXECUTE ON FUNCTION review_scope.endorse() FROM PUBLIC")
    assert read() == positive
    ddl("DROP FUNCTION review_scope.endorse()")
    assert read() is None
