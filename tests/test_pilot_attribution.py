from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from job_scout.domain.models import Job
from job_scout.pilot_attribution import eligible_counts, replacement_jobs


def fixture():
    now = datetime.now(UTC)
    job = Job(
        id="new", source="ashby", source_job_id="1", source_board_id="replacement",
        title="Software Engineer", company="Fixture",
        job_url="https://jobs.ashbyhq.com/replacement/1",
        apply_url="https://jobs.ashbyhq.com/replacement/1/application",
        canonical_url="https://jobs.ashbyhq.com/replacement/1",
        remote_status="remote", country="United States", content_fingerprint="fixture",
    )
    fan = SimpleNamespace(collection_started_at=now-timedelta(minutes=5),
                          collection_completed_at=now-timedelta(minutes=2),
                          persisted_at=now-timedelta(minutes=1))
    row = {
        "batch_id": "batch", "assembled_at": now.isoformat(), "job_id": job.id,
        "group_id": "group", "decision": "strong_match", "disposition": "outside_quota",
        "not_new": False, "ordinary_overlap": False, "canonical_url": str(job.canonical_url),
        "fingerprint": job.content_fingerprint, "lifecycle": "new",
        "first_seen_at": fan.persisted_at.isoformat(), "evaluated_at": now.isoformat(),
        "delivered": False,
        "proof": {
            "job_id": job.id, "source": job.source, "board": job.source_board_id,
            "provider_posting_id": job.source_job_id, "canonical_url": str(job.canonical_url),
            "content_fingerprint": job.content_fingerprint,
            "authority": "employer_verified_first_publication", "evidence_ref": "fixture",
            "original_at": (now-timedelta(hours=72)).isoformat(),
            "verified_at": (now-timedelta(minutes=2)).isoformat(),
        },
    }
    return job, fan, row


def test_original_proof_and_exact_new_group_required():
    job, fan, row = fixture()
    batches = {"US": "batch", "Europe": "other"}
    got = eligible_counts([row, row], {job.id: job}, batches, [], fan)
    assert got["verified_new"] == {"US": 1, "Europe": None}
    for patch in ({"ordinary_overlap": True}, {"not_new": True}, {"proof": None},
                  {"decision": "needs_review"}, {"disposition": "historically_suppressed"},
                  {"fingerprint": "different"}, {"lifecycle": "closed"},
                  {"first_seen_at": (fan.collection_started_at-timedelta(seconds=1)).isoformat()},
                  {"proof": row["proof"] | {"original_at":
                        (datetime.fromisoformat(row["evaluated_at"])-timedelta(hours=72,seconds=1)).isoformat()}}):
        assert eligible_counts([row | patch], {job.id: job}, batches, [], fan)["verified_new"]["US"] == 0
    assert eligible_counts([row], {job.id: job}, batches,
                           [{"job_id": "held", "canonical_url": str(job.canonical_url)}],
                           fan)["verified_new"]["US"] == 0
    assert eligible_counts([row | {"assembled_at": fan.collection_started_at.isoformat()}],
                           {job.id: job}, batches, [], fan)["verified_new"]["US"] is None


def test_replacement_only_excludes_ordinary_duplicates_and_partial():
    job, _, _ = fixture()
    proof = {"replacement_routes": ["ashby:replacement"]}
    target = SimpleNamespace(target_identity="ashby:replacement",
                             status=SimpleNamespace(value="success"), jobs=[job])
    counts, jobs = replacement_jobs(proof, [SimpleNamespace(targets=[target])])
    assert counts["ashby:replacement"]["normalized"] == 1 and set(jobs) == {job.id}
    ordinary = SimpleNamespace(target_identity="ashby:ordinary", jobs=[job])
    assert replacement_jobs(proof, [SimpleNamespace(targets=[target,ordinary])])[1] == {}
    target.status.value = "partial"
    assert replacement_jobs(proof, [SimpleNamespace(targets=[target])])[1] == {}
