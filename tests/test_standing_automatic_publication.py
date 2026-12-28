"""Actual disposable native preparation -> exact standing automatic finalizer target."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
from test_mixed_publication_preparation import discover, mixed_setup

from job_scout import managed_receipt_release as release
from job_scout import managed_recurring_verification as managed
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import OperatorClientStore
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.shared_index_journal import IndexJournalHeld


@pytest.mark.parametrize("case",["valid","no_candidate","review","wrong_destination","wrong_control",
    "wrong_reservation","wrong_action","wrong_run","denied","claim_denied","depleted","expire_claim",
    "expire_authorize","unknown_outcome"])
def test_standing_publication_one_existing_committed_target(repo,monkeypatch,tmp_path,case):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path)
    profiles=ClientDeliveryProfileStore(repo)
    profile=profiles.get(brief.client_id,dest.destination_id)
    profile=profiles.upsert(client_id=profile.client_id,destination_id=profile.destination_id,
        sourcing_plan_id=profile.sourcing_plan_id,daily_quota=10,timezone="UTC",status="active",delivery_mode="auto")
    grant=replace(grant,config=replace(grant.config,quota=1,max_profile_batch_size=1,prepare_for_auto_profile=True),
        provider_boards=(("gem",frozenset({"gem-fixture"})),),reservation_id=str(uuid4()),reservation_sha256="f"*64)
    report,calls=discover(repo,monkeypatch,tmp_path,brief,grant,scenario="gem_only")
    assert report["gem_publication_prepared"]==1 and not sheet.append_calls
    batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
    registry=SimpleNamespace(approved_registry_sha256="a"*64)
    registered=OperatorClientStore(repo).get_for_profile(brief.client_id,dest.destination_id)
    control=recurring_profile_control_sha256(profiles.get(brief.client_id,dest.destination_id),dest.config_sha256)
    prepared=managed._prepared_result(batch=batch,grant=grant,registry=registry,managed=registered,
        destination=dest,control=control,observed=1,sent=len(calls),now=NOW)
    run=VerifiedRecurringRun(123,"b"*40,NOW.replace(minute=0,second=0,microsecond=0),"primary",NOW)
    deadline=min(grant.expires_at,NOW+timedelta(minutes=3))
    target=prepared.native_projection.target
    authority=managed.CurrentStandingAutomaticPublication("c"*64,run.run_id,run.head,run.original_hour,
        grant.client_id,grant.profile_id,dest.destination_id,dest.config_sha256,dest.spreadsheet_id,dest.sheet_id,
        control,registered.brief_revision,registered.brief_sha256,registry.approved_registry_sha256,
        grant.reservation_id,grant.reservation_sha256,str(uuid4()),"d"*64,10,5,NOW,deadline,target.action)
    if case=="no_candidate":
        prepared=managed.ManagedPreparation(1,0,0,delivery_mode="auto")
    elif case=="review":
        prepared=managed.ManagedPreparation(1,2,1,batch.batch_id,batch.generation_id,batch.request.evaluation_id)
    elif case=="wrong_destination":
        authority=replace(authority,spreadsheet_id="wrong")
    elif case=="wrong_control":
        authority=replace(authority,profile_control_sha256="e"*64)
    elif case=="wrong_reservation":
        authority=replace(authority,preparation_reservation_id=str(uuid4()))
    elif case=="wrong_action":
        authority=replace(authority,action="append_one_with_date")
    elif case=="wrong_run":
        authority=replace(authority,run_id=124)
    state={"now":NOW};events=[]
    session=SimpleNamespace(_active=True,_failed=False,_expired=lambda:False,_same_thread=lambda:True,
        _max_leases=64,_leases=42 if case=="depleted" else 10)
    monkeypatch.setattr(managed,"_adapter",SimpleNamespace(get=lambda:session))
    monkeypatch.setattr(managed,"_counted",lambda *_:None)
    def authorize(actual_run,actual_authority,operation,actual_session):
        events.append("authority")
        assert actual_run==run and actual_authority==authority and actual_session is session
        if case=="expire_authorize":
            state["now"]=deadline
        return case!="denied"
    def claim(actual_run,actual_authority,operation,actual_session):
        events.append("claim")
        assert actual_run==run and actual_authority==authority and actual_session is session
        assert operation.batch_id==batch.batch_id and operation.generation_id==batch.generation_id
        if case=="expire_claim":
            state["now"]=deadline
        return case!="claim_denied"
    def writer(*,repository,approval,authorize,clock,native_projection):
        events.append("writer")
        assert native_projection==prepared.native_projection
        assert type(approval) is release.ManagedAutomaticReleaseApproval and approval.expires_at==deadline
        assert approval.action==target.action and authorize(approval)
        assert not authorize(replace(approval,evaluation_id="wrong"))
        return {"confirmed_rows":0 if case=="unknown_outcome" else 1,"append_attempts":1,"replay_appends":0}
    monkeypatch.setattr(release,"release_managed_receipt",writer)
    def invoke():
        return managed._publish_committed_native(repository=repo,prepared=prepared,authority=authority,run=run,
            grant=grant,registry=registry,authorize_publication=authorize,claim_publication=claim,clock=lambda:state["now"])
    if case in {"valid","no_candidate"}:
        outcome=invoke()
        assert outcome.confirmed_rows==(1 if case=="valid" else 0)
        assert events.count("claim")==events.count("writer")==(1 if case=="valid" else 0)
    else:
        with pytest.raises(IndexJournalHeld):
            invoke()
        assert events.count("writer")==int(case=="unknown_outcome")
    assert not sheet.append_calls
