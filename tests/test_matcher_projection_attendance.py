"""Offline evidence of a provider-native marker required by projected matching."""
from test_lever_public_requirements_review import _REQUIRED, _brief, _collect, _sections

from job_scout.domain.models import MatchDecision
from job_scout.matching.attendance import LEVER_PUBLIC_ATTENDANCE_KEY
from job_scout.matching.matcher import match_job
from job_scout.sourcing_plan import _POSTGRES_MATCH_INVENTORY_SQL, _POSTGRES_RUN_MATCH_INVENTORY_SQL
from job_scout.yield_scheduling import _POSTGRES_YIELD_PAYLOAD_SQL


def test_real_lever_negative_marker_must_not_disappear_in_sql_projection():
    job = _collect(_sections(_REQUIRED))
    brief = _brief()
    assert job.raw_metadata[LEVER_PUBLIC_ATTENDANCE_KEY] is True
    assert match_job(job, brief).decision == MatchDecision.REJECT
    # The original recent-inventory and yield SQL removed all raw_metadata,
    # reproducing the exact loss using the existing real collector fixture.
    dropped = job.model_copy(update={"description_html": None, "raw_metadata": {}})
    assert match_job(dropped, brief).decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
    for query in (_POSTGRES_MATCH_INVENTORY_SQL, _POSTGRES_RUN_MATCH_INVENTORY_SQL, _POSTGRES_YIELD_PAYLOAD_SQL):
        assert LEVER_PUBLIC_ATTENDANCE_KEY in query


def _fixture_jobs():
    from uuid import UUID

    rejected = _collect(_sections(_REQUIRED))
    jobs = [rejected]
    for n, title, description in (
        (1, "Senior Backend Software Engineer", "Fully remote US. Build backend APIs and database migrations."),
        (2, "Backend Software Engineer Mobile", "Fully remote US. Build backend web services and mobile integrations."),
    ):
        identity = str(UUID(int=n, version=4))
        url = f"https://jobs.lever.co/fixturecompany/{identity}"
        jobs.append(_collect([], id=identity, hostedUrl=url, applyUrl=url+"/apply", text=title, descriptionPlain=description))
    return [job.model_copy(update={"raw_metadata": {**job.raw_metadata, "unused_provider_payload": "P"*20_000},
                                  "description_html": "<p>" + "H"*4_096 + "</p>"}) for job in jobs]


def _reference_matching_projection(job):
    """Reference logical shape only; exact SQL execution requires native PG."""
    from job_scout.domain.models import Job

    payload = job.model_dump(mode="json")
    payload.pop("description_html")
    raw = payload.pop("raw_metadata")
    if job.source == "lever" and raw.get(LEVER_PUBLIC_ATTENDANCE_KEY) is True:
        payload["raw_metadata"] = {LEVER_PUBLIC_ATTENDANCE_KEY: True}
    return Job.model_validate(payload)


def _brief_with_signal():
    return _brief().model_copy(update={"preferred_terms": ["backend"]})


def _evaluate_and_prepare(repo, brief, snapshot, evaluated_at, tmp_path, label):
    from job_scout.domain.daily_batch import DailyBatchRequest
    from job_scout.orchestration.daily_batch import prepare_daily_batch
    from job_scout.sourcing_plan import evaluate_recent_inventory
    from job_scout.storage.daily_batches import DailyBatchStore

    report, ids = evaluate_recent_inventory(repository=repo, brief=brief, snapshot=snapshot,
                                             evaluated_at=evaluated_at, match_scope_id="attendance-projection")
    batches = DailyBatchStore(repo)
    digest = batches.evidence_digest(brief.client_id, ids, match_scope_id="attendance-projection")
    result = prepare_daily_batch(repository=repo, request=DailyBatchRequest(
        client_id=brief.client_id, destination=str(tmp_path / f"{label}.csv"), idempotency_key=label,
        requested_quota=3, max_jobs_per_employer_per_batch=2, evidence_scope_id="attendance-projection",
        evaluation_id=label, candidate_job_ids=ids, evidence_sha256=digest, match_scope_id="attendance-projection",
        max_posting_age_hours=72, unknown_posting_age_policy="reject", freshness_evaluated_at=evaluated_at,
    ))
    return report, ids, digest, result.counts, batches.export_rows(result.batch_id), result.items


def test_reference_projected_matching_preserves_exact_order_receipts_and_transfer_bound(tmp_path):
    from test_lever_public_requirements_review import _NOW

    from job_scout.sourcing_plan import RecentInventorySnapshot, load_recent_inventory_snapshot
    from job_scout.storage.sqlite import SQLiteRepository

    jobs = _fixture_jobs()
    brief = _brief_with_signal()
    repo = SQLiteRepository(tmp_path / "projection.sqlite")
    repo.upsert_jobs(jobs)
    full = load_recent_inventory_snapshot(repository=repo, evaluated_at=_NOW)
    projected = RecentInventorySnapshot(evaluated_at=_NOW, retention_hours=72,
                                        jobs=tuple(_reference_matching_projection(job) for job in full.jobs))
    assert sorted(j.id for j in full.jobs) == [j.id for j in projected.jobs]
    baseline = _evaluate_and_prepare(repo, brief, full, _NOW, tmp_path, "full")
    reduced = _evaluate_and_prepare(repo, brief, projected, _NOW, tmp_path, "projected")
    assert baseline == reduced
    assert jobs[0].id not in reduced[1] and len(reduced[1]) == 2
    assert len(reduced[-1]) == 2
    assert [item.representative_job_id for item in baseline[-1]] == [item.representative_job_id for item in reduced[-1]]
    # Reference byte accounting, not a native PostgreSQL/Neon wire measurement.
    html_only = sum(len(job.model_copy(update={"description_html": None}).model_dump_json().encode()) for job in full.jobs)
    projected_bytes = sum(len(job.model_dump_json().encode()) for job in projected.jobs)
    print(f"Representative matcher payload bytes (HTML already omitted): {html_only:,} -> {projected_bytes:,}")
    assert projected_bytes < html_only / 5
    assert next(job for job in projected.jobs if job.id == jobs[0].id).raw_metadata == {LEVER_PUBLIC_ATTENDANCE_KEY: True}
    with repo.connect() as connection:
        original = connection.execute("SELECT payload_json FROM jobs ORDER BY id").fetchall()
    assert all("unused_provider_payload" in row["payload_json"] for row in original)


def test_reference_projection_keeps_only_literal_boolean_on_exact_bound_lever():
    from pydantic import HttpUrl

    clean = _collect([])
    for marker in (None, False, "true", 1):
        job = clean.model_copy(update={"raw_metadata": {LEVER_PUBLIC_ATTENDANCE_KEY: marker}})
        projected = _reference_matching_projection(job)
        assert projected.raw_metadata == {}
        assert match_job(projected, _brief()).model_dump(exclude={"evaluated_at"}) == match_job(job, _brief()).model_dump(exclude={"evaluated_at"})
    wrong = clean.model_copy(update={"raw_metadata": {LEVER_PUBLIC_ATTENDANCE_KEY: True},
                                    "apply_url": HttpUrl("https://jobs.lever.co/other-company/8bb6399b-4300-47e7-a488-eaa7ba05d25d/apply")})
    assert _reference_matching_projection(wrong).raw_metadata == {LEVER_PUBLIC_ATTENDANCE_KEY: True}
    assert match_job(_reference_matching_projection(wrong), _brief()).decision != MatchDecision.REJECT
