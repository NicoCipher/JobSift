"""Disposable Pegel documented-field fixture through the active core seam.

No index/API requests, storage, admission, Review, or publication. Vendor field
names are documented in the public Pegel job-skill API reference; all data is
fictional. This proves the same existing transport and strict matching logic
can consume source-neutral evidence, not actual Pegel response or supply.
"""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from job_scout.exact_core_posting import (
    DiscoveryOrigin,
    ExactPostingRequest,
    observe_exact_core_posting,
)
from job_scout.headcountlabs import extract_posting_coordinates
from job_scout.matching.matcher import match_job
from job_scout.search_brief import SearchBrief
from job_scout.source_discovery import candidate_from_url

NOW = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
BRIEF = SearchBrief.model_validate({
    "brief_version": "operator-style-sourcing-brief-v1",
    "client_id": "german-disposable-fixture",
    "target_roles": ["Software Engineer"],
    "preferred_terms": ["software"],
    "target_market": {"countries": ["Germany"], "intent": "must", "unknown_policy": "reject"},
    "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "reject"},
    "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
    "delivery_policy": {"max_jobs_per_employer_per_batch": 2},
})


@pytest.mark.parametrize(
    ("case", "expected_status", "expected_freshness", "expected_eligible"),
    [
        ("fresh", "verified", "fresh_72h", True),
        ("stale", "verified", "stale_over_72h", False),
        ("unknown", "verified", "unknown_posting_age", False),
        ("wrong_region", "verified", "fresh_72h", False),
        ("wrong_id", "malformed_response", None, False),
        ("closed", "closed_at_employer", None, False),
    ],
)
def test_pegel_fictional_lead_observes_existing_core_and_strict_brief(
    case, expected_status, expected_freshness, expected_eligible,
):
    # https://github.com/ElxMaj/pegel-berlin-job-skill/blob/main/references/pegel-api.md
    record = {
        "id": "00000000-0000-4000-8000-000000000123",
        "title": "Software Engineer",
        "company": {"slug": "example", "name": "Example"},
        "markets": ["berlin"],
        "atsUrl": "https://job-boards.greenhouse.io/example/jobs/123",
        "pegelUrl": "https://pegel.berlin/jobs/fictional",
        "postedAt": NOW.isoformat(),
        "firstSeenAt": NOW.isoformat(),
        "lastSeenAt": NOW.isoformat(),
        "status": "active",
    }
    candidate = candidate_from_url(record["atsUrl"])
    assert candidate is not None and candidate["target_identity"] == "greenhouse:example"
    posting, external_path = extract_posting_coordinates(record["atsUrl"], candidate)
    assert posting == "123"
    # Preserve reviewed source provenance only, not its date or role claims.
    origin = DiscoveryOrigin("pegel", record["id"], {
        "license": "CC0 1.0", "terms": "https://pegel.berlin/terms",
    })
    exact = ExactPostingRequest(candidate, "Example", posting, external_path)
    calls = []

    def employer(request):
        calls.append((request.method, str(request.url)))
        if case == "closed":
            return httpx.Response(404)
        body = {
            "id": 124 if case == "wrong_id" else 123,
            "title": "Software Engineer", "absolute_url": record["atsUrl"],
            "location": {"name": "Remote, United States" if case == "wrong_region" else "Remote, Germany"},
            "content": "<p>Build backend software and APIs.</p>",
        }
        if case != "unknown":
            body["first_published"] = (NOW - timedelta(hours=73 if case == "stale" else 6)).isoformat()
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(employer)) as client:
        result = observe_exact_core_posting(exact, origin=origin, client=client, now=NOW)

    assert calls == [("GET", "https://boards-api.greenhouse.io/v1/boards/example/jobs/123")]
    assert result.employer_requests == 1
    assert result.origin == origin
    assert result.origin.source == "pegel" and result.origin.record_id == record["id"]
    assert result.status == expected_status and result.freshness_status == expected_freshness
    assert set(result.origin.evidence) == {"license", "terms"}
    eligible = False
    if result.job is not None:
        assert (result.job.source, result.job.source_board_id, result.job.source_job_id) == ("greenhouse", "example", "123")
        assert str(result.job.canonical_url) == record["atsUrl"]
        assert "headcountlabs_discovery" not in result.job.raw_metadata
        assert "pegel" not in result.job.raw_metadata
        assert "pegelUrl" not in result.job.raw_metadata
        eligible = (
            result.freshness_status == "fresh_72h"
            and match_job(result.job, BRIEF).decision == "strong_match"
        )
        if case == "unknown":
            assert result.job.posted_at is None
        elif case == "stale":
            assert result.job.posted_at == NOW - timedelta(hours=73)
    assert eligible is expected_eligible
