"""Exercise native reserved collection, exact form requests and real shared preparation."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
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
    "expired_before_form", "throttled", "unconfirmed", "paused", "auto", "missing_grant",
    "wrong_digest", "profile_paused_in_form", "clock_rollback", "native_budget", "wrong_database",
])
def test_reserved_canary_exact_proof_uses_existing_prepare_only(repo, monkeypatch, tmp_path, scenario):  # noqa: F811
    gateway, dest, claim, config = registered(
        repo, monkeypatch, tmp_path, cap=3 if scenario in {"cap", "native_budget"} else 4,
        profile_status="paused" if scenario == "paused" else "active",
        mode="auto" if scenario == "auto" else "review",
    )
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
    if scenario == "success":
        assert fixture.calls == [WIDGET, DETAIL, URL, URL+"/apply"]
        assert len(opened) == 1 and len(claimant.confirmed) == 1
        assert result["authorized_employer_requests"] == 4
        assert result["publication_action"] == "prepared"
        assert result["publication_verified"] == result["publication_selected"] == 1
        assert batch.selected_count == 1 and len(batch.request.employer_publication_proofs) == 1
        assert batch.request.employer_publication_proofs[0].observed_form_url == URL+"/apply"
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
