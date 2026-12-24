"""Exact scoped source cursor -> durable managed Review batch (mock transport only)."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import _hcl_record
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_recruitee_publication_proof import APPLY, BOARD, FORM, NOW, URL, html
from test_teamtailor_discovery_preparation import setup
from test_workable_private_review import KEY

from job_scout import headcountlabs, live_runner, source_discovery
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.orchestration import daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant

REAL_CLIENT = httpx.Client


def run(repo, monkeypatch, tmp_path, brief, grant, scenario="success", at=NOW, *, live_clock=False, eu=True):  # noqa: F811
    calls = []
    day = at.date().isoformat() if live_clock else "2026-12-23"
    if scenario == "actual_cutoff":
        day = "2026-12-21"
    record = _hcl_record("recruitee-scoped", URL, "recruitee", country="PL" if eu else "US",
                         source_posting_id="2886556", title="Full-Stack Software Engineer")

    second_url = URL.replace("full-stack-software-engineer", "second-engineer")
    second_apply = second_url + "/c/new"
    second = _hcl_record("recruitee-second", second_url, "recruitee", country="PL",
                         source_posting_id="2886557", title="Full-Stack Software Engineer")

    def respond(request):
        assert request.method == "GET"
        calls.append(str(request.url))
        if str(request.url) in {URL, APPLY}:
            assert "authorization" not in request.headers and "cookie" not in request.headers
            if scenario == "closed_form" and str(request.url) == APPLY:
                return httpx.Response(410)
            detail_changes = None if eu else {
                "applicantLocationRequirements": [{"@type": "Country", "name": "United States"}],
                "description": "<p>Develop software. Fully remote in the United States.</p>",
            }
            return httpx.Response(200, text=html(day=day, extra=FORM if str(request.url) == APPLY else "",
                                                  detail_changes=detail_changes),
                                  headers={"content-type": "text/html"})
        if str(request.url) in {second_url, second_apply} and scenario == "mixed_cap":
            return httpx.Response(200, text=html(day=day, extra=FORM if str(request.url) == second_apply else "",
                offer={"id": 2141271, "externalId": 2886557, "guid": "second", "slug": "second-engineer"},
                detail_changes={"description": "<p>Build databases and software. Fully remote in Poland.</p>"}),
                headers={"content-type": "text/html"})
        assert request.url.host == "api.headcountlabs.com"
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if (request.url.params.get("country") == "US") == eu:
            return httpx.Response(200, json={"count": 0} if request.url.path == "/v1/jobs/count" else {"data": [], "next_cursor": None})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 2 if scenario == "mixed_cap" else 1})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [record, second] if scenario == "mixed_cap" else [record], "next_cursor": None})

    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kw: REAL_CLIENT(
        transport=httpx.MockTransport(respond), **kw,
    ))
    runner = headcountlabs.HeadcountLabsDiscovery

    def make_runner(client, store, **kw):
        return runner(client, store, **kw, us_brief=None if eu else brief, delay_seconds=0, clock=lambda: at)

    def forbid_gateway(*args, **kw):
        pytest.fail("source must not instantiate Sheet gateway")

    monkeypatch.setattr(live_runner, "GoogleSheetsGateway", forbid_gateway)
    monkeypatch.setattr(daily_batch, "GoogleSheetsGateway", forbid_gateway)
    if live_clock:
        monkeypatch.setattr(source_discovery, "utc_now", lambda: at+timedelta(seconds=5) if APPLY in calls else at)
    result = source_discovery.run_once(
        database=Path(repo.path), base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"recruitee-source.json", max_health_checks=4 if scenario == "budget" else 12,
        enable_headcountlabs=True, now=None if live_clock else at, headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        deferred_review_binding=(brief.client_id, grant.profile_id, KEY),
        publication_preparation_grant=grant if scenario != "default_off" else None,
    )
    assert URL not in (tmp_path/"recruitee-source.json").read_text()
    return result, [u for u in calls if ".recruitee.com/" in u]


def scope(repo, monkeypatch, tmp_path, *, eu=True):  # noqa: F811
    from job_scout.storage import daily_batches, sqlite

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return (NOW+timedelta(seconds=10)).astimezone(tz) if tz else (NOW+timedelta(seconds=10)).replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Frozen)
    monkeypatch.setattr(sqlite, "datetime", Frozen)
    brief, sheet, dest, tt = setup(repo, monkeypatch, tmp_path, eu=eu)
    grant = PublicationPreparationGrant(
        tt.config, tt.client_id, tt.profile_id, tt.brief_sha256, tt.destination_sha256,
        (("recruitee", frozenset({BOARD})),), NOW+timedelta(minutes=30), 3,
    )
    return brief, sheet, dest, grant


@pytest.mark.parametrize("scenario", ["success", "lost_reply", "paused", "actual_cutoff", "closed_form", "default_off", "budget", "wrong_board", "pending"])
def test_actual_source_recruitee_durable_preparation(repo, monkeypatch, tmp_path, scenario):  # noqa: F811
    brief, sheet, dest, grant = scope(repo, monkeypatch, tmp_path)
    if scenario == "wrong_board":
        grant = replace(grant, provider_boards=(("recruitee", frozenset({"other-employer"})),))
    result, calls = run(repo, monkeypatch, tmp_path, brief, grant, scenario)
    positive = scenario in {"success", "lost_reply", "paused", "pending"}
    expected = [] if scenario in {"default_off", "budget", "wrong_board"} else [URL] if scenario == "actual_cutoff" else [URL, APPLY]
    assert calls == expected
    assert sheet.append_calls == 0
    independent = SQLiteRepository(repo.path, initialized_only=True)
    store = DailyBatchStore(independent)
    batch = store.recover_unresolved(brief.client_id, dest.logical_uri)
    assert bool(batch) is positive
    assert result["headcountlabs"].get("recruitee_publication_prepared", 0) == int(positive)
    if not positive:
        return
    assert batch.selected_count == 1
    proof = batch.request.employer_publication_proofs[0]
    assert proof.application_url == APPLY and proof.publication_at is None
    if scenario == "pending":
        result, calls = run(repo, monkeypatch, tmp_path, brief, grant)
        # Completed page can start a new cycle, but same pending batch stops GETs.
        assert not calls
        recovered = store.recover_unresolved(brief.client_id, dest.logical_uri)
        assert recovered.batch_id == batch.batch_id
        assert sheet.append_calls == 0
        return
    if scenario == "paused":
        profile = ClientDeliveryProfileStore(independent).get(brief.client_id, dest.destination_id)
        ClientDeliveryProfileStore(independent).upsert(
            client_id=brief.client_id, destination_id=dest.destination_id,
            sourcing_plan_id=profile.sourcing_plan_id, daily_quota=5, timezone="UTC",
            status="paused", delivery_mode="review",
        )
    if scenario == "lost_reply":
        sheet.uncertain = True
    final = daily_batch.finalize_daily_batch(repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet)
    if scenario == "paused":
        assert final.status == "failed" and sheet.append_calls == 0
    elif scenario == "lost_reply":
        assert final.status == "failed" and sheet.append_calls == 1
        sheet.uncertain = False
        assert daily_batch.finalize_daily_batch(repository=independent, batch_id=batch.batch_id,
                                                sheets_gateway=sheet).status == "delivered"
        assert sheet.append_calls == 1
    else:
        assert final.status == "delivered" and sheet.append_calls == 1


def test_source_uses_true_post_form_clock_for_same_day(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = scope(repo, monkeypatch, tmp_path)
    result, calls = run(repo, monkeypatch, tmp_path, brief, grant, live_clock=True)
    assert calls == [URL, APPLY]
    assert result["headcountlabs"]["recruitee_publication_prepared"] == 1
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    proof = batch.request.employer_publication_proofs[0]
    assert proof.verified_at == NOW+timedelta(seconds=5)
    assert proof.latest_possible == proof.verified_at and proof.post_response_observation
    assert sheet.append_calls == 0


def test_cap_retry_resumes_second_lead_after_first_receipt(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = scope(repo, monkeypatch, tmp_path)
    result, calls = run(repo, monkeypatch, tmp_path, brief, grant, "mixed_cap")
    assert calls == [URL, APPLY]
    assert result["headcountlabs"]["recruitee_publication_prepared"] == 1
    assert result["headcountlabs"]["retry_required"] >= 1
    independent = SQLiteRepository(repo.path, initialized_only=True)
    first = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert daily_batch.finalize_daily_batch(repository=independent, batch_id=first.batch_id,
                                             sheets_gateway=sheet).status == "delivered"
    # Advance one second, while independent finalization's test clock remains later.
    result, calls = run(repo, monkeypatch, tmp_path, brief, grant, "mixed_cap", at=NOW+timedelta(seconds=1))
    second_url = URL.replace("full-stack-software-engineer", "second-engineer")
    assert calls == [second_url, second_url + "/c/new"]
    assert result["headcountlabs"]["recruitee_publication_prepared"] == 1
    second = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert first.batch_id != second.batch_id
    assert sheet.append_calls == 1


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub-CI PostgreSQL",
)
def test_native_managed_recruitee_lost_append(migration_database, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.storage.postgres import PostgresRepository

    native = PostgresRepository(migration_database, initialized_only=True)
    monkeypatch.setattr(source_discovery, "create_repository", lambda _: native)
    brief, sheet, dest, grant = scope(native, monkeypatch, tmp_path)
    result, calls = run(native, monkeypatch, tmp_path, brief, grant)
    assert calls == [URL, APPLY]
    assert result["headcountlabs"]["recruitee_publication_prepared"] == 1
    independent = PostgresRepository(migration_database, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    sheet.uncertain = True
    assert daily_batch.finalize_daily_batch(repository=independent, batch_id=batch.batch_id,
                                             sheets_gateway=sheet).status == "failed"
    sheet.uncertain = False
    assert daily_batch.finalize_daily_batch(repository=independent, batch_id=batch.batch_id,
                                             sheets_gateway=sheet).status == "delivered"
    assert sheet.append_calls == 1


def test_synthetic_us_scope_keeps_regional_delivery_separate(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = scope(repo, monkeypatch, tmp_path, eu=False)
    result, calls = run(repo, monkeypatch, tmp_path, brief, grant, eu=False)
    assert calls == [URL, APPLY] and result["headcountlabs"]["recruitee_publication_prepared"] == 1
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert daily_batch.finalize_daily_batch(repository=repo, batch_id=batch.batch_id,
                                             sheets_gateway=sheet).status == "delivered"
    assert sheet.append_calls == 1
