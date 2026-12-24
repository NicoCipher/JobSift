"""Scoped native Ashby board reuse -> one existing managed batch, offline only."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_ashby_board_review import _row
from test_ashby_publication_proof import _FORM, repo  # noqa: F401
from test_gem_private_review import API as GEM_API
from test_gem_private_review import PAYLOAD as GEM_PAYLOAD
from test_gem_private_review import URL as GEM_URL
from test_gem_publication_proof import FORM as GEM_FORM
from test_headcountlabs_verify import NOW, _hcl_record
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_teamtailor_discovery_preparation import setup
from test_workable_private_review import KEY

from job_scout import gem_private_review, headcountlabs, live_runner, source_discovery
from job_scout.deferred_review_store import DeferredReviewStore, PrivateReviewUnavailable
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.orchestration import daily_batch
from job_scout.posting_freshness import AshbyPublicationProof, GemPublicationProof
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant

REAL_CLIENT = httpx.Client


def board_api(board):
    return f"https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=false"


def row(board, i):
    return _row(
        i,
        board=board,
        title=("Senior Backend Software Engineer" if i == 1 else "Senior Mobile Software Engineer"),
        descriptionPlain=(
            "Develop distributed database systems. Remote US only."
            if i == 1
            else "Develop mobile apps. Remote US only."
        ),
    )


def configured(repository, monkeypatch, tmp_path, *, scopes=None, cap=5):
    brief, sheet, dest, old = setup(repository, monkeypatch, tmp_path)
    monkeypatch.setattr(
        gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"})
    )
    grant = PublicationPreparationGrant(
        old.config,
        old.client_id,
        old.profile_id,
        old.brief_sha256,
        old.destination_sha256,
        scopes or (("ashby", frozenset({"0g"})),),
        old.expires_at,
        cap,
    )
    return brief, sheet, dest, grant


def source(
    repository,
    monkeypatch,
    tmp_path,
    brief,
    grant,
    *,
    scenario="cache",
    at=NOW,
    board_review=True,
    max_health=24,
):
    if scenario == "cache":
        jobs = [row("0g", 1), row("0g", 2)]
    elif scenario == "pending":
        jobs = [row("0g", 1), row("0x", 2)]
    elif scenario == "board_limit":
        jobs = [row("829studios", 1), row("0g", 1), row("0x", 1), row("1password", 1)]
    else:
        jobs = [row("0g", 1)]
    records = []
    for i, job in enumerate(jobs):
        rec = _hcl_record(f"ash-{i}", job["jobUrl"], "ashby", source_posting_id=job["id"])
        records.append(rec)
    if scenario == "mixed":
        records.append(_hcl_record("gem", GEM_URL, "gem", source_posting_id="post_001"))
    calls = []
    board_urls = {board_api(job["jobUrl"].split("/")[3]) for job in jobs}
    form_urls = {job["applyUrl"] for job in jobs}

    def handler(request):
        url = str(request.url)
        assert request.method == "GET"
        calls.append(url)
        if url in board_urls:
            board = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200, json={"jobs": [j for j in jobs if j["jobUrl"].split("/")[3] == board]}
            )
        if url in form_urls:
            assert "authorization" not in request.headers and "cookie" not in request.headers
            return httpx.Response(
                200,
                text="<script>hydrate()</script>" if scenario == "uncertain" else _FORM,
                headers={"content-type": "text/html"},
            )
        if url == GEM_API:
            return httpx.Response(200, json=GEM_PAYLOAD)
        if url == GEM_URL:
            return httpx.Response(200, text=GEM_FORM, headers={"content-type": "text/html"})
        assert request.url.host == "api.headcountlabs.com"
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": len(records)})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": records, "next_cursor": None})

    monkeypatch.setattr(
        source_discovery.httpx,
        "Client",
        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )
    runner = headcountlabs.HeadcountLabsDiscovery

    def make_runner(client, store, **kw):
        return runner(client, store, **kw, us_brief=brief, delay_seconds=0, clock=lambda: at)

    def forbidden(*args, **kw):
        pytest.fail("source preparation must not open Sheet gateway")

    monkeypatch.setattr(live_runner, "GoogleSheetsGateway", forbidden)
    monkeypatch.setattr(daily_batch, "GoogleSheetsGateway", forbidden)
    out = tmp_path / "source-report.json"
    result = source_discovery.run_once(
        database=Path(repository.path),
        base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=out,
        max_health_checks=max_health,
        enable_headcountlabs=True,
        enable_ashby_board_review=board_review,
        now=at,
        headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **__: {}})(),
        deferred_review_binding=(brief.client_id, grant.profile_id, KEY),
        publication_preparation_grant=grant,
    )
    assert "fixture-key" not in out.read_text()
    return result["headcountlabs"], [url for url in calls if "api.headcountlabs.com" not in url]


def test_ashby_cache_shared_forms_and_legacy_tuple(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = configured(repo, monkeypatch, tmp_path, cap=3)
    report, calls = source(repo, monkeypatch, tmp_path, brief, grant)
    assert calls == [board_api("0g"), row("0g", 1)["applyUrl"], row("0g", 2)["applyUrl"]]
    assert report["employer_requests_sent"] == 3
    assert report["ashby_publication_prepared"] == 2
    independent = SQLiteRepository(repo.path, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == 2 and batch.request.employer_publication_proofs is None
    assert len(batch.request.ashby_publication_proofs) == 2
    assert all(isinstance(p, AshbyPublicationProof) for p in batch.request.ashby_publication_proofs)
    assert sheet.append_calls == 0
    sheet.uncertain = True
    assert (
        daily_batch.finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "failed"
    )
    assert (
        daily_batch.finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "delivered"
    )
    assert sheet.append_calls == 1


def test_ashby_and_gem_one_receipt_both_typed_fields(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = configured(
        repo,
        monkeypatch,
        tmp_path,
        scopes=(
            ("ashby", frozenset({"0g"})),
            ("gem", frozenset({"gem-fixture"})),
        ),
        cap=4,
    )
    report, calls = source(repo, monkeypatch, tmp_path, brief, grant, scenario="mixed")
    assert calls == [board_api("0g"), row("0g", 1)["applyUrl"], GEM_API, GEM_URL]
    assert report["ashby_publication_prepared"] == report["gem_publication_prepared"] == 1
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == 2
    assert isinstance(batch.request.ashby_publication_proofs[0], AshbyPublicationProof)
    assert isinstance(batch.request.employer_publication_proofs[0], GemPublicationProof)
    assert sheet.append_calls == 0
    assert (
        daily_batch.finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "delivered"
    )
    assert sheet.append_calls == 1


def test_ashby_cap_pending_recovers_only_second_board(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = configured(
        repo, monkeypatch, tmp_path, scopes=(("ashby", frozenset({"0g", "0x"})),), cap=2
    )
    report, calls = source(repo, monkeypatch, tmp_path, brief, grant, scenario="pending")
    assert calls == [board_api("0g"), row("0g", 1)["applyUrl"]] and report["retry_required"] >= 1
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    _, calls = source(
        repo, monkeypatch, tmp_path, brief, grant, scenario="pending", at=NOW + timedelta(minutes=1)
    )
    assert not calls
    assert (
        daily_batch.finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "delivered"
    )
    report, calls = source(
        repo, monkeypatch, tmp_path, brief, grant, scenario="pending", at=NOW + timedelta(minutes=2)
    )
    assert calls == [board_api("0x"), row("0x", 2)["applyUrl"]]
    assert report["ashby_publication_prepared"] == 1
    second = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert second.batch_id != batch.batch_id and sheet.append_calls == 1
    from job_scout.storage import daily_batches, sqlite

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            now = NOW + timedelta(minutes=2)
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Later)
    monkeypatch.setattr(sqlite, "datetime", Later)
    assert (
        daily_batch.finalize_daily_batch(
            repository=repo, batch_id=second.batch_id, sheets_gateway=sheet
        ).status
        == "delivered"
    )
    assert sheet.append_calls == 2


def test_ashby_scoped_and_ordinary_share_three_board_cap(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, _dest, grant = configured(
        repo,
        monkeypatch,
        tmp_path,
        scopes=(("ashby", frozenset({"0g", "0x", "1password"})),),
        cap=7,
    )
    report, calls = source(repo, monkeypatch, tmp_path, brief, grant, scenario="board_limit")
    assert calls == [
        board_api("829studios"),
        board_api("0g"),
        row("0g", 1)["applyUrl"],
        board_api("0x"),
        row("0x", 1)["applyUrl"],
    ]
    assert board_api("1password") not in calls and report["retry_required"] >= 1
    assert report["ashby_publication_prepared"] == 2
    assert sheet.append_calls == 0


def test_ashby_unauthorized_and_uncertain_never_prepare(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = configured(repo, monkeypatch, tmp_path)
    with pytest.raises(PrivateReviewUnavailable):
        source(repo, monkeypatch, tmp_path, brief, grant, board_review=False)
    with pytest.raises(PrivateReviewUnavailable):
        source(
            repo,
            monkeypatch,
            tmp_path,
            brief,
            replace(grant, provider_boards=(("ashby", frozenset({"unknown-board-fixture"})),)),
        )
    report, calls = source(repo, monkeypatch, tmp_path, brief, grant, scenario="uncertain")
    assert len(calls) == 2 and report["ashby_publication_prepared"] == 0
    assert DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri) is None
    review = DeferredReviewStore(repo, profile_id=grant.profile_id, key=KEY).read(as_of=NOW)
    assert len(review) == 1 and not review[0].application_acceptance_verified
    assert sheet.append_calls == 0


def test_ashby_managed_scope_changes_block_append_and_pending_producer_io(
    repo,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    brief, sheet, dest, grant = configured(repo, monkeypatch, tmp_path)
    source(repo, monkeypatch, tmp_path, brief, grant, scenario="single")
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    profile = ClientDeliveryProfileStore(repo).get(brief.client_id, dest.destination_id)
    ClientDeliveryProfileStore(repo).upsert(
        client_id=brief.client_id,
        destination_id=dest.destination_id,
        sourcing_plan_id=profile.sourcing_plan_id,
        daily_quota=5,
        timezone="UTC",
        status="paused",
        delivery_mode="review",
    )
    # Direct preparation-only caller may reach this race after the scoped
    # session's active check. It must not instantiate a Sheet gateway.
    from job_scout.operator_clients import OperatorClientStore
    from job_scout.sourcing_plan import RecentInventorySnapshot

    managed = OperatorClientStore(repo).get_for_profile(brief.client_id, dest.destination_id)
    result = live_runner.run_once(
        grant.config,
        repository=repo,
        brief_override=brief,
        plan_id_override=managed.sourcing_plan_id,
        brief_revision_id_override=f"operator-r{managed.brief_revision}",
        brief_sha256_override=managed.brief_sha256,
        recent_inventory_snapshot=RecentInventorySnapshot(
            evaluated_at=NOW, retention_hours=72, jobs=()
        ),
        ashby_publication_proofs=batch.request.ashby_publication_proofs,
    )
    assert result["action"] == "ashby_publication_scope_hold"
    assert (
        daily_batch.finalize_daily_batch(
            repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "failed"
    )
    assert sheet.append_calls == 0


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub-CI PostgreSQL",
)
@pytest.mark.parametrize("scenario", ["mixed", "paused"])
def test_native_managed_ashby_receipt(migration_database, monkeypatch, tmp_path, scenario):  # noqa: F811
    from job_scout.storage import daily_batches, sqlite
    from job_scout.storage.postgres import PostgresRepository

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Frozen)
    monkeypatch.setattr(sqlite, "datetime", Frozen)
    native = PostgresRepository(migration_database, initialized_only=True)
    monkeypatch.setattr(source_discovery, "create_repository", lambda _: native)
    brief, sheet, dest, grant = configured(
        native,
        monkeypatch,
        tmp_path,
        scopes=(
            ("ashby", frozenset({"0g"})),
            ("gem", frozenset({"gem-fixture"})),
        ),
        cap=4,
    )
    report, calls = source(
        native,
        monkeypatch,
        tmp_path,
        brief,
        grant,
        scenario="mixed" if scenario == "mixed" else "single",
    )
    assert report["ashby_publication_prepared"] == 1
    assert len(calls) == (4 if scenario == "mixed" else 2)
    independent = PostgresRepository(migration_database, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == (2 if scenario == "mixed" else 1) and sheet.append_calls == 0
    if scenario == "paused":
        profile = ClientDeliveryProfileStore(independent).get(brief.client_id, dest.destination_id)
        ClientDeliveryProfileStore(independent).upsert(
            client_id=brief.client_id,
            destination_id=dest.destination_id,
            sourcing_plan_id=profile.sourcing_plan_id,
            daily_quota=5,
            timezone="UTC",
            status="paused",
            delivery_mode="review",
        )
        assert (
            daily_batch.finalize_daily_batch(
                repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
            ).status
            == "failed"
        )
        assert sheet.append_calls == 0
    else:
        sheet.uncertain = True
        assert (
            daily_batch.finalize_daily_batch(
                repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
            ).status
            == "failed"
        )
        assert (
            daily_batch.finalize_daily_batch(
                repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
            ).status
            == "delivered"
        )
        assert sheet.append_calls == 1
