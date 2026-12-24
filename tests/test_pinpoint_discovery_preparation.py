"""Actual scoped discovery -> durable shared batch -> independent release, offline only."""

from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_job34_paired_delivery import Sheet, destination
from test_pinpoint_private_review import BOARD, DETAIL, POST, URL, page
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_workable_private_review import KEY

from job_scout import headcountlabs, pinpoint_private_review, source_discovery
from job_scout.deferred_review_store import DeferredReviewStore, PrivateReviewUnavailable
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.live_runner import LiveRunnerConfig
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.review_evidence import PinpointReviewEvidence, _stable_brief_fingerprint
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.teamtailor_discovery_preparation import PinpointPreparationGrant

REAL_CLIENT = httpx.Client
APPLY = URL + "/applications/new"
FORM = (
    f'<form method="post" action="{URL}/applications">'
    '<input name="application_form[application][first_name]" type="text">'
    '<input name="application_form[application][last_name]" type="text">'
    '<input name="application_form[application][email]" type="email">'
    '<button type="submit">Submit</button></form>'
)



def setup(repo, monkeypatch, tmp_path, *, eu=False):  # noqa: F811
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    brief = (_europe_rehearsal_brief(US_BRIEF, ["PL"]) if eu else
             US_BRIEF.model_copy(update={"client_id": "pinpoint-discovery-fixture"}))
    sheet = Sheet("pinpoint-eu" if eu else "pinpoint-us")
    dest = destination(repo, brief.client_id, sheet)
    plan = "fixture-pinpoint-managed"
    ClientDeliveryProfileStore(repo).upsert(
        client_id=brief.client_id, destination_id=dest.destination_id,
        sourcing_plan_id=plan, daily_quota=5, timezone="UTC", status="active", delivery_mode="review",
    )
    managed = OperatorClientStore(repo).upsert(
        client_id=brief.client_id, display_name="Fixture", destination_id=dest.destination_id,
        destination_name="Fixture", sourcing_plan_id=plan, brief=brief,
    )
    profile = delivery_profile_control_id(brief.client_id, dest.destination_id)
    cfg = LiveRunnerConfig(
        plan_path=tmp_path/"unused.json", database_path=Path(repo.path), csv_path=tmp_path/"unused.csv",
        reports_dir=tmp_path/"reports", spreadsheet_id=None, sheet_tab=None, quota=5,
        interval_seconds=3600, timezone="UTC", auto_release=False, allow_partial=False, run_once=True,
        destination_id=dest.destination_id, profile_managed=True, source_before_delivery=False,
    )
    grant = PinpointPreparationGrant(
        cfg, brief.client_id, profile, managed.brief_sha256, dest.config_sha256,
        frozenset({BOARD}), NOW+timedelta(minutes=30), 3,
    )
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    monkeypatch.setattr(pinpoint_private_review, "PINPOINT_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({BOARD}))
    monkeypatch.setattr(headcountlabs, "load_us_brief", lambda: None if eu else brief)
    return brief, sheet, dest, grant


def discover(repo, monkeypatch, tmp_path, brief, grant, *, scenario="success", eu=False, max_health=12, key=KEY, at=NOW):  # noqa: F811
    calls = []
    country = "PL" if eu else "US"
    detail = {**DETAIL, "hiringOrganization": {"name": "Fixture"}}
    detail["jobLocation"] = {"address": {"addressCountry": country}}
    if scenario == "stale":
        detail["datePosted"] = (NOW-timedelta(days=76)).isoformat()
    if scenario == "naive":
        detail["datePosted"] = (NOW-timedelta(hours=1)).replace(tzinfo=None).isoformat()
    detail["applicantLocationRequirements"] = {"@type": "Country", "name": "Poland" if eu else "United States"}
    record = _hcl_record("tt-scoped", URL, "pinpoint", country=country, source_posting_id=POST)
    record["postings"][0]["application_url"]["value"] = APPLY
    second_post = "d109d9d9-2981-48d3-bb05-021850c1ba5a"
    second_url = URL.replace(POST, second_post)
    second_apply = second_url + "/applications/new"
    second = _hcl_record("tt-second", second_url, "pinpoint", country=country, source_posting_id=second_post)
    second["postings"][0]["application_url"]["value"] = second_apply
    real_client = REAL_CLIENT
    runner = headcountlabs.HeadcountLabsDiscovery

    def respond(request):
        assert request.method == "GET"
        calls.append(str(request.url))
        if str(request.url) == URL:
            return page(detail, link=APPLY)
        if str(request.url) == second_url and scenario == "mixed_cap":
            distinct = {**detail, "identifier": {**detail["identifier"], "value": second_post},
                        "description": "<p>Develop database software. All team sessions are virtual.</p>"}
            return page(distinct, link=second_apply)
        if str(request.url) in {APPLY, second_apply}:
            if scenario == "closed_form":
                return httpx.Response(410)
            if scenario == "js_only":
                return httpx.Response(200, text="<script>hydrate()</script>")
            return httpx.Response(200, text=FORM.replace(URL, second_url) if str(request.url)==second_apply else FORM, headers={"content-type": "text/html"})
        assert request.url.host == "api.headcountlabs.com"
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 2 if scenario == "mixed_cap" else 1})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [record, second] if scenario == "mixed_cap" else [record], "next_cursor": None})

    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(respond), **kw,
    ))

    def make_runner(client, store, **kwargs):
        return runner(client, store, **kwargs, us_brief=None if eu else brief,
                      delay_seconds=0, clock=lambda: at)

    out = tmp_path/"source-report.json"
    from job_scout import live_runner
    from job_scout.orchestration import daily_batch as delivery

    def forbidden_gateway(*args, **kwargs):
        pytest.fail("source preparation must not instantiate a Sheet gateway")

    monkeypatch.setattr(live_runner, "GoogleSheetsGateway", forbidden_gateway)
    monkeypatch.setattr(delivery, "GoogleSheetsGateway", forbidden_gateway)
    result = source_discovery.run_once(
        database=Path(repo.path), base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=out, max_health_checks=max_health, enable_headcountlabs=True,
        now=at, headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        deferred_review_binding=(brief.client_id, grant.profile_id, key),
        pinpoint_publication_grant=grant if scenario != "default_off" else None,
    )
    assert URL not in out.read_text() and "fixture-key" not in out.read_text()
    return result, calls


@pytest.mark.parametrize("eu", [False, True])
@pytest.mark.parametrize("scenario", ["success", "lost_reply", "changed_brief", "paused", "expired", "hidden_form"])
def test_actual_cross_invocation_managed_pinpoint_preparation(repo, monkeypatch, tmp_path, eu, scenario):  # noqa: F811
    brief, sheet, dest, grant = setup(repo, monkeypatch, tmp_path, eu=eu)
    result, calls = discover(repo, monkeypatch, tmp_path, brief, grant, eu=eu)
    assert [url for url in calls if "pinpointhq.com" in url] == [URL, APPLY]
    assert result["headcountlabs"]["employer_requests_sent"] == 2
    assert result["headcountlabs"]["pinpoint_publication_prepared"] == 1
    assert sheet.append_calls == 0
    # New independent repository instance. No captured object, key, or callback
    # is passed into finalization, only the existing durable prepared batch.
    independent = SQLiteRepository(repo.path, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == 1
    assert batch.request.employer_publication_proofs[0].observed_form_url == APPLY
    assert batch.request.brief_revision_id.startswith("operator-r")
    if scenario == "changed_brief":
        changed = brief.model_copy(update={"target_roles": ["Payroll Supervisor"]})
        OperatorClientStore(independent).upsert(
            client_id=brief.client_id, display_name="Fixture", destination_id=dest.destination_id,
            destination_name="Fixture", sourcing_plan_id="fixture-pinpoint-managed", brief=changed,
        )
    if scenario == "paused":
        ClientDeliveryProfileStore(independent).upsert(
            client_id=brief.client_id, destination_id=dest.destination_id,
            sourcing_plan_id="fixture-pinpoint-managed", daily_quota=5, timezone="UTC",
            status="paused", delivery_mode="review",
        )
    if scenario == "expired":
        from job_scout.storage import daily_batches

        class Future(datetime):
            @classmethod
            def now(cls, tz=None):
                return (NOW+timedelta(hours=6)).astimezone(tz) if tz else (NOW+timedelta(hours=6)).replace(tzinfo=None)

        monkeypatch.setattr(daily_batches, "datetime", Future)
    if scenario == "hidden_form":
        with independent.connect() as c:
            c.execute("UPDATE jobs SET lifecycle='closed' WHERE id=?", (batch.items[0].representative_job_id,))
    if scenario == "lost_reply":
        sheet.uncertain = True
    final = finalize_daily_batch(repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet)
    if scenario in {"changed_brief", "paused", "expired", "hidden_form"}:
        assert final.status == "failed" and sheet.append_calls == 0
    else:
        assert sheet.append_calls == 1
        if scenario == "lost_reply":
            assert final.status == "failed"
            # An already committed response can reconcile even after a pause.
            ClientDeliveryProfileStore(independent).upsert(
                client_id=brief.client_id, destination_id=dest.destination_id,
                sourcing_plan_id="fixture-pinpoint-managed", daily_quota=5, timezone="UTC",
                status="paused", delivery_mode="review",
            )
        retry = finalize_daily_batch(repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet)
        assert retry.status == "delivered" and sheet.append_calls == 1


@pytest.mark.parametrize("scenario", ["default_off", "closed_form", "js_only", "budget", "wrong_key", "stale", "naive"])
def test_scoped_source_does_not_promote_uncertain_or_unapproved_evidence(repo, monkeypatch, tmp_path, scenario):  # noqa: F811
    brief, sheet, dest, grant = setup(repo, monkeypatch, tmp_path)
    if scenario == "wrong_key":
        store = DeferredReviewStore(repo, profile_id=grant.profile_id, key=KEY)
        evidence = PinpointReviewEvidence(
            board=BOARD, provider_posting_id=POST, canonical_url=URL, title="Senior Software Engineer",
            employer="Fixture", client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
            region="us", countries_matching_scope=("US",), observed_at=NOW,
            advertised_at=NOW-timedelta(hours=1), expires_at=NOW+timedelta(hours=5),
        )
        assert store.stash(brief=brief, items=(evidence,), withdrawn=(), observed_at=NOW) == 1
        with pytest.raises(PrivateReviewUnavailable):
            discover(repo, monkeypatch, tmp_path, brief, grant, key=b"y"*32)
        return
    result, calls = discover(
        repo, monkeypatch, tmp_path, brief, grant, scenario=scenario,
        max_health=4 if scenario == "budget" else 12,
    )
    expected = [] if scenario == "budget" else [URL] if scenario in {"default_off", "stale", "naive"} else [URL, APPLY]
    assert [url for url in calls if "pinpointhq.com" in url] == expected
    assert sheet.append_calls == 0 and DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri) is None
    assert result["headcountlabs"].get("pinpoint_publication_prepared", 0) == 0


def test_pending_shared_batch_pins_lead_without_rechecking_employer(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = setup(repo, monkeypatch, tmp_path)
    _, _ = discover(repo, monkeypatch, tmp_path, brief, grant)
    before = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert before.selected_count == 1
    result, calls = discover(repo, monkeypatch, tmp_path, brief, grant)
    assert not [url for url in calls if "pinpointhq.com" in url]
    assert result["headcountlabs"]["retry_required"] >= 1
    assert result["headcountlabs"]["regions"]["us"]["stopped_reason"] == "employer_verification_pending"
    after = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert before.batch_id == after.batch_id and before.generation_id == after.generation_id
    assert sheet.append_calls == 0
    with repo.connect() as c:
        assert any("page_progress" in row["crawl_id"] for row in c.execute(
            "SELECT crawl_id FROM source_discovery_cursors"
        ))


def test_cap_held_second_exact_ad_resumes_after_first_receipt(repo, monkeypatch, tmp_path):  # noqa: F811
    brief, sheet, dest, grant = setup(repo, monkeypatch, tmp_path)
    result, calls = discover(repo, monkeypatch, tmp_path, brief, grant, scenario="mixed_cap")
    assert [url for url in calls if "pinpointhq.com" in url] == [URL, APPLY]
    assert result["headcountlabs"]["employer_requests_sent"] == 2
    assert result["headcountlabs"]["retry_required"] >= 1
    first = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert first.selected_count == 1
    # Complete the first batch via independent invocation; the second lead is
    # still pending rather than terminally consumed by the capped page.
    independent = SQLiteRepository(repo.path, initialized_only=True)
    assert finalize_daily_batch(repository=independent, batch_id=first.batch_id, sheets_gateway=sheet).status == "delivered"
    result, calls = discover(
        repo, monkeypatch, tmp_path, brief, grant, scenario="mixed_cap", at=NOW+timedelta(minutes=1),
    )
    second = URL.replace(POST, "d109d9d9-2981-48d3-bb05-021850c1ba5a")
    assert [url for url in calls if "pinpointhq.com" in url] == [second, second+"/applications/new"]
    assert result["headcountlabs"]["pinpoint_publication_prepared"] == 1
    followup = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert followup.batch_id != first.batch_id and followup.selected_count == 1
    assert sheet.append_calls == 1


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub-CI PostgreSQL",
)
@pytest.mark.parametrize("scenario", ["lost_reply", "paused"])
def test_native_managed_pinpoint_proof_receipt_scope(migration_database, monkeypatch, tmp_path, scenario):  # noqa: F811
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
    brief, sheet, dest, grant = setup(native, monkeypatch, tmp_path)
    result, calls = discover(native, monkeypatch, tmp_path, brief, grant)
    assert [url for url in calls if "pinpointhq.com" in url] == [URL, APPLY]
    assert result["headcountlabs"]["pinpoint_publication_prepared"] == 1
    independent = PostgresRepository(migration_database, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)

    def pause():
        ClientDeliveryProfileStore(independent).upsert(
            client_id=brief.client_id, destination_id=dest.destination_id,
            sourcing_plan_id="fixture-pinpoint-managed", daily_quota=5, timezone="UTC",
            status="paused", delivery_mode="review",
        )

    if scenario == "paused":
        pause()
        assert finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet,
        ).status == "failed"
        assert sheet.append_calls == 0
    else:
        sheet.uncertain = True
        assert finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet,
        ).status == "failed"
        pause()
        assert finalize_daily_batch(
            repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet,
        ).status == "delivered"
        assert sheet.append_calls == 1


@pytest.mark.parametrize("contradiction", ["same_id_edit", "changed_date", "copy", "already_delivered"])
def test_pinpoint_known_history_uses_exact_shared_runtime(repo, monkeypatch, tmp_path, contradiction):  # noqa: F811
    from job_scout.domain.models import Job
    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.pinpoint_publication import (
        stage_pinpoint_publication,
        verify_pinpoint_publication,
    )

    brief, sheet, dest, grant = setup(repo, monkeypatch, tmp_path)
    lead = extract_headcountlabs_lead(
        _hcl_record("pin-history", URL, "pinpoint", source_posting_id=POST, country="US"),
        region="us", allowed_countries={"US"}, brief=brief,
    )
    details = {**DETAIL, "hiringOrganization": {"name": "Fixture"}}
    calls = []

    def handler(req):
        calls.append(str(req.url))
        assert req.method == "GET"
        return page(details, link=APPLY) if str(req.url) == URL else httpx.Response(
            200, text=FORM, headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status, count, job, proof = verify_pinpoint_publication(
            lead, brief, now=NOW, client=client, repository=repo,
            authorized_boards=frozenset({BOARD}), remaining_requests=2,
        )
        assert status == "employer_publication_verified" and count == 2
        assert stage_pinpoint_publication(repo, job, brief, proof, now=NOW)
        if contradiction == "same_id_edit":
            details["description"] += "<p>New edit.</p>"
        elif contradiction == "changed_date":
            details["datePosted"] = (NOW-timedelta(minutes=30)).isoformat()
        elif contradiction == "copy":
            other = "b109d9d9-2981-48d3-bb05-021850c1ba5a"
            alias = URL.replace(POST, other)
            copy = Job.model_validate({
                **job.model_dump(mode="json"), "id": "other-variant", "source_job_id": other,
                "canonical_url": alias, "job_url": alias, "apply_url": alias+"/applications/new",
                "raw_metadata": {**job.raw_metadata, "provider_posting_id": other},
            })
            repo.upsert_job(copy)
        else:
            # Existing managed source path creates the only verified receipt.
            discover(repo, monkeypatch, tmp_path, brief, grant)
            batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
            assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet).status == "delivered"
        calls.clear()
        status, count, job, proof = verify_pinpoint_publication(
            lead, brief, now=NOW, client=client, repository=repo,
            authorized_boards=frozenset({BOARD}), remaining_requests=2,
        )
        assert status == "known_edit_or_contradiction" and count == 1
        assert calls == [URL] and job is None and proof is None


@pytest.mark.parametrize("action,method", [
    ("/en/postings/b109d9d9-2981-48d3-bb05-021850c1ba5a/applications", "post"),
    ("https://foreign.pinpointhq.com/en/postings/"+POST+"/applications", "post"),
    (URL+"/applications?x=1", "post"), (URL+"/applications", "get"),
])
def test_pinpoint_actual_provider_form_requires_exact_same_variant_action(repo, monkeypatch, tmp_path, action, method):  # noqa: F811
    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.pinpoint_publication import verify_pinpoint_publication

    brief, _, _, _ = setup(repo, monkeypatch, tmp_path)
    lead = extract_headcountlabs_lead(
        _hcl_record("pin-form", URL, "pinpoint", source_posting_id=POST, country="US"),
        region="us", allowed_countries={"US"}, brief=brief,
    )
    details = {**DETAIL, "hiringOrganization": {"name": "Fixture"}}
    form = FORM.replace(f'{URL}/applications"', f'{action}"').replace('method="post"', f'method="{method}"')

    def handler(req):
        assert req.method == "GET"
        return page(details, link=APPLY) if str(req.url) == URL else httpx.Response(
            200, text=form, headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status, count, job, proof = verify_pinpoint_publication(
            lead, brief, now=NOW, client=client, repository=repo,
            authorized_boards=frozenset({BOARD}), remaining_requests=2,
        )
    assert status == "form_controls_unproven" and count == 2 and job is None and proof is None


def test_pinpoint_deadline_can_expire_before_independent_append(repo, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.storage import daily_batches

    brief, sheet, dest, grant = setup(repo, monkeypatch, tmp_path)
    monkeypatch.setitem(DETAIL, "validThrough", (NOW+timedelta(hours=1)).isoformat())
    result, _ = discover(repo, monkeypatch, tmp_path, brief, grant)
    assert result["headcountlabs"]["pinpoint_publication_prepared"] == 1
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)

    class AfterDeadline(datetime):
        @classmethod
        def now(cls, tz=None):
            return (NOW+timedelta(hours=1)).astimezone(tz) if tz else (NOW+timedelta(hours=1)).replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", AfterDeadline)
    assert finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=sheet).status == "failed"
    assert sheet.append_calls == 0


def test_pinpoint_history_only_locale_free_canonical_alias():
    from job_scout.history import source_identity
    from job_scout.pinpoint_identity import exact_pinpoint_coordinates

    canonical = URL.replace("/en/postings/", "/postings/")
    assert exact_pinpoint_coordinates(canonical) is None
    assert source_identity(canonical) == source_identity(URL) == source_identity(APPLY)
    assert source_identity(canonical + "?x=1") == (None, None, None)
    assert source_identity(canonical + "/applications/new") == (None, None, None)
    assert source_identity(canonical.replace("https://", "https://wrong@")) == (None, None, None)


@pytest.mark.parametrize("extra", ["canonical", "hidden", "competing", "contradictory_canonical", "modified_conflict"])
def test_pinpoint_publication_observer_requires_unambiguous_visible_advert(repo, monkeypatch, tmp_path, extra):  # noqa: F811
    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.pinpoint_publication import verify_pinpoint_publication

    brief, _, _, _ = setup(repo, monkeypatch, tmp_path)
    lead = extract_headcountlabs_lead(
        _hcl_record("pin-page", URL, "pinpoint", source_posting_id=POST, country="US"),
        region="us", allowed_countries={"US"}, brief=brief,
    )
    detail = {**DETAIL, "hiringOrganization": {"name": "Fixture"}}
    canonical = URL.replace("/en/postings/", "/postings/")
    raw = page(detail, link=APPLY).text
    if extra == "canonical":
        raw += f'<link rel="canonical" href="{canonical}">'
    elif extra == "hidden":
        raw = raw.replace('<a href=', '<a hidden href=')
    elif extra == "competing":
        raw += f'<a href="{APPLY.replace(POST, "b109d9d9-2981-48d3-bb05-021850c1ba5a")}">Apply elsewhere</a>'
    elif extra == "contradictory_canonical":
        raw += f'<link rel="canonical" href="{canonical.replace(BOARD, "foreign")}">'
    else:
        raw += f'<meta property="article:modified_time" content="{NOW.isoformat()}">'

    def handler(req):
        assert req.method == "GET"
        return httpx.Response(200, text=raw if str(req.url) == URL else FORM,
                              headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status, count, job, proof = verify_pinpoint_publication(
            lead, brief, now=NOW, client=client, repository=repo,
            authorized_boards=frozenset({BOARD}), remaining_requests=2,
        )
    if extra == "canonical":
        assert status == "employer_publication_verified" and count == 2 and proof.matches(job)
    else:
        assert status == "exact_form_route_unproven" and count == 1 and job is None and proof is None
