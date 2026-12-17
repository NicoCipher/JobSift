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


def collect(rows, *, prior=None, bad=None, target=TARGET, detail_overrides=None):
    calls = []

    def route(req):
        calls.append(str(req.url))
        if req.url.path.endswith("/job_posts/"):
            return httpx.Response(200, json=rows)
        post = req.url.path.split("/")[-1]
        if post == bad:
            return httpx.Response(404)
        detail = next(r for r in rows if r["id"] == post)
        return httpx.Response(200, json=detail | (detail_overrides or {}).get(post, {}))

    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        result = GemReviewCollector(client, clock=lambda: NOW).collect(target, prior=prior)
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

    def test_detail_budget_prioritizes_fresh_us_software_not_a_new_alias(self):
        older_siblings = [
            row(f"old{i}", f"other-{i}", f"req-{i}", age=96)
            for i in range(8)
        ]
        alias = row("alias", "job-A", "137")
        fresh = row("fresh", "job-B", "150", location={"name": "United States - Remote"})
        known_old = row("old-parent-alias", "job-A", "137", age=120)
        result, calls = collect([*older_siblings, alias, fresh, known_old])
        self.assertEqual(len(calls), 9)
        self.assertTrue(calls[1].endswith("/fresh"))
        self.assertNotIn("alias", [job.source_job_id for job in result.jobs])
        self.assertNotIn("old-parent-alias", [job.source_job_id for job in result.jobs])
        self.assertEqual(result.jobs[0].eligible_countries, {"United States"})
        self.assertIsNone(result.jobs[0].posted_at)

    def test_public_fetch_label_and_old_first_date_survive_newer_update(self):
        # Public ATS metadata only; use a stub body.
        fetch_row = {'absolute_url': 'https://jobs.gem.com/fetch/am9icG9zdDqcPLU_pAksbUNimaNKdiiL',
         'id': 'am9icG9zdDqcPLU_pAksbUNimaNKdiiL',
         'internal_job_id': 'am9iOleFAotP6ojMQQ_o7_sQFjU',
         'requisition_id': 'FET-1042',
         'title': 'Senior Backend Engineer II, Data & Agentic Context Platforms',
         'first_published_at': '2026-09-08T21:15:41.255Z',
         'updated_at': '2026-12-15T18:00:41.630Z',
         'location': {'name': 'United States'},
         'location_type': 'remote',
         'content': '<p>Fixture body; timestamps and identity are from the public Fetch '
                    'feed.</p>'}

        result, calls = collect([fetch_row], target=SourceTarget(board_id="fetch", company="Fetch"))
        self.assertEqual(len(calls), 2)
        job = result.jobs[0]
        self.assertEqual(job.eligible_countries, {"United States"})
        original = datetime.fromisoformat(job.raw_metadata["earliest_known_vacancy_at"])
        self.assertLess(original, NOW - timedelta(hours=72))
        self.assertIsNone(job.posted_at)

    def test_public_fetch_us_remote_alias_is_recognized_exactly(self):
        public_metadata = {'id': 'am9icG9zdDo6q84VRHkxL8uLlP7IwKeT',
         'internal_job_id': 'am9iOmBRc1rz_KgJPX0fYpGhU_U',
         'requisition_id': 'P-FET-843',
         'title': 'Senior iOS Software Engineer I',
         'first_published_at': '2026-04-07T14:28:29.964Z',
         'absolute_url': 'https://jobs.gem.com/fetch/am9icG9zdDo6q84VRHkxL8uLlP7IwKeT',
         'location': {'name': 'United States - Remote'},
         'location_type': 'remote',
         'content': '<p>Test fixture body.</p>'}
        fetch = SourceTarget(board_id="fetch", company="Fetch")
        result, _ = collect([public_metadata], target=fetch)
        self.assertEqual(result.jobs[0].eligible_countries, {"United States"})
        self.assertIsNone(result.jobs[0].posted_at)

    def test_remote_alias_requires_matching_detail_and_explicit_remote_state(self):
        remote = row("new", location={"name": "United States - Remote"})
        for override in ({"location": {"name": "United States"}}, {"location_type": "hybrid"}):
            result, _ = collect([remote], detail_overrides={"new": override})
            self.assertFalse(result.jobs[0].eligible_countries)
            self.assertIsNone(result.jobs[0].posted_at)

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
