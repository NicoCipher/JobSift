"""Sealed source observation through counted preparation and a separate receipt release."""
from __future__ import annotations

import hashlib
import json
import socket
import time
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_countable_delivery_native import _LOCAL_DB, _exercise_approved_release, pytestmark
from test_headcountlabs_verify import _hcl_record
from test_postgres_integration import migration_database  # noqa: F401
from test_private_delivery_receiver import BOARD, CANONICAL, FORM, POST, Gateway

from job_scout import managed_candidate_preparation as preparation
from job_scout import neon_provider_backed_pilot as pilot
from job_scout import neon_provider_backed_preparation as hosted_preparation
from job_scout.application_proof import probe_application
from job_scout.delivery_destinations import (
    DELIVERY_FIELDS,
    DELIVERY_FIELDS_V2,
    ClientSheetDestinationStore,
)
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.models import SearchBrief
from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import (
    _capture_delivery_evidence,
    _PrivateObservedForm,
    verify_single_posting,
)
from job_scout.managed_receipt_release import ManagedReleaseApproval
from job_scout.matching.matcher import match_job
from job_scout.neon_provider_pilot_launcher import _record
from job_scout.operator_clients import OperatorClientStore
from job_scout.private_delivery_evidence import seal_private_delivery_evidence, utc_text
from job_scout.private_delivery_receiver import PrivateDeliveryHeld
from job_scout.private_link_report import generate_recipient_key, recipient_public_key
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres import PostgresRepository

__all__ = ["pytestmark"]

_DETAIL = f"https://api.smartrecruiters.com/v1/companies/{BOARD}/postings/{POST}"
_SOURCE = {"run_id": 123, "attempt": 1, "head_sha": "a" * 40}


def _seal_candidate(brief, employer, recipient, provider, post, canonical):
    """Exercise the source's actual small projection, including the blank-preference rule."""
    raw = _hcl_record("fictional-observation", canonical, provider,
                      employer="Fictional", source_posting_id=post)
    raw["postings"][0]["application_url"]["value"] = canonical + "/apply"
    lead = extract_headcountlabs_lead(raw, region="us", allowed_countries={"US"}, brief=brief)
    with httpx.Client(transport=httpx.MockTransport(employer), trust_env=False) as client:
        observed = verify_single_posting(lead, client=client, now=datetime.now(UTC))
        detail_at = datetime.now(UTC)
        assert observed.verification_status == "verified" and observed.freshness_status == "fresh_72h"
        job = observed.job
        match = match_job(job, brief)
        proof = probe_application(job, client, remaining_requests=1, retain_observed_form_url=True)
        evidence = _capture_delivery_evidence(
            job=job, match=match, brief=brief, record_id=lead.job_id,
            detail_observed_at=detail_at, form=_PrivateObservedForm.capture(job, proof),
            _managed_mandatory_only_fixture=True,
        )
    assert evidence is not None and evidence.mandatory_only_verified == "mandatory_only_verified"
    return seal_private_delivery_evidence(recipient_public_key(recipient), evidence, **_SOURCE), job


@pytest.mark.parametrize("case", [
    "lost", "date_scope", "digest", "wrong_run", "wrong_tab", "profile_changed", "paused",
    "denied", "revoked", "closed", "duplicate", "alias", "lever", "depleted",
    "revoked_precommit", "wrong_action", "expired", "cookie", "changed_after_detail", "revoked_after_form",
])
def test_one_counted_preparation_from_encrypted_observation(
    migration_database, monkeypatch, case,  # noqa: F811
):
    import psycopg
    from psycopg.rows import dict_row

    assert migration_database == _LOCAL_DB

    def deny(*args, **kwargs):
        pytest.fail("no external transport allowed")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    brief = SearchBrief.model_validate({
        "client_id": "fictional-counted-client", "target_roles": ["Software Engineer"],
        "target_market": {"countries": ["United States"], "intent": "must", "unknown_policy": "review"},
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "review"},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
        "preferred_terms": [],
    })
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=10)
    calls = []
    provider = "lever" if case == "lever" else "smartrecruiters"
    post = "22222222-2222-2222-2222-222222222222" if case == "lever" else POST
    canonical = f"https://jobs.lever.co/fictional/{post}" if case == "lever" else CANONICAL
    detail = f"https://api.lever.co/v0/postings/fictional/{post}?mode=json" if case == "lever" else _DETAIL
    apply = canonical + "/apply"

    def employer(request):
        assert request.method == "GET" and not {"authorization", "cookie"}.intersection(request.headers)
        calls.append(str(request.url))
        if str(request.url) == detail:
            if case == "lever":
                return httpx.Response(200, json={
                    "id": post, "text": "Senior Software Engineer", "hostedUrl": canonical,
                    "applyUrl": apply, "workplaceType": "remote", "country": "US",
                    "categories": {"location": "Remote, US"}, "descriptionPlain": "Build software remotely. " * 40,
                    "createdAt": int((now - timedelta(hours=8)).timestamp() * 1000),
                })
            if case == "changed_after_detail" and len(calls) == 3:
                profiles.update_controls(profile, daily_quota=2)
            headers = {"Set-Cookie": "test=1"} if case == "cookie" and len(calls) == 3 else {}
            return httpx.Response(200, headers=headers, json={
                "id": POST, "name": "Senior Software Engineer", "active": True,
                "releasedDate": utc_text(now - timedelta(hours=8)), "postingUrl": CANONICAL,
                "applyUrl": apply, "company": {"identifier": BOARD, "name": "Fictional"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Build software remotely. " * 40}}},
            })
        assert str(request.url) == apply
        if case == "closed" and len(calls) == 4:
            return httpx.Response(410)
        return httpx.Response(200, text=FORM, headers={"Content-Type": "text/html"})

    key = generate_recipient_key()
    envelope, job = _seal_candidate(brief, employer, key, provider, post, canonical)
    assert calls == [detail, apply]
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: employer(request))

    # Set up the disposable registration before starting the staging operation.
    repository = PostgresRepository(_LOCAL_DB, initialized_only=True)
    gateway = Gateway()
    fields = DELIVERY_FIELDS_V2 if case == "date_scope" else DELIVERY_FIELDS
    gateway.rows = [list(fields)]
    destination = ClientSheetDestinationStore(repository).register_google_sheet(
        client_id=brief.client_id, destination_id="fixture-dest", display_name="Fixture",
        spreadsheet="fixture-sheet", tab_name="Jobs",
        column_mapping={name: name for name in fields}, gateway=gateway,
    )
    profiles = ClientDeliveryProfileStore(repository)
    profile = profiles.upsert(
        client_id=brief.client_id, destination_id=destination.destination_id, sourcing_plan_id="fixture-plan",
        daily_quota=1, timezone="UTC", status="paused", delivery_mode="review",
    )
    managed = OperatorClientStore(repository).upsert(
        client_id=brief.client_id, display_name="Fixture", destination_id=destination.destination_id,
        destination_name="Fixture", sourcing_plan_id="fixture-plan", brief=brief,
    )
    profile = profiles.update_controls(profile, status="active")
    approval = preparation.ManagedCandidateApproval(
        **_SOURCE, artifact_sha256=hashlib.sha256(envelope).hexdigest(), grant_id=str(uuid4()),
        expires_at=utc_text(expiry), max_employer_requests=2, client_id=brief.client_id,
        profile_id=delivery_profile_control_id(brief.client_id, destination.destination_id),
        destination_id=destination.destination_id, destination_sha256=destination.config_sha256,
        spreadsheet_id=destination.spreadsheet_id, sheet_id=destination.sheet_id,
        brief_sha256=_stable_brief_fingerprint(brief), provider=provider,
        board=job.source_board_id, company="Fictional", allow_compact_prepare=True,
        managed_revision=managed.brief_revision, managed_brief_sha256=managed.brief_sha256,
        action="prepare_one", reservation_id=str(uuid4()),
        profile_control_sha256=recurring_profile_control_sha256(profile, destination.config_sha256),
    )
    if case == "wrong_action":
        approval = replace(approval, action="append_one")
    if case == "expired":
        approval = replace(approval, expires_at=utc_text(now))
    if case == "alias":
        url = CANONICAL.replace(POST, "7000000001")
        alias = job.model_copy(update={"id": "prior-copy", "source_job_id": "7000000001",
                                      "job_url": url, "canonical_url": url, "apply_url": url+"/apply"})
        alias = type(job).model_validate(alias.model_dump(mode="json", warnings=False))
        repository.upsert_job(alias)
        repository.mark_exported(alias.id, brief.client_id, destination.logical_uri)
    if case == "digest":
        approval = replace(approval, artifact_sha256="d"*64)
    if case == "wrong_run":
        approval = replace(approval, run_id=234)
    if case == "wrong_tab":
        approval = replace(approval, sheet_id=destination.sheet_id+1)
    if case == "profile_changed":
        profiles.update_controls(profile, daily_quota=2)
    if case == "paused":
        profiles.update_controls(profile, status="paused")
    if case == "duplicate":
        repository.upsert_job(job)
        repository.mark_exported(job.id, brief.client_id, destination.logical_uri)

    physical = []

    def connect(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == _LOCAL_DB
        physical.append(1)
        return psycopg.connect(database_url, **kwargs)

    def counted(limit=64):
        return SequentialCountedRepositorySession(
            controlled_connector=connect, database_url=_LOCAL_DB, row_factory=dict_row,
            clock=time.monotonic, deadline=time.monotonic()+60, max_leases=limit,
        )

    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    staging = counted(5 if case == "depleted" else 64)

    revoked = False
    if case == "revoked_precommit":
        stage = preparation._stage_compact_prepared_receipt

        def revoke_after_selection(**kwargs):
            nonlocal revoked
            batch = stage(**kwargs)
            assert batch.selected_count == 1
            revoked = True
            return batch

        monkeypatch.setattr(preparation, "_stage_compact_prepared_receipt", revoke_after_selection)

    def authorize(pin, session):
        return (not revoked and pin is approval and session is staging and case != "denied"
                and not (case == "revoked" and len(calls) >= 3)
                and not (case == "revoked_after_form" and len(calls) == 4))

    def invoke():
        return preparation.prepare_managed_candidate(
            repository=repository, approval=approval, authorize=authorize, envelope=envelope, recipient_key=key,
        )

    # Neither possession of a candidate nor its grant is itself a counted admission.
    with pytest.raises(PrivateDeliveryHeld):
        invoke()
    assert not physical and len(calls) == 2
    with staging:
        if case not in {"lost", "lever", "date_scope"}:
            with pytest.raises(PrivateDeliveryHeld):
                invoke()
            if case in {"revoked", "cookie", "changed_after_detail"}:
                assert calls[2:] == [_DETAIL]
            elif case in {"closed", "alias", "revoked_after_form", "revoked_precommit"}:
                assert calls[2:] == [detail, apply]
            else:
                assert not calls[2:]
            assert revoked == (case == "revoked_precommit")
            assert not gateway.appends and len(gateway.rows) == 1
            with repository.connect() as connection:
                if case in {"alias", "revoked_precommit"}:
                    assert connection.execute("SELECT 1 FROM scoped_job_matches").fetchone() is None
                    assert connection.execute(
                        "SELECT 1 FROM source_discovery_cursors WHERE query_id=?", (approval.grant_id,),
                    ).fetchone() is not None
                assert connection.execute("SELECT 1 FROM daily_batches").fetchone() is None
                assert connection.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == int(case in {"duplicate", "alias"})
            return
        repository = PostgresRepository(_LOCAL_DB, initialized_only=True)
        receipt = invoke()
        assert staging._leases == 7
        assert receipt.prepared == 1 and receipt.employer_requests == 2
        assert not gateway.appends and len(gateway.rows) == 1
        # Only a separate, exact release proposal can bind the committed proof.
        release = ManagedReleaseApproval(
            approval.client_id, approval.profile_id, approval.destination_id, approval.destination_sha256,
            approval.spreadsheet_id, approval.sheet_id, receipt.batch_id, receipt.generation_id,
            receipt.evaluation_id, expiry, "append_one_with_date" if case == "date_scope" else "append_one",
        )
        evidence = receipt.pilot_evidence(release)
        assert evidence.receipt_sha256 == pilot._digest(asdict(release))
        assert evidence.client_age_hours == brief.posting_freshness.max_age_hours
        assert all(value not in repr(receipt) for value in (
            receipt.generation_id, receipt.batch_id, approval.spreadsheet_id, approval.client_id, canonical,
        ))
        for changed in (
            {"batch_id": "wrong"}, {"generation_id": "wrong"}, {"evaluation_id": "wrong"},
            {"client_id": "other"}, {"destination_id": "other"}, {"destination_sha256": "b"*64},
            {"profile_id": "other"}, {"spreadsheet_id": "other"}, {"sheet_id": 18}, {"sheet_id": True},
            {"action": "reconcile_only"}, {"expires_at": now},
            {"action": "append_one" if case == "date_scope" else "append_one_with_date"},
            {"expires_at": expiry.replace(tzinfo=None)},
        ):
            with pytest.raises(PrivateDeliveryHeld):
                receipt.pilot_evidence(replace(release, **changed))
        times = ("published_at", "verified_at", "proof_expires_at", "observation_expires_at")
        assert all(getattr(evidence, name).tzinfo is UTC for name in times)
        encoded = json.dumps(asdict(evidence), default=datetime.isoformat, sort_keys=True, separators=(",", ":"))
        assert _record(encoded, pilot.PreparedPilotEvidence, times) == evidence
        assert staging._leases == 7 and not gateway.appends
        batch = DailyBatchStore(repository, initialize=False).get(receipt.batch_id)
        assert pilot._candidate_digest(batch, release) == evidence.candidate_sha256
        assert batch.status == "prepared" and batch.selected_count == 1
        assert batch.generation_id and batch.generation_id == receipt.generation_id
        assert batch.request.evaluation_id == receipt.evaluation_id == approval.grant_id
        proof, = batch.request.employer_publication_proofs
        assert (proof.source, proof.published_at, proof.verified_at, proof.expires_at) == (
            evidence.source, evidence.published_at, evidence.verified_at, evidence.proof_expires_at,
        )
        assert evidence.observation_expires_at == batch.request.observation_expires_at
        assert evidence.brief_revision_id == batch.request.brief_revision_id
        assert evidence.brief_sha256 == batch.request.brief_sha256
        assert evidence.request_age_hours == batch.request.max_posting_age_hours
        assert proof.artifact_sha256 == approval.artifact_sha256
        assert proof.source_record_id == "fictional-observation" and proof.application_url == apply
        with pytest.raises(PrivateDeliveryHeld):
            invoke()
        assert calls[2:] == [detail, apply]
    assert physical == [1] and staging._raw.closed
    # Exercise the hosted stage's exact encrypted handoff on a real committed
    # generation, only after the one counted native session has closed.
    # Keep the temporary December cut-off synthetic so this regression remains
    # runnable after the pilot expires; never change a production setting.
    monkeypatch.setattr(hosted_preparation, "_PILOT_END", now + timedelta(days=1))
    receipt_key = generate_recipient_key()
    receipt_public = recipient_public_key(receipt_key)
    stage_scope = hosted_preparation.ProviderPreparationScope(
        org_id="fixture-org", project_id="withered-sound-28731894",
        stage_run_id="456", stage_head_sha="b" * 40,
        approval_sha256=pilot._digest(asdict(approval)),
        source_artifact_sha256=approval.artifact_sha256,
        source_artifact_pin_sha256="8"*64,
        host_pin_sha256="9"*64,
        marker_pin_sha256="7"*64,
        source_recipient_sha256=hashlib.sha256(recipient_public_key(key).encode()).hexdigest(),
        receipt_recipient_sha256=hashlib.sha256(receipt_public.encode()).hexdigest(),
        binding_sha256="c" * 64, upstream_ip_sha256="d" * 64,
        approved_at=now, deadline=expiry, max_bytes=1_000_000,
        client_age_hours=brief.posting_freshness.max_age_hours,
    )
    # Writer proof clock is real UTC in the native fixture. Confirm a closed,
    # committed result is distinct from the source observation and release.
    sealed_at = datetime.now(UTC)
    encrypted_receipt = hosted_preparation._seal_committed_receipt(
        stage_scope, approval, receipt, receipt_public, sealed_at,
    )
    assert receipt.batch_id.encode() not in encrypted_receipt
    assert receipt.generation_id.encode() not in encrypted_receipt
    assert not gateway.appends
    reopened = hosted_preparation.open_committed_preparation(
        stage_scope, approval, receipt_key, encrypted_receipt, datetime.now(UTC),
    )
    assert reopened == receipt and reopened.batch_id == batch.batch_id
    assert reopened.generation_id == batch.generation_id
    assert reopened.target_sha256 == preparation._target_digest(approval, release.action)
    with pytest.raises(pilot.ProviderPilotHeld):
        hosted_preparation.open_committed_preparation(
            stage_scope, approval, key, encrypted_receipt, datetime.now(UTC),
        )
    with counted():
        if case == "lever":
            import test_countable_delivery_native
            monkeypatch.setattr(test_countable_delivery_native, "CANONICAL", canonical)
        _exercise_approved_release("date_scope" if case == "date_scope" else "lost", repository, batch,
                                   approval, expiry, gateway, monkeypatch, receipt)
    assert physical == [1, 1]
