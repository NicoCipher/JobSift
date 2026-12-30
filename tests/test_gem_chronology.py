"""Hermetic tests of Gem chronology through the real archive collector."""
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from validation.gem_job_board_v1.chronology import build_chronology, main
from validation.gem_job_board_v1.replay import replay

NOW = datetime(2026, 12, 20, 15, tzinfo=UTC)


def row(post, age, internal="job-A", req="req-A", board="fixture"):
    return {
        "id": post,
        "internal_job_id": internal,
        "requisition_id": req,
        "title": "Software Engineer",
        "first_published_at": (NOW - timedelta(hours=age)).isoformat(),
        "absolute_url": f"https://jobs.gem.com/{board}/{post}",
        "content": "<p>Backend software; remote in the United States.</p>",
        "location": {"name": "United States"},
        "location_type": "remote",
    }


def archive(age, *rows, board="fixture", **extra):
    return {
        "board": board,
        "as_of": (NOW - timedelta(hours=age)).isoformat(),
        "list": list(rows),
        "details": {r["id"]: r for r in rows},
    } | extra


class TestGemChronology(unittest.TestCase):
    def test_known_old_alias_expired_but_original_age_stays_held(self):
        first = archive(100, row("old", 140))
        latest = archive(0, row("fresh-looking", 1), row("new", 1, "job-B", "req-B"))
        result = build_chronology([first, latest])
        self.assertEqual(result["delivery_candidates"], 0)
        rows = {r["posting_id"]: r for r in result["current_observations"]}
        self.assertEqual(rows["fresh-looking"]["disposition"], "known_outside_72h")
        self.assertEqual(rows["fresh-looking"]["observed_aliases"], 2)
        self.assertEqual(rows["new"]["disposition"], "unproven_original_date")

    def test_day_boundary_and_unsupported_history_are_not_admitted(self):
        latest = archive(0, row("edge", 72), earliest_observations=[
            {"internal_job_id": "job-A", "requisition_id": "req-A",
             "first_published_at": (NOW - timedelta(hours=900)).isoformat()},
        ])
        result = build_chronology([latest])
        self.assertEqual(result["current_observations"][0]["disposition"], "unproven_original_date")
        self.assertEqual(result["delivery_candidates"], 0)
        self.assertNotIn("internal_job_id", replay(latest)["observations"][0])

    def test_historical_bad_detail_is_not_silently_promoted_to_evidence(self):
        first = archive(90, row("old", 120), details={})
        latest = archive(0, row("now", 1))
        result = build_chronology([first, latest])
        self.assertEqual(result["partial_archives"], 1)
        self.assertEqual(result["current_observations"][0]["observed_aliases"], 1)
        self.assertEqual(result["current_observations"][0]["disposition"], "unproven_original_date")

    def test_changed_post_identity_or_date_keeps_vacancy_held(self):
        first = archive(90, row("old", 120))
        for late in (row("old", 1), row("old", 1, "job-B", "req-B"),
                     row("fresh", 1, "job-A", "req-B"),
                     row("fresh", 1, "job-B", "req-A")):
            with self.subTest(late=late):
                result = build_chronology([first, archive(0, late)])
                verified = result["current_observations"][0]
                self.assertEqual(verified["disposition"], "conflicting_source_history")
                self.assertIsNone(verified["earliest_observed_post_publication"])

    def test_detail_budget_prioritizes_new_parent_over_known_repost(self):
        first = archive(90, row("old", 120))
        latest = archive(0, row("repost", 1), row("fresh", 2, "job-B", "req-B"))
        result = build_chronology([first, latest], details=1)
        self.assertEqual(result["partial_archives"], 1)
        self.assertEqual(result["current_observations"][0]["posting_id"], "fresh")

    def test_reject_mixed_or_nonmonotonic_captures_and_cli(self):
        first = archive(90, row("old", 120))
        latest = archive(0, row("new", 2))
        for invalid in ([latest, first], [first, first],
                        [first, archive(0, row("new", 2, board="other"), board="other")]):
            with self.assertRaises(ValueError):
                build_chronology(invalid)
        with tempfile.TemporaryDirectory() as folder:
            first_path, latest_path = (Path(folder) / name for name in ("first.json", "last.json"))
            first_path.write_text(json.dumps(first), encoding="utf-8")
            latest_path.write_text(json.dumps(latest), encoding="utf-8")
            self.assertEqual(main([str(first_path), str(latest_path)]), 0)
            self.assertEqual(main([str(latest_path), str(first_path)]), 2)

