from datetime import UTC, datetime

import httpx
import pytest
from pydantic import BaseModel, HttpUrl, ValidationError
from test_client_sheet_destinations import CLIENT, FakeClientSheet, register

from job_scout import inventory_refresh, shard_fanin
from job_scout.ats_canary import persist_workable_canary
from job_scout.collectors.workable import WorkableCollector
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import CollectionStatus, RemoteStatus, SearchBrief, SourceTarget
from job_scout.export.batch_sheets import SHEET_COLUMNS
from job_scout.export.csv_exporter import export_row
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.sourcing_plan import SourcingPlan, collect_inventory_plan, evaluate_inventory_run
from job_scout.storage import daily_batches
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.workable_canary_runner import collect_workable_canary, core_cohort_completed

NOW = datetime(2026, 12, 12, 19, tzinfo=UTC)
TARGET = SourceTarget(board_id="Flosum", company="Flosum")
CODE = "AABBCCDDEE"
VACANCY = f"https://apply.workable.com/flosum/j/{CODE}"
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


@pytest.fixture
def align_workable_fixture_clocks(monkeypatch):
    # Keep the integration boundaries on the synthetic provider timeline.
    # Real-time retention and pre-append freshness remain enabled.
    class FixtureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(shard_fanin, "datetime", FixtureDateTime)
    monkeypatch.setattr(daily_batches, "datetime", FixtureDateTime)


def collect(rows=None, detail=None, *, board_response=None, budget=24, target=TARGET, now=NOW):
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
        result = WorkableCollector(client, detail_budget=budget, clock=lambda: now).collect(target)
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
    assert job.apply_url is None
    assert str(job.canonical_url) == export_row(job)["Job Link"] == VACANCY
    assert job.id == collect()[0].jobs[0].id


def test_undocumented_fields_cannot_supply_a_direct_apply_url():
    result, reqs = collect(
        rows=[ROW | {"url": VACANCY + "/apply"}],
        detail=DETAIL | {
            "application_url": VACANCY + "/apply",
            "applyUrl": "https://example.invalid/not-the-vacancy",
        },
    )
    assert result.status is CollectionStatus.SUCCESS
    assert len(reqs) == 2
    assert result.jobs[0].apply_url is None
    assert export_row(result.jobs[0])["Job Link"] == VACANCY


@pytest.mark.parametrize(
    ("published", "known"),
    [
        ("2026-12-12T19:00:00Z", False),
        ("2026-12-11T19:03:00-05:00", False),
        ("2026-12-12T00:01:00Z", True),
        ("2026-12-11T19:01:00-05:00", True),
        ("2026-12-12T00:02:00Z", True),
        ("2026-12-12T00:01:00", False),
        ("0001-01-01T00:00:00+01:00", False),
    ],
)
def test_exact_publication_cannot_be_later_than_evaluation_on_the_same_utc_day(published, known):
    result, requests = collect(
        detail={**DETAIL, "published": published},
        now=datetime(2026, 12, 12, 0, 2, tzinfo=UTC),
    )
    assert result.status == CollectionStatus.SUCCESS
    assert len(requests) == 2
    job = result.jobs[0]
    assert job.posted_at == (datetime(2026, 12, 12, tzinfo=UTC) if known else None)
    assert job.raw_metadata["date_precision"] == ("utc_day" if known else None)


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
    assert prepared.counts.selected_groups == 0 and not output.exists()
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
    assert prepared.counts.provider_paused_suppressed_groups == 2


def _workable_canary_registry():
    return ProductionSourceRegistry(
        registry_id="fixture-workable-canary",
        target_universe_git_blob_sha="0" * 40,
        health_manifest_sha256="1" * 64,
        health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={"workable": 1},
        targets=[
            ProductionTarget(
                target_identity="workable:flosum",
                source="workable",
                coordinates={"board": "flosum"},
                company_hint="Flosum",
                health_current_postings=2,
                health_inventory_exact=True,
            ),
        ],
    )


@pytest.mark.parametrize("legacy_frozen_link,ordinary", [(False, False), (True, False), (False, True)])
def test_workable_real_shard_fanin_and_sheet_retry(
    tmp_path, monkeypatch, align_workable_fixture_clocks, legacy_frozen_link, ordinary
):
    registry = _workable_canary_registry()
    plan, selected, manifest = inventory_refresh.build_refresh_plan(registry=registry, cohort=10)
    old = {**ROW, "shortcode": "001122AABB", "created_at": "2026-01-01"}

    def serve(req):
        if "/api/v1/" in req.url.path:
            return httpx.Response(200, json={"jobs": [ROW, old]})
        assert req.url.path.endswith(CODE)
        return httpx.Response(200, json=DETAIL)

    def collector_factory(source):
        assert source == "workable"
        return WorkableCollector(
            httpx.Client(transport=httpx.MockTransport(serve)), clock=lambda: NOW
        )

    monkeypatch.setattr(inventory_refresh, "default_collector_factory", collector_factory)
    if ordinary:
        artifact = inventory_refresh.collect_refresh_shard(
            registry=selected, manifest=manifest, plan=plan, shard_id="workable-000",
        )
    else:
        # Preserve the existing explicit legacy canary behavior; new ordinary
        # discovery must not fall back to that path without exact form proof.
        from job_scout.shard_collection import collect_shard
        artifact = collect_shard(
            registry=selected, manifest=manifest, shard_id="workable-000",
            collector_factory=collector_factory,
        )
    repo = SQLiteRepository(tmp_path / "canary.sqlite")
    evidence = {
        "repository": repo,
        "registry": selected,
        "manifest": manifest,
        "artifacts": [artifact],
        "now": lambda: NOW,
        "payload_retention_hours": 72,
    }
    run = persist_shard_artifacts(**evidence)
    assert run.status == "success"
    assert persist_shard_artifacts(**evidence).replayed
    assert run.metrics.postings_with_trustworthy_timestamps == 1
    ids = InventoryRunStore(repo).job_ids(run.run_id)
    assert len(ids) == 2
    vacancy_job = next(job for job in artifact.targets[0].jobs if job.posted_at is not None)
    if legacy_frozen_link:
        # Synthetic pre-upgrade payload, with the former guessed apply path.
        repo.upsert_job(vacancy_job.model_copy(update={"apply_url": HttpUrl(VACANCY + "/apply")}))
    frozen_link = VACANCY + "/apply" if legacy_frozen_link else VACANCY
    brief = SearchBrief(client_id=CLIENT, target_roles=[ROLE_NAME])
    evaluate_inventory_run(
        repository=repo, run_id=run.run_id, brief=brief, retention_hours=72, evaluated_at=NOW
    )
    sheet = FakeClientSheet()
    destination = register(repo, sheet)
    monkeypatch.setenv("JOBSIFT_WORKABLE_CANARY_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID", CLIENT)
    monkeypatch.setenv("JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID", destination.destination_id)
    request = DailyBatchRequest(
        client_id=brief.client_id,
        destination=destination.logical_uri,
        destination_id=destination.destination_id,
        destination_config_sha256=destination.config_sha256,
        idempotency_key="canary",
        requested_quota=10,
        evidence_scope_id=run.run_id,
        evaluation_id="fake-eval",
        candidate_job_ids=ids,
        max_posting_age_hours=72,
        unknown_posting_age_policy="reject",
        freshness_evaluated_at=NOW,
        evidence_sha256=DailyBatchStore(repo).evidence_digest(brief.client_id, ids),
        completeness="complete",
    )
    batch = prepare_daily_batch(repository=repo, request=request)
    if ordinary:
        assert batch.selected_count == 0
        assert sheet.append_calls == 0
        return
    assert batch.selected_count == 1
    assert batch.counts.unknown_age_suppressed_groups == 1
    assert DailyBatchStore(repo).export_rows(batch.batch_id)[0]["Job Link"] == frozen_link
    sheet.uncertain = True
    args = {"repository": repo, "batch_id": batch.batch_id, "sheets_gateway": sheet}
    assert finalize_daily_batch(**args).status == "failed"
    assert sheet.append_calls == 1
    if legacy_frozen_link:
        # Recollection after an uncertain append must not rewrite the old journal.
        repo.upsert_job(vacancy_job)
    monkeypatch.setenv("JOBSIFT_WORKABLE_CANARY_ENABLED", "false")
    assert finalize_daily_batch(**args).status == "delivered"
    assert sheet.append_calls == 1
    assert len(sheet.values) == 2
    assert sheet.values[1][SHEET_COLUMNS.index("Job Link")] == frozen_link
    assert DailyBatchStore(repo).export_rows(batch.batch_id)[0]["Job Link"] == frozen_link
    assert (
        prepare_daily_batch(
            repository=repo, request=request.model_copy(update={
                "idempotency_key": "next-canary",
                "evidence_sha256": DailyBatchStore(repo).evidence_digest(brief.client_id, ids),
            })
        ).selected_count
        == 0
    )


def test_workable_partial_never_authorizes_inventory_closure(tmp_path, monkeypatch):
    plan, registry, manifest = inventory_refresh.build_refresh_plan(
        registry=_workable_canary_registry(), cohort=10
    )

    def serve(request):
        if "/api/v1/" in request.url.path:
            return httpx.Response(200, json={"jobs": [ROW]})
        return httpx.Response(429, headers={"Retry-After": "300"})

    monkeypatch.setattr(
        inventory_refresh,
        "default_collector_factory",
        lambda _source: WorkableCollector(
            httpx.Client(transport=httpx.MockTransport(serve)), clock=lambda: NOW
        ),
    )
    artifact = inventory_refresh.collect_refresh_shard(
        registry=registry, manifest=manifest, plan=plan, shard_id="workable-000"
    )
    target = artifact.targets[0]
    assert target.status is CollectionStatus.PARTIAL
    assert target.jobs[0].posted_at is None
    assert target.jobs[0].apply_url is None
    with pytest.raises(ValueError, match="requires successful authoritative"):
        persist_shard_artifacts(
            repository=SQLiteRepository(tmp_path / "partial.sqlite"),
            registry=registry,
            manifest=manifest,
            artifacts=[artifact],
            invalidated_identities=[("workable", "flosum", "known-old")],
        )

    # A valid optional failure cannot create an inventory receipt, unlike a
    # primary collection. A mismatched artifact must still reject.
    addon_repo = SQLiteRepository(tmp_path / "optional.sqlite")
    scope = {
        "repository": addon_repo,
        "registry": registry,
        "manifest": manifest,
        "artifact": artifact,
    }
    assert persist_workable_canary(**scope) is None
    with addon_repo.connect() as conn:
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name='inventory_runs'").fetchone()
            is None
        )
    with pytest.raises(ValueError):
        persist_workable_canary(
            **{
                **scope,
                "artifact": artifact.model_copy(update={"shard_id": "workable-001"}),
            }
        )


def test_workable_optional_runner_defers_without_opening_database(tmp_path):
    path = tmp_path / "never.db"

    def no_open():
        pytest.fail("optional failure must not open an inventory database")

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(429, headers={"Retry-After": "300"})
        )
    ) as client:
        result = collect_workable_canary(
            logical_cohort=4,
            board_policy_blob_sha="a" * 40,
            clock=lambda: NOW,
            collector=WorkableCollector(client, clock=lambda: NOW),
            open_repository=no_open,
        )
    assert result["status"] == "rate_limited"
    assert result["board"] == "flosum"
    assert result["persisted"] is False
    assert not path.exists()


def test_workable_optional_runner_persists_only_bound_board(
    tmp_path, align_workable_fixture_clocks
):
    calls = []

    def serve(req):
        calls.append(str(req.url))
        if "/api/v1/" in req.url.path:
            return httpx.Response(200, json={"jobs": [ROW]})
        assert req.url.path.endswith(CODE)
        return httpx.Response(200, json=DETAIL)

    repo = SQLiteRepository(tmp_path / "workable-canary.sqlite")
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = collect_workable_canary(
            logical_cohort=5,
            board_policy_blob_sha="a" * 40,
            clock=lambda: NOW,
            collector=WorkableCollector(client, clock=lambda: NOW),
            open_repository=lambda: repo,
        )
    assert result["board"] == "lawnstarter" and result["persisted"]
    assert result["known_publication"] == 1
    assert len(calls) == 2 and all("/lawnstarter" in url for url in calls)
    assert len(InventoryRunStore(repo).job_ids(result["inventory_run_id"])) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"cohort": 11},
        {"marked_completed": False},
        {"fan_in_status": "partial"},
        {"hpe_deferred": True},
        {"cohort": "10"},
        {"marked_completed": 1},
    ],
)
def test_optional_workable_stage_cannot_run_after_core_degradation(change):
    receipt = {
        "cohort": 10,
        "marked_completed": True,
        "fan_in_status": "success",
        "hpe_deferred": False,
    }
    assert core_cohort_completed(receipt, 10)
    assert not core_cohort_completed({**receipt, **change}, 10)


def test_ninth_fresh_workable_role_defers_board_without_opening_db():
    detail_reads = 0

    def serve(req):
        nonlocal detail_reads
        if "/api/v1/" in req.url.path:
            return httpx.Response(
                200, json={"jobs": [{**ROW, "shortcode": f"ABCDEF{i:04d}"} for i in range(9)]}
            )
        detail_reads += 1
        return httpx.Response(200, json={**DETAIL, "shortcode": req.url.path.rsplit("/", 1)[-1]})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = collect_workable_canary(
            logical_cohort=5,
            board_policy_blob_sha="a" * 40,
            clock=lambda: NOW,
            collector=WorkableCollector(client, detail_budget=8, clock=lambda: NOW),
            open_repository=lambda: pytest.fail("partial cohort must not open repository"),
        )
    assert detail_reads == 8
    assert result["raw_postings"] == 9 and result["known_publication"] == 8
    assert result["status"] == "partial" and result["detail_budget_exhausted"]
    assert result["persisted"] is False


def test_ordinary_workable_crawler_uses_bounded_budget_and_requires_exact_publication(monkeypatch):
    from job_scout.posting_freshness import requires_workable_employer_proof

    original_client = httpx.Client
    mock_client = original_client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"jobs": []})
    ))
    with monkeypatch.context() as patch:
        patch.setattr(httpx, "Client", lambda **kwargs: mock_client)
        collector = inventory_refresh._refresh_collector_factory(
            "workable", workday_detail_concurrency=1, registry=_workable_canary_registry(),
            workday_briefs=None, workday_retained_candidates=None, incremental_target_state=None,
        )
    try:
        assert collector.detail_budget == 8
        assert collector.require_employer_proof is True
    finally:
        collector.close()
    with httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"jobs": [ROW]} if "/api/v1/" in request.url.path else DETAIL)
    )) as client:
        result = WorkableCollector(client, detail_budget=8, require_employer_proof=True, clock=lambda: NOW).collect(TARGET)
    assert result.status == CollectionStatus.SUCCESS
    assert requires_workable_employer_proof(result.jobs[0])
    assert result.jobs[0].apply_url is None
