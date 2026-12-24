"""One scoped discovery invocation, mixed exact providers, one durable Review batch."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_gem_private_review import API as GEM_API
from test_gem_private_review import PAYLOAD as GEM_PAYLOAD
from test_gem_private_review import URL as GEM_URL
from test_gem_publication_proof import FORM as GEM_FORM
from test_headcountlabs_verify import NOW, _hcl_record
from test_pinpoint_discovery_preparation import FORM as PIN_FORM
from test_pinpoint_private_review import BOARD as PIN_BOARD
from test_pinpoint_private_review import DETAIL as PIN_DETAIL
from test_pinpoint_private_review import POST as PIN_POST
from test_pinpoint_private_review import URL as PIN_URL
from test_pinpoint_private_review import page as pin_page
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_recruitee_publication_proof import APPLY as REC_FORM_URL
from test_recruitee_publication_proof import BOARD as REC_BOARD
from test_recruitee_publication_proof import FORM as REC_FORM
from test_recruitee_publication_proof import URL as REC_URL
from test_recruitee_publication_proof import html as rec_page
from test_teamtailor_discovery_preparation import setup
from test_teamtailor_private_review import BOARD as TT_BOARD
from test_teamtailor_private_review import DETAIL as TT_DETAIL
from test_teamtailor_private_review import POST as TT_POST
from test_teamtailor_private_review import URL as TT_URL
from test_teamtailor_private_review import page as tt_page
from test_teamtailor_publication_proof import ANCHOR
from test_teamtailor_publication_proof import APPLY as TT_FORM_URL
from test_teamtailor_publication_proof import FORM as TT_FORM
from test_workable_private_review import KEY

from job_scout import gem_private_review, headcountlabs, pinpoint_private_review, source_discovery
from job_scout.deferred_review_store import DeferredReviewStore, PrivateReviewUnavailable
from job_scout.domain.models import Job
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.posting_freshness import GemPublicationProof
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant

REAL_CLIENT = httpx.Client
PIN_FORM_URL = PIN_URL + "/applications/new"
BOARD_SCOPES = (
    ("teamtailor", frozenset({TT_BOARD})),
    ("pinpoint", frozenset({PIN_BOARD})),
    ("gem", frozenset({"gem-fixture"})),
)


def mixed_setup(repo, monkeypatch, tmp_path, *, eu=False, cap=6):  # noqa: F811
    brief, sheet, dest, old = setup(repo, monkeypatch, tmp_path, eu=eu)
    monkeypatch.setattr(
        pinpoint_private_review, "PINPOINT_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({PIN_BOARD})
    )
    monkeypatch.setattr(
        gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"})
    )
    grant = PublicationPreparationGrant(
        old.config,
        old.client_id,
        old.profile_id,
        old.brief_sha256,
        old.destination_sha256,
        BOARD_SCOPES,
        old.expires_at,
        cap,
    )
    return brief, sheet, dest, grant


def discover(
    repo,  # noqa: F811
    monkeypatch,
    tmp_path,
    brief,
    grant,
    *,
    eu=False,
    at=NOW,
    scenario="mixed",
    max_health=24,
):
    country = "PL" if eu else "US"
    name = "Poland" if eu else "United States"
    tt = _hcl_record("tt", TT_URL, "teamtailor", country=country, source_posting_id=TT_POST)
    tt["postings"][0]["application_url"]["value"] = TT_FORM_URL
    pin = _hcl_record("pin", PIN_URL, "pinpoint", country=country, source_posting_id=PIN_POST)
    pin["postings"][0]["application_url"]["value"] = PIN_FORM_URL
    gem = _hcl_record("gem", GEM_URL, "gem", country=country, source_posting_id="post_001")
    records = (
        [gem] if scenario in {"no_form", "stale", "alias_redirect", "gem_only"} else [tt, pin, gem]
    )
    if scenario == "mixed_recruitee":
        rec = _hcl_record("rec", REC_URL, "recruitee", country=country, source_posting_id="2886556",
                          title="Full-Stack Software Engineer")
        records.insert(0, rec)
    calls = []

    def respond(request):
        calls.append(str(request.url))
        assert request.method == "GET"
        if str(request.url) in {REC_URL, REC_FORM_URL} and scenario == "mixed_recruitee":
            # Synthetic dates and body, matching exact archived public field shapes.
            assert "authorization" not in request.headers and "cookie" not in request.headers
            return httpx.Response(200, text=rec_page(
                day="2026-12-21", extra=REC_FORM if str(request.url) == REC_FORM_URL else "",
                detail_changes={
                    "applicantLocationRequirements": [{"@type": "Country", "name": name}],
                    "description": f"<p>Build commerce software. Fully remote in {name}.</p>",
                },
            ), headers={"content-type": "text/html"})
        if str(request.url) == TT_URL:
            return tt_page(
                {
                    **TT_DETAIL,
                    "title": "Senior Backend Software Engineer",
                    "description": "<p>Build distributed API services. All team sessions are virtual.</p>",
                    "jobLocation": [{"address": {"addressCountry": country}}],
                    "applicantLocationRequirements": {"@type": "Country", "name": name},
                },
                extra=ANCHOR,
            )
        if str(request.url) == TT_FORM_URL:
            return httpx.Response(200, text=TT_FORM, headers={"content-type": "text/html"})
        if str(request.url) == PIN_URL:
            return pin_page(
                {
                    **PIN_DETAIL,
                    "title": "Senior Mobile Software Engineer",
                    "description": "<p>Write mobile apps. All team sessions are virtual.</p>",
                    "hiringOrganization": {"name": "Pinpoint fixture"},
                    "jobLocation": {"address": {"addressCountry": country}},
                    "applicantLocationRequirements": {"@type": "Country", "name": name},
                },
                link=PIN_FORM_URL,
            )
        if str(request.url) == PIN_FORM_URL:
            return httpx.Response(200, text=PIN_FORM, headers={"content-type": "text/html"})
        if str(request.url) == GEM_API:
            assert (
                not eu
                and "authorization" not in request.headers
                and "cookie" not in request.headers
            )
            payload = dict(GEM_PAYLOAD)
            if scenario == "stale":
                payload["first_published_at"] = "2026-11-23T21:50:06.808Z"
                payload["created_at"] = "2026-11-23T20:00:00Z"
            return httpx.Response(200, json=payload)
        if str(request.url) == GEM_URL:
            assert (
                not eu
                and "authorization" not in request.headers
                and "cookie" not in request.headers
            )
            if scenario == "alias_redirect":
                return httpx.Response(
                    302, headers={"location": GEM_URL.replace("post_001", "other")}
                )
            return httpx.Response(
                200,
                text=GEM_FORM if scenario != "no_form" else "<script>hydrate()</script>",
                headers={"content-type": "text/html"},
            )
        assert request.url.host == "api.headcountlabs.com"
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if scenario == "mixed_recruitee" and (request.url.params.get("country") == "US") == eu:
            return httpx.Response(200, json={"count": 0} if request.url.path == "/v1/jobs/count" else
                                  {"data": [], "next_cursor": None})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": len(records)})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": records, "next_cursor": None})

    monkeypatch.setattr(
        source_discovery.httpx,
        "Client",
        lambda **kw: REAL_CLIENT(
            transport=httpx.MockTransport(respond),
            **kw,
        ),
    )
    runner = headcountlabs.HeadcountLabsDiscovery

    def make_runner(client, store, **kwargs):
        return runner(
            client,
            store,
            **kwargs,
            us_brief=None if eu else brief,
            delay_seconds=0,
            clock=lambda: at,
        )

    from job_scout import live_runner
    from job_scout.orchestration import daily_batch as delivery

    def forbidden_gateway(*args, **kwargs):
        pytest.fail("source preparation must not instantiate Sheet gateway")

    monkeypatch.setattr(live_runner, "GoogleSheetsGateway", forbidden_gateway)
    monkeypatch.setattr(delivery, "GoogleSheetsGateway", forbidden_gateway)
    report = source_discovery.run_once(
        database=Path(repo.path),
        base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path / "source-report.json",
        max_health_checks=max_health,
        enable_headcountlabs=True,
        now=at,
        headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **__: {}})(),
        deferred_review_binding=(brief.client_id, grant.profile_id, KEY),
        publication_preparation_grant=grant,
    )
    assert GEM_URL not in (tmp_path / "source-report.json").read_text()
    return report["headcountlabs"], [url for url in calls if "api.headcountlabs.com" not in url]


@pytest.mark.parametrize("eu", [False, True])
def test_actual_mixed_scope_one_durable_batch(repo, monkeypatch, tmp_path, eu):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, eu=eu)
    report, calls = discover(repo, monkeypatch, tmp_path, brief, grant, eu=eu)
    expected = [TT_URL, TT_FORM_URL, PIN_URL, PIN_FORM_URL] + ([] if eu else [GEM_API, GEM_URL])
    assert calls == expected
    assert report["employer_requests_sent"] == len(expected)
    assert report["gem_publication_prepared"] == (0 if eu else 1)
    assert report["teamtailor_publication_prepared"] == report["pinpoint_publication_prepared"] == 1
    independent = SQLiteRepository(repo.path, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == (2 if eu else 3)
    assert {proof.source for proof in batch.request.employer_publication_proofs} == (
        {"teamtailor", "pinpoint"} if eu else {"teamtailor", "pinpoint", "gem"}
    )
    if not eu:
        proof = next(p for p in batch.request.employer_publication_proofs if p.source == "gem")
        assert (
            isinstance(proof, GemPublicationProof)
            and proof.internal_job_id == "job_001"
            and proof.requisition_id == "R001"
        )
    assert sheet.append_calls == 0
    assert (
        finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "delivered"
    )
    assert (
        finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "delivered"
    )
    assert sheet.append_calls == 1


def test_mixed_cap_pending_and_gem_recovery_after_first_receipt(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, cap=4)
    report, calls = discover(repo, monkeypatch, tmp_path, brief, grant)
    assert calls == [TT_URL, TT_FORM_URL, PIN_URL, PIN_FORM_URL]
    assert report["retry_required"] >= 1
    first = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert first.selected_count == 2
    # Unresolved prepared receipt blocks new employer calls.
    held, calls = discover(repo, monkeypatch, tmp_path, brief, grant, at=NOW + timedelta(minutes=1))
    assert not calls and held["retry_required"] >= 1
    assert (
        finalize_daily_batch(repository=repo, batch_id=first.batch_id, sheets_gateway=sheet).status
        == "delivered"
    )
    report, calls = discover(
        repo, monkeypatch, tmp_path, brief, grant, at=NOW + timedelta(minutes=2)
    )
    assert calls == [GEM_API, GEM_URL]
    assert report["gem_publication_prepared"] == 1
    second = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert second.batch_id != first.batch_id and second.selected_count == 1
    assert sheet.append_calls == 1
    from job_scout.storage import daily_batches, sqlite

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            current = NOW + timedelta(minutes=2)
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Later)
    monkeypatch.setattr(sqlite, "datetime", Later)
    assert (
        finalize_daily_batch(repository=repo, batch_id=second.batch_id, sheets_gateway=sheet).status
        == "delivered"
    )
    assert sheet.append_calls == 2


@pytest.mark.parametrize("scenario", ["no_form", "stale", "alias_redirect"])
def test_gem_unverified_inputs_never_stage(repo, monkeypatch, tmp_path, scenario):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    report, calls = discover(repo, monkeypatch, tmp_path, brief, grant, scenario=scenario)
    assert calls == ([GEM_API] if scenario == "stale" else [GEM_API, GEM_URL])
    assert report["gem_publication_prepared"] == 0
    assert DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri) is None
    assert sheet.append_calls == 0
    if scenario == "no_form":
        review = DeferredReviewStore(repo, profile_id=grant.profile_id, key=KEY)
        assert len(review.read(as_of=NOW)) == 1
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_mixed_scope_expired_invalid_or_unapproved_fails_before_requests(
    repo,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    brief, sheet, _dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    for bad in (
        replace(grant, expires_at=NOW),
        replace(grant, provider_boards=(("gem", frozenset({"unknown"})),)),
        replace(grant, provider_boards=((*BOARD_SCOPES, BOARD_SCOPES[0]))),
    ):
        with pytest.raises(PrivateReviewUnavailable):
            discover(repo, monkeypatch, tmp_path, brief, bad)
    assert sheet.append_calls == 0


def test_gem_parent_alias_after_mixed_prepare_blocks_shared_append(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    discover(repo, monkeypatch, tmp_path, brief, grant)
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    with repo.connect() as c:
        row = c.execute("SELECT payload_json FROM jobs WHERE source='gem'").fetchone()
    job = Job.model_validate_json(row["payload_json"])
    alias = Job.model_validate(
        {
            **job.model_dump(mode="json"),
            "id": "alias",
            "source_job_id": "other",
            "job_url": GEM_URL.replace("post_001", "other"),
            "canonical_url": GEM_URL.replace("post_001", "other"),
            "apply_url": GEM_URL.replace("post_001", "other"),
            "raw_metadata": {
                **job.raw_metadata,
                "id": "other",
                "absolute_url": GEM_URL.replace("post_001", "other"),
            },
        }
    )
    repo.upsert_job(alias)
    assert (
        finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet).status
        == "failed"
    )
    assert sheet.append_calls == 0


def test_mixed_batch_rechecks_changed_profile(repo, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.operator_clients import OperatorClientStore

    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    discover(repo, monkeypatch, tmp_path, brief, grant)
    independent = SQLiteRepository(repo.path, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    managed = OperatorClientStore(independent).get_for_profile(brief.client_id, dest.destination_id)
    OperatorClientStore(independent).upsert(
        client_id=brief.client_id,
        display_name="Fixture",
        destination_id=dest.destination_id,
        destination_name="Fixture",
        sourcing_plan_id=managed.sourcing_plan_id,
        brief=brief.model_copy(update={"target_roles": ["Payroll Supervisor"]}),
    )
    assert (
        finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "failed"
    )
    assert sheet.append_calls == 0


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub-CI PostgreSQL",
)
@pytest.mark.parametrize("with_recruitee", [False, True])
def test_native_mixed_proof_lost_reply_recovery(migration_database, monkeypatch, tmp_path, with_recruitee):  # noqa: F811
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
    brief, sheet, dest, grant = mixed_setup(native, monkeypatch, tmp_path)
    if with_recruitee:
        grant = replace(grant, max_requests=8, provider_boards=(*grant.provider_boards, ("recruitee", frozenset({REC_BOARD}))))
    report, calls = discover(native, monkeypatch, tmp_path, brief, grant,
                             scenario="mixed_recruitee" if with_recruitee else "mixed",
                             max_health=32 if with_recruitee else 24)
    assert len(calls) == (8 if with_recruitee else 6) and report["gem_publication_prepared"] == 1
    independent = PostgresRepository(migration_database, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == (4 if with_recruitee else 3) and sheet.append_calls == 0
    sheet.uncertain = True
    assert (
        finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "failed"
    )
    assert (
        finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet
        ).status
        == "delivered"
    )
    assert sheet.append_calls == 1


def test_mixed_prepared_form_observations_expire_before_append(repo, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.storage import daily_batches

    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    discover(repo, monkeypatch, tmp_path, brief, grant)
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            current = NOW + timedelta(hours=6)
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Later)
    assert (
        finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet).status
        == "failed"
    )
    assert sheet.append_calls == 0


def test_mixed_staged_gem_original_only_proof_never_delivers(repo, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.orchestration.daily_batch import prepare_daily_batch
    from job_scout.posting_freshness import OriginalPublicationProof

    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    discover(repo, monkeypatch, tmp_path, brief, grant)
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    gem = next(
        proof for proof in batch.request.employer_publication_proofs if proof.source == "gem"
    )
    original = OriginalPublicationProof(
        job_id=gem.job_id,
        source="gem",
        board=gem.board,
        provider_posting_id=gem.provider_posting_id,
        canonical_url=gem.canonical_url,
        content_fingerprint=gem.content_fingerprint,
        authority="employer_verified_first_publication",
        evidence_ref="isolated-original-only-negative",
        original_at=gem.published_at,
        verified_at=gem.verified_at,
    )
    request = batch.request.model_copy(
        update={
            "idempotency_key": "original-only-negative",
            "original_publication_proofs": (original,),
            "employer_publication_proofs": None,
        }
    )
    assert prepare_daily_batch(repository=repo, request=request).selected_count == 0
    assert sheet.append_calls == 0


@pytest.mark.parametrize("eu", [False, True])
def test_shared_four_provider_grant_one_durable_batch(repo, monkeypatch, tmp_path, eu):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, eu=eu, cap=8)
    grant = replace(grant, provider_boards=(*grant.provider_boards, ("recruitee", frozenset({REC_BOARD}))))
    report, calls = discover(repo, monkeypatch, tmp_path, brief, grant, eu=eu,
                             scenario="mixed_recruitee", max_health=32)
    expected = [REC_URL, REC_FORM_URL, TT_URL, TT_FORM_URL, PIN_URL, PIN_FORM_URL]
    if not eu:
        expected += [GEM_API, GEM_URL]
    assert calls == expected and report["employer_requests_sent"] == len(expected)
    assert report["recruitee_publication_prepared"] == 1
    assert report["teamtailor_publication_prepared"] == report["pinpoint_publication_prepared"] == 1
    assert report["gem_publication_prepared"] == (0 if eu else 1)
    independent = SQLiteRepository(repo.path, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == (3 if eu else 4)
    assert {p.source for p in batch.request.employer_publication_proofs} == (
        {"recruitee", "teamtailor", "pinpoint"} if eu else {"recruitee", "teamtailor", "pinpoint", "gem"}
    )
    rec = next(p for p in batch.request.employer_publication_proofs if p.source == "recruitee")
    assert rec.publication_at is None and not rec.post_response_observation
    assert sheet.append_calls == 0
    sheet.uncertain = True
    assert finalize_daily_batch(repository=independent, batch_id=batch.batch_id,
                                sheets_gateway=sheet).status == "failed"
    sheet.uncertain = False
    assert finalize_daily_batch(repository=independent, batch_id=batch.batch_id,
                                sheets_gateway=sheet).status == "delivered"
    assert sheet.append_calls == 1


def test_shared_cap_rec_tt_then_pin_gem_after_receipt(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, cap=4)
    grant = replace(grant, provider_boards=(*grant.provider_boards, ("recruitee", frozenset({REC_BOARD}))))
    report, calls = discover(repo, monkeypatch, tmp_path, brief, grant, scenario="mixed_recruitee", max_health=32)
    assert calls == [REC_URL, REC_FORM_URL, TT_URL, TT_FORM_URL]
    assert report["retry_required"] >= 2
    first = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert first.selected_count == 2
    held, calls = discover(repo, monkeypatch, tmp_path, brief, grant, scenario="mixed_recruitee", max_health=32, at=NOW+timedelta(minutes=1))
    assert not calls and held["retry_required"] >= 2
    assert finalize_daily_batch(repository=repo, batch_id=first.batch_id, sheets_gateway=sheet).status == "delivered"
    report, calls = discover(repo, monkeypatch, tmp_path, brief, grant, scenario="mixed_recruitee", max_health=32, at=NOW+timedelta(minutes=2))
    assert calls == [PIN_URL, PIN_FORM_URL, GEM_API, GEM_URL]
    assert report["gem_publication_prepared"] == report["pinpoint_publication_prepared"] == 1
    second = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert second.selected_count == 2 and second.batch_id != first.batch_id
    assert sheet.append_calls == 1
    from job_scout.storage import daily_batches, sqlite

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            current = NOW + timedelta(minutes=2)
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Later)
    monkeypatch.setattr(sqlite, "datetime", Later)
    assert finalize_daily_batch(repository=repo, batch_id=second.batch_id, sheets_gateway=sheet).status == "delivered"
    assert sheet.append_calls == 2


def test_standalone_managed_gem_profile_pause_blocks_append(repo, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.delivery_profiles import ClientDeliveryProfileStore

    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    report, calls = discover(repo, monkeypatch, tmp_path, brief, grant, scenario="gem_only")
    assert calls == [GEM_API, GEM_URL] and report["gem_publication_prepared"] == 1
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    profile = ClientDeliveryProfileStore(repo).get(brief.client_id, dest.destination_id)
    ClientDeliveryProfileStore(repo).upsert(
        client_id=brief.client_id, destination_id=dest.destination_id,
        sourcing_plan_id=profile.sourcing_plan_id, daily_quota=5, timezone="UTC",
        status="paused", delivery_mode="review",
    )
    assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet).status == "failed"
    assert sheet.append_calls == 0
