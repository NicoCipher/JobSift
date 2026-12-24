from datetime import UTC, datetime

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from job_scout.collectors.breezy import BreezyCollector
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import CollectionStatus, RemoteStatus, SearchBrief, SourceTarget
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.production_registry import ProductionTarget
from job_scout.sourcing_plan import SourcingPlan, collect_inventory_plan, evaluate_inventory_run
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 12, 19, tzinfo=UTC)
ID = "1234567890ab"
FRIENDLY = ID + "-software-engineer"
ROW = {
    "id": ID,
    "friendly_id": FRIENDLY,
    "name": "Software Engineer",
    "url": "https://evil.invalid/redirect",
    "published_date": "2026-12-12T01:00:00Z",
    "locations": [
        {
            "country": {"id": "US"},
            "name": "United States",
            "is_remote": True,
            "remote_details": {"value": "remote-location"},
        }
    ],
}
TARGET = SourceTarget(board_id="example", company="Example")


def page(date="2026-12-10", apply=True):
    return (
        '<script type="application/ld+json">{"@type":"JobPosting","title":"Software Engineer","datePosted":"'
        + date
        + '","jobLocationType":"TELECOMMUTE","applicantLocationRequirements":{"@type":"Country","name":"United States"},"description":"<p>Build APIs</p>"}</script>'
        + ('<a href="/p/' + FRIENDLY + '/apply">Apply</a>' if apply else "")
    )


def collect(*, rows=None, detail=None, response=None, budget=12, target=TARGET):
    calls = []

    def route(req):
        calls.append(str(req.url))
        if req.url.path == "/json":
            return (
                response
                if response is not None
                else httpx.Response(200, json=[ROW] if rows is None else rows)
            )
        return (
            detail
            if isinstance(detail, httpx.Response)
            else httpx.Response(200, text=page() if detail is None else detail)
        )

    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        r = BreezyCollector(client, budget=budget, clock=lambda: NOW).collect(target)
    return r, calls


def test_only_board_host_and_job_page_date_are_used():
    r, calls = collect()
    assert r.status is CollectionStatus.SUCCESS
    assert calls == ["https://example.breezy.hr/json", f"https://example.breezy.hr/p/{FRIENDLY}"]
    job = r.jobs[0]
    assert job.posted_at is None
    assert job.raw_metadata["observed_job_page_posting_date"] == "2026-12-10T00:00:00+00:00"
    assert job.remote_status is RemoteStatus.REMOTE
    assert job.eligible_countries == {"United States"}
    assert str(job.apply_url).endswith("/" + FRIENDLY + "/apply")


def test_refresh_does_not_rewrite_the_first_publication():
    r, _ = collect(detail=page("2024-11-06"))
    assert r.jobs[0].posted_at is None
    assert r.jobs[0].raw_metadata["observed_job_page_posting_date"] == "2024-11-06T00:00:00+00:00"
    later, _ = collect(detail=page("2026-12-13"))
    assert later.jobs[0].posted_at is None
    assert later.jobs[0].raw_metadata["observed_job_page_posting_date"] is None
    unknown, calls = collect(rows=[{**ROW, "published_date": "2026-10-01T08:00:00Z"}])
    assert unknown.jobs[0].posted_at is None and len(calls) == 1


def test_missing_active_detail_or_budget_exhaustion_is_partial():
    for opts in ({"detail": page(apply=False)}, {"detail": httpx.Response(429)}, {"budget": 0}):
        r, _ = collect(**opts)
        assert r.status is CollectionStatus.PARTIAL
        assert r.jobs[0].posted_at is None and r.jobs[0].apply_url is None


def test_mixed_workplaces_and_hidden_locations_are_not_promoted():
    second = {
        "country": {"id": "NG"},
        "hidden": True,
        "is_remote": True,
        "remote_details": {"value": "remote"},
    }
    hybrid = {"country": {"id": "GB"}, "is_remote": True, "remote_details": {"value": "hybrid"}}
    r, _ = collect(rows=[{**ROW, "locations": ROW["locations"] + [second, hybrid]}])
    assert r.jobs[0].eligible_countries == set()
    assert r.jobs[0].remote_status is RemoteStatus.UNKNOWN


def test_empty_board_is_not_an_error_or_uncertain_duplicate():
    assert collect(rows=[])[0].status is CollectionStatus.SUCCESS
    assert collect(response=httpx.Response(404))[0].status is CollectionStatus.INVALID_TARGET
    assert collect(response=httpx.Response(429))[0].status is CollectionStatus.RATE_LIMITED
    assert (
        collect(response=httpx.Response(200, json={}))[0].status is CollectionStatus.PARSE_FAILURE
    )
    assert collect(rows=[ROW, ROW])[0].status is CollectionStatus.PARTIAL
    invalid, reqs = collect(target=SourceTarget(board_id="site.net/path", company="Bad"))
    assert invalid.status is CollectionStatus.INVALID_TARGET and not reqs


def test_a_different_application_link_does_not_verify_the_listing():
    for different in ("https://elsewhere.invalid/p/" + FRIENDLY + "/apply", "/p/other/apply"):
        result, _ = collect(detail=page().replace("/p/" + FRIENDLY + "/apply", different))
        assert result.status is CollectionStatus.PARTIAL
        assert result.jobs[0].posted_at is None


ROLE_NAME = "Software Engineer"


def _run_preview_inventory(tmp_path, *, factory, target, provider):
    # This test-only plan subclass deliberately cannot be loaded through the
    # enabled-production registry's target union.
    class PreviewTarget(BaseModel):
        source: str
        target_identity: str
        company: str

        def source_target(self):
            return target

    class PreviewPlan(SourcingPlan):
        targets: list[PreviewTarget]

    repo = SQLiteRepository(tmp_path / "jobs.sqlite")
    output = tmp_path / "never-published.csv"
    brief = SearchBrief(client_id="isolated-test", target_roles=[ROLE_NAME])
    plan = PreviewPlan(
        plan_id=f"{provider}-preview",
        search_brief="only-a-test",
        database=str(tmp_path / "jobs.sqlite"),
        csv=str(output),
        targets=[
            PreviewTarget(
                source=provider,
                target_identity=f"{provider}:{target.board_id.casefold()}",
                company=target.company,
            )
        ],
    )
    first = collect_inventory_plan(
        plan, repository=repo, reports_dir=tmp_path, collector_factory=factory
    )
    second = collect_inventory_plan(
        plan, repository=repo, reports_dir=tmp_path, collector_factory=factory
    )
    assert first.status == second.status == "success"
    assert first.total_new == second.total_unchanged == 2
    full = evaluate_inventory_run(
        repository=repo,
        run_id=second.run_id,
        brief=brief,
        retention_hours=24 * 1500,
        evaluated_at=NOW,
    )
    assert full.total_evaluated == 2 and full.total_matched == 2
    with repo.connect() as conn:
        ids = tuple(row[0] for row in conn.execute("SELECT id FROM jobs"))
        assert len(ids) == 2
    request = DailyBatchRequest(
        client_id=brief.client_id,
        destination=str(output),
        idempotency_key="preview",
        requested_quota=10,
        max_posting_age_hours=72,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=NOW,
        evidence_scope_id=second.run_id,
        evaluation_id="evaluation",
        candidate_job_ids=ids,
        evidence_sha256=DailyBatchStore(repo).evidence_digest(brief.client_id, ids),
        completeness="complete",
        original_publication_proofs=(),
    )
    prepared = prepare_daily_batch(repository=repo, request=request)
    assert prepared.counts.selected_groups == 0 and not output.exists()
    with pytest.raises(ValidationError):
        ProductionTarget(
            target_identity=f"{provider}:probe",
            source=provider,
            coordinates={"board": "probe"},
            company_hint="Probe",
        )
    return prepared


def test_breezy_uses_shared_inventory_and_suppresses_an_old_reactivated_role(tmp_path):
    old_id = "9876543210ab"
    old = {**ROW, "id": old_id, "friendly_id": old_id + "-old", "name": "Software Engineer, Data"}

    def handle(req):
        if req.url.path == "/json":
            return httpx.Response(200, json=[ROW, old])
        if old_id in req.url.path:
            html = (
                page("2024-11-06")
                .replace(FRIENDLY, old["friendly_id"])
                .replace(ROW["name"], old["name"])
            )
            return httpx.Response(200, text=html)
        return httpx.Response(200, text=page())

    prepared = _run_preview_inventory(
        tmp_path,
        factory=lambda _source: BreezyCollector(
            httpx.Client(transport=httpx.MockTransport(handle)), clock=lambda: NOW
        ),
        target=TARGET,
        provider="breezy",
    )
    # The newly mandatory typed form/publication boundary holds the entire
    # unproved preview before age selection; neither old nor current hint is delivered.
    assert prepared.selected_count == 0
    assert prepared.counts.provider_paused_suppressed_groups == 2


@pytest.mark.parametrize("status", [201, 206, 302])
def test_ambiguous_http_response_does_not_confirm_a_board_or_detail(status):
    assert collect(response=httpx.Response(status, json=[ROW]))[0].status is (
        CollectionStatus.PROVIDER_ERROR
    )
    result, _ = collect(detail=httpx.Response(status, text=page()))
    assert result.status is CollectionStatus.PARTIAL
    assert result.jobs[0].apply_url is None


@pytest.mark.parametrize("head_office", ["US", "CA"])
@pytest.mark.parametrize("requirement", ["United States", "Canada", None])
def test_remote_location_uses_explicit_applicant_country_not_head_office(head_office, requirement):
    html = page().replace(
        '{"@type":"Country","name":"United States"}',
        "null" if requirement is None else
        '{"@type":"Country","name":"' + requirement + '"}',
    )
    [location] = ROW["locations"]
    result, _ = collect(
        rows=[{**ROW, "locations": [{**location, "country": {"id": head_office}}]}],
        detail=html,
    )
    assert result.jobs[0].eligible_countries == ({requirement} if requirement else set())


@pytest.mark.parametrize("stamp", [
    "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59",
])
def test_timestamp_overflow_is_not_board_failure(stamp):
    result, _ = collect(detail=page(stamp))
    assert result.status is CollectionStatus.SUCCESS
    assert result.jobs[0].raw_metadata["observed_job_page_posting_date"] is None
    assert result.jobs[0].posted_at is None


def test_query_or_fragment_does_not_authenticate_breezy_application_route():
    for suffix in ("?portal=other", "#inactive"):
        detail = page().replace(f'{FRIENDLY}/apply"', f'{FRIENDLY}/apply{suffix}"')
        result, _ = collect(detail=detail)
        assert result.status is CollectionStatus.PARTIAL
        assert result.jobs[0].apply_url is None
