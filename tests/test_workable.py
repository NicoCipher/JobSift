from datetime import UTC, datetime

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from job_scout.collectors.workable import WorkableCollector
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import CollectionStatus, RemoteStatus, SearchBrief, SourceTarget
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.production_registry import ProductionTarget
from job_scout.sourcing_plan import SourcingPlan, collect_inventory_plan, evaluate_inventory_run
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 12, 19, tzinfo=UTC)
TARGET = SourceTarget(board_id="Flosum", company="Flosum")
CODE = "AABBCCDDEE"
ROW = {
    "shortcode": CODE,
    "title": "Software Engineer",
    "created_at": "2026-12-12",
    "published_on": "2026-12-12",
    "telecommuting": True,
    "employment_type": "Full-time",
    "locations": [
        {"country": "United States", "hidden": False},
        {"country": "Nigeria", "hidden": True},
    ],
}
DETAIL = {
    "title": ROW["title"],
    "shortcode": CODE,
    "state": "published",
    "isInternal": False,
    "workplace": "remote",
    "remote": True,
    "published": "2026-12-12T00:00:00.000Z",
    "description": "<p>Build APIs</p>",
}


def collect(rows=None, detail=None, *, board_response=None, budget=24, target=TARGET):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if "/api/v1/" in request.url.path:
            return (
                board_response
                if board_response is not None
                else httpx.Response(200, json={"jobs": [ROW] if rows is None else rows})
            )
        return (
            detail
            if isinstance(detail, httpx.Response)
            else httpx.Response(200, json=DETAIL if detail is None else detail)
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = WorkableCollector(client, detail_budget=budget, clock=lambda: NOW).collect(target)
    return result, requests


def test_first_publication_needs_three_independent_fields_and_exact_detail():
    result, reqs = collect()
    assert result.status == CollectionStatus.SUCCESS
    job = result.jobs[0]
    assert reqs[-1].endswith(f"/flosum/jobs/{CODE}")
    assert job.source_board_id == "flosum"
    assert job.posted_at == datetime(2026, 12, 12, tzinfo=UTC)
    assert job.remote_status == RemoteStatus.REMOTE
    assert job.eligible_countries == {"United States"}
    assert str(job.apply_url) == f"https://apply.workable.com/j/{CODE}/apply/"
    assert job.id == collect()[0].jobs[0].id


def test_repost_or_absent_original_evidence_cannot_become_fresh():
    for created in ("2026-02-24", "", None, "2026-12-99"):
        result, requests = collect(rows=[{**ROW, "created_at": created}])
        assert len(requests) == 1
        assert result.jobs[0].posted_at is None
        assert result.jobs[0].remote_status == RemoteStatus.UNKNOWN
    disagree, _ = collect(detail={**DETAIL, "published": "2026-12-11T00:00:00.000Z"})
    assert disagree.jobs[0].posted_at is None


def test_partial_or_private_detail_cannot_be_authoritative():
    for d in (
        httpx.Response(429),
        {**DETAIL, "shortcode": "FFEEDDCCBB"},
        {**DETAIL, "state": "archived"},
        {**DETAIL, "isInternal": True},
    ):
        r, _ = collect(detail=d)
        assert r.status == CollectionStatus.PARTIAL
        assert r.jobs[0].posted_at is None
    conflict, _ = collect(detail={**DETAIL, "remote": False})
    assert conflict.jobs[0].remote_status == RemoteStatus.UNKNOWN


def test_detail_budget_and_throttle_do_not_retry_or_mark_the_board_complete():
    rows = [ROW, {**ROW, "shortcode": "1234567890"}]
    for kwargs in ({"budget": 0}, {"detail": httpx.Response(429)}):
        result, requests = collect(rows=rows, **kwargs)
        assert len(requests) <= 2
        assert result.status == CollectionStatus.PARTIAL
        assert result.raw_postings_received == 2


def test_empty_valid_response_is_distinct_from_errors_and_invalid_board():
    assert collect(rows=[])[0].status == CollectionStatus.SUCCESS
    assert collect(board_response=httpx.Response(404))[0].status == CollectionStatus.INVALID_TARGET
    assert collect(board_response=httpx.Response(429))[0].status == CollectionStatus.RATE_LIMITED
    assert (
        collect(board_response=httpx.Response(200, json={"wrong": []}))[0].status
        == CollectionStatus.PARSE_FAILURE
    )
    malicious = SourceTarget(board_id="example.org/path", company="Test")
    result, requests = collect(target=malicious)
    assert result.status == CollectionStatus.INVALID_TARGET and not requests
    repeat, requests = collect(
        rows=[ROW, {**ROW, "locations": [{"country": "Canada", "hidden": False}]}]
    )
    assert repeat.status == CollectionStatus.SUCCESS and len(repeat.jobs) == 1
    assert repeat.raw_postings_received == 2 and len(requests) == 2
    assert repeat.jobs[0].eligible_countries == {"United States", "Canada"}
    conflict, requests = collect(rows=[ROW, {**ROW, "published_on": "2026-12-11"}])
    assert conflict.status == CollectionStatus.PARTIAL and not conflict.jobs and len(requests) == 1


def test_structured_country_codes_and_verified_details_cannot_expand_scope():
    row = {
        **ROW,
        "locations": [
            {"country": "Mexico", "countryCode": "MX", "hidden": False},
            {"country": "United States", "countryCode": "MX", "hidden": False},
        ],
    }
    detail = {
        **DETAIL,
        "locations": [
            {"country": "Mexico", "countryCode": "MX", "hidden": False},
            {"country": "United States", "countryCode": "US", "hidden": False},
            {"country": "Nigeria", "countryCode": "NG", "hidden": True},
        ],
    }
    result, _ = collect(rows=[row], detail=detail)
    assert result.jobs[0].eligible_countries == {"Mexico"}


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
    )
    prepared = prepare_daily_batch(repository=repo, request=request)
    assert prepared.counts.selected_groups == 1 and not output.exists()
    with pytest.raises(ValidationError):
        ProductionTarget(
            target_identity=f"{provider}:probe",
            source=provider,
            coordinates={"board": "probe"},
            company_hint="Probe",
        )
    return prepared


def test_workable_uses_shared_inventory_and_blocks_republish_at_delivery(tmp_path):
    repost = {
        **ROW,
        "shortcode": "1234567890",
        "title": "Software Engineer, Database",
        "created_at": "2026-02-24",
    }

    def handle(req):
        if "/api/v1/" in req.url.path:
            return httpx.Response(200, json={"jobs": [ROW, repost]})
        assert req.url.path.endswith(CODE)
        return httpx.Response(200, json=DETAIL)

    prepared = _run_preview_inventory(
        tmp_path,
        factory=lambda _source: WorkableCollector(
            httpx.Client(transport=httpx.MockTransport(handle)), clock=lambda: NOW
        ),
        target=TARGET,
        provider="workable",
    )
    assert prepared.counts.unknown_age_suppressed_groups == 1
