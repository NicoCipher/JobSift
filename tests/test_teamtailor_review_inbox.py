import json
from datetime import UTC, datetime

import pytest

from validation.teamtailor_rss_v1.inbox import build_snapshot

NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)


def capture(job="42-test", *, host="employer.teamtailor.com", date="2026-12-18T10:00:00+00:00"):
    url = f"https://{host}/jobs/{job}"
    return {
        "canonical_url": url,
        "candidate_url": url,
        "apply_control_visible": True,
        "posting": {
            "@type": "JobPosting", "title": "Engineer", "datePosted": date,
            "jobLocationType": "TELECOMMUTE",
            "applicantLocationRequirements": {"@type": "Country", "name": "United Kingdom"},
        },
    }


def test_bounded_review_only_snapshot_dedupes_even_when_slug_changes():
    payload = [capture(), capture("42-renamed"), capture("43-another")]
    result = build_snapshot(json.dumps(payload), now=NOW)
    assert result["review_only"] is True
    assert len(result["items"]) == 2
    assert all(row["first_publication_verified"] is False for row in result["items"])


def test_foreign_stale_future_and_unconfirmed_rows_are_excluded():
    missing_apply = capture("46-other")
    missing_apply["apply_control_visible"] = False
    mismatch = capture("47-other")
    mismatch["candidate_url"] = capture("48-other")["candidate_url"]
    payload = [
        capture(host="teamtailor.com.example.org"),
        capture("44-old", date="2026-12-16T11:59:59+00:00"),
        capture("45-future", date="2026-12-19T12:00:01+00:00"),
        missing_apply, mismatch,
    ]
    assert build_snapshot(json.dumps(payload), now=NOW)["items"] == []


def test_rejects_oversized_or_invalid_snapshots():
    with pytest.raises(ValueError):
        build_snapshot(json.dumps([{}] * 26), now=NOW)
    with pytest.raises(ValueError):
        build_snapshot(" " * 32769, now=NOW)
