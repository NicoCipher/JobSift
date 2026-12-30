"""Prepared auto-proof consumer on the existing inventory timer, no real Sheet."""
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import test_mixed_publication_preparation as fixture
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401

from job_scout import (
    delivery_profiles,
    inventory_refresh,
    live_runner,
    pending_auto_proofs,
    profile_delivery_runner,
)
from job_scout.orchestration import daily_batch as delivery
from job_scout.storage import daily_batches, sqlite
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.refresh_schedule import InventoryRefreshScheduleStore
from job_scout.storage.sqlite import SQLiteRepository


@pytest.mark.parametrize("scenario",["ordinary","near_cutoff_baseline","near_cutoff_idle","lost_append","mode_changed"])
def test_existing_no_work_tick_then_eligible_scheduled_consumer(repo,monkeypatch,tmp_path,scenario):  # noqa: F811
    brief,sheet,dest,grant=fixture.mixed_setup(repo,monkeypatch,tmp_path,cap=3)
    profile_store=delivery_profiles.ClientDeliveryProfileStore(repo)
    profile=profile_store.get(brief.client_id,dest.destination_id)
    profile_store.upsert(client_id=profile.client_id,destination_id=profile.destination_id,
        sourcing_plan_id=profile.sourcing_plan_id,daily_quota=profile.daily_quota,timezone=profile.timezone,status="active",delivery_mode="auto")
    prepared_at=NOW+timedelta(minutes=43)
    clock={"now":prepared_at}
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock["now"].astimezone(tz) if tz else clock["now"].replace(tzinfo=None)
    for module in (daily_batches,sqlite,live_runner,delivery_profiles):monkeypatch.setattr(module,"datetime",Clock)
    near_cutoff=scenario!="ordinary"
    published=prepared_at-(timedelta(hours=71,minutes=45) if near_cutoff else timedelta(hours=1))
    monkeypatch.setattr(fixture,"GEM_PAYLOAD",{**fixture.GEM_PAYLOAD,"created_at":(published-timedelta(hours=1)).isoformat(),
        "first_published_at":published.isoformat(),"updated_at":prepared_at.isoformat()})
    grant=replace(grant,expires_at=prepared_at+timedelta(hours=1),config=replace(grant.config,prepare_for_auto_profile=True))
    result=fixture.discover(repo,monkeypatch,tmp_path,brief,grant,scenario="gem_only",at=prepared_at)
    batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
    assert batch is not None and batch.selected_count==1 and sheet.append_calls==0, result
    InventoryRunStore(repo)
    schedule=InventoryRefreshScheduleStore(repo)
    first=NOW+timedelta(minutes=19)
    initial=schedule.next_due(now=first)
    assert schedule.mark_completed(cohort=initial.cohort,completed_at=first)
    clock["now"]=NOW+timedelta(minutes=49)
    idle=inventory_refresh.prepare_scheduled_cohort(repository=repo,now=clock["now"])
    assert not idle["should_run"] and "proof_receipt_due" not in idle and sheet.append_calls==0
    if scenario=="mode_changed":
        with repo.connect() as connection:
            connection.execute("UPDATE client_delivery_profiles SET delivery_mode='review' WHERE client_id=? AND destination_id=?",(brief.client_id,dest.destination_id))
    opted=inventory_refresh.prepare_scheduled_cohort(repository=repo,now=clock["now"],check_auto_proof_receipts=True)
    assert opted["proof_receipt_due"]==(scenario!="mode_changed")
    # Exercise the actual PG-selected schedule-prepare CLI against the same
    # prepared receipt. The constructor spy models only the chosen mode; the
    # real one-bit receipt query and authoritative schedule store still run.
    import json
    import sys

    from job_scout.storage import refresh_schedule

    seen=[]
    def schedule_repository(path, *, initialized_only=False):
        assert path==Path(repo.path)
        seen.append(initialized_only)
        return repo
    due_path,recovery_path=tmp_path/"cli-due.json",tmp_path/"cli-recovery.json"
    with monkeypatch.context() as mp:
        mp.setenv("JOBSIFT_PERSISTENCE_BACKEND","postgres")
        mp.setattr(inventory_refresh,"create_repository",schedule_repository)
        mp.setattr(refresh_schedule,"datetime",Clock)
        mp.setattr(sys,"argv",["inventory_refresh","schedule-prepare","--database",str(repo.path),
            "--output",str(due_path),"--recovery-output",str(recovery_path),"--check-auto-proof-receipts"])
        inventory_refresh.main()
    assert seen==[True]
    assert json.loads(due_path.read_text())=={key:value for key,value in opted.items() if key!="recovery"}
    assert json.loads(recovery_path.read_text())==opted["recovery"] and sheet.append_calls==0
    if scenario in {"near_cutoff_idle","lost_append","mode_changed"}:
        independent=repo if repo.remote_url else SQLiteRepository(repo.path,initialized_only=True)
        if scenario=="lost_append":sheet.uncertain=True
        outcome=pending_auto_proofs.consume_pending_auto_proofs(independent,
            gateway_factory=(lambda:pytest.fail("paused/review scope did not need a gateway")) if scenario=="mode_changed" else lambda:sheet)
        if scenario=="mode_changed":
            assert outcome["considered"]==0 and sheet.append_calls==0
            return
        assert outcome["considered"]==1 and sheet.append_calls==1
        assert outcome["delivered_receipts"]==int(scenario=="near_cutoff_idle")
        assert pending_auto_proofs.has_pending_auto_proofs(independent)==(scenario=="lost_append")
        if scenario=="near_cutoff_idle":
            assert pending_auto_proofs.consume_pending_auto_proofs(independent,gateway_factory=lambda:pytest.fail("duplicate idle gateway"))["considered"]==0
    clock["now"]=NOW+timedelta(hours=1,minutes=19)
    next_due=inventory_refresh.prepare_scheduled_cohort(repository=repo,now=clock["now"])
    assert next_due["should_run"]
    monkeypatch.setattr(profile_delivery_runner,"create_repository",lambda *_a,**_k:repo)
    for module in (live_runner,delivery,profile_delivery_runner):monkeypatch.setattr(module,"GoogleSheetsGateway",lambda:sheet)
    profile_delivery_runner.run_active_profiles(database_path=Path(repo.path),plan_dir=tmp_path,reports_dir=tmp_path)
    assert sheet.append_calls==(0 if scenario=="near_cutoff_baseline" else 1)
    if scenario!="near_cutoff_baseline":assert DailyBatchStore(repo).get(batch.batch_id).status=="delivered"


def test_idle_workflow_reuses_existing_timer_and_lock_without_collection():
    text=Path(".github/workflows/refresh-live-inventory.yml").read_text()
    assert text.count('cron: "19,49 * * * *"')==1
    idle=text.split("  consume-prepared-auto-proof:",1)[1].split("  operator-snapshot:",1)[0]
    assert "needs.plan.outputs.should_run == 'false'" in idle
    assert "needs.plan.outputs.proof_receipt_due == 'true'" in idle
    assert "vars.JOBSIFT_SCHEDULED_PUBLICATION_ENABLED == 'true'" in idle
    assert "group: jobsift-client-delivery-mutation" in idle
    assert "python -m job_scout.pending_auto_proofs" in idle
    for forbidden in ("fan-in", "inventory_refresh", "profile_delivery_runner", "source-discovery"):
        assert forbidden not in idle


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",reason="native disposable PostgreSQL CI only")
@pytest.mark.parametrize("scenario",["near_cutoff_idle","lost_append"])
def test_native_pending_auto_proof_receipt_consumer(migration_database,monkeypatch,tmp_path,scenario):  # noqa: F811
    from job_scout.storage.postgres import PostgresRepository

    native = PostgresRepository(migration_database, initialized_only=True)
    # The actual discovery entrypoint must reopen the same disposable native
    # repository containing the registered fixture, not the default SQLite path.
    monkeypatch.setattr(fixture.source_discovery, "create_repository", lambda _: native)
    test_existing_no_work_tick_then_eligible_scheduled_consumer(native,monkeypatch,tmp_path,scenario)
