"""Tests for sealing, decrypting, and deduplicating 26+ review-only leads without public leaks."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from validation.no_neon_discovery.review_links import (
    SEALED_MARKER,
    build_review_snapshot,
    merge_review_items,
    open_review_snapshot,
    seal_review_snapshot,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
TEST_KEY = base64.urlsafe_b64encode(b"k" * 32).rstrip(b"=").decode("ascii")


def _twenty_six_report() -> dict[str, object]:
    personio_rows = [
        {
            "title": f"Software Engineer {i}",
            "url": f"https://personio.jobs.personio.de/job/{2919628 + i}",
            "posting_signal": None,
            "delivery_disposition": "unverified_review_only",
            "review_reason": "needs_original_date_proof",
        }
        for i in range(25)
    ]
    teamtailor_rows = [
        {
            "title": "Backend Software Engineer",
            "url": "https://career.teamtailor.com/jobs/8909399-backend-software-engineer",
            "posting_signal": (NOW - timedelta(hours=12)).isoformat(),
            "delivery_disposition": "unverified_review_only",
            "review_reason": "advertised_date_only",
        }
    ]
    return {
        "as_of": NOW.isoformat(),
        "mode": "no_neon_review",
        "links_published": 0,
        "delivery_history_checked": False,
        "providers": {
            "personio": {
                "board": "personio:personio.jobs.personio.de",
                "status": "reviewed_not_delivery_verified",
                "review_only": personio_rows,
            },
            "teamtailor": {
                "board": "teamtailor:career.teamtailor.com",
                "status": "reviewed_not_delivery_verified",
                "review_only": teamtailor_rows,
            },
            "rippling": {
                "board": "rippling:blocked",
                "status": "excluded",
                "review_only": [
                    {
                        "title": "Should Never Appear",
                        "url": "https://ats.rippling.com/acme/jobs/1",
                        "posting_signal": NOW.isoformat(),
                    }
                ],
            },
            "bamboohr": {
                "board": "bamboohr:blocked",
                "status": "excluded",
                "review_only": [
                    {
                        "title": "Should Never Appear Either",
                        "url": "https://acme.bamboohr.com/careers/1",
                        "posting_signal": NOW.isoformat(),
                    }
                ],
            },
        },
    }


def test_twenty_six_leads_round_trip_sealed_without_plaintext_or_delivery():
    snapshot = build_review_snapshot(_twenty_six_report(), now=NOW)
    assert snapshot["review_only"] is True
    assert snapshot["links_published"] == 0
    assert len(snapshot["items"]) == 26
    assert {item["provider"] for item in snapshot["items"]} == {"personio", "teamtailor"}
    assert all(item["status"] == "needs_review" for item in snapshot["items"])
    assert all(item["delivery_eligible"] is False for item in snapshot["items"])
    assert all(item["first_publication_verified"] is False for item in snapshot["items"])

    envelope = seal_review_snapshot(snapshot, TEST_KEY)
    assert envelope.startswith("v1.")
    assert "personio.jobs.personio.de" not in envelope
    assert "career.teamtailor.com" not in envelope
    assert "Software Engineer" not in envelope

    opened = open_review_snapshot(envelope, TEST_KEY)
    assert len(opened["items"]) == 26
    assert opened["links_published"] == 0


def test_replay_and_slug_rename_do_not_duplicate_leads():
    first = build_review_snapshot(_twenty_six_report(), now=NOW)
    renamed_report = _twenty_six_report()
    renamed_report["providers"]["teamtailor"]["review_only"][0]["url"] = (
        "https://career.teamtailor.com/jobs/8909399-senior-backend-engineer"
    )
    second = build_review_snapshot(
        renamed_report, now=NOW + timedelta(hours=2), prior_items=first["items"],
    )
    assert len(second["items"]) == 26
    replayed = merge_review_items(first["items"], second["items"], now=NOW + timedelta(hours=3))
    assert len(replayed) == 26
    teamtailor = [row for row in replayed if row["provider"] == "teamtailor"]
    assert len(teamtailor) == 1
    assert teamtailor[0]["first_seen_at"] == NOW.isoformat()
    assert teamtailor[0]["url"].endswith("8909399-senior-backend-engineer")


def test_stale_future_unsafe_and_delivery_claimed_rows_fail_closed():
    report = {
        "as_of": NOW.isoformat(),
        "mode": "supplemental_board_review",
        "boards": [
            {
                "board": "greenhouse:fixture",
                "status": "success",
                "review_only": [
                    {
                        "title": "Stale",
                        "url": "https://job-boards.greenhouse.io/fixture/jobs/1",
                        "posting_signal": (NOW - timedelta(hours=73)).isoformat(),
                    },
                    {
                        "title": "Future",
                        "url": "https://job-boards.greenhouse.io/fixture/jobs/2",
                        "posting_signal": (NOW + timedelta(minutes=5)).isoformat(),
                    },
                    {
                        "title": "Insecure",
                        "url": "http://job-boards.greenhouse.io/fixture/jobs/3",
                        "posting_signal": NOW.isoformat(),
                    },
                    {
                        "title": "Claimed deliverable",
                        "url": "https://job-boards.greenhouse.io/fixture/jobs/4",
                        "posting_signal": NOW.isoformat(),
                        "delivery_eligible": True,
                    },
                    {
                        "title": "Valid needs review",
                        "url": "https://job-boards.greenhouse.io/fixture/jobs/5",
                        "posting_signal": (NOW - timedelta(hours=2)).isoformat(),
                        "match_signal": "needs_review",
                    },
                ],
            }
        ],
    }
    snapshot = build_review_snapshot(report, now=NOW)
    assert [item["url"] for item in snapshot["items"]] == [
        "https://job-boards.greenhouse.io/fixture/jobs/5"
    ]
    assert snapshot["items"][0]["status"] == "needs_review"
    assert snapshot["items"][0]["delivery_eligible"] is False


def test_single_provider_allows_more_than_25_review_leads():
    report = {
        "as_of": NOW.isoformat(),
        "mode": "no_neon_review",
        "providers": {
            "personio": {
                "board": "personio:personio.jobs.personio.de",
                "status": "reviewed_not_delivery_verified",
                "review_only": [
                    {"title": f"Role {i}", "url": f"https://personio.jobs.personio.de/job/{i}"}
                    for i in range(1, 27)
                ],
            }
        },
    }
    snapshot = build_review_snapshot(report, now=NOW)
    assert len(snapshot["items"]) == 26


def test_cli_seal_emits_no_plaintext_and_skips_when_key_missing(tmp_path):
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(_twenty_six_report()), encoding="utf-8")

    env_unset = {k: v for k, v in os.environ.items() if k != "JOBSIFT_PROVISIONING_KEY"}
    skipped = subprocess.run(
        [sys.executable, "-m", "validation.no_neon_discovery.review_links", "seal", str(report_path)],
        env=env_unset, capture_output=True, text=True, check=True, timeout=10,
    )
    assert skipped.stdout == ""
    assert "personio.jobs.personio.de" not in skipped.stderr

    sealed = subprocess.run(
        [sys.executable, "-m", "validation.no_neon_discovery.review_links", "seal", str(report_path)],
        env={**env_unset, "JOBSIFT_PROVISIONING_KEY": TEST_KEY},
        capture_output=True, text=True, check=True, timeout=10,
    )
    assert sealed.stdout.startswith(SEALED_MARKER + "v1.")
    assert "personio.jobs.personio.de" not in sealed.stdout + sealed.stderr
    assert "career.teamtailor.com" not in sealed.stdout + sealed.stderr
    assert "Software Engineer" not in sealed.stdout + sealed.stderr
    assert "Sealed 26 review-only lead(s)" in sealed.stderr
    with pytest.raises(ValueError, match="authentication"):
        open_review_snapshot(
            sealed.stdout.strip().removeprefix(SEALED_MARKER),
            base64.urlsafe_b64encode(b"x" * 32).rstrip(b"=").decode("ascii"),
        )


def test_seal_refuses_deliverable_or_unkeyed_snapshots():
    snapshot = build_review_snapshot(_twenty_six_report(), now=NOW)
    with pytest.raises(ValueError, match="Missing"):
        seal_review_snapshot(snapshot, "")
    with pytest.raises(ValueError, match="non-deliverable"):
        seal_review_snapshot({**snapshot, "links_published": 1}, TEST_KEY)
