"""Broker restart proof on the existing disposable #179 PostgreSQL fixture.

The worker never receives a DB login; the test broker gets the generated
claim-only login on a private pipe. Python subprocesses make no public requests.
"""
import hmac
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
import test_optional_workable_claim_rehearsal as claims

from validation.optional_workable_dispatch_v1 import review_envelope
from validation.optional_workable_dispatch_v1.dispatch import CoreScope, ReservedRoute

isolated_repo = claims.isolated_repo
ledger = claims.ledger
authorized = claims.authorized
pytestmark = pytest.mark.skipif(
    claims.local_pg.POSTGRES_URL != claims.local_pg.CI_SERVICE or sys.platform != "linux",
    reason="existing disposable GitHub loopback PostgreSQL service only",
)
_FIXTURE_KEY = b"optional-workable-restart-test-issuer"
_EXIT_LOST_REPLY = 71
_EXIT_SPENT = 72

_BROKER = r"""
import json, os, re, sys
import psycopg

req, rep = map(int, sys.argv[1:3])
mode = sys.argv[3]
credentials = json.loads(sys.stdin.buffer.read(4097))
assert re.fullmatch(r"jobsift_fence_fixture_[a-f0-9]{32}", credentials["database"])
assert re.fullmatch(r"fixture_optional_[a-f0-9]{32}", credentials["user"])
with os.fdopen(req, "rb") as channel:
    incoming = channel.readline(2049)
assert incoming == bytes.fromhex(credentials["statement"]) + b"\n"
with psycopg.connect(host="127.0.0.1", hostaddr="127.0.0.1", port=5432,
        dbname=credentials["database"], user=credentials["user"],
        password=credentials["password"], sslmode="disable", connect_timeout=2) as connection:
    privileges = connection.execute(
        "SELECT session_user, current_database(), "
        "has_function_privilege(session_user, 'public.validation_claim_workable(bigint,text,text)', 'EXECUTE'), "
        "has_function_privilege(session_user, 'public.validation_complete_workable(uuid,text)', 'EXECUTE'), "
        "has_schema_privilege(session_user, 'validation_optional_claim', 'USAGE'), "
        "has_table_privilege(session_user, 'public.jobs', 'SELECT,INSERT,UPDATE,DELETE'), "
        "has_table_privilege(session_user, 'public.inventory_runs', 'SELECT,INSERT,UPDATE,DELETE'), "
        "has_table_privilege(session_user, 'public.inventory_run_jobs', 'SELECT,INSERT,UPDATE,DELETE')"
    ).fetchone()
    assert privileges == (
        credentials["user"], credentials["database"], True, False, False, False, False, False
    )
    claim = connection.execute(
        "SELECT * FROM public.validation_claim_workable(%s,%s,%s)", credentials["handle"],
    ).fetchone()
    # Exiting the connection context commits before a claim can be emitted.
if claim is None:
    os._exit(72)  # already spent / not authorized; do not send any token
assert claim[1] == credentials["board"]
if mode == "lose_after_commit":
    os._exit(71)  # no reply, no cleanup that can reissue the claim
with os.fdopen(rep, "wb") as channel:
    channel.write(json.dumps([str(claim[0]), claim[1], claim[2].isoformat()]).encode())
"""

_WORKER = r"""
import hmac, io, json, os, sys
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID

from job_scout import workable_canary_runner as runner
from validation.optional_workable_dispatch_v1 import review_envelope
from validation.optional_workable_dispatch_v1.dispatch import CoreScope, ReservedRoute

assert set(os.environ) <= {"LC_CTYPE"}, "worker must not inherit the test DSN"
scope = CoreScope(*SCOPE)
route = ReservedRoute(scope, BOARD, POLICY, datetime.fromisoformat(START),
                      datetime.fromisoformat(EXPIRES), purpose="review_only")
def now():
    return datetime.now(UTC)
def forbidden(*args, **kwargs):
    raise AssertionError("review worker may not open inventory or confirm")
class Claimant:
    def claim_once(self):
        with os.fdopen(REQ, "wb") as write:
            write.write(route.signed_bytes() + b"\n")
        with os.fdopen(REPLY, "rb") as read:
            payload = read.read(1025)
        if not payload:
            return None
        assert len(payload) <= 1024
        token, board, stamp = json.loads(payload)
        return runner.CommittedWorkableClaim(scope.cohort, board, UUID(token),
                                            datetime.fromisoformat(stamp), POLICY)
    confirm = forbidden
class Reply:
    status = 200
    headers = ()
    def __init__(self):
        self.body = io.BytesIO(b'{"jobs":[]}')
    def read(self, size):
        return self.body.read(size)

calls = []
@contextmanager
def open_response(request):
    assert EXPECT_TRANSPORT, "an ambiguous or replayed claim must not try the provider"
    assert request.url.path == "/api/v1/widget/accounts/methods"
    calls.append(request.url.path)
    yield Reply()

runner.persist_workable_canary = runner.create_repository = runner.collect_shard = forbidden
report = review_envelope.collect_review(
    approved_board=BOARD, limits=review_envelope.ReviewLimits(1024, 512, 512),
    expected=scope, route=route, signature=SIGNATURE,
    authenticate=lambda message, seen: hmac.compare_digest(hmac.digest(KEY, message, "sha256"), seen),
    open_claimant=lambda _route: Claimant(), open_response=open_response, now=now,
)
assert len(calls) == int(EXPECT_TRANSPORT)
os.write(1, json.dumps(report).encode())
"""


def _isolated_claim_role(ledger, scope):
    """Enable only the generated disposable #179 worker, with a one-test secret."""
    import psycopg
    from psycopg import sql

    assert claims.local_pg.POSTGRES_URL == claims.local_pg.CI_SERVICE
    dsn = urlsplit(ledger.repo.database_url)
    database = dsn.path.removeprefix("/")
    assert dsn.hostname == "127.0.0.1" and dsn.port == 5432
    assert re.fullmatch(r"jobsift_fence_fixture_[a-f0-9]{32}", database)
    secret = token_hex(24)
    with psycopg.connect(ledger.repo.database_url) as owner:
        role, board = owner.execute(
            "SELECT worker_login::text,board FROM validation_optional_claim.authority WHERE cohort=%s",
            (scope.cohort,),
        ).fetchone()
        assert board == "methods" and re.fullmatch(r"fixture_optional_[a-f0-9]{32}", role)
        worker = sql.Identifier(role)
        owner.execute(sql.SQL(
            "REVOKE EXECUTE ON FUNCTION public.validation_complete_workable(uuid,text) FROM {}"
        ).format(worker))
        verifier = owner.pgconn.encrypt_password(secret.encode(), role.encode(), b"scram-sha-256")
        owner.execute(sql.SQL("ALTER ROLE {} LOGIN CONNECTION LIMIT 1 PASSWORD {}").format(
            worker, sql.Literal(verifier.decode("ascii")),
        ))
    return {"database": database, "user": role, "password": secret, "board": board}


def _inventory_state(ledger):
    with ledger.repo.connect() as db:
        return tuple(
            tuple(db.execute(query).fetchone()) for query in (
                "SELECT count(*), coalesce(sum(xmin::text::bigint), 0) FROM jobs",
                "SELECT count(*), coalesce(sum(xmin::text::bigint), 0) FROM inventory_runs",
                "SELECT count(*), coalesce(sum(xmin::text::bigint), 0) FROM inventory_run_jobs",
                "SELECT count(*), coalesce(sum(xmin::text::bigint), 0) FROM inventory_target_observations",
                "SELECT count(*), coalesce(sum(xmin::text::bigint), 0) FROM daily_batches",
            )
        )


def _attempt(ledger, scope):
    with ledger.repo.connect() as db:
        return [
            tuple(row) for row in db.execute(
                "SELECT cohort,token,completed_run_id FROM validation_optional_claim.attempt WHERE cohort=?",
                (scope.cohort,),
            ).fetchall()
        ]


def _start_independent_broker(credentials, context, mode, *, expected_transport):
    real_popen = subprocess.Popen
    paths = [p for p in sys.path if p]
    bootstrap = f"import sys\nsys.path[:0]={paths!r}\n"
    request_read, request_write = os.pipe()
    reply_read, reply_write = os.pipe()
    broker = None
    try:
        broker = real_popen(
            (sys.executable, "-I", "-S", "-c", bootstrap + _BROKER,
             str(request_read), str(reply_write), mode),
            env={}, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, pass_fds=(request_read, reply_write),
        )
    finally:
        os.close(request_read)
        os.close(reply_write)
        if broker is None:
            os.close(request_write)
            os.close(reply_read)

    launched = False
    def give_worker_capability(*args, **kwargs):
        nonlocal launched
        try:
            return real_popen(*args, **kwargs, pass_fds=(request_write, reply_read))
        finally:
            launched = True
            os.close(request_write)
            os.close(reply_read)

    try:
        message = json.dumps(credentials).encode()
        assert len(message) <= 4096
        with broker.stdin:
            broker.stdin.write(message)
        inputs = context | {
            "REQ": request_write, "REPLY": reply_read, "EXPECT_TRANSPORT": expected_transport,
        }
        private_script = bootstrap + "\n".join(f"{k}={v!r}" for k, v in inputs.items()) + "\n" + _WORKER
        with patch.object(review_envelope.subprocess, "Popen", give_worker_capability):
            report = review_envelope.supervise_review_worker(
                (sys.executable, "-I", "-S", "-c", private_script),
                approved_board=credentials["board"], max_receipt_bytes=256, deadline_seconds=10,
            )
        return report, broker.wait(timeout=3), broker.pid
    finally:
        if not launched:
            os.close(request_write)
            os.close(reply_read)
        if broker.poll() is None:
            broker.kill()
        broker.wait()


@pytest.mark.parametrize("lose_reply", [False, True])
def test_private_broker_restart_keeps_committed_workable_claim_spent(ledger, authorized, lose_reply):
    scope = CoreScope(*authorized)
    now = datetime.now(UTC)
    route = ReservedRoute(
        scope, "methods", "b" * 40, now - timedelta(seconds=1), now + timedelta(seconds=40),
        purpose="review_only",
    )
    credentials = _isolated_claim_role(ledger, scope) | {
        "handle": authorized, "statement": route.signed_bytes().hex(),
    }
    context = {
        "SCOPE": authorized, "BOARD": route.board, "POLICY": route.policy_blob_sha,
        "START": route.not_before.isoformat(), "EXPIRES": route.expires_at.isoformat(),
        "KEY": _FIXTURE_KEY, "SIGNATURE": hmac.digest(_FIXTURE_KEY, route.signed_bytes(), "sha256"),
    }
    before = _inventory_state(ledger)
    assert _attempt(ledger, scope) == []
    observed, first_exit, first_pid = _start_independent_broker(
        credentials, context, "lose_after_commit" if lose_reply else "normal",
        expected_transport=not lose_reply,
    )
    if lose_reply:
        assert observed == {"status": "held_scope"} and first_exit == _EXIT_LOST_REPLY
    else:
        assert observed == {
            "status": "reviewed", "board": "methods", "raw_postings": 0, "known_publication": 0,
        } and first_exit == 0
    spent = _attempt(ledger, scope)
    assert len(spent) == 1 and spent[0][0] == scope.cohort
    assert spent[0][1] is not None and spent[0][2] is None

    replay, replay_exit, replay_pid = _start_independent_broker(
        credentials, context, "normal", expected_transport=False,
    )
    assert replay_pid != first_pid
    assert replay == {"status": "held_scope"} and replay_exit == _EXIT_SPENT
    assert _attempt(ledger, scope) == spent
    assert _inventory_state(ledger) == before
