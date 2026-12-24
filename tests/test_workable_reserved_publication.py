"""Exercise native reserved collection, exact form requests and real shared preparation."""
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_workable_publication_proof import BRIEF, DETAIL, URL, WIDGET, Fixture, _scope

from job_scout.collectors.workable import WorkableCollector
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.live_runner import LiveRunnerConfig
from job_scout.operator_clients import OperatorClientStore
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.workable_canary_runner import (
    CommittedWorkableClaim,
    collect_reserved_workable_canary,
)
from job_scout.workable_reserved_publication import WorkablePublicationGrant


class Claimant:
    def __init__(self, claim, confirmation=True):
        self.claim = claim
        self.confirmation = confirmation
        self.confirmed = []

    def claim_once(self):
        return self.claim

    def confirm(self, claim, run_id):
        assert claim == self.claim
        self.confirmed.append(run_id)
        return self.confirmation


def registered(repo, monkeypatch, tmp_path, *, cap=4, profile_status="active", mode="review"):  # noqa: F811
    DailyBatchStore(repo)
    gateway, dest = _scope(repo, monkeypatch)
    plan = "fixture-reserved-plan"
    ClientDeliveryProfileStore(repo).upsert(
        client_id=BRIEF.client_id, destination_id=dest.destination_id,
        sourcing_plan_id=plan, daily_quota=5, timezone="UTC", status=profile_status,
        delivery_mode=mode,
    )
    managed = OperatorClientStore(repo).upsert(
        client_id=BRIEF.client_id, display_name="Fixture", destination_id=dest.destination_id,
        destination_name="Fixture destination", sourcing_plan_id=plan, brief=BRIEF,
    )
    grant = WorkablePublicationGrant(
        BRIEF.client_id, dest.destination_id, managed.brief_sha256,
        NOW + timedelta(seconds=20), cap,
    )
    claim = CommittedWorkableClaim(0, "flosum", UUID("6e27e8ae-383b-4657-9e01-07bc80b74390"),
                                 NOW, "a" * 40, grant)
    config = LiveRunnerConfig(
        plan_path=tmp_path/"unused.json", database_path=Path(repo.path),
        csv_path=tmp_path/"unused.csv", reports_dir=tmp_path/"reports",
        spreadsheet_id=None, sheet_tab=None, quota=5, interval_seconds=3600, timezone="UTC",
        auto_release=False, allow_partial=False, run_once=True, destination_id=dest.destination_id,
        profile_managed=True, source_before_delivery=False,
    )
    return gateway, dest, claim, config


@pytest.mark.parametrize("scenario", [
    "success", "default_off", "cap", "expired_start", "expired_after_native",
    "expired_before_form", "throttled", "unconfirmed", "paused", "auto", "auto_authorized", "missing_grant",
    "wrong_digest", "profile_paused_in_form", "clock_rollback", "native_budget", "wrong_database",
])
def test_reserved_canary_exact_proof_uses_existing_prepare_only(repo, monkeypatch, tmp_path, scenario):  # noqa: F811
    gateway, dest, claim, config = registered(
        repo, monkeypatch, tmp_path, cap=3 if scenario in {"cap", "native_budget"} else 4,
        profile_status="paused" if scenario == "paused" else "active",
        mode="auto" if scenario in {"auto", "auto_authorized"} else "review",
    )
    if scenario == "auto_authorized":
        claim = replace(claim, publication_grant=replace(claim.publication_grant,delivery_mode="auto"))
        config = replace(config,prepare_for_auto_profile=True)
    if scenario == "missing_grant":
        claim = replace(claim, publication_grant=None)
    if scenario == "wrong_database":
        config = replace(config, database_path=tmp_path/"wrong.sqlite")
    if scenario == "wrong_digest":
        claim = replace(claim, publication_grant=replace(claim.publication_grant, brief_sha256="0"*64))
    fixture = Fixture()
    current = {"now": NOW + timedelta(seconds=20) if scenario == "expired_start" else NOW}
    claimant = Claimant(claim, confirmation=scenario != "unconfirmed")
    opened = []

    def open_repository():
        opened.append(repo)
        return repo

    def handler(request):
        if scenario == "expired_after_native" and str(request.url) == DETAIL:
            current["now"] = NOW + timedelta(seconds=20)
        if scenario == "expired_before_form" and str(request.url) == URL:
            current["now"] = NOW + timedelta(seconds=20)
        if scenario == "throttled" and str(request.url) == URL:
            fixture.calls.append(URL)
            return httpx.Response(429)
        if scenario == "clock_rollback" and str(request.url) == URL:
            current["now"] = NOW - timedelta(seconds=1)
        if scenario == "profile_paused_in_form" and str(request.url) == URL+"/apply":
            profile_store = ClientDeliveryProfileStore(repo)
            profile = profile_store.get(BRIEF.client_id, dest.destination_id)
            profile_store.upsert(
                client_id=profile.client_id, destination_id=profile.destination_id,
                sourcing_plan_id=profile.sourcing_plan_id, daily_quota=profile.daily_quota,
                timezone=profile.timezone, status="paused", delivery_mode="review",
            )
        if scenario == "native_budget" and str(request.url) == WIDGET:
            fixture.calls.append(WIDGET)
            return httpx.Response(200, json={"jobs": [
                fixture.row, {**fixture.row, "shortcode": "WORKABLE002"},
                {**fixture.row, "shortcode": "WORKABLE003"},
            ]})
        if scenario == "native_budget" and str(request.url).endswith("/jobs/WORKABLE002"):
            fixture.calls.append(str(request.url))
            return httpx.Response(200, json={**fixture.detail, "shortcode": "WORKABLE002"})
        return fixture.handler(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = collect_reserved_workable_canary(
            claimant=claimant,
            collector_factory=lambda: WorkableCollector(client, detail_budget=8, clock=lambda: current["now"]),
            open_repository=open_repository, clock=lambda: current["now"],
            publication_config=None if scenario == "default_off" else config,
        )
        assert not client.event_hooks["request"] and not client.event_hooks["response"]

    assert gateway.append_calls == 0
    store = DailyBatchStore(repo)
    batch = store.recover_unresolved(BRIEF.client_id, dest.logical_uri)
    if scenario in {"success", "auto_authorized"}:
        assert fixture.calls == [WIDGET, DETAIL, URL, URL+"/apply"]
        assert len(opened) == 1 and len(claimant.confirmed) == 1
        assert result["authorized_employer_requests"] == 4
        assert result["publication_action"] == "prepared"
        assert result["publication_verified"] == result["publication_selected"] == 1
        assert batch.selected_count == 1 and len(batch.request.employer_publication_proofs) == 1
        assert batch.request.employer_publication_proofs[0].observed_form_url == URL+"/apply"
        assert batch.request.managed_proof_delivery_mode == ("auto" if scenario=="auto_authorized" else None)
        if scenario=="auto_authorized":
            from job_scout import live_runner
            from job_scout.orchestration import daily_batch as delivery
            from job_scout.storage.sqlite import SQLiteRepository

            independent=SQLiteRepository(repo.path,initialized_only=True)
            profile=ClientDeliveryProfileStore(independent).get(BRIEF.client_id,dest.destination_id)
            monkeypatch.setattr(live_runner,"GoogleSheetsGateway",lambda:gateway)
            monkeypatch.setattr(delivery,"GoogleSheetsGateway",lambda:gateway)
            live_runner.run_once(replace(config,prepare_for_auto_profile=False),repository=independent,
                brief_override=BRIEF,plan_id_override=profile.sourcing_plan_id,
                brief_revision_id_override=batch.request.brief_revision_id,brief_sha256_override=batch.request.brief_sha256)
            assert DailyBatchStore(independent).get(batch.batch_id).status=="delivered" and gateway.append_calls==1
    else:
        assert batch is None
        if scenario in {"expired_start", "missing_grant"}:
            assert fixture.calls == [] and not opened and not claimant.confirmed
            assert result["status"] == "skipped_publication_authority"
        elif scenario == "native_budget":
            assert fixture.calls == [WIDGET, DETAIL, DETAIL.replace("WORKABLE001", "WORKABLE002")]
            assert result["authorized_employer_requests"] == 3
            assert not opened and not claimant.confirmed and not result["completed"]
        elif scenario == "profile_paused_in_form":
            assert fixture.calls == [WIDGET, DETAIL, URL, URL+"/apply"]
            assert result["authorized_employer_requests"] == 4
            assert result["publication_verified"] == 0
        elif scenario in {"expired_before_form", "throttled", "clock_rollback"}:
            assert fixture.calls == [WIDGET, DETAIL, URL]
            assert result["authorized_employer_requests"] == 3
        else:
            assert fixture.calls == [WIDGET, DETAIL]
            if scenario == "default_off":
                assert "authorized_employer_requests" not in result
                assert "publication_action" not in result
            else:
                assert result["authorized_employer_requests"] == 2


@pytest.mark.parametrize("scenario,detail_age,capture,expected_calls,selected", [
    ("cutoff", timedelta(hours=72), True, [WIDGET, DETAIL, URL, URL+"/apply"], 1),
    ("cutoff_stale", timedelta(hours=72, seconds=1), True, [WIDGET, DETAIL], 0),
    ("cutoff_unknown", None, True, [WIDGET, DETAIL], 0),
    ("outside_day", timedelta(hours=97), True, [WIDGET], 0),
    ("legacy_cutoff", timedelta(hours=72), False, [WIDGET], 0),
])
def test_reserved_workable_cutoff_day_hydrates_only_scoped_precise_candidates(
    repo, monkeypatch, tmp_path, scenario, detail_age, capture, expected_calls, selected,  # noqa: F811
):
    gateway, dest, claim, config = registered(repo, monkeypatch, tmp_path)
    day = (NOW-timedelta(hours=97 if scenario=="outside_day" else 72)).date().isoformat()
    stamp = (NOW-detail_age).isoformat() if detail_age is not None else None
    fixture = Fixture(widget={"created_at": day, "published_on": day}, detail={"published": stamp})
    claimant = Claimant(claim)
    with httpx.Client(transport=httpx.MockTransport(fixture.handler)) as client:
        result = collect_reserved_workable_canary(
            claimant=claimant, collector_factory=lambda: WorkableCollector(client, detail_budget=8, clock=lambda: NOW),
            open_repository=lambda: repo, clock=lambda: NOW, publication_config=config if capture else None,
        )
    assert fixture.calls == expected_calls
    assert gateway.append_calls == 0
    assert result["completed"] is True
    assert result.get("publication_selected", 0) == selected
    batch = DailyBatchStore(repo).recover_unresolved(BRIEF.client_id, dest.logical_uri)
    if selected:
        assert batch.selected_count == 1
        proof, = batch.request.employer_publication_proofs
        assert proof.published_at == NOW-detail_age
        assert proof.observed_form_url == URL+"/apply"
    else:
        assert batch is None


def test_cutoff_candidate_cannot_displace_ordinary_native_detail():
    fixture = Fixture()
    old_day = (NOW-timedelta(hours=72)).date().isoformat()
    earlier = {**fixture.row, "shortcode": "WORKABLE002", "created_at": old_day, "published_on": old_day}

    def handler(request):
        if str(request.url) == WIDGET:
            fixture.calls.append(WIDGET)
            return httpx.Response(200, json={"jobs": [earlier, fixture.row]})
        return fixture.handler(request)

    from test_workable_publication_observation import TARGET
    observations = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = WorkableCollector(client, detail_budget=1, clock=lambda: NOW).collect(
            TARGET, publication_observer=observations.append,
        )
    assert fixture.calls == [WIDGET, DETAIL]
    assert result.status.value == "success"
    assert {job.source_job_id for job in result.jobs} == {"WORKABLE001", "WORKABLE002"}
    assert len(observations) == 1 and observations[0].widget_row["shortcode"] == "WORKABLE001"


def test_cutoff_precise_form_cannot_bypass_compacted_prior_delivery(repo, monkeypatch, tmp_path):  # noqa: F811
    gateway, dest, claim, config = registered(repo, monkeypatch, tmp_path)
    # Synthetic retained exact identity from a confirmed historical delivery,
    # with no live/full payload. This is the existing compact ledger schema.
    with repo.connect() as c:
        c.execute(
            "INSERT INTO job_identity_ledger (source,source_board_id,source_job_id,canonical_url,"
            "employer_id,company,first_seen_at,last_seen_at,pruned_at,was_delivered) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("workable", "flosum", "WORKABLE001", URL, None, "Fixture",
             NOW.isoformat(), NOW.isoformat(), NOW.isoformat(), 1),
        )
    day = (NOW-timedelta(hours=72)).date().isoformat()
    fixture = Fixture(widget={"created_at": day, "published_on": day},
                      detail={"published": (NOW-timedelta(hours=72)).isoformat()})
    with httpx.Client(transport=httpx.MockTransport(fixture.handler)) as client:
        report = collect_reserved_workable_canary(
            claimant=Claimant(claim), collector_factory=lambda: WorkableCollector(client, detail_budget=8, clock=lambda: NOW),
            open_repository=lambda: repo, clock=lambda: NOW, publication_config=config,
        )
    assert fixture.calls == [WIDGET, DETAIL, URL]
    assert report["publication_selected"] == 0
    assert gateway.append_calls == 0
    assert DailyBatchStore(repo).recover_unresolved(BRIEF.client_id, dest.logical_uri) is None

MUTATIONS = ["unchanged", "paused", "changed_brief", "changed_plan", "disabled_destination", "lost_reply_then_paused"]


@pytest.mark.parametrize("mutation", MUTATIONS)
def test_independent_reserved_workable_finalizer_rechecks_scope(repo, monkeypatch, tmp_path, mutation):  # noqa: F811
    from job_scout.storage.sqlite import SQLiteRepository

    gateway, dest, claim, config = registered(repo, monkeypatch, tmp_path)
    fixture = Fixture()
    with httpx.Client(transport=httpx.MockTransport(fixture.handler)) as client:
        result = collect_reserved_workable_canary(
            claimant=Claimant(claim),
            collector_factory=lambda: WorkableCollector(client, detail_budget=8, clock=lambda: NOW),
            open_repository=lambda: repo, clock=lambda: NOW, publication_config=config,
        )
    assert result["publication_selected"] == 1
    independent = SQLiteRepository(repo.path, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(BRIEF.client_id, dest.logical_uri)
    assert batch.selected_count == 1
    _check_independent_finalizer(repo, independent, gateway, dest, batch, mutation)


def _check_independent_finalizer(repo, independent, gateway, dest, batch, mutation):  # noqa: F811
    from job_scout.delivery_destinations import ClientSheetDestinationStore
    from job_scout.orchestration.daily_batch import finalize_daily_batch

    if mutation == "lost_reply_then_paused":
        gateway.uncertain = True
        assert finalize_daily_batch(repository=independent, batch_id=batch.batch_id,
                                    sheets_gateway=gateway).status == "failed"
        gateway.uncertain = False

    profiles = ClientDeliveryProfileStore(repo)
    profile = profiles.get(BRIEF.client_id, dest.destination_id)
    profiles.upsert(
        client_id=profile.client_id, destination_id=profile.destination_id,
        sourcing_plan_id="different-plan" if mutation == "changed_plan" else profile.sourcing_plan_id,
        daily_quota=profile.daily_quota, timezone=profile.timezone,
        status="paused" if mutation in {"paused", "lost_reply_then_paused"} else "active",
        delivery_mode="review",
    )
    if mutation == "changed_brief":
        OperatorClientStore(repo).upsert(
            client_id=BRIEF.client_id, display_name="Fixture", destination_id=dest.destination_id,
            destination_name="Fixture destination", sourcing_plan_id=profile.sourcing_plan_id,
            brief=BRIEF.model_copy(update={"notes": "Changed scope fixture"}),
        )
    if mutation == "disabled_destination":
        ClientSheetDestinationStore(repo).disable(BRIEF.client_id, dest.destination_id)
    finished = finalize_daily_batch(repository=independent, batch_id=batch.batch_id,
                                    sheets_gateway=gateway)
    if mutation in {"unchanged", "lost_reply_then_paused"}:
        assert finished.status == "delivered" and gateway.append_calls == 1
    else:
        assert finished.status == "failed" and gateway.append_calls == 0


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub-CI PostgreSQL",
)
@pytest.mark.parametrize("mutation", MUTATIONS)
def test_native_managed_workable_finalizer_scope(migration_database, monkeypatch, tmp_path, mutation):  # noqa: F811
    from test_workable_publication_proof import _stage

    from job_scout.live_runner import run_once
    from job_scout.sourcing_plan import RecentInventorySnapshot
    from job_scout.storage import daily_batches, sqlite
    from job_scout.storage.postgres import PostgresRepository

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Frozen)
    monkeypatch.setattr(sqlite, "datetime", Frozen)
    native = PostgresRepository(migration_database, initialized_only=True)
    gateway, dest, _claim, config = registered(native, monkeypatch, tmp_path)
    job, proof, _ = _stage(native)
    managed = OperatorClientStore(native).get_for_profile(BRIEF.client_id, dest.destination_id)
    snapshot = RecentInventorySnapshot(
        evaluated_at=NOW, retention_hours=config.inventory_retention_hours, jobs=(job,),
    )
    # The reserved collector is intentionally SQLite-only; test native shared
    # preparation and finalization with identical typed proof/scope inputs.
    result = run_once(
        config, repository=native, brief_override=managed.brief,
        plan_id_override=managed.sourcing_plan_id,
        brief_revision_id_override=f"operator-r{managed.brief_revision}",
        brief_sha256_override=managed.brief_sha256, recent_inventory_snapshot=snapshot,
        employer_publication_proofs=(proof,),
    )
    assert result["selected_count"] == 1
    independent = PostgresRepository(migration_database, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(BRIEF.client_id, dest.logical_uri)
    assert batch.selected_count == 1
    _check_independent_finalizer(native, independent, gateway, dest, batch, mutation)
