"""Disposable PostgreSQL proof for one reserved Workable board."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import test_post_cutover_inventory_proof as native
import test_postgres_profile_quarantine_rehearsal as local_pg
from test_sealed_first_review_rehearsal import BorrowedTransaction
from test_workable import ROW

from job_scout import workable_canary_runner
from job_scout.collectors.workable import WorkableCollector
from job_scout.storage.inventory_runs import InventoryRunStore
from validation.optional_workable_claim_v1.shadow import Claim, attempt_plan, run_workable_shadow
from validation.post_cutover_inventory_v1.proof import Consumed, candidate_receipt

pytestmark = pytest.mark.skipif(
    local_pg.POSTGRES_URL != local_pg.CI_SERVICE, reason="disposable loopback PostgreSQL only",
)
isolated_repo = local_pg.isolated_repo
RULES = Path("validation/optional_workable_claim_v1/fixture_only.sql")
RESERVED_BOARD = "methods"


@pytest.fixture
def ledger(request):
    import psycopg
    from psycopg import sql

    repo = request.getfixturevalue("isolated_repo")
    roles = {name: f"fixture_optional_{uuid4().hex}" for name in ("worker", "foreign")}
    with psycopg.connect(local_pg.POSTGRES_URL, autocommit=True) as admin:
        for role in roles.values():
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(sql.Identifier(role)))
    try:
        with psycopg.connect(repo.database_url) as admin:
            admin.execute(RULES.read_text(encoding="utf-8"))
            for role in roles.values():
                admin.execute(sql.SQL(
                    "GRANT EXECUTE ON FUNCTION public.validation_claim_workable(bigint,text,text), "
                    "public.validation_complete_workable(uuid,text) TO {}"
                ).format(sql.Identifier(role)))

        @contextmanager
        def dial(role="worker"):
            # Only the disposable database owner enters these NOLOGIN roles in
            # the harness. No installed credential or authentication claim.
            with psycopg.connect(repo.database_url) as caller:
                caller.execute(
                    sql.SQL("SET SESSION AUTHORIZATION {}").format(sql.Identifier(roles[role]))
                )
                assert caller.execute("SELECT session_user").fetchone()[0] == roles[role]
                yield caller

        def issue(inputs, independently_pinned_sha):
            source = inputs["request"]
            report = inputs["report"]
            with repo.connect() as c:
                c.execute("BEGIN IMMEDIATE")
                committed = native._snapshot(BorrowedTransaction(c), report.run_id, source.approved_targets)
                candidate_receipt(**(inputs | {
                    "approved_reference_sha256": independently_pinned_sha,
                    "committed": committed,
                    "consumed": Consumed(),
                }))
                c.execute(
                    "INSERT INTO validation_optional_claim.authority "
                    "(cohort,core_run_id,artifact_sha,reference_sha,core_plan,core_started,"
                    "core_persisted,core_targets,core_members,board,worker_login,available_until) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,clock_timestamp()+ interval '15 minutes')",
                    (source.cohort, report.run_id, report.artifact_set_sha256, independently_pinned_sha,
                     committed.run.plan_id, committed.run.started_at, committed.run.completed_at,
                     sorted(source.approved_targets), committed.run.membership_count,
                     RESERVED_BOARD, roles["worker"]),
                )
            return source.cohort, report.run_id, independently_pinned_sha

        def claim(handle, *, role="worker"):
            with dial(role) as caller:
                row = caller.execute(
                    "SELECT * FROM public.validation_claim_workable(%s,%s,%s)", handle,
                ).fetchone()
                result = Claim(*row) if row else None
            # The context must commit before a caller may request a board.
            return result

        def complete(token, run_id, *, role="worker"):
            with dial(role) as caller:
                done = caller.execute(
                    "SELECT public.validation_complete_workable(%s,%s)", (token, run_id),
                ).fetchone()[0]
            return done

        yield SimpleNamespace(repo=repo, issue=issue, claim=claim, complete=complete, dial=dial)
    finally:
        with psycopg.connect(repo.database_url, autocommit=True) as admin:
            for role in roles.values():
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        with psycopg.connect(local_pg.POSTGRES_URL, autocommit=True) as admin:
            for role in roles.values():
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.fixture
def authorized(ledger):
    inputs = native._run(ledger.repo)
    return ledger.issue(inputs, inputs["approved_reference_sha256"])


def _shadow(ledger, authorized, client, *, claim=None, complete=None, collector_factory=None):
    return run_workable_shadow(
        cohort=authorized[0],
        claim_once=claim if claim is not None else lambda: ledger.claim(authorized),
        collector_factory=collector_factory or (
            lambda: WorkableCollector(client, detail_budget=8, clock=lambda: datetime.now(UTC))
        ),
        open_repository=lambda: ledger.repo,
        complete=complete or ledger.complete,
        now=lambda: datetime.now(UTC),
        board_policy_blob_sha="a" * 40,
    )


def test_competing_workers_launch_only_exact_workable_board_and_complete(ledger, authorized):
    paths = []
    barrier = Barrier(2, timeout=15)

    def handler(req):
        paths.append(req.url.path)
        return httpx.Response(200, json={"jobs": [{**ROW, "created_at": None}]})

    def runner():
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            barrier.wait()
            return _shadow(ledger, authorized, http)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.submit(runner), workers.submit(runner)
        results = [first.result(timeout=30), second.result(timeout=30)]
    assert {status for status, _ in results} == {"held", "complete"}
    assert paths == ["/api/v1/widget/accounts/methods"]
    run_id = next(run_id for status, run_id in results if status == "complete")
    store = InventoryRunStore(ledger.repo)
    assert store.get(run_id).status == "success"
    assert len(store.target_job_ids(run_id, "workable:methods")) == 1
    assert not store.target_job_ids(run_id, "workable:lawnstarter")
    assert ledger.claim(authorized) is None
    with ledger.repo.connect() as c:
        row = c.execute("SELECT cohort,completed_run_id FROM validation_optional_claim.attempt").fetchone()
    assert (row["cohort"], row["completed_run_id"]) == (authorized[0], run_id)


def test_wrong_or_unverified_authority_cannot_claim_or_self_endorse(ledger, authorized):
    import psycopg

    cohort, run_id, exact = authorized
    for handle in ((cohort + 1, run_id, exact), (cohort, "wrong-run", exact),
                   (cohort, run_id, "b" * 64)):
        assert ledger.claim(handle) is None
    assert ledger.claim(authorized, role="foreign") is None
    for operation in (
        "UPDATE validation_optional_claim.authority SET board='flosum'",
        "DELETE FROM validation_optional_claim.attempt",
        "UPDATE inventory_runs SET status='success'",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), ledger.dial() as caller:
            caller.execute(operation)
    assert ledger.claim(authorized) is not None


@pytest.mark.parametrize("status", ["partial", "failure", "replay"])
def test_unhealthy_or_replayed_native_core_cannot_be_authorized(ledger, status):
    inputs = native._run(ledger.repo, status=status if status != "replay" else "success")
    if status == "replay":
        inputs = native._seal(inputs, report=native._persist(ledger.repo, inputs))
    with pytest.raises(ValueError, match="complete committed success|previous attempt or replay"):
        ledger.issue(inputs, inputs["approved_reference_sha256"])
    assert ledger.claim((native.COHORT, inputs["report"].run_id, inputs["approved_reference_sha256"])) is None


def test_authority_rechecks_committed_core_instead_of_trusting_an_earlier_success(ledger, authorized):
    with ledger.repo.connect() as c:
        c.execute(
            "UPDATE inventory_target_observations SET status='partial' WHERE run_id=?",
            (authorized[1],),
        )
    assert ledger.claim(authorized) is None


@pytest.mark.parametrize("reason", ["an_old_start", "partial", "wrong_provider", "wrong_board", "no_target"])
def test_a_nonmatching_observation_cannot_complete_the_durable_claim(ledger, authorized, reason):
    claim = ledger.claim(authorized)
    assert claim is not None
    source = "breezy" if reason == "wrong_provider" else "workable"
    board = "flosum" if reason == "wrong_board" else claim.board
    start = claim.reserved_at if reason != "an_old_start" else claim.reserved_at - timedelta(seconds=1)
    status = "partial" if reason == "partial" else "success"
    run_id = f"synthetic-{reason}"
    store = InventoryRunStore(ledger.repo)
    store.create(run_id=run_id, plan_id=attempt_plan(authorized[0], claim), started_at=start)
    store.persist_jobs_and_finish(
        run_id=run_id, jobs=[], memberships=[], status=status, completed_at=start,
        target_observations=[] if reason == "no_target" else [
            (f"{source}:{board}", source, status, start, start, 0, 0, 0, 0, 0),
        ],
    )
    assert not ledger.complete(claim.token, run_id)
    assert ledger.claim(authorized) is None


@pytest.mark.parametrize("loss", ["claim", "provider", "persist", "complete"])
def test_uncertain_reply_never_releases_the_slot_or_sends_again(ledger, authorized, loss, monkeypatch):
    calls = []

    def reserve():
        claim = ledger.claim(authorized)
        if loss == "claim":
            assert claim is not None
            raise OSError("fixture claim reply lost after commit")
        return claim

    def finish(token, run_id):
        assert ledger.complete(token, run_id)
        raise OSError("fixture completion reply lost after commit")

    def handler(req):
        calls.append(req.url.path)
        if loss == "provider":
            raise OSError("fixture provider reply lost")
        return httpx.Response(200, json={"jobs": []})

    if loss == "persist":
        persist_native = workable_canary_runner.persist_workable_canary

        def lose_persist_reply(**kwargs):
            assert persist_native(**kwargs).status == "success"
            raise OSError("fixture native persistence reply lost after commit")

        monkeypatch.setattr(workable_canary_runner, "persist_workable_canary", lose_persist_reply)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(OSError, match="reply lost"):
            _shadow(
                ledger, authorized, http, claim=reserve,
                complete=finish if loss == "complete" else None,
            )
        assert _shadow(ledger, authorized, http) == ("held", None)
    assert calls == ([] if loss == "claim" else ["/api/v1/widget/accounts/methods"])
    with ledger.repo.connect() as c:
        row = c.execute("SELECT token,completed_run_id FROM validation_optional_claim.attempt").fetchone()
        rows = c.execute(
            "SELECT count(*) FROM inventory_runs WHERE plan_id LIKE 'workable-reserved-%'"
        ).fetchone()[0]
    assert rows == int(loss in {"persist", "complete"})
    if loss == "complete":
        assert row["completed_run_id"] is not None
        assert ledger.complete(row["token"], row["completed_run_id"])
        assert not ledger.complete(row["token"], "unverified-run")
    else:
        assert row["completed_run_id"] is None


def test_partial_provider_keeps_claim_without_optional_inventory(ledger, authorized):
    day = datetime.now(UTC).date().isoformat()

    def respond(req):
        if "/api/v1/" in req.url.path:
            row = {**ROW, "created_at": day, "published_on": day}
            return httpx.Response(200, json={"jobs": [row]})
        return httpx.Response(429)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        assert _shadow(ledger, authorized, http) == ("incomplete", None)
        assert _shadow(ledger, authorized, http) == ("held", None)
    with ledger.repo.connect() as c:
        assert c.execute(
            "SELECT count(*) FROM inventory_runs WHERE plan_id LIKE 'workable-reserved-%'"
        ).fetchone()[0] == 0


def test_oversize_detail_budget_consumes_claim_without_request(ledger, authorized):
    def never(_request):
        pytest.fail("budget must be checked before any provider request")

    with httpx.Client(transport=httpx.MockTransport(never)) as client:
        with pytest.raises(ValueError, match="unchanged native Workable detail budget"):
            _shadow(
                ledger, authorized, client,
                collector_factory=lambda: WorkableCollector(client, detail_budget=9),
            )
        assert _shadow(ledger, authorized, client) == ("held", None)


def test_claim_expiration_is_rechecked_after_waiting_on_the_core_lock(ledger, authorized):
    with ThreadPoolExecutor(max_workers=1) as worker:
        with ledger.repo.connect() as blocker:
            blocker.execute(
                "SELECT run_id FROM inventory_runs WHERE run_id=? FOR UPDATE", (authorized[1],),
            )
            with ledger.repo.connect() as authority:
                expires = authority.execute(
                    "UPDATE validation_optional_claim.authority "
                    "SET available_until=clock_timestamp()+interval '4 seconds' "
                    "WHERE cohort=? RETURNING available_until", (authorized[0],),
                ).fetchone()[0]
            claimed = worker.submit(ledger.claim, authorized)
            wait_deadline = monotonic() + 3
            while monotonic() < wait_deadline:
                with ledger.repo.connect() as observer:
                    waiting = observer.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE datname=current_database() AND wait_event_type='Lock' "
                        "AND query LIKE 'SELECT * FROM public.validation_claim_workable%')",
                    ).fetchone()[0]
                if waiting:
                    break
                sleep(0.03)
            else:
                pytest.fail("claim must reach the locked, initially current core")
            blocker.execute(
                "SELECT pg_sleep(greatest(0,extract(epoch FROM (?::timestamptz-clock_timestamp())))+0.05)",
                (expires,),
            )
        assert claimed.result(timeout=10) is None
    with ledger.repo.connect() as c:
        assert c.execute("SELECT count(*) FROM validation_optional_claim.attempt").fetchone()[0] == 0
