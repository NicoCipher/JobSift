"""One settled list may use one explicitly approved Ashby board. Offline only."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_ashby_board_review import _lead
from test_ashby_discovery_preparation import board_api, configured, row
from test_ashby_publication_proof import _FORM, repo  # noqa: F401
from test_headcountlabs_verify import NOW, _hcl_record
from test_workable_private_review import KEY

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_precharged_verification import (
    _route_native,
    recurring_profile_control_sha256,
)
from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.headcount_recurring_source import (
    RecurringDiscoveryPage,
    VerifiedStandingHeadcountScope,
)
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.posting_freshness import AshbyPublicationProof
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_index_journal import IndexJournalHeld
from job_scout.teamtailor_discovery_preparation import TeamtailorDiscoveryPreparation

BOARD = "ashby-fixture"
API = board_api(BOARD)
APPLICATION = row(BOARD, 1)["applyUrl"]


@pytest.mark.parametrize(("case", "expected"), [
    ("manual", [API, APPLICATION]),
    ("primary", [API, APPLICATION]),
    ("automatic", [API, APPLICATION]),
    ("automatic_revoked", [API]),
    ("duplicate", [API]),
    ("duplicate_alias", [API]),
    ("revoked_after_stage", [API, APPLICATION]),
    ("stale", [API]),
    ("throttled_board", [API]),
    ("throttled_form", [API, APPLICATION]),
    ("hybrid", [API]),
    ("wrong_region", [API]),
    ("unknown", [API]),
    ("closed", [API, APPLICATION]),
    ("wrong_form", [API]),
    ("revoked", [API]),
    ("revoked_after_form", [API, APPLICATION]),
    ("denied", []),
    ("no_authorizer", []),
    ("no_opt_in", []),
    ("too_small", []),
    ("multiple_boards", []),
    ("missing_registry_entry", []),
    ("missing_snapshot", []),
    ("changed_registry", []),
    ("index_present", []),
    ("other_ashby_lead", []),
    ("eligible_index", ["core"]),
])
def test_recurring_ashby_board_requires_current_scope_and_exact_form(
    repo, monkeypatch, tmp_path, case, expected,  # noqa: F811
):
    boards = {BOARD, "second-fixture"} if case == "multiple_boards" else {BOARD}
    brief, sheet, dest, prior = configured(
        repo, monkeypatch, tmp_path, scopes=(("ashby", frozenset(boards)),),
        cap=4 if case == "too_small" else 5,
    )
    automatic = case.startswith("automatic")
    if automatic:
        profiles = ClientDeliveryProfileStore(repo)
        original = profiles.get(brief.client_id, dest.destination_id)
        profiles.upsert(client_id=brief.client_id, destination_id=dest.destination_id,
                        sourcing_plan_id=original.sourcing_plan_id, daily_quota=10, timezone="UTC",
                        status="active", delivery_mode="auto")
    grant = replace(
        prior, config=replace(prior.config, quota=1, max_profile_batch_size=1,
                              prepare_for_auto_profile=automatic),
        board_discovery_enabled=case != "no_opt_in",
        reservation_id=str(uuid4()), reservation_sha256="f"*64,
    )
    store = DeferredReviewStore(repo, profile_id=grant.profile_id, key=KEY)
    prep = TeamtailorDiscoveryPreparation(repo, grant, store, database=Path(repo.path), clock=lambda: NOW)
    approved = {f"ashby:{board}": "Fictional Employer" for board in boards}
    if case == "missing_registry_entry":
        approved = {"ashby:other-fixture": "Fictional Employer"}
    leads = ()
    if case == "other_ashby_lead":
        leads = (_lead(1, board="other-fixture"),)
    if case == "eligible_index":
        approved["greenhouse:fixture"] = "Other Employer"
        record = _hcl_record(
            "other", "https://job-boards.greenhouse.io/fixture/jobs/1234567",
            "greenhouse", country="US", source_posting_id="1234567",
        )
        leads = (extract_headcountlabs_lead(
            record, region="us", allowed_countries={"US"}, brief=brief,
        ),)
    digest = provisioning_payload_sha256(approved)
    snapshot = RecurringRegistrySnapshot(
        tuple(sorted(approved.items())), "a"*64, None, digest, "mixed", False, NOW,
    )
    profile = ClientDeliveryProfileStore(repo).get(brief.client_id, dest.destination_id)
    run = VerifiedRecurringRun(1, "b"*40, NOW, "manual" if case == "manual" else "primary", NOW)
    scope = VerifiedStandingHeadcountScope(
        run, "c"*64, NOW+timedelta(minutes=30), grant.brief_sha256, _stable_brief_fingerprint(brief),
        recurring_profile_control_sha256(profile, grant.destination_sha256), prep.registration.brief_revision,
        "us", 50, True, True, True, True, True, digest, None if case == "missing_snapshot" else snapshot,
    )
    if case == "changed_registry":
        approved[f"ashby:{BOARD}"] = "Changed Employer"
    present = (("ashby", int(case == "index_present")),)
    page = RecurringDiscoveryPage(NOW, leads, present, (), _scope=scope)
    posting = row(BOARD, 1)
    if case == "stale":
        posting["publishedAt"] = (NOW - timedelta(hours=73)).isoformat()
    elif case == "hybrid":
        posting["workplaceType"] = "Hybrid"
    elif case == "wrong_region":
        posting.update(location="Remote, Germany", address={"postalAddress": {"addressCountry": "DE"}})
    elif case == "unknown":
        posting["publishedAt"] = None
    elif case == "wrong_form":
        posting["applyUrl"] = row(BOARD, 2)["applyUrl"]
    calls = []
    checks = []

    def authorize():
        checks.append(len(calls))
        if case in {"revoked", "automatic_revoked"}:
            return not calls
        if case == "revoked_after_stage":
            return not prep.page
        if case == "revoked_after_form":
            return APPLICATION not in calls
        return case != "denied"

    def respond(request):
        assert request.method == "GET"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        if request.url.host == "boards-api.greenhouse.io" and case == "eligible_index":
            calls.append("core")
            return httpx.Response(404)
        calls.append(str(request.url))
        if str(request.url) == API:
            headers = {"Retry-After": "30"} if case == "throttled_board" else {}
            jobs = [posting] * (2 if case == "duplicate" else 1)
            if case == "duplicate_alias":
                jobs.append({"id": posting["id"].replace("-", ""), "isListed": False})
            return httpx.Response(200, headers=headers, json={"jobs": jobs})
        assert str(request.url) == APPLICATION
        if case == "closed":
            return httpx.Response(410)
        headers = {"Retry-After": "30"} if case == "throttled_form" else {}
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html", **headers})

    success = case in {"manual", "primary", "automatic"}
    with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client:
        args = {"preparation": prep, "approved_companies": approved, "brief": brief, "client": client,
                    "now": NOW, "max_employer_requests": grant.max_requests, "prepare_native": True}
        if case != "no_authorizer":
            args["authorize_ashby_board"] = authorize
        try:
            result = _route_native(page, scope, **args)
        except IndexJournalHeld:
            if case not in {"automatic_revoked", "revoked", "revoked_after_form", "revoked_after_stage", "denied", "changed_registry",
                            "missing_snapshot", "missing_registry_entry"}:
                raise
        else:
            assert result["employer_requests_sent"] == len(calls) <= grant.max_requests
            assert result.get("native_prepared", 0) == int(success)
        if success:
            assert {0, 1, 2} <= set(checks)
            with pytest.raises(IndexJournalHeld):
                _route_native(page, scope, **args)
    assert calls == expected
    receipt = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    if success:
        assert receipt.selected_count == 1
        if automatic:
            from job_scout.managed_recurring_verification import (
                NativeAutomaticPreparation,
                _prepared_result,
            )
            from job_scout.operator_clients import OperatorClientStore

            registered = OperatorClientStore(repo).get_for_profile(brief.client_id, dest.destination_id)
            result = _prepared_result(
                batch=receipt, grant=grant, registry=snapshot, managed=registered,
                destination=dest, control=scope.profile_control_sha256, observed=len(leads),
                sent=len(calls), now=NOW,
            )
            assert isinstance(result, NativeAutomaticPreparation)
            assert receipt.request.managed_proof_delivery_mode == "auto"
        proof, = receipt.request.ashby_publication_proofs
        assert isinstance(proof, AshbyPublicationProof)
        assert proof.authority == "ashby_employer_published_at"
        assert proof.published_at == datetime.fromisoformat(posting["publishedAt"])
        assert proof.application_url == APPLICATION and proof.form_sha256
    else:
        assert receipt is None
    assert sheet.append_calls == 0
