"""Protected owner January migration-only entrypoint; synthetic wire, no egress."""
import base64
import hashlib
import json
import os
import socket
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from test_headcount_first_journal_run import Fixture
from test_shared_index_reset_migration import JAN, seed_december

from job_scout import headcount_first_journal_run as runner
from job_scout import headcount_manual_continuation_scope as scope
from job_scout import headcount_self_service_scope as self_scope
from job_scout import private_link_report as crypto
from job_scout.domain.models import SearchBrief
from job_scout.headcount_usage_fields import _TIME_BASIS, _month_reset
from job_scout.index_journal_genesis import GenesisHeld
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_checkpoint_encryption import (
    open_counter_checkpoint,
    seal_counter_checkpoint,
)
from job_scout.storage.shared_index_counter_snapshot import decode_counter_checkpoint
from job_scout.storage.shared_index_journal import (
    JOURNAL_REF,
    REPOSITORY_ID,
    IndexCheckpointRecord,
    IndexJournalHeld,
)
from job_scout.storage.shared_index_reset_migration import VerifiedResetMigrationWitness


class MigrationFixture(Fixture):
    witness = None

    def authorize_checkpoint(self, pin, *, operation):
        if operation == "migrate_v2_after_reset":
            return type(self.witness) is VerifiedResetMigrationWitness and pin == self.witness.predecessor
        return super().authorize_checkpoint(pin, operation=operation)


@pytest.mark.parametrize("case",["success","early","pending","wrong_header","mismatched_input","no_owner_attestation"])
def test_owner_migration_only_actual_source_entrypoint(tmp_path, case):
    now = JAN - timedelta(days=1) if case == "early" else JAN
    key = b"synthetic" * 3 + b"12345"
    fixture = MigrationFixture(key)
    fixture.record=IndexCheckpointRecord("a"*40,"b"*40,seal_counter_checkpoint(
        decode_counter_checkpoint(seed_december(pending=case=="pending")), key=key,
        repository_id=REPOSITORY_ID,ref=JOURNAL_REF,parent="b"*40))
    run=scope.VerifiedManualContinuationRun(123,"c"*40,now.replace(minute=0),now,fixture.pin())
    brief=SearchBrief.model_validate({"client_id":"synthetic","target_roles":["Software Engineer"],
        "target_market":{"countries":["United States"],"intent":"must","unknown_policy":"review"},
        "work_mode":{"modes":["remote"],"intent":"must","unknown_policy":"review"},
        "posting_freshness":{"max_age_hours":72,"unknown_policy":"reject"}})
    payload=brief.model_dump(mode="json")
    stored=provisioning_payload_sha256(payload)
    stable=_stable_brief_fingerprint(brief)
    profile="e"*64
    public=crypto.recipient_public_key(crypto.generate_recipient_key())
    policy=self_scope.build_self_service_policy(source_head=run.head,stored=stored,stable=stable,profile=profile,
        revision=1,recipient=public,account_key="synthetic-key",checkpoint_key=key,
        issued_at=now-timedelta(minutes=1),expires_at=now+timedelta(hours=1))
    encrypted=self_scope.seal_policy_record(policy,checkpoint_key=key,source_head=run.head)
    event=tmp_path/"event.json"
    event.write_text(json.dumps({"inputs":{"headcount_self_service":"true",
        "owner_attests_current_continuity":"false" if case=="no_owner_attestation" else "true",
        "headcount_january_reset_migration":"false" if case=="mismatched_input" else "true"}}))
    prefix="JOBSIFT_INDEX_HCL_CONTINUATION"
    env={"RUNNER_TEMP":str(tmp_path),"GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
        "GITHUB_REPOSITORY":"NicoCipher/JobSift","GITHUB_REPOSITORY_ID":"1356268330","GITHUB_REPOSITORY_OWNER":"NicoCipher",
        "GITHUB_WORKFLOW":"Review source search","GITHUB_WORKFLOW_REF":"NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main",
        "GITHUB_REF":"refs/heads/main","GITHUB_SHA":run.head,"GITHUB_WORKFLOW_SHA":run.head,"GITHUB_RUN_ID":str(run.run_id),
        "GITHUB_RUN_ATTEMPT":"1","GITHUB_EVENT_PATH":str(event),prefix+"_MODE":"false",
        "JOBSIFT_INDEX_HCL_FIRST_MODE":"false","JOBSIFT_INDEX_HCL_JANUARY_MIGRATION":"true",
        prefix+"_MANAGED_BRIEF":base64.b64encode(json.dumps(payload).encode()).decode(),
        prefix+"_BRIEF_SHA":stored,prefix+"_STABLE_SHA":stable,prefix+"_PROFILE_SHA":profile,prefix+"_MANAGED_REVISION":"1",
        "JOBSIFT_INDEX_JOURNAL_AEAD_KEY":base64.b64encode(key).decode(),"HEADCOUNTLABS_API_KEY":"synthetic-key",
        "JOBSIFT_INDEX_HCL_SELF_SERVICE_MODE":"true","JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD":run.head,
        "JOBSIFT_INDEX_HCL_SELF_SERVICE_OWNER_ATTESTS":"true","JOBSIFT_INDEX_HCL_SELF_SERVICE_RECIPIENT":public,
        "JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY":encrypted,
        "JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY_SHA":hashlib.sha256(encrypted.encode()).hexdigest()}
    calls=[]
    def handler(_transport, request):
        calls.append(request.url.path)
        assert request.url.host=="api.headcountlabs.com" and request.url.path=="/v1/usage/analytics"
        assert fixture.creations==1
        headers={"content-type":"application/json","X-Data-Requests-Window":"day","X-Data-Requests-Used":"1",
            "X-Data-Requests-Limit":"1000","X-Data-Requests-Remaining":"999","X-Data-Records-Used":"3",
            "X-Data-Records-Limit":"100000","X-Data-Records-Remaining":"99997","X-Data-Records-Charged":"0",
            "X-Data-Records-Reset":(now if case=="wrong_header" else _month_reset(now)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        body={"query_timestamp":now.isoformat(),"time_basis":_TIME_BASIS,"group_by":None,"data":[]}
        return httpx.Response(200,headers=headers,stream=httpx.ByteStream(json.dumps(body).encode()))
    def writer(_client,_token,_run,pin,operation,*args,reset_witness=None):
        if operation=="migrate_v2_after_reset":
            assert fixture.creations==2 and reset_witness.predecessor == pin
            assert reset_witness.source_continuity_sha256==env["JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY_SHA"]
            fixture.witness=reset_witness
        else:
            assert reset_witness is None
        return fixture
    owner=(run.run_id,run.head,run.original_hour,now)
    with patch.dict(os.environ,{},clear=True),patch.object(socket.socket,"connect",side_effect=AssertionError("no network")), \
         patch("socket.getaddrinfo",side_effect=AssertionError("no DNS")),patch.object(httpx.HTTPTransport,"handle_request",handler), \
         patch.object(runner,"verify_source_checkout",return_value=run.head),patch.object(runner,"verify_manual_owner_run",return_value=owner), \
         patch.object(self_scope,"verify_manual_owner_run",return_value=owner),patch.object(runner,"_install_token",return_value="ghs_synthetic"), \
         patch.object(runner,"_verify_rules"),patch.object(runner,"_api"),patch.object(runner,"_writer",side_effect=writer), \
         patch.object(runner,"resolve_recurring_predecessor",side_effect=lambda *_a,**_k:fixture.pin()):
        summary={}
        if case=="success":
            assert runner._source(env,summary_out=summary,clock=lambda:now) is False
            assert summary=={"january_migration_confirmed":1}
            assert calls==["/v1/usage/analytics"] and fixture.creations==3
            rows=open_counter_checkpoint(fixture.record.ciphertext,key=key,repository_id=REPOSITORY_ID,
                ref=JOURNAL_REF,parent=fixture.record.parent)
            state=json.loads(next(r.crawl_id for r in rows if r.query_id=="__state__"))
            assert state["version"]==2 and state["provider_records"]==3 and state["hcl_requests"]==1
            with pytest.raises((GenesisHeld,IndexJournalHeld)):
                runner._source(env,clock=lambda:now)
            assert calls==["/v1/usage/analytics"] and fixture.creations==3
        else:
            with pytest.raises((GenesisHeld,IndexJournalHeld)):
                runner._source(env,summary_out=summary,clock=lambda:now)
            assert not summary and fixture.witness is None
            assert calls==(["/v1/usage/analytics"] if case=="wrong_header" else [])
            assert fixture.creations==(1 if case=="wrong_header" else 0)
    assert not Path(tmp_path,"jobsift-continuation-managed-delivery.enc").exists()


def test_host_migration_operation_is_not_ordinary_writer_authority(monkeypatch):
    from dataclasses import replace

    from test_shared_index_reset_migration import bootstrap

    from job_scout.storage.shared_index_github_hosted import (
        IndexGitHubHostedTransport,
        VerifiedIndexHostedWriter,
        VerifiedIndexResetMigrationWriter,
    )

    fixture,_,_,witness=bootstrap(monkeypatch)
    pin=fixture.pin()
    token="ghs_fixture"
    expiry=JAN+timedelta(minutes=2)
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as client:
        common=(pin,"migrate_v2_after_reset",123,"c"*40,hashlib.sha256(token.encode()).hexdigest(),
            client._transport,JAN,expiry,True,True,True)
        def adapter(proof):
            return IndexGitHubHostedTransport(proof=proof,token=token,client=client,clock=lambda:JAN)
        ordinary=VerifiedIndexHostedWriter(*common)
        with pytest.raises(IndexJournalHeld):
            adapter(ordinary).authorize_checkpoint(pin,operation="migrate_v2_after_reset")
        valid=VerifiedIndexResetMigrationWriter(*common,reset_witness=witness)
        assert adapter(valid).authorize_checkpoint(pin,operation="migrate_v2_after_reset")
        for invalid in (replace(valid,reset_witness=None),
                        replace(valid,reset_witness=replace(witness,no_unresolved_prior_egress=False)),
                        replace(valid,reset_witness=replace(witness,source_continuity_sha256="0"*64)),
                        replace(valid,exact_owner_run_verified=False),
                        replace(valid,verified_at=JAN-timedelta(days=1))):
            with pytest.raises(IndexJournalHeld):
                adapter(invalid).authorize_checkpoint(pin,operation="migrate_v2_after_reset")
        with pytest.raises(IndexJournalHeld):
            adapter(replace(valid,operation="charge")).authorize_checkpoint(pin,operation="charge")
