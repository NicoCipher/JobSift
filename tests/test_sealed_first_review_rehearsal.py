"""Closed test-only composition of the real store, quarantine and fan-in proof."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import pytest
import test_post_cutover_inventory_proof as fanin
from test_delivery_profile_release_guards import setup_profile, strict_fixture_brief
from test_postgres_profile_quarantine_rehearsal import (
    CI_SERVICE,
    POSTGRES_URL,
    _arm_in_fixture,
    isolated_repo,
)

from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job, RemoteStatus
from job_scout.export.batch_sheets import sheet_destination
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.production_registry import sha256_json
from job_scout.storage.daily_batches import DailyBatchStore, canonical
from job_scout.strict_generation_scope import Binding, _prove
from validation.post_cutover_inventory_v1.proof import Consumed, candidate_receipt, report_digest

__all__ = ["isolated_repo"]
pytestmark = pytest.mark.skipif(POSTGRES_URL != CI_SERVICE, reason="local disposable PostgreSQL only")
SQL = Path("validation/sealed_first_review_v1/fixture_only.sql")
ATTEMPT = "authorized-fixture-attempt"


class BorrowedTransaction:
    """Use real application stores without letting them commit the outer fixture lock."""

    initialized_only = True

    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def connect(self):
        yield self.connection


def _body(request):
    return canonical(request.model_dump(mode="json"))


@dataclass(frozen=True)
class PrecheckedNative:
    key: str
    committed: object
    payloads: tuple[tuple[str, str], ...]


def _proof_key(request, inputs):
    return sha256_json({
        "request": _body(request), "cutover": inputs["request"].digest(),
        "reference": inputs["reference"].digest(), "report": report_digest(inputs["report"]),
    })


def _payload_digest(job):
    return sha256_json(job.model_dump(mode="json", exclude={"last_seen_at", "discovered_at"}))


def _native_check(request, inputs, approved_reference, committed, spent, fixture_clock):
    artifact_jobs = {
        (observation.target_identity, job.id): job
        for artifact in inputs["artifacts"]
        for observation in artifact.targets
        for job in observation.jobs
    }
    payloads = []
    for job_id in request.candidate_job_ids:
        routes = [target for target, member in committed.memberships if job_id == member]
        if len(routes) != 1:
            raise ValueError("uncertain candidate membership")
        candidate_receipt(
            **(inputs | {
                "committed": committed, "consumed": spent, "now": fixture_clock,
                "target": routes[0], "job_id": job_id,
                "approved_reference_sha256": approved_reference,
            })
        )
        source = artifact_jobs.get((routes[0], job_id))
        if source is None:
            raise ValueError("candidate payload is missing")
        payloads.append((job_id, _payload_digest(source)))
    return PrecheckedNative(_proof_key(request, inputs), committed, tuple(payloads))


def _seal(
    repo, binding, request, inputs, *, attempt, fixture_clock,
    fail_before_commit=False, prechecked=None,
):
    """No runtime caller. The authority and clock are trusted fixture inputs."""
    cutover = inputs["request"]
    report = inputs["report"]
    ref = inputs["reference"]
    with repo.connect() as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT p.*,d.spreadsheet_id,d.tab_name,d.config_sha256 "
            "FROM client_delivery_profiles p JOIN client_sheet_destinations d "
            "USING(client_id,destination_id) WHERE p.client_id=? AND p.destination_id=? "
            "FOR UPDATE OF p,d",
            (binding.client_id, binding.destination_id),
        ).fetchone()
        approved = c.execute(
            "SELECT * FROM validation_sealed_review.authorization WHERE request_id=? FOR UPDATE",
            (cutover.request_id,),
        ).fetchone()
        marker = c.execute(
            "SELECT * FROM validation_sealed_review.cutover_marker "
            "WHERE client_id=? AND destination_id=? FOR UPDATE",
            (binding.client_id, binding.destination_id),
        ).fetchone()
        if row is None or approved is None or marker is None or ref is None or report is None:
            raise ValueError("missing sealed authority")
        scope = f"{binding.plan_id}:{report.run_id}:sealed-first-review"
        exact = (
            approved["attempt_id"] == attempt
            and approved["reference_id"] == ref.reference_id
            and approved["reference_sha"] == ref.digest()
            and approved["request_sha"] == cutover.digest()
            and approved["report_sha"] == report_digest(report)
            and approved["artifact_sha"] == report.artifact_set_sha256
            and approved["run_id"] == report.run_id
            and approved["approved_batch_request"] == _body(request)
            and approved["profile_epoch"] == row["updated_at"] == marker["profile_epoch"]
            and cutover.cutover_id == marker["cutover_id"]
            and cutover.cutoff.isoformat() == marker["cutoff"]
            and approved["control_id"] == delivery_profile_control_id(row["client_id"], row["destination_id"])
            and (approved["client_id"], approved["destination_id"]) == (binding.client_id, binding.destination_id)
            and (cutover.client_id, cutover.destination_id) == (binding.client_id, binding.destination_id)
            and approved["cutover_id"] == cutover.cutover_id
            and row["validation_writer_quarantine"] and row["delivery_mode"] == "review"
            and request.include_needs_review and request.evidence_scope_id == scope
            and request.completeness == "complete" and not request.source_failures
            and request.requested_quota <= row["daily_quota"]
            and request.evaluation_id == scope
            and request.idempotency_key == f"sealed-review:{cutover.cutover_id}"
            and request.candidate_job_ids and request.brief_sha256 == binding.digest
            and request.brief_revision_id == binding.revision and request.match_scope_id == binding.digest
            and (request.client_id, request.destination_id) == (binding.client_id, binding.destination_id)
            and request.destination == f"client-sheet://{binding.destination_id}"
            and fixture_clock <= cutover.expires_at
        )
        if not exact:
            raise ValueError("sealed profile or attempt changed")
        legacy = c.execute(
            "SELECT 1 FROM daily_batches WHERE client_id=? AND destination=? "
            "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
            "OR export_after_sha256 IS NOT NULL OR (status='failed' AND delivered_at IS NULL "
            "AND error LIKE 'prepared posting is no longer fresh at delivery:%')) LIMIT 1",
            (binding.client_id, sheet_destination(row["spreadsheet_id"], row["tab_name"])),
        ).fetchone()
        if legacy is not None:
            raise ValueError("legacy pending generation")
        existing = approved["batch_id"]
        proof = _prove(
            c, binding, None, postgres=True, expected_batch_id=existing,
            expected_generation_id=approved["generation_id"], expect_no_pending=existing is None,
            expected_registration_digest=request.destination_config_sha256,
        )
        if proof.outcome != ("exact_comparable" if existing else "none"):
            raise ValueError("held generation or scope")
        borrowed = BorrowedTransaction(c)
        store = DailyBatchStore(borrowed)
        if existing:
            result = store.get(existing)
            if result.status != "prepared" or _body(result.request) != _body(request):
                raise ValueError("sealed review generation changed")
            if store.export_journal(existing) != (None, None):
                raise ValueError("sealed review acquired an unexpected journal")
            return result

        used = c.execute(
            "SELECT request_id,reference_id,run_id,artifact_sha FROM validation_sealed_review.authorization "
            "WHERE batch_id IS NOT NULL"
        ).fetchall()
        spent = Consumed(*(frozenset(x[field] for x in used) for field in (
            "request_id", "reference_id", "run_id", "artifact_sha",
        )))
        if prechecked is not None:
            for query, cap in (
                ("SELECT 1 FROM inventory_run_jobs WHERE run_id=? LIMIT 1 OFFSET ?",
                 len(prechecked.committed.memberships)),
                ("SELECT 1 FROM inventory_target_observations WHERE run_id=? LIMIT 1 OFFSET ?",
                 len(prechecked.committed.observations)),
            ):
                if c.execute(query, (report.run_id, cap)).fetchone() is not None:
                    raise ValueError("preverified evidence exceeded its locked bound")
        committed = fanin._snapshot(borrowed, report.run_id, cutover.approved_targets)
        if prechecked is None:
            prechecked = _native_check(
                request, inputs, approved["reference_sha"], committed, spent, fixture_clock,
            )
        if (
            prechecked.key != _proof_key(request, inputs)
            or prechecked.committed != committed
            or cutover.request_id in spent.request_ids or ref.reference_id in spent.reference_ids
            or report.run_id in spent.run_ids or report.artifact_set_sha256 in spent.artifact_sets
        ):
            raise ValueError("preverified evidence or consumption changed under lock")
        for job_id, expected_payload in prechecked.payloads:
            current = c.execute("SELECT payload_json FROM jobs WHERE id=?", (job_id,)).fetchone()
            if current is None or _payload_digest(Job.model_validate_json(current["payload_json"])) != expected_payload:
                raise ValueError("candidate payload changed")

        c.execute(
            "INSERT INTO validation_sealed_review.permit "
            "VALUES (pg_backend_pid(),txid_current(),?,?,?)",
            (request.client_id, request.destination, _body(request)),
        )
        result = prepare_daily_batch(repository=borrowed, request=request)
        if result.status != "prepared" or result.selected_count < 1:
            raise ValueError("no review generation")
        left = c.execute("SELECT 1 FROM validation_sealed_review.permit WHERE txid=txid_current()").fetchone()
        if left is not None:
            raise ValueError("review permit not consumed by a new insert")
        written = c.execute(
            "UPDATE validation_sealed_review.authorization SET batch_id=?,generation_id=? "
            "WHERE request_id=? AND batch_id IS NULL",
            (result.batch_id, result.generation_id, cutover.request_id),
        )
        if written.rowcount != 1:
            raise ValueError("authorization already consumed")
        if fail_before_commit:
            raise ValueError("fixture rollback before acknowledgement")
        return result


@pytest.fixture
def prepared_inputs(request, monkeypatch):
    repo = request.getfixturevalue("isolated_repo")
    import psycopg

    with psycopg.connect(repo.database_url) as raw:
        raw.execute(SQL.read_text(encoding="utf-8"))
    gateway, destination, _, profile = setup_profile(repo)
    base_job = fanin._job

    def remote(target):
        source = base_job(target)
        return Job.model_validate(source.model_dump() | {
            "remote_status": RemoteStatus.REMOTE, "location_text": "Remote - US",
        })

    monkeypatch.setattr(fanin, "_job", remote)
    brief = strict_fixture_brief().model_copy(update={"target_roles": ["Software Engineer"]})
    managed = OperatorClientStore(repo).upsert(
        client_id=profile.client_id, destination_id=profile.destination_id, sourcing_plan_id=profile.sourcing_plan_id,
        display_name="Fixture", destination_name="Fixture", brief=brief,
    )
    binding = Binding(
        profile.client_id, profile.destination_id, profile.sourcing_plan_id, "managed",
        f"operator-r{managed.brief_revision}", managed.brief_sha256,
    )
    with repo.connect() as c:
        assert _arm_in_fixture(BorrowedTransaction(c), profile, destination) == "armed"
        c.execute(
            "INSERT INTO validation_sealed_review.cutover_marker VALUES (?,?,?,?,?)",
            (profile.client_id, profile.destination_id, "fixture-cutover",
             profile.updated_at.isoformat(), fanin.NOW.isoformat()),
        )

    # Native synthetic collection starts only after the marker commits.
    inputs = fanin._run(repo)
    cutover = replace(inputs["request"], client_id=profile.client_id, destination_id=profile.destination_id)
    inputs = fanin._seal(inputs, request=cutover)
    store = DailyBatchStore(repo)
    ids = (fanin.JOB,)
    for job_id in ids:
        with repo.connect() as c:
            payload = c.execute("SELECT payload_json FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        repo.save_scoped_match(match_job(Job.model_validate_json(payload), brief), binding.digest)
    scope = f"{binding.plan_id}:{inputs['report'].run_id}:sealed-first-review"
    batch_request = DailyBatchRequest(
        client_id=profile.client_id, destination=destination.logical_uri,
        destination_id=profile.destination_id, destination_config_sha256=destination.config_sha256,
        idempotency_key=f"sealed-review:{cutover.cutover_id}", requested_quota=2,
        include_needs_review=True, candidate_job_ids=ids, completeness="complete",
        max_jobs_per_employer_per_batch=brief.delivery_policy.max_jobs_per_employer_per_batch,
        employer_cooldown_days=brief.delivery_policy.employer_cooldown_days,
        max_posting_age_hours=brief.posting_freshness.max_age_hours,
        unknown_posting_age_policy=brief.posting_freshness.unknown_policy,
        evidence_sha256=store.evidence_digest(profile.client_id, ids, match_scope_id=binding.digest),
        evidence_scope_id=scope, evaluation_id=scope, brief_revision_id=binding.revision,
        brief_sha256=binding.digest, match_scope_id=binding.digest,
    )
    ref, report = inputs["reference"], inputs["report"]
    with repo.connect() as c:
        c.execute(
            "INSERT INTO validation_sealed_review.authorization "
            "(request_id,attempt_id,reference_id,reference_sha,request_sha,report_sha,artifact_sha,run_id,"
            "client_id,destination_id,cutover_id,profile_epoch,control_id,approved_batch_request) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cutover.request_id, ATTEMPT, ref.reference_id, ref.digest(), cutover.digest(),
             report_digest(report), report.artifact_set_sha256, report.run_id, profile.client_id,
             profile.destination_id, cutover.cutover_id, profile.updated_at.isoformat(),
             delivery_profile_control_id(profile.client_id, profile.destination_id), _body(batch_request)),
        )
    return repo, binding, batch_request, inputs, gateway, profile


def _call(values, **kwargs):
    repo, binding, batch_request, inputs, _, _ = values
    return _seal(repo, binding, batch_request, inputs, **({
        "attempt": ATTEMPT, "fixture_clock": fanin.NOW + timedelta(minutes=3),
    } | kwargs))


def _counts(repo):
    with repo.connect() as c:
        return tuple(c.execute(query).fetchone()[0] for query in (
            "SELECT COUNT(*) FROM daily_batches",
            "SELECT COUNT(*) FROM validation_sealed_review.authorization WHERE batch_id IS NOT NULL",
            "SELECT COUNT(*) FROM validation_sealed_review.permit",
            "SELECT COUNT(*) FROM exports",
        ))


def test_first_review_is_atomic_replayable_and_cannot_make_a_journal(prepared_inputs):
    repo, _, batch_request, _, gateway, _ = prepared_inputs
    with pytest.raises(ValueError, match="fixture rollback"):
        _call(prepared_inputs, fail_before_commit=True)
    assert _counts(repo) == (0, 0, 0, 0)
    first = _call(prepared_inputs)
    # Discard the response and ask again: exact generation, no second INSERT.
    retried = _call(prepared_inputs)
    assert first == retried and first.selected_count == 1 and first.status == "prepared"
    assert _counts(repo) == (1, 1, 0, 0)
    assert first.request.include_needs_review and len(gateway.values) == 1
    with pytest.raises(sqlite3.DatabaseError, match="quarantine"), repo.connect() as c:
        c.execute(
            "UPDATE daily_batches SET export_before_sha256=?,export_after_sha256=? WHERE batch_id=?",
            ("a" * 64, "b" * 64, first.batch_id),
        )
    assert DailyBatchStore(repo).export_journal(first.batch_id) == (None, None)
    with pytest.raises(sqlite3.DatabaseError, match="quarantine"):
        prepare_daily_batch(repository=repo, request=batch_request.model_copy(update={"idempotency_key": "other"}))
    assert _counts(repo) == (1, 1, 0, 0)



def test_concurrent_acknowledgements_converge_on_one_review(prepared_inputs):
    repo, _, _, _, gateway, _ = prepared_inputs
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(_call, prepared_inputs)
        two = pool.submit(_call, prepared_inputs)
        result = one.result(timeout=12)
        assert two.result(timeout=12) == result
    assert result.status == "prepared" and result.request.include_needs_review
    assert _counts(repo) == (1, 1, 0, 0)
    assert len(gateway.values) == 1


@pytest.mark.parametrize("case", [
    "untrusted", "expired", "no_authority", "extra_pending", "epoch", "tampered_report", "cutoff",
])
def test_unproved_or_changed_handoff_never_creates_review(prepared_inputs, case):
    repo, binding, _, inputs, _, profile = prepared_inputs
    kwargs = {}
    if case == "untrusted":
        kwargs["attempt"] = "different-attempt"
    elif case == "expired":
        kwargs["fixture_clock"] = inputs["request"].expires_at + timedelta(seconds=1)
    elif case == "no_authority":
        with repo.connect() as c:
            c.execute("DELETE FROM validation_sealed_review.authorization")
    elif case == "extra_pending":
        # Synthetic corruption after the closed marker, never an ordinary write.
        with repo.connect() as c:
            c.execute("ALTER TABLE daily_batches DISABLE TRIGGER validation_profile_writer_quarantine")
            c.execute(
                "INSERT INTO daily_batches (batch_id,client_id,destination,idempotency_key,requested_quota,"
                "selected_count,shortfall,status,assembled_at,request_json,counts_json,dedupe_version) "
                "VALUES (?,?,?,?,1,0,1,'prepared',?,'{}','{}','fixture')",
                ("fixture-unexpected", profile.client_id, f"client-sheet://{profile.destination_id}",
                 "fixture-unexpected", fanin.NOW.isoformat()),
            )
            c.execute("ALTER TABLE daily_batches ENABLE TRIGGER validation_profile_writer_quarantine")
    elif case == "epoch":
        with repo.connect() as c:
            c.execute(
                "UPDATE client_delivery_profiles SET updated_at=? WHERE client_id=? AND destination_id=?",
                ((fanin.NOW + timedelta(days=1)).isoformat(), binding.client_id, binding.destination_id),
            )
    elif case == "cutoff":
        with repo.connect() as c:
            c.execute("UPDATE validation_sealed_review.cutover_marker SET cutoff=?", (
                (fanin.NOW + timedelta(seconds=1)).isoformat(),
            ))
    elif case == "tampered_report":
        inputs["report"] = inputs["report"].model_copy(update={"replayed": True})
    with pytest.raises(ValueError):
        _call(prepared_inputs, **kwargs)
    assert _counts(repo) == (int(case == "extra_pending"), 0, 0, 0)
