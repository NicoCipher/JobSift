"""Disposable PostgreSQL acceptance for explicit vacancy reconciliation."""
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta

import pytest
from test_daily_batch import CLIENT, finalize, prepare, request, seed
from test_postgres_integration import migration_database  # noqa: F401

from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.domain.models import SourceTarget
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.upgrade_greenhouse_vacancies import upgrade

pytestmark = pytest.mark.skipif(
    not os.getenv("JOBSIFT_TEST_POSTGRES_URL"), reason="disposable PostgreSQL required",
)


def test_old_schema_upgrade_is_idempotent(migration_database, tmp_path):  # noqa: F811
    now = datetime.now(UTC)
    board = "upgrade-fixture"
    collector = GreenhouseCollector()

    def posting(post, internal, req, age):
        stamp = now - timedelta(hours=age)
        job = collector._normalize(
            _GreenhouseJob.model_validate({
                "id": post, "internal_job_id": internal, "requisition_id": req,
                "title": f"Backend Engineer {post}", "content": f"Distinct wording {post}",
                "absolute_url": f"https://job-boards.greenhouse.io/{board}/jobs/{post}",
                "first_published": stamp,
            }),
            SourceTarget(source="greenhouse", board_id=board, company=board),
        )
        metadata = {key: val for key, val in job.raw_metadata.items()
                    if not key.startswith("greenhouse_")}
        return job.model_copy(update={"raw_metadata": metadata}), {
            "board": board, "posting_id": str(post), "internal_job_id": internal,
            "requisition_id": req, "first_published": stamp.isoformat(),
        }

    pairs = [posting(101, 201, "137", 100), posting(102, 201, "137", 1),
             posting(103, 202, "150", 100), posting(104, 202, "150", 1),
             posting(105, 203, "151", 1)]
    jobs = [job for job, _ in pairs]
    repo = PostgresRepository(migration_database)
    with repo.connect() as c:
        for table in ("greenhouse_unresolved_postings", "greenhouse_vacancy_postings",
                      "greenhouse_vacancy_history"):
            c.execute(f"DROP TABLE {table}")
    seed(repo, jobs)
    path = tmp_path / "out.csv"
    repo.mark_exported(jobs[0].id, CLIENT, str(path))
    manifest = json.dumps({
        "source": "greenhouse", "board": board, "as_of": now.isoformat(),
        "known_posting_ids": ["101", "102", "103", "104", "105", "106"],
        "official_identity_evidence": [item for _, item in pairs],
        "unresolved_ids": ["106"],
    }).encode()

    def snapshot():
        with repo.connect() as c:
            return tuple(
                tuple(tuple(row) for row in c.execute(sql).fetchall())
                for sql in (
                    "SELECT * FROM greenhouse_vacancy_postings ORDER BY board,posting_id",
                    "SELECT * FROM greenhouse_vacancy_history ORDER BY vacancy_key",
                    "SELECT * FROM greenhouse_unresolved_postings ORDER BY board,posting_id",
                    "SELECT * FROM exports ORDER BY job_id",
                    "SELECT * FROM group_deliveries ORDER BY group_id",
                    "SELECT id,last_seen_at,last_verified_at FROM jobs ORDER BY id",
                )
            )

    stamp = hashlib.sha256(manifest).hexdigest()
    assert upgrade(migration_database, manifest, stamp)["distinct_vacancies"] == 3
    first = snapshot()
    assert upgrade(migration_database, manifest, stamp)["mapped_existing"] == 5
    assert snapshot() == first
    result = prepare(repo, request(
        repo, path, jobs[1:2] + jobs[3:], max_jobs_per_employer_per_batch=3,
        max_posting_age_hours=72, freshness_evaluated_at=now,
        unknown_posting_age_policy="reject",
    ))
    assert result.selected_count == 1
    assert result.items[0].representative_job_id == jobs[4].id
    assert not path.exists()
    # A late, unparsed legacy delivery URL for an unresolved posting
    # must invalidate selection while leaving the destination untouched.
    with repo.connect() as c:
        c.execute("INSERT INTO destination_observed_links VALUES (?,?,?,?,?,?,?)", (
            CLIENT, str(path), f"https://boards.greenhouse.io/{board}/jobs/106",
            None, None, None, now.isoformat(),
        ))
    held = finalize(repo, result)
    assert held.status == "failed" and "unresolved Greenhouse vacancy history" in held.error
    assert not path.exists()
