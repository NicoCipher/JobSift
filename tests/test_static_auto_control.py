"""Disposable checks for the original registered automatic client's release guard."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
import test_client_sheet_destinations as sheet_fixture

from job_scout import manual_yield, strict_release_guard
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.daily_batch import RetryableDestinationConflict
from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.strict_generation_scope import Binding


@pytest.fixture
def scoped(tmp_path, monkeypatch):
    repo = SQLiteRepository(tmp_path / "disposable.sqlite")
    DailyBatchStore(repo)
    monkeypatch.setattr(sheet_fixture, "CLIENT", "nicocipher")
    gateway = sheet_fixture.FakeClientSheet()
    destination = sheet_fixture.register(repo, gateway, mapping={
        "Job Title": "Role", "Company Name": "Company", "Job Link": "URL",
        "Job Description": "Notes", "Status": "Stage", "Batch ID": "Batch",
    })
    store = ClientDeliveryProfileStore(repo)
    store.upsert(
        client_id=destination.client_id, destination_id=destination.destination_id,
        sourcing_plan_id="sample-plan", daily_quota=1, status="active",
        delivery_mode="auto", timezone="Africa/Lagos",
    )
    profile = store.get(destination.client_id, destination.destination_id)
    binding = Binding(profile.client_id, profile.destination_id, profile.sourcing_plan_id,
                      "file", "test-revision", "a" * 64)
    monkeypatch.setattr(strict_release_guard, "active_binding", lambda: binding)
    monkeypatch.setattr(manual_yield, "_US_TAB", sha256(b"sheet123:321").hexdigest())
    request = SimpleNamespace(
        client_id=profile.client_id, destination_id=profile.destination_id,
        destination=destination.logical_uri, destination_config_sha256=destination.config_sha256,
        evaluation_id="evaluation", requested_quota=1, include_needs_review=False,
        uses_bound_publication_proof=True, managed_proof_delivery_mode=None,
        static_auto_prepared="static-auto-v1",
    )
    result = SimpleNamespace(request=request, batch_id="batch", generation_id="generation", selected_count=1)
    now = datetime.now(UTC)
    control = strict_release_guard.StaticAutoReleaseControl(
        result.batch_id, result.generation_id, request.evaluation_id,
        recurring_profile_control_sha256(profile, destination.config_sha256),
        destination.config_sha256, now - timedelta(seconds=1), now + timedelta(minutes=2),
    )
    return repo, store, profile, result, control, now


def test_exact_existing_auto_config_passes(scoped):
    repo, _, _, result, control, now = scoped
    with repo.connect() as conn:
        strict_release_guard.check_static_auto_control(conn, result, control, now=now)


@pytest.mark.parametrize("change", ["expired", "wrong_batch", "wrong_generation",
                                   "wrong_evaluation", "wrong_config", "wrong_profile",
                                   "review", "no_proof", "multiple", "managed"])
def test_changed_request_or_commitment_holds(scoped, change):
    repo, _, _, result, control, now = scoped
    if change == "expired":
        now = control.expires_at
    elif change == "wrong_batch":
        control = replace(control, batch_id="another")
    elif change == "wrong_generation":
        control = replace(control, generation_id="another")
    elif change == "wrong_evaluation":
        control = replace(control, evaluation_id="another")
    elif change == "wrong_config":
        control = replace(control, destination_config_sha256="b" * 64)
    elif change == "wrong_profile":
        control = replace(control, profile_control_sha256="b" * 64)
    elif change == "review":
        result.request.include_needs_review = True
    elif change == "no_proof":
        result.request.uses_bound_publication_proof = False
    elif change == "multiple":
        result.selected_count = 2
    elif change == "managed":
        result.request.managed_proof_delivery_mode = "auto"
    with repo.connect() as conn, pytest.raises(RetryableDestinationConflict):
        strict_release_guard.check_static_auto_control(conn, result, control, now=now)


@pytest.mark.parametrize("field, value", [("status", "paused"), ("delivery_mode", "review"),
                                         ("sourcing_plan_id", "another-plan")])
def test_changed_registered_profile_holds(scoped, field, value):
    repo, _, profile, result, control, now = scoped
    # Only synthetic database; exercise exact committed control reread.
    assert field in {"status", "delivery_mode", "sourcing_plan_id"}
    with repo.connect() as conn:
        conn.execute(f"UPDATE client_delivery_profiles SET {field}=? WHERE client_id=? AND destination_id=?",
                     (value, profile.client_id, profile.destination_id))
        with pytest.raises(RetryableDestinationConflict):
            strict_release_guard.check_static_auto_control(conn, result, control, now=now)


@pytest.mark.parametrize("form_proof", [False, True, "gem"])
def test_existing_writer_requires_application_proof(scoped, monkeypatch, tmp_path, form_proof):
    import json

    import httpx
    from test_ashby_board_review import _row
    from test_daily_batch import posting
    from test_gem_private_review import API, PAYLOAD, URL
    from test_gem_publication_proof import FORM, lead
    from test_headcountlabs_verify import US_BRIEF
    from test_original_publication_batch import proof
    from test_strict_generation_scope_probe import brief

    from job_scout.collectors.ashby import AshbyCollector, _AshbyJob
    from job_scout.delivery_destinations import ClientSheetDestinationStore
    from job_scout.domain.daily_batch import DailyBatchRequest
    from job_scout.domain.models import JobMatch, SourceTarget
    from job_scout.gem_publication import stage_gem_publication, verify_gem_publication
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.operator_clients import OperatorClientStore
    from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
    from job_scout.posting_freshness import AshbyPublicationProof
    from job_scout.sourcing_plan import RecentInventorySnapshot
    from job_scout.strict_generation_scope import FileSnapshot

    repo, _, profile, _, control, now = scoped
    OperatorClientStore(repo)
    destination = ClientSheetDestinationStore(repo).get(profile.client_id, profile.destination_id)
    gateway = sheet_fixture.FakeClientSheet()
    scoped_brief = (US_BRIEF if form_proof == "gem" else brief()).model_copy(
        update={"client_id": profile.client_id, "work_mode": brief().work_mode})
    raw = scoped_brief.model_dump_json().encode()
    path = "sample-revision.json"
    files = FileSnapshot(json.dumps({
        "plan_id": profile.sourcing_plan_id, "search_brief": path,
        "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "greenhouse", "company": "Sample", "board": "sample"}],
    }).encode(), path, raw)
    digest = sha256(raw).hexdigest()
    binding = Binding(profile.client_id, profile.destination_id, profile.sourcing_plan_id,
                      "file", "sample-revision", digest)
    monkeypatch.setattr(strict_release_guard, "active_binding", lambda: binding)
    monkeypatch.setattr(strict_release_guard, "binding_files", lambda *args: files)

    if form_proof == "gem":
        payload = dict(PAYLOAD, first_published_at=(now - timedelta(hours=1)).isoformat(),
                       created_at=(now - timedelta(hours=2)).isoformat(), updated_at=now.isoformat())
        calls = []
        def handler(request):
            calls.append(str(request.url))
            assert request.method == "GET"
            if str(request.url) == API:
                return httpx.Response(200, json=payload)
            assert str(request.url) == URL
            return httpx.Response(200, text=FORM, headers={"content-type": "text/html"})
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            status, count, candidate, bound_proof = verify_gem_publication(
                lead(), scoped_brief, now=now, client=client, repository=repo,
                authorized_boards=frozenset({"gem-fixture"}), remaining_requests=2,
            )
        assert status == "employer_publication_verified" and count == len(calls) == 2
        assert bound_proof.matches(candidate)
        assert stage_gem_publication(repo, candidate, scoped_brief, bound_proof, now=now)
        proof_fields = {"employer_publication_proofs": (bound_proof,)}
    elif form_proof:
        row = _row(1, publishedAt=(now - timedelta(hours=1)).isoformat())
        candidate = AshbyCollector()._normalize(_AshbyJob.model_validate(row),
                                                SourceTarget(board_id="acme", company="Sample"), None)
        candidate = candidate.model_copy(update={"discovered_at": now, "last_seen_at": now})
        bound_proof = AshbyPublicationProof(
            job_id=candidate.id, board=candidate.source_board_id, provider_posting_id=candidate.source_job_id,
            canonical_url=str(candidate.canonical_url), content_fingerprint=candidate.content_fingerprint,
            published_at=candidate.posted_at, verified_at=now,
            application_url=str(candidate.apply_url), observed_form_url=str(candidate.apply_url),
            form_sha256="a" * 64,
        )
        proof_fields = {"ashby_publication_proofs": (bound_proof,)}
    else:
        candidate = posting(1, posted_at=now, discovered_at=now, last_seen_at=now,
                            job_url="https://job-boards.greenhouse.io/acme/jobs/1",
                            canonical_url="https://job-boards.greenhouse.io/acme/jobs/1")
        proof_fields = {"original_publication_proofs": (proof(candidate, now, now),)}

    if form_proof != "gem":
        repo.upsert_job(candidate)
    repo.save_scoped_match(JobMatch(job_id=candidate.id, client_id=profile.client_id,
                                  decision="strong_match", evaluated_at=now, matcher_version="fixture"), digest)
    ids = (candidate.id,)
    req = DailyBatchRequest(
        client_id=profile.client_id, destination=destination.logical_uri,
        destination_id=destination.destination_id, destination_config_sha256=destination.config_sha256,
        idempotency_key="trial", requested_quota=1, evidence_scope_id=digest, evaluation_id="eval",
        candidate_job_ids=ids, evidence_sha256=DailyBatchStore(repo).evidence_digest(
            profile.client_id, ids, match_scope_id=digest),
        match_scope_id=digest, brief_revision_id=binding.revision, brief_sha256=digest,
        freshness_evaluated_at=now, max_posting_age_hours=72,
        static_auto_prepared="static-auto-v1" if form_proof else None,
        **proof_fields,
    )
    if form_proof == "gem":
        plan_path = tmp_path / "plan.json"
        plan_path.write_bytes(files.plan_json)
        (tmp_path / path).write_bytes(files.brief_json)
        config = LiveRunnerConfig(
            plan_path=plan_path, database_path=tmp_path / "disposable.sqlite",
            csv_path=tmp_path / "not-published.csv", reports_dir=tmp_path / "reports",
            spreadsheet_id=None, sheet_tab=None, quota=1, interval_seconds=3600,
            timezone=profile.timezone, auto_release=False, allow_partial=False, run_once=True,
            destination_id=profile.destination_id, profile_managed=True, max_profile_batch_size=1,
            source_before_delivery=False, prepare_for_auto_profile=True,
            include_delivered_selected_jobs=False,
        )
        wrong_plan = tmp_path / "other-plan.json"
        wrong_plan.write_text(json.dumps(dict(json.loads(files.plan_json), plan_id="other-plan")))
        held = run_once(
            replace(config, plan_path=wrong_plan), repository=repo,
            recent_inventory_snapshot=RecentInventorySnapshot(evaluated_at=now, retention_hours=72,
                                                               jobs=(candidate,)),
            employer_publication_proofs=(bound_proof,),
        )
        assert held["action"] == "strict_pending_scope_hold"
        with repo.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM daily_batches").fetchone()[0] == 0
        result = run_once(
            config,
            repository=repo,
            recent_inventory_snapshot=RecentInventorySnapshot(evaluated_at=now, retention_hours=72,
                                                               jobs=(candidate,)),
            employer_publication_proofs=(bound_proof,),
        )
        assert result["action"] == "prepared", result
        batch = DailyBatchStore(repo).get(result["batch_id"])
        assert batch.request.managed_proof_delivery_mode is None
        assert batch.request.static_auto_prepared == "static-auto-v1"
        assert not batch.request.include_needs_review
        assert gateway.append_calls == 0
    else:
        batch = prepare_daily_batch(repository=repo, request=req)
    assert batch.selected_count == 1, batch.counts
    control = replace(control, batch_id=batch.batch_id, generation_id=batch.generation_id,
                      evaluation_id=batch.request.evaluation_id)
    if not form_proof:
        with pytest.raises(RetryableDestinationConflict, match="static automatic"):
            finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
                                 expected_generation_id=batch.generation_id, static_auto_control=control)
        assert gateway.append_calls == 0
    else:
        # Old ordinary profile recovery is not a protected static append.
        with pytest.raises(RetryableDestinationConflict, match="static automatic prepared commitment"):
            finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
                                 expected_generation_id=batch.generation_id)
        assert gateway.append_calls == 0
        delivered = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
                                         expected_generation_id=batch.generation_id, static_auto_control=control)
        assert delivered.status == "delivered", delivered.error
        assert gateway.append_calls == 1 and gateway.values[1][3] == candidate.description_text
        again = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
                                     expected_generation_id=batch.generation_id, static_auto_control=control)
        assert again.status == "delivered" and gateway.append_calls == 1


def test_existing_native_source_preparation_uses_static_file_profile(scoped, monkeypatch, tmp_path):
    import json

    import httpx
    from test_gem_private_review import API, PAYLOAD, URL
    from test_gem_publication_proof import FORM, lead
    from test_headcountlabs_verify import US_BRIEF
    from test_strict_generation_scope_probe import brief

    from job_scout import gem_private_review
    from job_scout.deferred_review_store import DeferredReviewStore
    from job_scout.delivery_destinations import ClientSheetDestinationStore
    from job_scout.delivery_profiles import delivery_profile_control_id
    from job_scout.live_runner import LiveRunnerConfig
    from job_scout.operator_clients import OperatorClientStore
    from job_scout.orchestration.daily_batch import finalize_daily_batch
    from job_scout.storage.source_discovery import SourceDiscoveryStore
    from job_scout.strict_generation_scope import FileSnapshot
    from job_scout.teamtailor_discovery_preparation import (
        PublicationPreparationGrant,
        TeamtailorDiscoveryPreparation,
    )

    repo, _, profile, _, control, now = scoped
    OperatorClientStore(repo)
    SourceDiscoveryStore(repo)
    destination = ClientSheetDestinationStore(repo).get(profile.client_id, profile.destination_id)
    actual_brief = US_BRIEF.model_copy(update={"client_id": profile.client_id, "work_mode": brief().work_mode})
    raw = actual_brief.model_dump_json().encode()
    path = "sample-revision.json"
    files = FileSnapshot(json.dumps({
        "plan_id": profile.sourcing_plan_id, "search_brief": path,
        "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "greenhouse", "company": "Sample", "board": "sample"}],
    }).encode(), path, raw)
    plan_path = tmp_path / "plan.json"
    plan_path.write_bytes(files.plan_json)
    (tmp_path / path).write_bytes(raw)
    digest = sha256(raw).hexdigest()
    binding = Binding(profile.client_id, profile.destination_id, profile.sourcing_plan_id,
                      "file", "sample-revision", digest)
    monkeypatch.setattr(strict_release_guard, "active_binding", lambda: binding)
    monkeypatch.setattr(strict_release_guard, "binding_files", lambda *args: files)
    monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"}))
    profile_id = delivery_profile_control_id(profile.client_id, profile.destination_id)
    with monkeypatch.context() as patcher:
        wrong = replace(binding, client_id="other-fixture-client")
        patcher.setattr(strict_release_guard, "active_binding", lambda: wrong)
        with pytest.raises(ValueError, match="static Review scope"):
            DeferredReviewStore(
                repo, profile_id=delivery_profile_control_id(wrong.client_id, wrong.destination_id),
                key=b"q"*32, static_binding=wrong,
            )
    private = DeferredReviewStore(repo, profile_id=profile_id, key=b"q"*32, static_binding=binding)
    config = LiveRunnerConfig(
        plan_path=plan_path, database_path=tmp_path / "disposable.sqlite",
        csv_path=tmp_path / "not-published.csv", reports_dir=tmp_path / "reports",
        spreadsheet_id=None, sheet_tab=None, quota=1, interval_seconds=3600,
        timezone=profile.timezone, auto_release=False, allow_partial=False, run_once=True,
        destination_id=profile.destination_id, profile_managed=True, max_profile_batch_size=1,
        source_before_delivery=False, prepare_for_auto_profile=True, include_delivered_selected_jobs=False,
    )
    grant = PublicationPreparationGrant(
        config, profile.client_id, profile_id, digest, destination.config_sha256,
        (("gem", frozenset({"gem-fixture"})),), now + timedelta(minutes=5), 2,
    )
    prep = TeamtailorDiscoveryPreparation(repo, grant, private,
                                         database=config.database_path, clock=lambda: now,
                                         expected_static_profile_sha256=control.profile_control_sha256)
    assert prep.active(actual_brief)
    payload = dict(PAYLOAD, first_published_at=(now - timedelta(hours=1)).isoformat(),
                   created_at=(now - timedelta(hours=2)).isoformat(), updated_at=now.isoformat())
    calls = []

    def handler(request):
        calls.append(str(request.url))
        assert request.method == "GET"
        if str(request.url) == API:
            return httpx.Response(200, json=payload)
        assert str(request.url) == URL
        return httpx.Response(200, text=FORM, headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with monkeypatch.context() as patcher:
            patcher.setattr(manual_yield, "_US_TAB", "a" * 64)
            blocked, _, count, _ = prep.verify(lead(), actual_brief, now=now, client=client,
                                                remaining_requests=2, lead_key="fixture")
            assert blocked == "deferred_request_budget" and count == 0 and not calls
            with repo.connect() as connection:
                assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        with repo.connect() as connection:
            connection.execute("UPDATE client_delivery_profiles SET daily_quota=2 WHERE client_id=? AND destination_id=?",
                               (profile.client_id, profile.destination_id))
        blocked, _, count, _ = prep.verify(lead(), actual_brief, now=now, client=client,
                                            remaining_requests=2, lead_key="fixture")
        assert blocked == "deferred_request_budget" and count == 0 and not calls
        with repo.connect() as connection:
            connection.execute("UPDATE client_delivery_profiles SET daily_quota=1 WHERE client_id=? AND destination_id=?",
                               (profile.client_id, profile.destination_id))
        status, _, count, _ = prep.verify(lead(), actual_brief, now=now, client=client,
                                           remaining_requests=2, lead_key="fixture")
    assert status == "employer_publication_verified" and count == len(calls) == 2
    keys, selected = prep.prepare_page(actual_brief)
    assert keys == {"fixture"} and selected == 1
    batch = prep.prepared_batch
    assert batch.request.static_auto_prepared == "static-auto-v1"
    assert not batch.request.include_needs_review
    gateway = sheet_fixture.FakeClientSheet()
    control = replace(control, batch_id=batch.batch_id, generation_id=batch.generation_id,
                      evaluation_id=batch.request.evaluation_id)
    result = finalize_daily_batch(repository=repo, batch_id=batch.batch_id, sheets_gateway=gateway,
                                  expected_generation_id=batch.generation_id, static_auto_control=control)
    assert result.status == "delivered" and gateway.append_calls == 1
    assert gateway.values[1][3].strip()


def test_uncertain_candidates_are_visible_without_changing_verified_sheet(tmp_path, monkeypatch):
    import json

    import test_review_preview_receipt as fixture
    from test_strict_generation_scope_probe import brief

    from job_scout.deferred_review_store import DeferredReviewStore
    from job_scout.delivery_destinations import ClientSheetDestinationStore
    from job_scout.delivery_profiles import delivery_profile_control_id
    from job_scout.operator_clients import OperatorClientStore
    from job_scout.review_evidence import ReviewEvidence, _stable_brief_fingerprint
    from job_scout.review_preview import ReviewPreviewAuthorization
    from job_scout.review_preview_runner import run_review_preview
    from job_scout.storage.source_discovery import SourceDiscoveryStore
    from job_scout.strict_generation_scope import FileSnapshot

    repo = SQLiteRepository(tmp_path / "preview.sqlite")
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    OperatorClientStore(repo)
    book = fixture.Workbook()
    book.rows["US Jobs"][0].append("Description")
    destinations = ClientSheetDestinationStore(repo)
    parent = destinations.register_google_sheet(
        client_id="nicocipher", destination_id="primary-jobs", display_name="Fixture",
        spreadsheet="isolated-book", tab_name="US Jobs", column_mapping=fixture.MAPPING | {
            "Job Description": "Description",
        }, gateway=book,
    )
    preview = destinations.register_google_sheet(
        client_id=parent.client_id, destination_id="fixture-review", display_name="Fixture",
        spreadsheet="isolated-book", tab_name="US Needs Review", column_mapping=fixture.PREVIEW_MAPPING,
        gateway=book, purpose="needs_review", preview_of_destination_id=parent.destination_id,
    )
    ClientDeliveryProfileStore(repo).upsert(
        client_id=parent.client_id, destination_id=parent.destination_id, sourcing_plan_id="sample-plan",
        daily_quota=5, timezone="UTC", status="active", delivery_mode="auto",
    )
    scoped_brief = brief().model_copy(update={"client_id": parent.client_id})
    raw = scoped_brief.model_dump_json().encode()
    path = "sample-revision.json"
    files = FileSnapshot(json.dumps({
        "plan_id": "sample-plan", "search_brief": path, "database": "unused.db", "csv": "unused.csv",
        "targets": [{"source": "greenhouse", "company": "Sample", "board": "sample"}],
    }).encode(), path, raw)
    binding = Binding(parent.client_id, parent.destination_id, "sample-plan",
                      "file", "sample-revision", sha256(raw).hexdigest())
    monkeypatch.setattr(strict_release_guard, "active_binding", lambda: binding)
    monkeypatch.setattr(strict_release_guard, "binding_files", lambda *args: files)
    monkeypatch.setattr(manual_yield, "_US_TAB", sha256(f"{parent.spreadsheet_id}:{parent.sheet_id}".encode()).hexdigest())
    private = DeferredReviewStore(repo, profile_id=delivery_profile_control_id(parent.client_id, parent.destination_id),
                                  key=b"q"*32, static_binding=binding)
    now = datetime.now(UTC)
    evidence = ReviewEvidence(
        board="acme", provider_posting_id=fixture.POST, canonical_url=fixture.URL,
        title="Backend Engineer", employer="Acme", client_id=parent.client_id, region="us",
        brief_sha256=_stable_brief_fingerprint(scoped_brief), countries_matching_scope=("US",),
        observed_at=now, advertised_at=now-timedelta(hours=1), expires_at=now+timedelta(hours=2),
    )
    assert private.stash(brief=scoped_brief, items=[evidence], withdrawn=[], observed_at=now) == 1
    legacy = ReviewPreviewAuthorization(parent.client_id, parent.destination_id, parent.config_sha256,
                                        preview.destination_id, preview.config_sha256, fixture.ALLOWLIST)
    with pytest.raises(ValueError):
        run_review_preview(repository=repo, authorization=legacy, key=b"q"*32, gateway_factory=lambda: book)
    auth = replace(legacy, static_file_sha256=binding.digest)
    assert auth.fingerprint != legacy.fingerprint
    result = run_review_preview(repository=repo, authorization=auth, key=b"q"*32, gateway_factory=lambda: book)
    assert result["action"] == "review_preview_delivered"
    assert book.appends == ["US Needs Review"]
    assert len(book.rows["US Jobs"]) == 1
    assert book.rows["US Needs Review"][1][-1] == fixture.REVIEW_DISPOSITION
    second = run_review_preview(repository=repo, authorization=auth, key=b"q"*32, gateway_factory=lambda: book)
    assert second["action"] == "review_preview_empty"
    assert book.appends == ["US Needs Review"]
