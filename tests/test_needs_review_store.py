"""Disposable SQLite tests for durable, owner-only Needs Review history."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import UnknownEligibilityPolicy
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.storage.needs_review import NeedsReviewStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.no_neon_discovery.review_links import build_review_snapshot

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
OWNER = "owner:primary"
OTHER_OWNER = "owner:other"


def _twenty_six_snapshot(now: datetime = NOW, *, rename_teamtailor: bool = False) -> dict[str, object]:
    personio = [
        {
            "title": f"Software Engineer {i + 1}",
            "url": f"https://personio.jobs.personio.de/job/{2919628 + i}",
            "posting_signal": None,
            "review_reason": "needs_original_date_proof",
        }
        for i in range(25)
    ]
    tt_slug = "8909399-renamed-backend-role" if rename_teamtailor else "8909399-backend-software-engineer"
    report = {
        "as_of": now.isoformat(),
        "mode": "no_neon_review",
        "providers": {
            "personio": {
                "board": "personio:personio.jobs.personio.de",
                "status": "reviewed_not_delivery_verified",
                "review_only": personio,
            },
            "teamtailor": {
                "board": "teamtailor:career.teamtailor.com",
                "status": "reviewed_not_delivery_verified",
                "review_only": [
                    {
                        "title": "Backend Software Engineer",
                        "url": f"https://career.teamtailor.com/jobs/{tt_slug}",
                        "posting_signal": (now - timedelta(hours=10)).isoformat(),
                        "review_reason": "advertised_date_only",
                    }
                ],
            },
            "rippling": {
                "board": "rippling:blocked",
                "status": "excluded",
                "review_only": [
                    {
                        "title": "Blocked Rippling",
                        "url": "https://ats.rippling.com/acme/jobs/1",
                        "posting_signal": now.isoformat(),
                    }
                ],
            },
            "bamboohr": {
                "board": "bamboohr:blocked",
                "status": "excluded",
                "review_only": [
                    {
                        "title": "Blocked BambooHR",
                        "url": "https://acme.bamboohr.com/careers/1",
                        "posting_signal": now.isoformat(),
                    }
                ],
            },
        },
    }
    return build_review_snapshot(report, now=now)


def test_twenty_six_leads_survive_replay_ten_plus_runs_72h_and_restart(tmp_path):
    db_path = tmp_path / "durable_review.db"
    repo = SQLiteRepository(db_path)
    store = NeedsReviewStore(repo)

    first = store.record_snapshot(OWNER, "run-01", _twenty_six_snapshot(NOW), now=NOW)
    assert first == {
        "run_id": "run-01",
        "replayed": False,
        "inserted": 26,
        "updated": 0,
        "total_for_owner": 26,
    }

    # Exact same run_id replay is a no-op (no duplicate rows, no seen_count bump).
    replay_same = store.record_snapshot(OWNER, "run-01", _twenty_six_snapshot(NOW), now=NOW)
    assert replay_same == {
        "run_id": "run-01",
        "replayed": True,
        "inserted": 0,
        "updated": 0,
        "total_for_owner": 26,
    }

    # Replay under a new run_id with a renamed Teamtailor slug merges cleanly.
    replay_renamed = store.record_snapshot(
        OWNER,
        "run-02",
        _twenty_six_snapshot(NOW, rename_teamtailor=True),
        now=NOW + timedelta(hours=1),
    )
    assert replay_renamed["inserted"] == 0
    assert replay_renamed["updated"] == 26
    assert replay_renamed["total_for_owner"] == 26

    # Run 12 more distinct runs with newer unrelated leads; none of the 26 may be evicted.
    for index in range(3, 15):
        at = NOW + timedelta(hours=index)
        snap = {
            "version": 1,
            "mode": "isolated_known_board_review",
            "observed_at": at.isoformat(),
            "review_only": True,
            "links_published": 0,
            "provider_statuses": {f"greenhouse:board-{index}": "reviewed_not_delivery_verified"},
            "items": [
                {
                    "provider": "greenhouse",
                    "board": f"greenhouse:board-{index}",
                    "title": f"Later Role {index}",
                    "url": f"https://job-boards.greenhouse.io/acme{index}/jobs/{1000 + index}",
                    "posting_signal": at.isoformat(),
                    "first_seen_at": at.isoformat(),
                    "last_seen_at": at.isoformat(),
                    "review_reason": "needs_original_date_proof",
                    "delivery_disposition": "unverified_review_only",
                    "delivery_eligible": False,
                    "first_publication_verified": False,
                    "status": "needs_review",
                }
            ],
        }
        store.record_snapshot(OWNER, f"run-{index:02d}", snap, now=at)

    # Simulate a full restart past 72 hours (96h later).
    del store, repo
    restarted_repo = SQLiteRepository(db_path)
    restarted_store = NeedsReviewStore(restarted_repo)
    later = NOW + timedelta(hours=96)

    history = restarted_store.list_leads(OWNER, now=later, include_expired=True)
    assert history["storage_mode"] == "durable_private_store"
    assert history["history_complete"] is True
    assert history["runs_recorded"] == 14
    assert history["total"] == 38
    assert history["expired_count"] == 38
    assert history["active_count"] == 0
    assert history["delivery_eligible"] is False

    personio_rows = [item for item in history["items"] if item["provider"] == "personio"]
    teamtailor_rows = [item for item in history["items"] if item["provider"] == "teamtailor"]
    assert len(personio_rows) == 25
    assert len(teamtailor_rows) == 1
    assert teamtailor_rows[0]["url"] == "https://career.teamtailor.com/jobs/8909399-renamed-backend-role"
    assert teamtailor_rows[0]["seen_count"] == 2
    assert teamtailor_rows[0]["first_seen_at"] == NOW.isoformat()
    assert all(item["expired"] is True for item in history["items"])
    assert all(item["delivery_eligible"] is False for item in history["items"])
    assert all(item["first_publication_verified"] is False for item in history["items"])
    assert all(item["status"] == "needs_review" for item in history["items"])

    # Active-only view excludes expired items while history still keeps all 38.
    active = restarted_store.list_leads(OWNER, now=later, include_expired=False)
    assert active["total"] == 38
    assert active["expired_count"] == 38
    assert active["items"] == []

    # Different owner sees nothing (owner-only isolation).
    other = restarted_store.list_leads(OTHER_OWNER, now=later, include_expired=True)
    assert other["total"] == 0
    assert other["runs_recorded"] == 0
    assert other["items"] == []

    # Zero review leads enter delivery tables or prepare_daily_batch.
    from job_scout.storage.daily_batches import DailyBatchStore

    batch = prepare_daily_batch(
        repository=restarted_repo,
        request=DailyBatchRequest(
            client_id="client-1",
            destination=str(tmp_path / "daily-batch.csv"),
            idempotency_key="review-isolation-check",
            requested_quota=50,
            evidence_scope_id="scope-1",
            evaluation_id="eval-1",
            candidate_job_ids=(),
            evidence_sha256=DailyBatchStore(restarted_repo).evidence_digest("client-1", ()),
            include_needs_review=False,
            max_posting_age_hours=72,
            unknown_posting_age_policy=UnknownEligibilityPolicy.REJECT,
            freshness_evaluated_at=later,
            original_publication_proofs=(),
        ),
    )
    assert batch.selected_count == 0
    assert batch.items == ()
    with restarted_repo.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0


def test_db_constraints_and_guards_reject_delivery_eligible_or_excluded_providers(tmp_path):
    db_path = tmp_path / "constraints.db"
    repo = SQLiteRepository(db_path)
    store = NeedsReviewStore(repo)

    with pytest.raises(ValueError, match="non-deliverable"):
        store.record_snapshot(
            OWNER,
            "bad-1",
            {"version": 1, "review_only": False, "links_published": 0, "items": []},
            now=NOW,
        )

    with pytest.raises(ValueError, match="owner_id"):
        store.list_leads("   ", now=NOW)

    with repo.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO needs_review_leads ("
                "owner_id, lead_key, provider, board, title, url, posting_signal, "
                "first_seen_at, last_seen_at, review_reason, seen_count, last_run_id, "
                "delivery_disposition, delivery_eligible, first_publication_verified, status"
                ") VALUES (?, ?, 'personio', NULL, 'Bad', 'https://a.jobs.personio.de/job/1', NULL, "
                "?, ?, 'needs_review', 1, 'r1', 'unverified_review_only', 1, 0, 'needs_review')",
                (OWNER, "personio:a.jobs.personio.de:1", NOW.isoformat(), NOW.isoformat()),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO needs_review_leads ("
                "owner_id, lead_key, provider, board, title, url, posting_signal, "
                "first_seen_at, last_seen_at, review_reason, seen_count, last_run_id, "
                "delivery_disposition, delivery_eligible, first_publication_verified, status"
                ") VALUES (?, ?, 'rippling', NULL, 'Bad', 'https://ats.rippling.com/a/jobs/1', NULL, "
                "?, ?, 'needs_review', 1, 'r1', 'unverified_review_only', 0, 0, 'needs_review')",
                (OWNER, "rippling:a:1", NOW.isoformat(), NOW.isoformat()),
            )


def test_cli_ingest_and_list_round_trip(tmp_path):
    db_path = tmp_path / "cli.db"
    snap_path = tmp_path / "snap.json"
    snap_path.write_text(json.dumps(_twenty_six_snapshot(NOW)), encoding="utf-8")

    ingest = subprocess.run(
        [
            sys.executable, "-m", "job_scout.storage.needs_review",
            "ingest", "--db", str(db_path), "--owner", OWNER, "--run-id", "cli-run-1", str(snap_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(ingest.stdout)["inserted"] == 26

    listing = subprocess.run(
        [
            sys.executable, "-m", "job_scout.storage.needs_review",
            "list", "--db", str(db_path), "--owner", OWNER,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(listing.stdout)
    assert data["total"] == 26
    assert data["storage_mode"] == "durable_private_store"
    assert len(data["items"]) == 26
