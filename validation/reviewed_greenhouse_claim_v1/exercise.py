"""Disposable loopback fixture, not an application database client."""

from __future__ import annotations

import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from json import dumps
from pathlib import Path
from threading import Barrier, Event
from urllib.parse import urlsplit

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from job_scout.source_discovery import SourceAdmissionProbe, candidate_from_url
from job_scout.storage.discovery_renewal_budget import RenewalBudgetEvidence, RenewalOpportunity
from job_scout.storage.postgres import PostgresConnection, PostgresRepository
from job_scout.storage.source_discovery import SourceDiscoveryStore, _begin_write
from validation.reviewed_greenhouse_fence_v1.fence import Claim, plan_for_escrow
from validation.reviewed_greenhouse_manifest_v1.manifest import validate_reviewed_manifest

WORKER = "jobsift_claim_lab_worker"
LEGACY = "jobsift_claim_lab_legacy"
SLOT = "fixture-slot"
GENERATION = "fixture-generation-1"
TARGET = "greenhouse:Synthetic-Claim"
PERMIT = sha256(b"synthetic one-use permit").hexdigest()


@contextmanager
def _connect(url, role=None):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "postgresql" or parsed.hostname != "127.0.0.1"
        or parsed.port not in (5432, 59473) or parsed.path != "/jobsift_migration_ci"
        or parsed.username != "postgres" or parsed.query or parsed.fragment
    ):
        raise RuntimeError("only the dedicated disposable loopback fixture is supported")
    if role not in (None, WORKER, LEGACY):
        raise ValueError("unexpected fixture role")
    with psycopg.connect(url, connect_timeout=4) as db:
        db.execute("SET LOCAL lock_timeout = '5s'")
        db.execute("SET LOCAL statement_timeout = '10s'")
        if role is not None:
            db.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        yield db


def _claim(url, params):
    with _connect(url, WORKER) as db:
        receipt = db.execute(
            "SELECT reviewed_claim_lab.claim(%s,%s,%s,%s,%s,%s)", params,
        ).fetchone()[0]
    # Leaving the connection context commits before handing the receipt to egress.
    return receipt


def _state(url, identity=TARGET):
    with _connect(url) as db:
        return db.execute(
            "SELECT state FROM reviewed_claim_lab.escrow WHERE identity=%s", (identity,),
        ).fetchone()[0]


def _legacy_observe(raw, identity, seen_at):
    raw.row_factory = dict_row
    connection = PostgresConnection(raw)
    _begin_write(connection)
    slug = identity.removeprefix("greenhouse:")
    witness = f"https://job-boards.greenhouse.io/{slug}/jobs/1"
    value = candidate_from_url(witness)
    assert value is not None and value["target_identity"] == identity
    SourceDiscoveryStore._observe_one(connection, {
        **value, "discovery_source": "synthetic-ordinary-authority",
        "crawl_id": "fixture", "captured_at": "fixture", "query_id": "fixture",
        "discovered_url": witness, "observed_at": seen_at,
    })


def _plan(now):
    slug = TARGET.removeprefix("greenhouse:")
    root = f"https://job-boards.greenhouse.io/{slug}"
    owner = f'<a href="{root}">Jobs</a>'.encode()
    feed = dumps({"jobs": [{"id": 1, "absolute_url": f"{root}/jobs/1"}]}).encode()
    captures = {sha256(raw).hexdigest(): raw for raw in (owner, feed)}

    def capture(url, media, raw):
        return {
            "url": url, "status": 200, "content_type": media,
            "captured_at": (now - timedelta(seconds=1)).isoformat(),
            "sha256": sha256(raw).hexdigest(),
        }

    manifest = dumps({
        "schema": "reviewed-greenhouse-manifest-v1", "reviewed_at": now.isoformat(),
        "boards": [{
            "root_url": root, "owner_host": "hiring.example", "witness_id": 1,
            "owner_page": capture("https://hiring.example/careers", "text/html", owner),
            "feed": capture(
                f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", "application/json", feed,
            ),
        }],
    }).encode()
    pin = sha256(manifest).hexdigest()
    reviewed = validate_reviewed_manifest(
        manifest, approved_manifest_sha256=pin, captures=captures, existing_identities=frozenset(), now=now,
    )
    ordinary = [f"greenhouse:Synthetic-overdue-{i:02}" for i in range(19)]
    protected = "greenhouse:Synthetic-protected"
    rows = [{
        "target_identity": key,
        "latest_health_checked_at": (
            now - timedelta(hours=48)
            + (timedelta(minutes=10) if key == protected else -timedelta(minutes=1))
        ).isoformat(),
        "latest_health_evidence_sha256": "a" * 64,
    } for key in (*ordinary, protected)]
    proof = RenewalBudgetEvidence(
        now, RenewalOpportunity(now, now + timedelta(minutes=3), 20), (), (ordinary[-1],),
    )
    return plan_for_escrow(
        reviewed=reviewed, expected_manifest_pin=pin,
        supplied_claim=Claim(GENERATION, SLOT, pin, TARGET, reviewed.valid_until, PERMIT),
        baseline=[(r, "expiry_guard") for r in rows], unchecked=[{"target_identity": TARGET}],
        previous=rows, attestation=proof, now=now, limit=20,
    )


def _seed_fixtures(url):
    sql_source = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    with _connect(url) as db:
        now = db.execute("SELECT clock_timestamp()").fetchone()[0]
        planned = _plan(now)
        claim = planned.claim
        attestation = sha256(dumps({
            "slot_id": claim.slot_id,
            "generation": claim.generation,
            "manifest_sha256": claim.manifest_sha256,
            "identity": claim.identity,
            "capture_expires_at": claim.original_expiry.isoformat(),
            "starts_at": planned.opportunity.current.starts_at.isoformat(),
            "complete_by": planned.opportunity.current.complete_by.isoformat(),
            "ordinary_reservations": planned.retained_ids,
            "logical_cap": planned.total,
            "first_reserved": 1,
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        db.execute(sql_source)
        db.execute(
            "INSERT INTO reviewed_claim_lab.slots "
            "(slot_id,generation,attestation_sha,active_window,logical_cap,ordinary_reserved,first_reserved) "
            "VALUES (%s,%s,%s,tstzrange(%s,%s,'[)'),%s,%s,%s)",
            (
                claim.slot_id, claim.generation, attestation, now,
                planned.opportunity.current.complete_by, planned.total, len(planned.retained_ids), 1,
            ),
        )
        for identity, expiry in (
            (TARGET, claim.original_expiry),
            ("greenhouse:Synthetic-Expired", now - timedelta(seconds=1)),
            ("greenhouse:Synthetic-Alias", claim.original_expiry),
            # Tests capacity even if an erroneous trusted fixture grants this extra seed.
            ("greenhouse:Synthetic-Extra", claim.original_expiry),
        ):
            db.execute(
                "INSERT INTO reviewed_claim_lab.escrow "
                "(slot_id,identity,manifest_sha,permit_sha,original_expiry) VALUES (%s,%s,%s,%s,%s)",
                (claim.slot_id, identity, claim.manifest_sha256, PERMIT, expiry),
            )
    with _connect(url, LEGACY) as db:
        _legacy_observe(db, "greenhouse:Synthetic-Ordinary", now)
    return now, (SLOT, GENERATION, attestation, TARGET, claim.manifest_sha256, PERMIT)


def _prove_alias_recheck(url, params, now):
    claimant_connected = Event()
    pid = []

    def behind_writer():
        with _connect(url, WORKER) as waiting:
            pid.append(waiting.info.backend_pid)
            claimant_connected.set()
            outcome = waiting.execute(
                "SELECT reviewed_claim_lab.claim(%s,%s,%s,%s,%s,%s)", params,
            ).fetchone()[0]
        return outcome

    with ThreadPoolExecutor(max_workers=1) as workers:
        with _connect(url, LEGACY) as writer:
            _legacy_observe(writer, "greenhouse:Synthetic-ALIAS", now)
            future = workers.submit(behind_writer)
            assert claimant_connected.wait(timeout=4)
            deadline = time.monotonic() + 3
            with _connect(url) as observer:
                while True:
                    # The block proves this is an overlapping transaction, not
                    # merely a before/after mock of the alias check.
                    waited = observer.execute(
                        "SELECT wait_event FROM pg_stat_activity WHERE pid=%s", (pid[0],),
                    ).fetchone()
                    if waited is not None and waited[0] == "advisory":
                        break
                    assert time.monotonic() < deadline, "claim did not wait behind existing writer"
                    observer.execute("SELECT pg_stat_clear_snapshot()")
                    time.sleep(0.01)
        assert future.result(timeout=5) is None
    assert _state(url, params[3]) == "staged"


def exercise_durable_claim(url):
    now, params = _seed_fixtures(url)
    assert _state(url) == "staged"
    store = SourceDiscoveryStore(PostgresRepository(url))
    original = store.health_candidates(now=now, limit=20)
    assert [r["target_identity"] for r in original] == ["greenhouse:Synthetic-Ordinary"]
    with pytest.raises(psycopg.errors.ExclusionViolation), _connect(url) as db:
        db.execute(
            "INSERT INTO reviewed_claim_lab.slots "
            "SELECT 'overlapping-fixture-slot',generation,attestation_sha,active_window,"
            "logical_cap,ordinary_reserved,first_reserved FROM reviewed_claim_lab.slots",
        )

    for role, query in (
        (LEGACY, "SELECT * FROM reviewed_claim_lab.escrow"),
        (LEGACY, "SELECT reviewed_claim_lab.claim(NULL,NULL,NULL,NULL,NULL,NULL)"),
        (WORKER, "SELECT * FROM reviewed_claim_lab.escrow"),
        (WORKER, "UPDATE reviewed_claim_lab.escrow SET state='staged'"),
        (WORKER, "UPDATE reviewed_claim_lab.slots SET ordinary_reserved=0"),
        (WORKER, "DELETE FROM public.source_discovery_targets"),
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), _connect(url, role) as db:
            db.execute(query)
    for index in (0, 1, 2, 3, 4, 5):
        wrong = (*params[:index], "wrong", *params[index + 1:])
        assert _claim(url, wrong) is None
    assert _claim(url, (*params[:3], "greenhouse:Synthetic-Expired", *params[4:])) is None
    assert store.health_candidates(now=now, limit=20) == original
    _prove_alias_recheck(url, (*params[:3], "greenhouse:Synthetic-Alias", *params[4:]), now)

    start_together = Barrier(2, timeout=4)

    def simultaneous_claim():
        start_together.wait()
        return _claim(url, params)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(lambda _: simultaneous_claim(), range(2)))
    acquired = [receipt for receipt in outcomes if receipt is not None]
    assert len(acquired) == 1 and _state(url) == "unknown"
    assert _claim(url, (*params[:3], "greenhouse:Synthetic-Extra", *params[4:])) is None

    # A distinct interpreter knows the original capability but not any local
    # memory or receipt; the durable unknown result prevents a repeat attempt.
    restarted = subprocess.run(
        [
            sys.executable, "-c",
            (
                "import sys; from validation.reviewed_greenhouse_claim_v1.exercise import _claim;"
                "raise SystemExit(0 if _claim(sys.argv[1], tuple(sys.argv[2:])) is None else 1)"
            ),
            url, *params,
        ],
        check=False, capture_output=True, timeout=10,
    )
    assert restarted.returncode == 0
    assert restarted.stdout == b"" and restarted.stderr == b""

    physical = []

    def response(request):
        assert _state(url) == "unknown"  # independent connection sees committed consumption
        assert request.method == "GET" and request.url.host == "boards-api.greenhouse.io"
        physical.append(1)
        return httpx.Response(200, json={"jobs": [{"id": 1}]})

    with httpx.Client(transport=httpx.MockTransport(response), trust_env=False) as mock:
        result = SourceAdmissionProbe(mock, delay_seconds=0).probe({
            "source": "greenhouse", "coordinates": {"board": TARGET.removeprefix("greenhouse:")},
        })
    assert result["classification"] == "active" and physical == [1]
    assert _claim(url, params) is None  # simulate loss of response before outcome commit
    with _connect(url, WORKER) as db:
        assert db.execute("SELECT reviewed_claim_lab.finish(%s,'active')", (acquired[0],)).fetchone()[0]
        assert not db.execute(
            "SELECT reviewed_claim_lab.finish(%s,'restricted')", (acquired[0],),
        ).fetchone()[0]
    assert _state(url) == "active" and _claim(url, params) is None

    # Deliberate nondeployment counterexample: once the short lock ends, an
    # independently authorized old writer still controls the ordinary queue.
    with _connect(url, LEGACY) as db:
        _legacy_observe(db, TARGET, now)
    default_choices = store.health_candidates(now=now, limit=20)
    assert any(r["target_identity"] == TARGET and r["health_selection_reason"] == "new_candidate"
               for r in default_choices)
    assert store.admitted_snapshot(now=now)[0] == []  # escrow active is not source admission
