import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_client_sheet_destinations import FakeClientSheet, register
from test_yield_scheduling import _small_greenhouse_registry

from job_scout import inventory_refresh, live_runner, manual_yield, profile_delivery_runner
from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.models import SourceTarget
from job_scout.incremental_collection import IncrementalTargetState
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repo = SQLiteRepository(tmp_path / "db")
    from job_scout.storage.daily_batches import DailyBatchStore

    DailyBatchStore(repo)
    gateway = FakeClientSheet()
    monkeypatch.setattr("test_client_sheet_destinations.CLIENT", "nicocipher")
    dest = register(repo, gateway)
    monkeypatch.setattr(manual_yield, "_US_TAB", hashlib.sha256(b"sheet123:321").hexdigest())
    monkeypatch.setattr(profile_delivery_runner, "GoogleSheetsGateway", lambda: gateway)
    monkeypatch.setattr(live_runner, "GoogleSheetsGateway", lambda: gateway)
    monkeypatch.setattr("job_scout.orchestration.daily_batch.GoogleSheetsGateway", lambda: gateway)
    ClientDeliveryProfileStore(repo).upsert(
        client_id=dest.client_id,
        destination_id=dest.destination_id,
        sourcing_plan_id="taiwo-software-remote-us-v3",
        daily_quota=50,
        status="active",
        delivery_mode="auto",
        timezone="Africa/Lagos",
    )
    return repo, gateway


def posting(n, now):
    return {
        "id": n,
        "title": "Backend Software Engineer",
        "location": {"name": "Remote US"},
        "first_published": now.isoformat(),
        "absolute_url": f"https://job-boards.greenhouse.io/yield-9/jobs/{n}",
        "content": "Build customer web applications and backend APIs for our clients.",
    }


def test_delivery_and_next_refresh(setup, tmp_path, monkeypatch):
    repo, gateway = setup
    store = InventoryRunStore(repo)
    now = datetime.now(UTC)
    target = SourceTarget(board_id="yield-9", company="Example")
    collector = GreenhouseCollector()
    for i in [1, 2]:
        at = now - timedelta(hours=4 - i)
        payload = posting(i, at)
        payload["title"] = ["", "Backend Software Engineer", "Frontend Software Engineer"][i]
        payload["content"] += " " + (
            "Payment processing." if i == 1 else "React forms and dashboards."
        )
        job = collector._normalize(_GreenhouseJob.model_validate(payload), target)
        store.create(run_id=str(i), plan_id="trial", started_at=at)
        store.persist_jobs_and_finish(
            run_id=str(i),
            jobs=[job],
            memberships=[("greenhouse:yield-9", job)],
            status="success",
            completed_at=at,
        )

    def deliver():
        return profile_delivery_runner.run_active_profiles(
            database_path=tmp_path / "db",
            plan_dir=Path("config/sourcing_plans"),
            reports_dir=tmp_path / "reports",
            cypher_ranked=True,
        )[0]

    result = deliver()
    assert result["new_sheet_links"] == 2, result
    assert deliver()["new_sheet_links"] == 0
    assert gateway.append_calls == 1
    registry = _small_greenhouse_registry()
    for i in range(3):
        start = now - timedelta(hours=20 - i)
        store.create(run_id=f"failure-{i}", plan_id="trial", started_at=start)
        store.persist_jobs_and_finish(
            run_id=f"failure-{i}",
            jobs=[],
            memberships=[],
            target_observations=[
                (
                    "greenhouse:yield-0",
                    "greenhouse",
                    "invalid_target",
                    start,
                    start,
                    100,
                    0,
                    0,
                    0,
                    0,
                )
            ],
            status="partial",
            completed_at=start,
        )
    state = {
        t.target_identity: {"last_observed_at": (now - timedelta(days=3 if i else 5)).isoformat()}
        for i, t in enumerate(registry.targets)
    }
    state["greenhouse:yield-9"]["last_observed_at"] = (now - timedelta(hours=26)).isoformat()
    args = {
        "registry": registry,
        "cohort": 1,
        "limits": {"greenhouse": 2},
        "selection_state": state,
        "yield_state": {},
        "incremental_target_state": [
            IncrementalTargetState(source="greenhouse", board_id=t.coordinates["board"])
            for t in registry.targets
        ],
    }
    normal, baseline, _ = inventory_refresh.build_refresh_plan(**args)
    ranked, subset, manifest = inventory_refresh.build_refresh_plan(**args, manual_repository=repo)
    assert normal.total_targets == ranked.total_targets == 2
    assert ranked.manual_greenhouse_boards == ["yield-9"]
    assert {x.target_identity for x in baseline.targets} - {
        x.target_identity for x in subset.targets
    } == {"greenhouse:yield-0"}
    assert any("greenhouse:yield-9" in shard.target_identities for shard in manifest.shards)
    assert {s.board_id for s in ranked.incremental_target_state} == {
        t.coordinates["board"] for t in subset.targets
    }

    # Run the actual planned worker, persist its posting and send through the
    # normal profile runner. Only HTTP and Sheets are replaced.
    def send(client, request, **kwargs):
        assert request.url.path.endswith("/yield-9/jobs")
        fresh = posting(3, now)
        fresh.update(
            title="Mobile Software Engineer",
            content="Build new iOS shopping and checkout applications for consumers.",
        )
        return httpx.Response(200, request=request, json={"jobs": [fresh]})

    monkeypatch.setattr(httpx.Client, "send", send)
    worker = next(s for s in manifest.shards if "greenhouse:yield-9" in s.target_identities)
    artifact = inventory_refresh.collect_refresh_shard(
        registry=subset, manifest=manifest, plan=ranked, shard_id=worker.shard_id
    )
    collected = artifact.targets[0].jobs
    assert len(collected) == 1
    store.create(run_id="ranked", plan_id="trial", started_at=now)
    store.persist_jobs_and_finish(
        run_id="ranked",
        jobs=collected,
        memberships=[("greenhouse:yield-9", collected[0])],
        status="success",
        completed_at=datetime.now(UTC),
    )
    assert deliver()["new_sheet_links"] == 1
    assert gateway.values[-1][2].endswith("/yield-9/jobs/3")
    assert deliver()["new_sheet_links"] == 0
    assert gateway.append_calls == 2


def test_closed_if_other_tab(setup, monkeypatch):
    monkeypatch.setattr(manual_yield, "_US_TAB", "bad")
    with pytest.raises(ValueError, match="one active"):
        manual_yield.resolve(setup[0])
    assert setup[1].append_calls == 0


def test_promoted_board_uses_one_request(monkeypatch):
    calls = []

    def send(client, request, **kwargs):
        calls.append(request.url)
        data = posting(1, datetime.now(UTC))
        return httpx.Response(
            200, request=request, json={"jobs": [data, dict(data, id=2, first_published=None)]}
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    collector = inventory_refresh._refresh_collector_factory(
        "greenhouse",
        workday_detail_concurrency=1,
        registry=None,
        workday_briefs=None,
        workday_retained_candidates=None,
        manual_greenhouse_boards=["yield-9"],
        incremental_target_state=[IncrementalTargetState(source="greenhouse", board_id="yield-9")],
    )
    result = collector.collect(SourceTarget(board_id="yield-9", company="Example"))
    assert len(calls) == 1
    assert len(result.jobs) == 1 and result.status.value == "partial"


def test_manual_switch_cannot_target_the_scheduled_path():
    workflow = Path(".github/workflows/refresh-live-inventory.yml").read_text()
    assert 'elif [ "$REFRESH_MODE" = manual ] && [ "$CYPHER_RANKED" = true ]' in workflow
    assert "needs.plan.outputs.mode == 'manual' && inputs.cypher_ranked || false" in workflow
    assert workflow.count("--cypher-ranked") == 1
    assert 'test "$GITHUB_REF" = refs/heads/main' in workflow


def test_manual_quality_gates():
    now = datetime.now(UTC)
    collector = GreenhouseCollector()
    target = SourceTarget(board_id="yield-9", company="Example")

    def accepted(**changes):
        row = posting(1, now)
        row.update(changes)
        job = collector._normalize(_GreenhouseJob.model_validate(row), target)
        return manual_yield.eligible(job, now)

    assert accepted()
    assert not accepted(first_published=None)
    assert not accepted(first_published=now - timedelta(hours=73))
    assert not accepted(location={"name": "Remote Canada"})
    assert not accepted(content="You must attend quarterly in-person meetings.")
    assert not accepted(content="")


def test_review_mode_cannot_be_converted_to_auto(setup):
    repo, gateway = setup
    with repo.connect() as c:
        c.execute("UPDATE client_delivery_profiles SET delivery_mode='review'")
    with pytest.raises(ValueError, match="auto permission"):
        manual_yield.resolve(repo)
    assert gateway.append_calls == 0


def test_ashby_manual_swaps_keep_provider_budget_and_recheck(setup, monkeypatch):
    repo, _ = setup
    store = InventoryRunStore(repo)
    now = datetime.now(UTC)
    base = _small_greenhouse_registry(16)
    targets = [
        t.model_copy(
            update={
                "source": "ashby",
                "target_identity": t.target_identity.replace("greenhouse:", "ashby:"),
            }
        )
        for t in base.targets
    ]
    registry = base.model_copy(
        update={"targets": targets, "target_counts_by_source": {"ashby": 16}}
    )
    for i in range(3):
        at = now - timedelta(hours=8 - i)
        store.create(run_id=str(i), plan_id="trial", started_at=at)
        store.persist_jobs_and_finish(
            run_id=str(i),
            jobs=[],
            memberships=[],
            status="partial",
            completed_at=at,
            target_observations=[
                (t.target_identity, "ashby", "invalid_target", at, at, 100, 0, 0, 0, 0)
                for t in targets[:8]
            ],
        )
    counts = {t.target_identity: (2, 2) for t in targets[8:]}
    counts["ashby:yield-0"] = (1, 1)
    counts["ashby:yield-8"] = (1, 1)
    counts["ashby:yield-15"] = (3, 6)
    monkeypatch.setattr(manual_yield, "history", lambda *_: counts)
    state = {
        t.target_identity: {
            "last_observed_at": (now - timedelta(days=4 if i < 8 else 2)).isoformat()
        }
        for i, t in enumerate(targets)
    }
    state["ashby:yield-9"]["last_observed_at"] = now.isoformat()
    args = {
        "registry": registry,
        "cohort": 1,
        "limits": {"ashby": 8},
        "selection_state": state,
        "yield_state": {},
        "incremental_target_state": [],
    }
    _, baseline, _ = inventory_refresh.build_refresh_plan(**args)
    plan, subset, manifest = inventory_refresh.build_refresh_plan(**args, manual_repository=repo)
    assert plan.manual_greenhouse_boards == []
    assert plan.total_targets == 8
    assert {k for shard in manifest.shards for k in shard.target_identities} == {
        f"ashby:yield-{i}" for i in [0, 7, 10, 11, 12, 13, 14, 15]
    }
    assert subset.target_counts_by_source == baseline.target_counts_by_source
    assert manual_yield.prioritize(
        repo, registry, baseline, {}, state, now + timedelta(days=1)
    ) == (baseline, [])


def test_ashby_history_counts_distinct_jobs_only():
    import json
    from types import SimpleNamespace

    url = "https://jobs.ashbyhq.com/Example/06b71069-99ef-44d4-a890-b47584f35c0d"
    rows = [
        {
            "export_row_json": json.dumps({"Job Link": url + suffix}),
            "delivered_at": "2026-12-14T23:01:00Z",
        }
        for suffix in ["", "/application", "-bad"]
    ]
    connection = SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchall=lambda: rows))
    dest = SimpleNamespace(client_id="test", logical_uri="test")
    assert manual_yield.history(connection, dest, datetime.now(UTC)) == {"ashby:Example": (1, 1)}
    rows.append(
        {
            "export_row_json": json.dumps({"Job Link": url[:-1] + "a"}),
            "delivered_at": "2026-12-15T01:00:00Z",
        }
    )
    assert manual_yield.history(connection, dest, datetime.now(UTC)) == {"ashby:Example": (1, 2)}
    rows.append(
        {
            "export_row_json": json.dumps({"Job Link": url[:-1] + "b"}),
            "delivered_at": "2026-12-15T23:00:00Z",
        }
    )
    assert manual_yield.history(connection, dest, datetime.now(UTC)) == {"ashby:Example": (2, 3)}


def test_manual_detail_triage_preserves_known_and_audits_drift(monkeypatch):
    from test_smartrecruiters import detail, posting, target

    from job_scout.search_brief import load_search_brief

    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    calls = []

    def send(client, request, **kwargs):
        identifier = request.url.path.split("/")[-1]
        calls.append(identifier)
        if identifier == "postings":
            items = [
                dict(posting(i), name=name, releasedDate=datetime.now(UTC).isoformat())
                for i, name in [
                    ("1", "Hotel Reception Manager"),
                    ("2", "Hotel Reception Manager"),
                    ("3", "Safety Engineer (Backend Leaning)"),
                    ("18", "Front Desk Clerk"),
                    ("4", "Front Desk Clerk"),
                ]
            ]
            return httpx.Response(
                200,
                request=request,
                json={"limit": 100, "offset": 0, "totalFound": 5, "content": items},
            )
        return httpx.Response(200, request=request, json=detail(identifier))

    monkeypatch.setattr(httpx.Client, "send", send)
    args = {
        "registry": _small_greenhouse_registry(),
        "workday_detail_concurrency": 1,
        "workday_briefs": [brief],
        "workday_retained_candidates": [],
        "incremental_target_state": [
            IncrementalTargetState(
                source="smartrecruiters", board_id="acme", known_source_job_ids=["2"]
            )
        ],
    }
    normal = inventory_refresh._refresh_collector_factory("smartrecruiters", **args)
    assert normal.title_filter is None
    normal.client.close()
    worker = inventory_refresh._refresh_collector_factory(
        "smartrecruiters", manual_detail_triage=True, **args
    )
    with worker.client:
        result = worker.collect(target())
    assert calls == ["postings", "2", "3", "18", "4"]
    assert len(result.jobs) == 4 and result.status.value == "partial"
    assert worker.last_counts["negative_title_mismatches"] == 1
    assert worker.last_counts["response_body_bytes"] > 0
    assert worker.last_counts["prefilter_suppressed"] == 1


def test_duties_recover_review_without_authorizing_delivery(setup):
    from job_scout.matching.matcher import match_job
    from job_scout.search_brief import load_search_brief
    from job_scout.sourcing_plan import RecentInventorySnapshot, evaluate_recent_inventory

    repo, _ = setup
    now = datetime.now(UTC)
    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    row = posting(33, now)
    row.update(
        title="Safety Engineer (Backend Leaning)",
        content="Develop backend services, APIs and user-facing interfaces. Build internal safety services.",
    )
    job = GreenhouseCollector()._normalize(
        _GreenhouseJob.model_validate(row), SourceTarget(board_id="yield-9", company="Example")
    )
    assert match_job(job, brief).decision.value == "reject"
    assert manual_yield.assess_manual_role(job, brief).decision.value == "needs_review"
    for changes in [
        {"title": "Solutions Engineer (Backend Leaning)"},
        {"description_text": "Support API customers."},
    ]:
        assert (
            manual_yield.assess_manual_role(job.model_copy(update=changes), brief).decision.value
            == "reject"
        )
    snapshot = RecentInventorySnapshot(
        evaluated_at=now, retention_hours=72, jobs=(job,), manual_duties=True
    )
    InventoryRunStore(repo)
    repo.upsert_job(job)
    _, ids = evaluate_recent_inventory(
        repository=repo, brief=brief, snapshot=snapshot, evaluated_at=now
    )
    assert not ids


def test_europe_review_is_separate_fresh_and_deduplicated():
    from types import SimpleNamespace

    now = datetime.now(UTC)
    job = GreenhouseCollector()._normalize(
        _GreenhouseJob.model_validate(posting(3, now)),
        SourceTarget(board_id="yield-9", company="Example"),
    )
    poland = job.model_copy(
        update={
            "country": "Poland",
            "eligible_countries": {"Poland"},
            "location_text": "Remote Poland",
        }
    )
    assert not manual_yield.eligible(poland, now)

    def review(*jobs, existing=()):
        return manual_yield.european_review(SimpleNamespace(jobs=jobs, evaluated_at=now), existing)

    assert review(job) == 0
    assert review(poland, poland) == 1
    assert review(poland, existing=[str(poland.job_url)]) == 0
    assert review(poland.model_copy(update={"posted_at": now - timedelta(hours=73)})) == 0
    assert (
        review(
            poland.model_copy(
                update={"description_text": "You must attend quarterly in-person meetings."}
            )
        )
        == 0
    )


def test_renew_expired_only_after_official_probe(setup, monkeypatch):
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    from job_scout.source_discovery import candidate_from_url
    from job_scout.storage.source_discovery import SourceDiscoveryStore

    repo, _ = setup
    store = SourceDiscoveryStore(repo)
    now = datetime.now(UTC)
    old = now - timedelta(days=4)
    url = "https://job-boards.greenhouse.io/acme/jobs/12345"
    candidate = candidate_from_url(url)
    store.observe_candidate(
        **candidate,
        discovery_source="commoncrawl-cdx",
        crawl_id="test",
        query_id="test",
        captured_at="20261003120000",
        discovered_url=url,
        observed_at=old,
    )
    key = candidate["target_identity"]
    store.record_health(
        target_identity=key, checked_at=old, result={"classification": "active", "request_count": 1}
    )
    assert not store.admitted_snapshot(now=now)[0]
    monkeypatch.setattr(manual_yield, "history", lambda *_: {key: (2, 2)})

    def send(client, request, **kwargs):
        assert request.url.host == "boards-api.greenhouse.io"
        return httpx.Response(200, request=request, json={"jobs": [{"id": 12345}]})

    monkeypatch.setattr(httpx.Client, "send", send)
    assert manual_yield.renew_expired(store, None, now) == 1
    assert len(store.admitted_snapshot(now=now)[0]) == 1
    assert manual_yield.renew_expired(store, None, now) == 0


def test_postscript_growth_ai_market_and_fleetio_parts_application_duties():
    from job_scout.search_brief import load_search_brief

    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    row = posting(47, datetime.now(UTC))
    row.update(
        title="Senior Fullstack Engineer, Growth / AI",
        location={"name": "Remote"},
        content="This position is fully remote and can be based in the US or Canada.",
    )
    job = GreenhouseCollector()._normalize(
        _GreenhouseJob.model_validate(row), SourceTarget(board_id="yield-9", company="Example")
    )
    job = job.model_copy(update={"country": None, "eligible_countries": set()})
    recovered = manual_yield.explicit_remote_market(job)
    assert recovered.eligible_countries == {"United States", "Canada"}
    assert manual_yield.assess_manual_role(recovered, brief).decision.value == "strong_match"
    for text in ("Our customers are in the US.", row["content"] + " Canada only."):
        unknown = job.model_copy(update={"description_text": text})
        assert not manual_yield.explicit_remote_market(unknown).eligible_countries
    spain = job.model_copy(update={"location_text": "Remote Spain"})
    assert manual_yield.explicit_remote_market(spain).eligible_countries == {"Spain"}
    product = recovered.model_copy(
        update={
            "title": "Senior Product Engineer, Parts",
            "description_text": "Build software for customers to manage orders. Writing code in Ruby on Rails, ship new features.",
        }
    )
    assert manual_yield.assess_manual_role(product, brief).decision.value == "strong_match"
    for change in ({"title": "Product Manager"}, {"description_text": "Support Rails users."}):
        rejected = product.model_copy(update=change)
        assert manual_yield.assess_manual_role(rejected, brief).decision.value == "reject"


def test_reverse_search_precharges_retries_and_stops_at_cap(tmp_path):
    from job_scout.cypher_trial import TrialBudget
    from job_scout.reverse_check import search_leads

    budget = TrialBudget(tmp_path / "budget.sqlite")
    budget.start()
    import sqlite3

    with sqlite3.connect(budget.path) as db:
        db.execute("UPDATE trial SET requests=1198")
    seen = []

    def search(query):
        seen.append(budget.counts()[1])
        return None if len(seen) == 1 else ["https://apply.workable.com/covergo/j/55F9BB51AF/"]

    leads = {}
    with pytest.raises(RuntimeError, match="exhausted"):
        search_leads(budget, ["one", "two"], search, leads)
    assert seen == [1199, 1200]
    assert leads == {"workable:covergo": ["55F9BB51AF"]}


def test_reverse_lagos_midnight():
    from job_scout.reverse_check import lagos_bucket

    now = datetime(2026, 12, 16, 12, tzinfo=UTC)
    day = now.date() - timedelta(days=1)
    start = datetime(2026, 12, 14, 23, tzinfo=UTC)
    assert lagos_bucket(start - timedelta(seconds=1), day, now) == "older"
    assert lagos_bucket(start, day, now) == "new"
    assert lagos_bucket(start + timedelta(days=1), day, now) == "later"


def test_covergo_health_admission_is_separate_from_canary(tmp_path, monkeypatch):
    from job_scout.cypher_trial import TrialBudget
    from job_scout.reverse_check import admit_covergo
    from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
    from job_scout.source_discovery import candidate_from_url

    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    assert "covergo" not in WORKABLE_ALLOWED_BOARDS
    assert not candidate_from_url("https://apply.workable.com/covergo/j/x/extra")
    budget = TrialBudget(tmp_path / "budget.sqlite")
    budget.start()

    def respond(self, request):
        assert request.url.path == "/api/v1/widget/accounts/covergo"
        return httpx.Response(200, json={"jobs": [{"title": "Developer", "shortcode": "ABC"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    assert admit_covergo(budget, tmp_path / "admit.sqlite")
    assert budget.counts() == (1, 1, 1)


def test_reddit_specialized_staff_role_needs_explicit_role_and_application_work():
    from job_scout.search_brief import load_search_brief

    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    row = posting(48, datetime.now(UTC))
    row.update(
        title="Staff Engineer, Ads Recommendations and Forecasting",
        location={"name": "Remote - United States"},
        content=(
            "We’re looking for a Staff Backend Engineer to build services that deliver "
            "alerts to advertisers. Build alert features in Ads Manager. "
            "Experience shipping, and operating backend services and APIs."
        ),
    )
    job = GreenhouseCollector()._normalize(
        _GreenhouseJob.model_validate(row), SourceTarget(board_id="yield-9", company="Example")
    )
    assert manual_yield.assess_manual_role(job, brief).decision.value == "strong_match"
    for evidence in ("Staff Backend Engineer", "alerts to advertisers", "features in"):
        changed = job.model_copy(update={"description_text": row["content"].replace(evidence, "")})
        assert manual_yield.assess_manual_role(changed, brief).decision.value == "reject"


def test_private_reverse_excludes_both_tabs_and_cross_region_repeats(monkeypatch):
    from job_scout.reverse_check import private_review

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    def link(i):
        return f"https://job-boards.greenhouse.io/example/jobs/{i}"

    tables = {"US":[link(1)],"Europe":[link(2)]}
    rows = [
        [region,"example","Developer",link(i),None,None,None,None,None,"strong_match",
         None,None,None,None,"new"]
        for region in ("US","Europe") for i in (1,2,3)
    ]
    assert private_review(rows,tables)==[rows[2]]
