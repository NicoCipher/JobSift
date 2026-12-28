"""Disposable counted test-client activation only; no external requests."""

import socket
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from test_countable_delivery_native import _LOCAL_DB, pytestmark
from test_postgres_integration import migration_database  # noqa: F401
from test_private_delivery_receiver import Gateway

from job_scout.delivery_destinations import DELIVERY_FIELDS, ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.domain.models import SearchBrief
from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
from job_scout.managed_review_resume import (
    ManagedReviewResumeHeld,
    ResumeReviewApproval,
    resume_review_one,
)
from job_scout.operator_clients import OperatorClientStore
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.postgres import PostgresRepository

__all__ = ["pytestmark"]


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "wrong_hash",
        "wrong_destination",
        "paused_changed",
        "other_mode",
        "denied",
        "revoked",
        "expired",
        "pending",
    ],
)
def test_native_resume_exact_review_profile(migration_database, monkeypatch, case):  # noqa: F811
    import psycopg
    from psycopg.rows import dict_row

    assert migration_database == _LOCAL_DB

    def deny(*args, **kwargs):
        pytest.fail("external network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    monkeypatch.delenv("JOBSIFT_NEON_TRANSFER_GUARD", raising=False)
    repository = PostgresRepository(_LOCAL_DB, initialized_only=True)
    gateway = Gateway()
    gateway.rows = [list(DELIVERY_FIELDS)]

    def register(client, sheet):
        brief = SearchBrief.model_validate(
            {
                "client_id": client,
                "target_roles": ["Software Engineer"],
                "preferred_terms": [],
                "target_market": {
                    "countries": ["United States"],
                    "intent": "must",
                    "unknown_policy": "review",
                },
                "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "review"},
                "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
            }
        )
        dest = ClientSheetDestinationStore(repository).register_google_sheet(
            client_id=client,
            destination_id="fixture-dest",
            display_name="Fixture",
            spreadsheet=sheet,
            tab_name="Jobs",
            column_mapping={name: name for name in DELIVERY_FIELDS},
            gateway=gateway,
        )
        profiles = ClientDeliveryProfileStore(repository)
        profile = profiles.upsert(
            client_id=client,
            destination_id=dest.destination_id,
            sourcing_plan_id=f"fixture-plan-{client}",
            daily_quota=1,
            timezone="Africa/Lagos",
            status="paused",
            delivery_mode="review",
        )
        managed = OperatorClientStore(repository).upsert(
            client_id=client,
            display_name="Fixture",
            destination_id=dest.destination_id,
            destination_name="Fixture",
            sourcing_plan_id=f"fixture-plan-{client}",
            brief=brief,
        )
        return profile, dest, managed

    profile, dest, managed = register("fictional-resume-target", "fixture-sheet")
    unrelated, other_dest, other_managed = register("fictional-resume-other", "fixture-sheet-other")
    store = ClientDeliveryProfileStore(repository)
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    approval = ResumeReviewApproval(
        action="resume_review_one",
        stage_run_id="123",
        stage_head_sha="a" * 40,
        attempt=1,
        grant_id=str(uuid4()),
        reservation_id=str(uuid4()),
        expires_at=expiry,
        client_id=profile.client_id,
        profile_id=delivery_profile_control_id(profile.client_id, dest.destination_id),
        destination_id=dest.destination_id,
        destination_sha256=dest.config_sha256,
        spreadsheet_id=dest.spreadsheet_id,
        sheet_id=dest.sheet_id,
        sourcing_plan_id=profile.sourcing_plan_id,
        managed_revision=managed.brief_revision,
        managed_brief_sha256=managed.brief_sha256,
        stable_brief_sha256=_stable_brief_fingerprint(managed.brief),
        paused_control_sha256=recurring_profile_control_sha256(profile, dest.config_sha256),
    )
    if case == "wrong_hash":
        approval = replace(approval, paused_control_sha256="b" * 64)
    elif case == "wrong_destination":
        approval = replace(approval, spreadsheet_id="wrong-sheet")
    elif case == "paused_changed":
        store.update_controls(profile, daily_quota=2)
    elif case == "other_mode":
        store.update_controls(profile, delivery_mode="auto")
    elif case == "expired":
        approval = replace(approval, expires_at=datetime.now(UTC))
    if case == "pending":
        # Synthetic pre-existing unresolved generation on the exact logical
        # destination; activation must not touch it or any delivery history.
        with repository.connect() as c:
            c.execute(
                "INSERT INTO daily_batches (batch_id,generation_id,client_id,destination,idempotency_key,requested_quota,selected_count,shortfall,status,assembled_at,request_json,counts_json,dedupe_version) VALUES (?,?,?,?,?,1,0,1,'prepared',?,?,?,?)",
                (
                    str(uuid4()),
                    str(uuid4()),
                    profile.client_id,
                    dest.logical_uri,
                    "fixture-pending",
                    datetime.now(UTC).isoformat(),
                    "{}",
                    "{}",
                    "fixture",
                ),
            )
    baseline = store.get(profile.client_id, dest.destination_id)
    physical = []

    def connect(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == _LOCAL_DB
        physical.append(1)
        return psycopg.connect(database_url, **kwargs)

    session = SequentialCountedRepositorySession(
        controlled_connector=connect,
        database_url=_LOCAL_DB,
        row_factory=dict_row,
        clock=time.monotonic,
        deadline=time.monotonic() + 60,
        max_leases=2,
    )
    revoked = False
    if case == "revoked":
        writer = ClientDeliveryProfileStore.write_prepared

        def revoke(connection, value):
            nonlocal revoked
            writer(connection, value)
            revoked = True

        monkeypatch.setattr(ClientDeliveryProfileStore, "write_prepared", staticmethod(revoke))

    def authorize(pin, actual):
        return pin is approval and actual is session and case != "denied" and not revoked

    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    with pytest.raises(ManagedReviewResumeHeld):
        resume_review_one(repository=repository, approval=approval, authorize=authorize)
    assert not physical
    with session:
        if case == "valid":
            receipt = resume_review_one(
                repository=repository, approval=approval, authorize=authorize
            )
            assert session._leases == 2
            assert receipt.prior_control_sha256 == approval.paused_control_sha256
            assert receipt.active_control_sha256 != receipt.prior_control_sha256
        else:
            with pytest.raises(ManagedReviewResumeHeld):
                resume_review_one(repository=repository, approval=approval, authorize=authorize)
    monkeypatch.delenv("JOBSIFT_NEON_TRANSFER_GUARD", raising=False)
    after = store.get(profile.client_id, dest.destination_id)
    if case == "valid":
        assert after.model_dump(exclude={"status", "updated_at"}) == baseline.model_dump(
            exclude={"status", "updated_at"}
        )
        assert after.status == "active" and after.updated_at >= baseline.updated_at
        assert (
            recurring_profile_control_sha256(after, dest.config_sha256)
            == receipt.active_control_sha256
        )
        assert physical == [1]
    else:
        assert after == baseline
    assert store.get(unrelated.client_id, other_dest.destination_id) == unrelated
    assert (
        OperatorClientStore(repository).get_for_profile(
            unrelated.client_id, other_dest.destination_id
        )
        == other_managed
    )
    assert (
        OperatorClientStore(repository).get_for_profile(profile.client_id, dest.destination_id)
        == managed
    )
    assert (
        ClientSheetDestinationStore(repository).get(profile.client_id, dest.destination_id) == dest
    )
    with repository.connect() as c:
        remaining = c.execute(
            "SELECT count(*) AS n FROM daily_batches WHERE client_id=? AND destination=?",
            (profile.client_id, dest.logical_uri),
        ).fetchone()
        assert remaining["n"] == int(case == "pending")
    assert not gateway.appends


@pytest.mark.parametrize("case", ["valid", "wrong_request", "changed_timestamp", "revoked"])
def test_native_registration_anchor_uses_same_counted_writer(migration_database, monkeypatch, case):  # noqa: F811
    import psycopg
    from psycopg.rows import dict_row

    from job_scout.managed_review_resume import (
        RegisteredReviewResumeApproval,
        resume_registered_review_one,
    )
    from job_scout.neon_provider_backed_pilot import _digest
    from job_scout.operator_clients import provisioning_payload_sha256
    from job_scout.operator_provisioning import _client_id, register_prepared_paused_client

    assert migration_database == _LOCAL_DB

    def deny(*args, **kwargs):
        pytest.fail("external network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    monkeypatch.delenv("JOBSIFT_NEON_TRANSFER_GUARD", raising=False)
    repository = PostgresRepository(_LOCAL_DB, initialized_only=True)
    gateway = Gateway()
    gateway.rows = [list(DELIVERY_FIELDS)]
    request_id = str(uuid4())
    name = "Fictional original client"
    client = _client_id(name, request_id)
    prepared = ClientSheetDestinationStore(repository).prepare_google_sheet(
        client_id=client,
        destination_id="jobs",
        display_name=f"{name} Jobs",
        spreadsheet="fictional-sheet",
        tab_name="Jobs",
        column_mapping={field: field for field in DELIVERY_FIELDS},
        gateway=gateway,
    )
    request = {
        "request_id": request_id,
        "operation": "create_client",
        "profile_status": "paused",
        "sheet_id": prepared.sheet_id,
        "header_sha256": prepared.header_sha256,
        "payload": {
            "client_name": name,
            "criteria": {
                "role_titles": ["Software Engineer"],
                "country": "US",
                "work_modes": ["remote"],
            },
            "daily_limit": 1,
            "delivery_mode": "review",
            "timezone": "Africa/Lagos",
            "sheet": {
                "url": prepared.spreadsheet_id,
                "tab": prepared.tab_name,
                "column_mapping": prepared.column_mapping,
            },
        },
    }
    digest = provisioning_payload_sha256(request)
    result = register_prepared_paused_client(
        repository, private_request=request, expected_request_sha256=digest, prepared=prepared
    )
    store = ClientDeliveryProfileStore(repository)
    profile = store.get(client, "jobs")
    managed = OperatorClientStore(repository).get_for_profile(client, "jobs")
    a = RegisteredReviewResumeApproval(
        action="resume_registered_review_one",
        stage_run_id="123",
        stage_head_sha="a" * 40,
        attempt=1,
        grant_id=str(uuid4()),
        reservation_id=str(uuid4()),
        expires_at=datetime.now(UTC) + timedelta(minutes=4),
        client_id=client,
        profile_id=result["profile_id"],
        destination_id="jobs",
        destination_sha256=prepared.config_sha256,
        spreadsheet_id=prepared.spreadsheet_id,
        sheet_id=prepared.sheet_id,
        sourcing_plan_id=profile.sourcing_plan_id,
        managed_revision=1,
        managed_brief_sha256=managed.brief_sha256,
        stable_brief_sha256=_stable_brief_fingerprint(managed.brief),
        registration_request_id=request_id,
        registration_request_sha256=digest,
        registration_result_sha256=_digest(result),
        client_name=name,
        destination_name=prepared.display_name,
        tab_name=prepared.tab_name,
        header_sha256=prepared.header_sha256,
    )
    if case == "wrong_request":
        a = replace(a, registration_request_sha256="f" * 64)
    elif case == "changed_timestamp":
        with repository.connect() as c:
            c.execute(
                "UPDATE client_delivery_profiles SET updated_at=? WHERE client_id=?",
                (datetime.now(UTC).isoformat(), client),
            )
    baseline = store.get(client, "jobs")
    physical = []

    def connect(*, site, database_url, **kwargs):
        assert site == "repository" and database_url == _LOCAL_DB
        physical.append(1)
        return psycopg.connect(database_url, **kwargs)

    session = SequentialCountedRepositorySession(
        controlled_connector=connect,
        database_url=_LOCAL_DB,
        row_factory=dict_row,
        clock=time.monotonic,
        deadline=time.monotonic() + 60,
        max_leases=2,
    )
    revoked = False
    if case == "revoked":
        writer = ClientDeliveryProfileStore.write_prepared

        def revoke(connection, value):
            nonlocal revoked
            writer(connection, value)
            revoked = True

        monkeypatch.setattr(ClientDeliveryProfileStore, "write_prepared", staticmethod(revoke))

    def authorize(pin, actual):
        return pin is a and actual is session and not revoked

    monkeypatch.setenv("JOBSIFT_NEON_TRANSFER_GUARD", "true")
    with session:
        if case == "valid":
            receipt = resume_registered_review_one(
                repository=repository, approval=a, authorize=authorize
            )
            assert session._leases == 2
            assert receipt.prior_control_sha256 == recurring_profile_control_sha256(
                profile, prepared.config_sha256
            )
        else:
            with pytest.raises(ManagedReviewResumeHeld):
                resume_registered_review_one(repository=repository, approval=a, authorize=authorize)
    monkeypatch.delenv("JOBSIFT_NEON_TRANSFER_GUARD", raising=False)
    after = store.get(client, "jobs")
    if case == "valid":
        assert after.model_dump(exclude={"status", "updated_at"}) == baseline.model_dump(
            exclude={"status", "updated_at"}
        )
        assert after.status == "active"
        assert (
            recurring_profile_control_sha256(after, prepared.config_sha256)
            == receipt.active_control_sha256
        )
        assert physical == [1]
    else:
        assert after == baseline
    assert OperatorClientStore(repository).get_for_profile(client, "jobs") == managed
    assert ClientSheetDestinationStore(repository).get(client, "jobs") == prepared
    assert not gateway.appends
