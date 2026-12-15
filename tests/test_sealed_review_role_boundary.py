"""Disposable role-boundary gate; nothing here is an application credential path."""

import secrets
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import test_post_cutover_inventory_proof as fanin
import test_sealed_first_review_rehearsal as sealed
from test_postgres_profile_quarantine_rehearsal import CI_SERVICE, POSTGRES_URL, isolated_repo
from test_sealed_first_review_rehearsal import prepared_inputs

from job_scout.delivery_profiles import delivery_profile_control_id
from validation.post_cutover_inventory_v1.proof import Consumed

__all__ = ["isolated_repo", "prepared_inputs"]
pytestmark = pytest.mark.skipif(POSTGRES_URL != CI_SERVICE, reason="local disposable PostgreSQL only")
RULES = Path("validation/sealed_review_acl_v1/fixture_only.sql")
FOREIGN = "fixture-foreign-client"


@pytest.fixture
def isolated_roles(request):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    values = request.getfixturevalue("prepared_inputs")
    repo, _, _, inputs, _, profile = values
    roles = {key: f"fixture_{key}_{uuid4().hex}" for key in ("issuer", "blind", "worker", "reader", "foreign")}
    credentials = {key: secrets.token_urlsafe(32) for key in roles}
    with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
        for key, name in roles.items():
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE NOBYPASSRLS")
                .format(sql.Identifier(name), sql.Literal(credentials[key]))
            )
    try:
        with psycopg.connect(repo.database_url) as admin:
            admin.execute(RULES.read_text(encoding="utf-8"))
            cutover = inputs["request"]
            handle = delivery_profile_control_id(profile.client_id, profile.destination_id)
            proof_call = (cutover.request_id, handle, sealed.ATTEMPT)
            admin.execute(
                "INSERT INTO validation_review_acl.delegation "
                "(request_id,control_id,attempt_id,issuer_login,preparer_login) VALUES (%s,%s,%s,%s,%s)",
                (*proof_call, roles["issuer"], roles["blind"]),
            )
            for name in roles.values():
                admin.execute(sql.SQL(
                    "GRANT EXECUTE ON FUNCTION public.validation_fixture_endorse(text,text,text), "
                    "public.validation_fixture_blind_admission(text,text,text) TO {}",
                ).format(sql.Identifier(name)))
            for table in ("client_delivery_profiles", "client_sheet_destinations", "daily_batches"):
                admin.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))
                for key in ("worker", "reader", "foreign"):
                    pattern = sql.SQL(
                        "CREATE POLICY {} ON {} TO {} USING (client_id={}) WITH CHECK (client_id={})",
                    )
                    subject = FOREIGN if key == "foreign" else profile.client_id
                    admin.execute(pattern.format(
                        sql.Identifier(f"fixture_acl_{key}"), sql.Identifier(table),
                        sql.Identifier(roles[key]), sql.Literal(subject), sql.Literal(subject),
                    ))
                    admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
                        sql.Identifier(table), sql.Identifier(roles[key]),
                    ))

            for key in ("worker", "foreign"):
                admin.execute(sql.SQL(
                    "GRANT INSERT, UPDATE (status,export_before_sha256,export_after_sha256,error) "
                    "ON daily_batches TO {}",
                ).format(sql.Identifier(roles[key])))
                # PostgreSQL row locks require some UPDATE permission on the
                # row. Only ordinary controls are granted, never the marker.
                for table in ("client_delivery_profiles", "client_sheet_destinations"):
                    admin.execute(sql.SQL("GRANT UPDATE (status) ON {} TO {}").format(
                        sql.Identifier(table), sql.Identifier(roles[key]),
                    ))

        def dial(key):
            return psycopg.connect(make_conninfo(
                repo.database_url, user=roles[key], password=credentials[key],
            ))

        yield values, proof_call, dial, roles
    finally:
        with psycopg.connect(repo.database_url, autocommit=True) as admin:
            for table in ("client_delivery_profiles", "client_sheet_destinations", "daily_batches"):
                for key in ("worker", "reader", "foreign"):
                    admin.execute(sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(
                        sql.Identifier(f"fixture_acl_{key}"), sql.Identifier(table),
                    ))
            for name in roles.values():
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
        with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
            for name in roles.values():
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def _blind_fixture(values, credential, handle):
    """Fixed input test broker. Production has no implementation of this privileged bridge."""
    repo, binding, batch, inputs, _, _ = values
    control = delivery_profile_control_id(binding.client_id, binding.destination_id)
    with credential as caller:
        if handle[:2] != (inputs["request"].request_id, control):
            raise ValueError("fixture request is outside the endorsed control")
        admitted = caller.execute(
            "SELECT public.validation_fixture_blind_admission(%s,%s,%s)", handle,
        ).fetchone()[0]
    if not admitted:
        raise ValueError("fixture caller not endorsed")
    # Bound the fixture eagerly before expensive native artifact checking.
    if (
        not 1 <= len(inputs["artifacts"]) <= 4 or len(batch.candidate_job_ids) > 8
        or len(inputs["request"].approved_targets) > 16
        or inputs["report"].metrics.inventory_memberships > 64
    ):
        raise ValueError("fixture evidence exceeds verification limits")
    if sum(len(a.model_dump_json().encode()) for a in inputs["artifacts"]) > 65536:
        raise ValueError("fixture artifact bytes exceed verification limits")
    clock = fanin.NOW + timedelta(minutes=3)
    with repo.connect() as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        approved = c.execute(
            "SELECT reference_sha FROM validation_sealed_review.authorization WHERE request_id=?",
            (inputs["request"].request_id,),
        ).fetchone()
        if approved is None:
            raise ValueError("fixture authorization missing")
        committed = fanin._snapshot(
            sealed.BorrowedTransaction(c), inputs["report"].run_id, inputs["request"].approved_targets,
        )
        checked = sealed._native_check(batch, inputs, approved["reference_sha"], committed, Consumed(), clock)
    return sealed._seal(
        repo, binding, batch, inputs, attempt=handle[2], fixture_clock=clock, prechecked=checked,
    )


def test_roles_cannot_self_endorse_or_mutate_the_private_boundary(isolated_roles):
    import psycopg
    from psycopg import sql

    values, handle, dial, roles = isolated_roles
    _, _, batch, _, _, profile = values
    for key in ("worker", "reader", "foreign", "blind"):
        with dial(key) as caller:
            assert caller.execute("SELECT session_user").fetchone()[0] == roles[key]
            assert not caller.execute(
                "SELECT public.validation_fixture_endorse(%s,%s,%s)", handle,
            ).fetchone()[0]
        with pytest.raises(ValueError, match="not endorsed"):
            _blind_fixture(values, dial(key), handle)
        for statement in (
            "UPDATE validation_sealed_review.authorization SET batch_id='fixture-fabricated'",
            "INSERT INTO validation_sealed_review.permit VALUES (1,1,'a','b','c')",
            "UPDATE client_delivery_profiles SET validation_writer_quarantine=FALSE",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), dial(key) as caller:
                caller.execute(statement)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), dial("worker") as caller:
        caller.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(roles["issuer"])))

    with dial("foreign") as caller:
        assert caller.execute("SELECT * FROM client_delivery_profiles").fetchall() == []
    for role, outside in (("foreign", profile.client_id), ("worker", FOREIGN)):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), dial(role) as caller:
            caller.execute(
                "INSERT INTO daily_batches(batch_id,client_id,destination,idempotency_key,requested_quota,"
                "selected_count,shortfall,status,assembled_at,request_json,counts_json,dedupe_version) "
                "VALUES ('foreign-attempt',%s,%s,'foreign-attempt',1,0,1,'prepared',%s,'{}','{}','fixture')",
                (outside, batch.destination, fanin.NOW.isoformat()),
            )


def test_private_issuer_and_blind_preparer_keep_one_read_only_generation(isolated_roles, monkeypatch):
    import psycopg

    values, handle, dial, _ = isolated_roles
    repo, _, batch, _, gateway, _ = values
    with dial("issuer") as caller:
        assert not caller.execute(
            "SELECT public.validation_fixture_endorse(%s,%s,%s)", (*handle[:2], "wrong-attempt"),
        ).fetchone()[0]
        assert caller.execute("SELECT public.validation_fixture_endorse(%s,%s,%s)", handle).fetchone()[0]
        assert not caller.execute("SELECT public.validation_fixture_blind_admission(%s,%s,%s)", handle).fetchone()[0]
    for key in ("issuer", "worker", "reader", "foreign"):
        with pytest.raises(ValueError, match="not endorsed"):
            _blind_fixture(values, dial(key), handle)

    native_check = sealed._native_check
    calls = []

    def observe(*args, **kwargs):
        calls.append(1)
        return native_check(*args, **kwargs)

    monkeypatch.setattr(sealed, "_native_check", observe)
    first = _blind_fixture(values, dial("blind"), handle)
    assert len(calls) == 1  # Full native parsing did not rerun in the locked transaction.
    assert first.status == "prepared" and first.request.include_needs_review
    assert _blind_fixture(values, dial("blind"), handle) == first
    assert sealed._counts(repo) == (1, 1, 0, 0)
    assert len(gateway.values) == 1
    for key in ("worker", "reader", "blind", "issuer"):
        with pytest.raises(psycopg.Error), dial(key) as caller:
            caller.execute(
                "UPDATE daily_batches SET export_before_sha256=%s,export_after_sha256=%s "
                "WHERE batch_id=%s AND destination=%s",
                ("a" * 64, "b" * 64, first.batch_id, batch.destination),
            )
    assert sealed._counts(repo) == (1, 1, 0, 0)

def test_blind_rechecks_immutable_evidence_inside_the_existing_lock(isolated_roles, monkeypatch):
    values, handle, dial, _ = isolated_roles
    repo, _, _, inputs, _, _ = values
    with dial("issuer") as issuer:
        assert issuer.execute("SELECT public.validation_fixture_endorse(%s,%s,%s)", handle).fetchone()[0]
    real_seal = sealed._seal

    def after_preverify(*args, **kwargs):
        with repo.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM inventory_run_jobs WHERE run_id=? AND job_id=?", (
                inputs["report"].run_id, fanin.JOB,
            ))
        return real_seal(*args, **kwargs)

    monkeypatch.setattr(sealed, "_seal", after_preverify)
    with pytest.raises(ValueError, match="preverified evidence or consumption changed"):
        _blind_fixture(values, dial("blind"), handle)
    assert sealed._counts(repo) == (0, 0, 0, 0)
