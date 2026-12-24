"""Opted-in verified automatic profiles use one independent writer and bound mode."""
from dataclasses import replace

import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_mixed_publication_preparation import discover, mixed_setup

from job_scout import live_runner
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.orchestration import daily_batch as delivery
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


@pytest.mark.parametrize("scenario", ["ordinary", "lost_append", "pause", "mode_change", "wrong_grant"])
def test_verified_auto_producer_never_writes_and_existing_runner_recovers(repo,monkeypatch,tmp_path,scenario):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path)
    profiles=ClientDeliveryProfileStore(repo)
    profile=profiles.get(brief.client_id,dest.destination_id)
    profiles.upsert(client_id=profile.client_id,destination_id=profile.destination_id,
                    sourcing_plan_id=profile.sourcing_plan_id,daily_quota=profile.daily_quota,
                    timezone=profile.timezone,status="active",delivery_mode="auto")
    config=replace(grant.config,prepare_for_auto_profile=scenario!="wrong_grant")
    grant=replace(grant,config=config)
    if scenario=="wrong_grant":
        from job_scout.deferred_review_store import PrivateReviewUnavailable
        with pytest.raises(PrivateReviewUnavailable):
            discover(repo,monkeypatch,tmp_path,brief,grant,scenario="gem_only")
        assert sheet.append_calls==0
        return
    discover(repo,monkeypatch,tmp_path,brief,grant,scenario="gem_only")
    assert sheet.append_calls==0
    independent=SQLiteRepository(repo.path,initialized_only=True)
    store=DailyBatchStore(independent)
    batch=store.recover_unresolved(brief.client_id,dest.logical_uri)
    assert batch.selected_count==1 and batch.request.managed_proof_delivery_mode=="auto"
    assert not batch.request.include_needs_review
    from job_scout.domain.daily_batch import DailyBatchRequest
    with pytest.raises(ValueError):
        DailyBatchRequest.model_validate(batch.request.model_dump() | {"candidate_job_ids": (*batch.request.candidate_job_ids,"unproved-job")})
    if scenario in {"pause","mode_change"}:
        # Simulate a concurrent mode/status change in disposable storage after
        # the exact immutable receipt has been prepared.
        with independent.connect() as c:
            if scenario=="pause":
                c.execute("UPDATE client_delivery_profiles SET status='paused' WHERE client_id=? AND destination_id=?",(brief.client_id,dest.destination_id))
            else:
                c.execute("UPDATE client_delivery_profiles SET delivery_mode='review' WHERE client_id=? AND destination_id=?",(brief.client_id,dest.destination_id))
        result=delivery.finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet)
        assert result.status=="failed" and sheet.append_calls==0
        return
    if scenario=="lost_append": sheet.uncertain=True
    monkeypatch.setattr(live_runner,"GoogleSheetsGateway",lambda:sheet)
    monkeypatch.setattr(delivery,"GoogleSheetsGateway",lambda:sheet)
    ordinary=replace(config,prepare_for_auto_profile=False)
    def run():
        return live_runner.run_once(ordinary,repository=independent,brief_override=brief,
            plan_id_override=profile.sourcing_plan_id,brief_revision_id_override=batch.request.brief_revision_id,
            brief_sha256_override=batch.request.brief_sha256)
    run()
    assert sheet.append_calls==1
    if scenario=="lost_append": run()
    assert store.get(batch.batch_id).status=="delivered" and sheet.append_calls==1
