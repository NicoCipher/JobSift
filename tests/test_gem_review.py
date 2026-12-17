"""No-network contract tests for the review-only Gem board reader."""
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import CollectionStatus, SearchBrief, SourceTarget
from job_scout.matching.matcher import match_job
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.gem_job_board_v1.review import GemReviewCollector

NOW = datetime(2026, 12, 17, 14, tzinfo=UTC)
TARGET = SourceTarget(board_id="fixture", company="Fixture")


def row(post, internal="job-A", req="137", age=1, **changes):
    return {
        "id": post, "internal_job_id": internal, "requisition_id": req,
        "title": "Software Engineer",
        "first_published_at": (NOW - timedelta(hours=age)).isoformat(),
        "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
        "absolute_url": f"https://jobs.gem.com/fixture/{post}",
        "content": "<p>Build backend software. Fully remote in the United States.</p>",
        "location": {"name": "United States"}, "location_type": "remote",
    } | changes


def collect(rows, *, prior=None, bad=None):
    calls = []

    def route(req):
        calls.append(str(req.url))
        if req.url.path.endswith("/job_posts/"):
            return httpx.Response(200, json=rows)
        post = req.url.path.split("/")[-1]
        if post == bad:
            return httpx.Response(404)
        return httpx.Response(200, json=next(r for r in rows if r["id"] == post))

    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        result = GemReviewCollector(client, clock=lambda: NOW).collect(TARGET, prior=prior)
    return result, calls


class GemReviewTest(unittest.TestCase):
    def test_first_post_not_first_vacancy_and_history_survives_removed_alias(self):
        old, new = row("old", age=100), row("new")
        result, calls = collect([old, new, row("distinct", "job-B", "150")])
        self.assertEqual(result.status, CollectionStatus.SUCCESS)
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(result.jobs), 3)
        ages = [j.raw_metadata["earliest_known_vacancy_at"] for j in result.jobs]
        self.assertEqual(ages[0], ages[1])
        self.assertNotEqual(ages[1], ages[2])
        self.assertTrue(all(j.posted_at is None for j in result.jobs))
        replay, calls = collect([new], prior={
            ("fixture", "job-A", "137"): NOW - timedelta(hours=100),
        })
        self.assertEqual(replay.jobs[0].raw_metadata["earliest_known_vacancy_at"], ages[0])

    def test_exact_direct_url_remote_and_live_detail(self):
        positive, _ = collect([row("new")])
        self.assertEqual(positive.jobs[0].eligible_countries, {"United States"})
        self.assertEqual(str(positive.jobs[0].apply_url), "https://jobs.gem.com/fixture/new")
        hybrid, _ = collect([row("new", location_type="hybrid")])
        self.assertFalse(hybrid.jobs[0].eligible_countries)
        unknown, _ = collect([row("new", location={"name": "Remote"})])
        self.assertFalse(unknown.jobs[0].eligible_countries)
        for records, bad in (
            ([row("new", absolute_url="https://jobs.gem.com/other/new")], None),
            ([row("new", first_published_at=None)], None),
            ([row("new")], "new"),
        ):
            result, _ = collect(records, bad=bad)
            self.assertEqual(result.status, CollectionStatus.PARTIAL)
            self.assertFalse(result.jobs)

    def test_real_matcher_and_prepare_never_deliver_unproved_original(self):
        result, _ = collect([row("new"), row("alias"), row("fresh", "job-B", "150")])
        brief = SearchBrief(client_id="gem-review", target_roles=["Software Engineer"])
        with tempfile.TemporaryDirectory() as tmp:
            repo = SQLiteRepository(Path(tmp) / "db.sqlite")
            for job in result.jobs:
                repo.upsert_job(job)
                repo.save_match(match_job(job, brief))
            ids = tuple(job.id for job in result.jobs)
            dest = Path(tmp) / "never.csv"
            req = DailyBatchRequest(
                client_id=brief.client_id, destination=str(dest), requested_quota=3,
                idempotency_key="review", evidence_scope_id="mock", evaluation_id="mock",
                candidate_job_ids=ids, max_posting_age_hours=72, unknown_posting_age_policy="reject",
                freshness_evaluated_at=NOW, original_publication_proofs=(),
                evidence_sha256=DailyBatchStore(repo).evidence_digest(brief.client_id, ids),
            )
            batch = prepare_daily_batch(repository=repo, request=req)
            self.assertEqual(batch.selected_count, 0)
            self.assertFalse(dest.exists())
            with repo.connect() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM exports").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
