from datetime import UTC, datetime

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from job_scout import inventory_refresh
from job_scout.collectors.breezy import BreezyCollector
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import CollectionStatus, RemoteStatus, SearchBrief, SourceTarget
from job_scout.orchestration.daily_batch import prepare_daily_batch
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.shard_fanin import persist_shard_artifacts
from job_scout.sourcing_plan import SourcingPlan, collect_inventory_plan, evaluate_inventory_run
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 12, 19, tzinfo=UTC)
ID = "1234567890ab"
FRIENDLY = ID + "-senior-engineer"
ROW = {
    "id": ID,
    "friendly_id": FRIENDLY,
    "name": "Senior Engineer",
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
        '<script type="application/ld+json">{"@type":"JobPosting","title":"Senior Engineer","datePosted":"'
        + date
        + '","description":"<p>Build APIs</p>"}</script>'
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
    assert job.posted_at == datetime(2026, 12, 10, tzinfo=UTC)
    assert job.remote_status is RemoteStatus.REMOTE
    assert job.eligible_countries == {"United States"}
    assert str(job.apply_url).endswith("/" + FRIENDLY + "/apply")


def test_refresh_does_not_rewrite_the_first_publication():
    r, _ = collect(detail=page("2024-11-06"))
    assert r.jobs[0].posted_at.year == 2024
    later, _ = collect(detail=page("2026-12-13"))
    assert later.jobs[0].posted_at is None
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
    assert r.jobs[0].eligible_countries == {"United States", "United Kingdom"}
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


ROLE_NAME = "Senior Engineer"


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


def test_breezy_uses_shared_inventory_and_suppresses_an_old_reactivated_role(tmp_path):
    old_id = "9876543210ab"
    old = {**ROW, "id": old_id, "friendly_id": old_id + "-old", "name": "Senior Engineer, Data"}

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
    assert prepared.counts.provider_paused_suppressed_groups == 2


def test_breezy_rotates_a_board_in_disposable_inventory_without_a_publish_scope(
    tmp_path, monkeypatch
):
    target = ProductionTarget(
        target_identity="breezy:uvation",
        source="breezy",
        coordinates={"board": "uvation"},
        company_hint="Uvation",
    )
    registry = ProductionSourceRegistry(
        registry_id="breezy-test",
        target_universe_git_blob_sha="a" * 40,
        health_manifest_sha256="b" * 64,
        health_evidence_updated_at=NOW.isoformat(),
        target_counts_by_source={"breezy": 1},
        targets=[target],
    )
    plan, selected, manifest = inventory_refresh.build_refresh_plan(registry=registry, cohort=1)
    monkeypatch.setattr(
        inventory_refresh,
        "default_collector_factory",
        lambda _: BreezyCollector(
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda req: (
                        httpx.Response(200, json=[ROW])
                        if req.url.path == "/json"
                        else httpx.Response(200, text=page())
                    )
                )
            ),
            clock=lambda: NOW,
        ),
    )
    artifact = inventory_refresh.collect_refresh_shard(
        registry=selected,
        manifest=manifest,
        plan=plan,
        shard_id="breezy-000",
    )
    repo = SQLiteRepository(tmp_path / "inventory.sqlite")
    report = persist_shard_artifacts(
        repository=repo,
        registry=selected,
        manifest=manifest,
        artifacts=[artifact],
        payload_retention_hours=72,
        now=lambda: NOW,
    )
    assert report.status == "success"
    assert report.metrics.postings_with_trustworthy_timestamps == 1
    assert report.metrics.inventory_memberships == 1


def test_breezy_budget_exhaustion_reports_itself_and_stays_partial():
    rows = [
        {**ROW, "id": f"123456789{i:03d}", "friendly_id": f"123456789{i:03d}-senior-engineer"}
        for i in range(9)
    ]
    calls = []

    def serve(req):
        calls.append(req.url.path)
        if req.url.path == "/json":
            return httpx.Response(200, json=rows)
        slug = req.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, text=page().replace(FRIENDLY, slug))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = BreezyCollector(client, budget=8, clock=lambda: NOW).collect(TARGET)
    assert len(calls) == 9
    assert result.status is CollectionStatus.PARTIAL
    assert "detail budget exhausted" in result.errors[0]
    assert sum(job.apply_url is not None for job in result.jobs) == 8


def test_reserved_breezy_uses_real_fan_in_and_emits_exact_registry_receipt(tmp_path):
    from job_scout.breezy_canary_runner import collect_reserved_breezy
    from job_scout.canary_slot import CanarySlot
    from job_scout.storage.inventory_runs import InventoryRunStore

    repo = SQLiteRepository(tmp_path / "breezy-reserved.sqlite")

    def route(req):
        assert req.url.host == "bitdeer.breezy.hr"
        return (
            httpx.Response(200, json=[ROW])
            if req.url.path == "/json"
            else httpx.Response(200, text=page())
        )

    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        result = collect_reserved_breezy(
            cohort=508,
            slot=CanarySlot("breezy", "bitdeer"),
            board_policy_blob_sha="a" * 40,
            collector=BreezyCollector(client, budget=8, clock=lambda: NOW),
            open_repository=lambda: repo,
            clock=lambda: NOW,
        )
    assert result["persisted"] is True and result["known_publication"] == 1
    receipt = InventoryRunStore(repo).get(result["inventory_run_id"])
    assert receipt.status == "success" and receipt.plan_id.startswith("breezy-canary-508-")


def test_reserved_breezy_partial_never_opens_database():
    from job_scout.breezy_canary_runner import collect_reserved_breezy
    from job_scout.canary_slot import CanarySlot

    def no_db():
        raise AssertionError("partial Breezy result opened the repository")

    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(429))) as client:
        result = collect_reserved_breezy(
            cohort=508,
            slot=CanarySlot("breezy", "bitdeer"),
            board_policy_blob_sha="a" * 40,
            collector=BreezyCollector(client, budget=8, clock=lambda: NOW),
            open_repository=no_db,
            clock=lambda: NOW,
        )
    assert result["persisted"] is False and result["inventory_run_id"] is None

def test_shared_reservation_breezy_observation_has_independent_storage_proof(tmp_path):
    from job_scout.breezy_canary_runner import collect_reserved_breezy
    from job_scout.storage.disposable_canary_attempts import DisposableCanaryAttempts
    from validation.breezy_provider_v1.guarded_shadow import run_optional_shadow

    repo = SQLiteRepository(tmp_path / "breezy-shared-slot.sqlite")
    ledger = DisposableCanaryAttempts(repo)
    calls = []

    def route(request):
        calls.append((request.url.host, request.url.path))
        assert request.url.host == "bitdeer.breezy.hr"
        return (
            httpx.Response(200, json=[ROW])
            if request.url.path == "/json"
            else httpx.Response(200, text=page())
        )

    def collect(cohort, slot):
        with httpx.Client(transport=httpx.MockTransport(route)) as client:
            return collect_reserved_breezy(
                cohort=cohort,
                slot=slot,
                board_policy_blob_sha="b" * 40,
                collector=BreezyCollector(client, budget=8, clock=lambda: NOW),
                open_repository=lambda: repo,
                clock=lambda: NOW,
            )

    def verified(cohort, slot, run_id):
        with repo.connect() as connection:
            rows = connection.execute(
                "SELECT r.status,r.plan_id,o.source,o.target_identity,o.status "
                "FROM inventory_runs r JOIN inventory_target_observations o ON o.run_id=r.run_id "
                "WHERE r.run_id=? AND r.completed_at IS NOT NULL",
                (run_id,),
            ).fetchall()
        return (
            len(rows) == 1
            and rows[0][0] == "success"
            and rows[0][1].startswith(f"breezy-canary-{cohort}-")
            and tuple(rows[0][2:]) == (slot.provider, f"{slot.provider}:{slot.board}", "success")
        )

    core = {"cohort": 509, "marked_completed": True, "fan_in_status": "success", "hpe_deferred": False}
    context = {
        "cohort": 509, "core_receipt": core, "collectors": {"breezy": collect}, "verified_inventory": verified,
    }
    result = run_optional_shadow(ledger, **context)
    assert result["persisted"] is True and result["completed"] is True and result["known_publication"] == 1
    assert len(calls) == 2
    # Reopening the ledger simulates the next process after a restart.
    assert run_optional_shadow(DisposableCanaryAttempts(repo), **context)["status"] == "skipped"
    assert len(calls) == 2
