"""Actual scoped native prepared fixture; no new source or release authority."""
import hashlib
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
from test_mixed_publication_preparation import PIN_BOARD, REC_BOARD, TT_BOARD, discover, mixed_setup

from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
from job_scout.managed_receipt_release import (
    ManagedAutomaticReleaseApproval,
    ManagedReleaseApproval,
)
from job_scout.managed_recurring_verification import (
    ManagedPreparation,
    NativeAutomaticPreparation,
    _prepared_result,
)
from job_scout.native_preparation_receipt import (
    NativePreparationReceiptPin,
    open_native_preparation,
    seal_native_preparation,
)
from job_scout.native_prepared_proof import committed_native_projection, native_prepared_proof
from job_scout.native_prepared_release_check import match_current_native_preparation
from job_scout.neon_provider_backed_pilot import ProviderPilotHeld, _candidate_digest, _digest
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.private_link_report import generate_recipient_key, recipient_public_key
from job_scout.storage.daily_batches import DailyBatchStore, _OriginalPublicationHeld
from job_scout.storage.shared_index_journal import IndexJournalHeld


@pytest.mark.parametrize(("source","board"),[("gem","gem-fixture"),("teamtailor",TT_BOARD),
    ("pinpoint",PIN_BOARD),("recruitee",REC_BOARD)])
@pytest.mark.parametrize("mode", ["review", "auto"])
def test_actual_native_preparation_exact_commitment(repo, monkeypatch, tmp_path, source, board, mode):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path)
    profiles=ClientDeliveryProfileStore(repo)
    profile=profiles.get(brief.client_id,dest.destination_id)
    profiles.upsert(client_id=brief.client_id,destination_id=dest.destination_id,
        sourcing_plan_id=profile.sourcing_plan_id,daily_quota=1,timezone="UTC",status="active",delivery_mode=mode)
    grant=replace(grant,config=replace(grant.config,quota=1,max_profile_batch_size=1,prepare_for_auto_profile=mode=="auto"),
        provider_boards=((source,frozenset({board})),),reservation_id=str(uuid4()),reservation_sha256="f"*64)
    report,calls=discover(repo,monkeypatch,tmp_path,brief,grant,
        scenario="gem_only" if source=="gem" else "mixed_recruitee" if source=="recruitee" else "mixed")
    assert report[source+"_publication_prepared"]==1 and len(calls)=={"gem":2,"teamtailor":4,"pinpoint":4,"recruitee":5}[source]
    assert sheet.append_calls==0
    batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
    proof,=batch.request.employer_publication_proofs
    approval_type = ManagedAutomaticReleaseApproval if mode == "auto" else ManagedReleaseApproval
    approval=approval_type(brief.client_id,grant.profile_id,dest.destination_id,dest.config_sha256,
        dest.spreadsheet_id,dest.sheet_id,batch.batch_id,batch.generation_id,batch.request.evaluation_id,
        NOW+timedelta(minutes=20),"append_one")
    args={"batch":batch,"approval":approval,"brief":brief,"expected_revision":1,
        "source":proof.source,"board":proof.board,"posting_id":proof.provider_posting_id,"now":NOW}
    prepared=native_prepared_proof(**args)
    assert prepared.proof_sha256==_digest(proof.model_dump(mode="json"))
    assert prepared.candidate_sha256==_candidate_digest(batch,approval)
    assert prepared.observation_expires_at is None
    assert prepared.deadline==approval.expires_at
    projection=committed_native_projection(
        batch=batch,brief=brief,managed_revision=1,destination=dest,profile_id=grant.profile_id,
        profile_control_sha256=recurring_profile_control_sha256(profiles.get(brief.client_id,dest.destination_id),dest.config_sha256),
        registry_sha256="a"*64,grant=grant,now=NOW,
    )
    # Same result construction called by the admitted recurring producer;
    # the committed batch is real disposable native preparation, not an invented receipt.
    managed = OperatorClientStore(repo).get_for_profile(brief.client_id,dest.destination_id)
    result_args = {"batch":batch, "grant":grant, "registry":SimpleNamespace(approved_registry_sha256="a"*64),
        "managed":managed, "destination":dest, "control":projection.profile_control_sha256, "observed":1,
        "sent":len(calls), "now":NOW}
    result = _prepared_result(**result_args)
    if mode == "auto":
        assert type(result) is NativeAutomaticPreparation
        assert result.native_projection == projection
        assert batch.batch_id not in repr(result) and dest.spreadsheet_id not in repr(result)
    else:
        assert type(result) is ManagedPreparation
        assert not hasattr(result,"native_projection")
    wrong_grant = replace(grant, config=replace(grant.config, prepare_for_auto_profile=mode!="auto"))
    with pytest.raises(IndexJournalHeld):
        _prepared_result(**(result_args | {"grant":wrong_grant}))
    assert projection.proof.candidate_sha256==prepared.candidate_sha256
    assert projection.target.batch_id==batch.batch_id and projection.reservation_id==grant.reservation_id
    assert batch.batch_id not in repr(projection)
    assert match_current_native_preparation(repo,batch,projection,approval,NOW)
    with pytest.raises(ProviderPilotHeld):
        match_current_native_preparation(repo,batch,projection,replace(approval,expires_at=projection.proof.deadline+timedelta(seconds=1)),NOW)
    with pytest.raises(ProviderPilotHeld):
        match_current_native_preparation(repo,batch,replace(projection,profile_control_sha256="c"*64),approval,NOW)
    key=generate_recipient_key()
    public=recipient_public_key(key)
    pin=NativePreparationReceiptPin(123,"d"*40,1,"c"*64,projection.registry_sha256,
        projection.reservation_id,projection.reservation_sha256,projection.profile_control_sha256,
        hashlib.sha256(public.encode()).hexdigest(),NOW,NOW+timedelta(minutes=5),500000)
    with pytest.raises(ProviderPilotHeld):
        seal_native_preparation(pin,projection,public,NOW,0,mode=mode)
    if source!="recruitee":
        with pytest.raises(ProviderPilotHeld):
            seal_native_preparation(pin,replace(projection,proof=replace(projection.proof,
                earliest_publication_at=projection.proof.earliest_publication_at-timedelta(seconds=1))),public,NOW,100,mode=mode)
    sealed=seal_native_preparation(pin,projection,public,NOW,100,mode=mode)
    assert batch.batch_id.encode() not in sealed and dest.spreadsheet_id.encode() not in sealed
    assert open_native_preparation(pin,key,sealed,NOW,mode=mode)==projection
    other_mode = "auto" if mode == "review" else "review"
    from dataclasses import asdict
    wrong_fields = asdict(approval)
    wrong_fields.pop("delivery_mode", None)
    wrong_type = ManagedAutomaticReleaseApproval if mode == "review" else ManagedReleaseApproval
    with pytest.raises(ProviderPilotHeld):
        match_current_native_preparation(repo,batch,projection,wrong_type(**wrong_fields),NOW)
    with pytest.raises(ProviderPilotHeld):
        open_native_preparation(pin,key,sealed,NOW,mode=other_mode)
    with pytest.raises(ProviderPilotHeld):
        seal_native_preparation(pin,projection,public,NOW,100,mode=other_mode)
    for altered in (replace(pin,run_id=124),replace(pin,profile_control_sha256="0"*64)):
        with pytest.raises(ProviderPilotHeld):
            open_native_preparation(altered,key,sealed,NOW,mode=mode)
    with pytest.raises(ProviderPilotHeld):
        open_native_preparation(pin,generate_recipient_key(),sealed,NOW,mode=mode)
    with pytest.raises(ProviderPilotHeld):
        open_native_preparation(pin,key,sealed,projection.proof.deadline,mode=mode)
    if source=="recruitee":
        assert proof.publication_at is None
        assert prepared.earliest_publication_at==proof.earliest_possible
        assert prepared.latest_publication_at==proof.latest_possible
    for change in ({"source":"lever"},{"board":"wrong"},{"posting_id":"wrong"},{"expected_revision":2},
                   {"approval":replace(approval,generation_id="wrong")},
                   {"brief":brief.model_copy(update={"target_roles":["Contradictory"]})},
                   {"now":approval.expires_at}):
        with pytest.raises(ProviderPilotHeld):
            native_prepared_proof(**(args|change))
    if mode == "auto" and source == "gem":
        # Exact disposable legacy layout, matching the historical registered
        # client schema that has no purpose or preview columns.
        columns=("client_id,destination_id,display_name,spreadsheet_id,sheet_id,tab_name,header_json,"
            "header_sha256,column_mapping_json,config_sha256,status,created_at,updated_at")
        with repo.connect() as conn:
            conn.execute(f"CREATE TABLE legacy_destination AS SELECT {columns} FROM client_sheet_destinations")
            conn.execute("DROP TABLE client_sheet_destinations")
            conn.execute("ALTER TABLE legacy_destination RENAME TO client_sheet_destinations")
            conn.execute("CREATE UNIQUE INDEX legacy_dest_identity ON client_sheet_destinations(client_id,destination_id)")
    if mode == "auto":
        # Verify the same loaded record under the finalizer's actual write lock.
        with repo.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            DailyBatchStore._verify_managed_publication_scope(conn,batch.request,
                expected_profile_control_sha256=projection.profile_control_sha256)
    profiles.update_controls(profiles.get(brief.client_id,dest.destination_id),daily_quota=2)
    if mode == "auto":
        with repo.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            with pytest.raises(_OriginalPublicationHeld,match="automatic controls changed"):
                DailyBatchStore._verify_managed_publication_scope(conn,batch.request,
                    expected_profile_control_sha256=projection.profile_control_sha256)
        final = finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=sheet,
            expected_generation_id=batch.generation_id,expected_profile_control_sha256=projection.profile_control_sha256)
        assert final.status != "delivered"
        assert sheet.append_calls == 0
    with pytest.raises(ProviderPilotHeld):
        match_current_native_preparation(repo,batch,projection,approval,NOW)
    assert sheet.append_calls==0
