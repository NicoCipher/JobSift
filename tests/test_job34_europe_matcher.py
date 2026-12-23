from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_daily_batch import history
from test_job34_paired_delivery import Sheet, destination

from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import MatchDecision, SourceTarget
from job_scout.matching.matcher import match_job
from job_scout.normalization.location import normalize_location
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.posting_freshness import OriginalPublicationProof, posting_freshness_disposition
from job_scout.search_brief import load_search_brief
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

# Titles and locality from GitLab's public application pages. Timestamps are
# synthetic boundary controls, not evidence that these jobs are still fresh.
POSITIONS = {
    8977395002: "Staff Software Engineer, Security Platform: Dependency Firewall and Build Security",
    8977372002: "Senior Software Engineer (Go), Security Platform: Secrets Manager",
    8977328002: "Staff Software Engineer (Go), Security Platform: Secrets Manager",
}
DESCRIPTIONS = {
    8977395002: (
        "Build software that controls permitted dependencies and verifies how application releases "
        "are produced. Design backend build provenance and ecosystem integrations."
    ),
    8977372002: (
        "Build backend software in Go using OpenBao. Develop monitoring, backup recovery and "
        "reliable upgrades for GitLab Secrets Manager."
    ),
    8977328002: (
        "Set technical direction for the Secrets Manager platform. Build Go software for "
        "OpenBao, and design integrations that make short-lived credentials usable by workloads."
    ),
}
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
US = load_search_brief(
    Path(__file__).parents[1] / "config/search_briefs/taiwo_software_remote_us_v3.json"
)
EU = US.model_copy(update={
    "client_id": "europe_software_remote_v1",
    "target_market": US.target_market.model_copy(update={"countries": {"Poland"}}),
})


def collect(position, *, location="Remote, Poland", title=None, published=NOW, alias_of=None, unique_url=False):
    representative = alias_of or position
    url = f"https://job-boards.greenhouse.io/gitlab/jobs/{position if unique_url else representative}"
    payload = {
        "id": position, "title": title or POSITIONS[representative],
        "content": f"<p>{DESCRIPTIONS[representative]}</p>",
        "location": {"name": location}, "absolute_url": url,
        "first_published": published.isoformat() if published else None,
    }

    def feed(request):
        assert request.url.host == "boards-api.greenhouse.io"
        assert request.url.path == "/v1/boards/gitlab/jobs"
        return httpx.Response(200, json={"jobs": [payload]})

    with httpx.Client(transport=httpx.MockTransport(feed)) as client:
        result = GreenhouseCollector(client).collect(SourceTarget(board_id="gitlab", company="GitLab"))
    assert result.status.value == "success"
    job, = result.jobs
    return job


@pytest.mark.parametrize("position", POSITIONS)
def test_exact_posting_titles_and_poland_location_match_eu_not_us(position):
    job = collect(position)
    assert job.eligible_countries == {"Poland"}
    europa = match_job(job, EU)
    assert europa.decision is MatchDecision.STRONG_MATCH
    assert match_job(job, US).decision is MatchDecision.REJECT


def test_management_exception_is_independent_of_location_and_eu_only():
    position = 8977372002
    # Pin country separately so the pre-fix failure isolates title parsing.
    job = collect(position).model_copy(update={"eligible_countries": {"Poland", "United States"}})
    eu = EU.model_copy(update={"excluded_seniority": {"manager"}})
    assert match_job(job, eu).decision is not MatchDecision.REJECT
    assert "management/executive title excluded: manager" in match_job(job, US).rejection_reasons


@pytest.mark.parametrize("title", [
    "Software Engineer: Engineering Manager",
    "Software Engineering Manager, Security Platform: Secrets Manager",
    "Software Engineer Manager, Security Platform: Secrets Manager",
    "Staff Software Engineer: Secrets Manager, Team Manager",
])
def test_real_manager_titles_are_rejected(title):
    job = collect(8977328002, title=title).model_copy(update={"eligible_countries": {"Poland"}})
    decision = match_job(job, EU)
    assert decision.decision is MatchDecision.REJECT


@pytest.mark.parametrize("location", ["Remote, Europe", "Remote, EMEA", "Remote, PL", "Poland, OH"])
def test_unknown_or_us_locality_never_infers_poland(location):
    assert "Poland" not in normalize_location(location).countries


def test_existing_us_hybrid_and_unknown_remote_rules_unchanged():
    position = 8977395002
    assert match_job(collect(position, location="Remote, United States"), US).decision is not (
        MatchDecision.REJECT
    )
    for location in ("Hybrid, Poland", "Poland"):
        assert match_job(collect(position, location=location), EU).decision is MatchDecision.REJECT
    assert normalize_location("Poland, OH").country == "United States"


@pytest.mark.parametrize(("published", "reason"), [
    (NOW - timedelta(hours=72), None),
    (NOW - timedelta(hours=72, seconds=1), "stale_posting"),
    (None, "posting_age_unknown"),
])
def test_existing_strict_freshness_rejects_stale_or_missing_age(published, reason):
    job = collect(8977328002, published=published)
    assert posting_freshness_disposition(
        posted_at=job.posted_at, max_age_hours=EU.posting_freshness.max_age_hours,
        unknown_policy=EU.posting_freshness.unknown_policy, evaluated_at=NOW,
    ) == reason

@pytest.mark.parametrize("strict_proof", [False, True])
def test_normal_registered_prepare_preserves_strict_match_freshness_cap_and_paired_history(tmp_path, strict_proof):
    repo = SQLiteRepository(tmp_path / "job34-eu-matcher.db")
    fake_sheet = Sheet("europe-matcher")
    dest = destination(repo, EU.client_id, fake_sheet)
    eligible = [collect(position) for position in POSITIONS]
    # Model legacy stored alias evidence, which the current collector now correctly
    # refuses to acquire as a conflicting official hosted URL. Keep the existing
    # history/deduplication test at the repository boundary.
    duplicate = collect(9990001001, alias_of=8977395002, unique_url=True).model_copy(update={
        "job_url": eligible[0].job_url, "canonical_url": eligible[0].canonical_url,
    })
    # Separate provider identities, distinct roles and controlled timestamps prevent
    # unrelated grouping. The deliberate legacy alias shares the exact URL.
    controls = [
        collect(9990001002, alias_of=8977372002, title="Software Engineer, CI Cache",
                published=NOW - timedelta(hours=72, seconds=1), unique_url=True),
        collect(9990001003, alias_of=8977372002, title="Software Engineer, Build Upload",
                published=None, unique_url=True),
        collect(9990001004, alias_of=8977395002, title="Software Engineer, Hybrid Build",
                location="Hybrid, Poland", unique_url=True),
        collect(9990001005, alias_of=8977395002, title="Software Engineer, EMEA Build",
                location="Remote, EMEA", unique_url=True),
    ]
    jobs = [*eligible, duplicate, *controls]
    for job in jobs:
        repo.upsert_job(job)
        repo.save_match(match_job(job, EU))
    assert repo.delivery_group_id(eligible[0].id) == repo.delivery_group_id(duplicate.id)
    ids = tuple(job.id for job in jobs)
    proofs = tuple(
        OriginalPublicationProof(
            job_id=job.id, source=job.source, board=job.source_board_id,
            provider_posting_id=job.source_job_id, canonical_url=str(job.canonical_url),
            content_fingerprint=job.content_fingerprint, authority="greenhouse_direct_first_published",
            evidence_ref="offline synthetic Greenhouse payload", original_at=job.posted_at,
            verified_at=NOW,
        )
        for job in jobs if job.posted_at is not None
    )

    def prepare(key):
        return prepare_daily_batch(repository=repo, request=DailyBatchRequest(
            client_id=EU.client_id, destination=dest.logical_uri,
            destination_id=dest.destination_id,
            destination_config_sha256=dest.config_sha256, idempotency_key=key,
            requested_quota=5, evidence_scope_id="offline-matcher-fixture", evaluation_id=key,
            candidate_job_ids=ids, evidence_sha256=DailyBatchStore(repo).evidence_digest(
                EU.client_id, ids,
            ),
            max_jobs_per_employer_per_batch=EU.delivery_policy.max_jobs_per_employer_per_batch,
            max_posting_age_hours=EU.posting_freshness.max_age_hours,
            unknown_posting_age_policy=EU.posting_freshness.unknown_policy,
            freshness_evaluated_at=NOW, original_publication_proofs=proofs if strict_proof else None,
        ))

    first = prepare("job34-first")
    assert EU.delivery_policy.max_jobs_per_employer_per_batch == 2
    assert first.selected_count == 2
    assert first.counts.company_cap_suppressed_groups == 1
    assert first.counts.stale_posting_suppressed_groups == 1
    assert first.counts.unknown_age_suppressed_groups == 1
    assert {i.representative_job_id for i in first.items} <= {
        job.id for job in (*eligible, duplicate)
    }

    history(repo, eligible[0], client=US.client_id)
    replay = prepare("job34-after-us-history")
    assert replay.counts.historically_suppressed_groups == 1
    assert {i.representative_job_id for i in replay.items} == {job.id for job in eligible[1:]}
    assert fake_sheet.append_calls == 0
