"""One distinct owner standing setup, no provider or journal writes."""
import base64
import hashlib
import io
import json
import socket
import zipfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from test_headcount_self_service_setup import fixture

from job_scout import headcount_source_only_host as host
from job_scout import headcount_standing_setup as setup
from job_scout.domain.models import SearchBrief
from job_scout.headcount_recurring_registry import bind_recurring_registry
from job_scout.headcount_self_service_scope import open_policy_record
from job_scout.headcount_standing_free_only_policy import CurrentFreeOnlyContinuity
from job_scout.index_journal_genesis import GenesisHeld
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.production_registry import load_production_registry, sha256_json
from job_scout.storage.shared_index_journal import (
    IndexCheckpointPin,
    IndexJournalHeld,
    VerifiedFreeOnlyLedgerObservation,
)
from job_scout.storage.shared_index_quota import ProviderFloor


@pytest.mark.parametrize('case',['success','old_mode','missing_owner','wrong_scope','stale_setup','writer_key',
    'wrong_floor','pending','changed_registry','wrong_scope_recipient','bad_credit','bad_country','bad_remote','bad_freshness'])
def test_protected_standing_setup_prepares_only_exact_encrypted_bundle(tmp_path,case):
    env,now,head,run,key,api_key,recipient,event=fixture(tmp_path)
    env['GITHUB_WORKSPACE']=str(Path(__file__).resolve().parents[1])
    env['GITHUB_TOKEN']='fictional-read-token'
    p=setup.PREFIX
    env.update({p+'_SETUP':'true',p+'_OWNER_ATTESTS':'true',p+'_RECIPIENT':recipient})
    event_data={'inputs':{'headcount_standing_free_only_setup':'true','owner_attests_standing_free_only':'true',
        'private_link_report_recipient':recipient}}
    if case=='old_mode':
        event_data['inputs']['headcount_self_service_setup']='true'
    if case=='wrong_scope_recipient':
        event_data['inputs']['private_link_report_recipient']='not-recipient'
    event.write_text(json.dumps(event_data))
    base=load_production_registry(Path(env['GITHUB_WORKSPACE'])/'config/source_registries/production_active_v1.json')
    base_sha=sha256_json(base.model_dump(mode='json'))
    registry=bind_recurring_registry(base,expected_base_sha256=base_sha,admitted_snapshot=None,mode='core',observed_at=now)
    prefix='JOBSIFT_INDEX_HCL_CONTINUATION'
    payload=json.loads(base64.b64decode(env[prefix+'_MANAGED_BRIEF']))
    if case=='bad_country':
        payload['target_market']['countries']=['Germany']
    if case=='bad_remote':
        payload['work_mode']['unknown_policy']='allow'
    if case=='bad_freshness':
        payload['posting_freshness']['max_age_hours']=96
    brief=SearchBrief.model_validate(payload)
    data=brief.model_dump(mode='json')
    env[prefix+'_MANAGED_BRIEF']=base64.b64encode(json.dumps(data).encode()).decode()
    env[prefix+'_BRIEF_SHA']=provisioning_payload_sha256(data)
    from job_scout.review_evidence import _stable_brief_fingerprint
    env[prefix+'_STABLE_SHA']=_stable_brief_fingerprint(brief)
    config={'version':'jobsift-standing-source-config-v1','source_revision':1,
        'stored_brief_sha256':env[prefix+'_BRIEF_SHA'],'stable_brief_sha256':env[prefix+'_STABLE_SHA'],
        'approved_registry_sha256':registry.approved_registry_sha256,
        'recipient_sha256':hashlib.sha256(recipient.encode()).hexdigest(),'region':'us','max_records':50,
        'output_mode':'private_verified_report'}
    attestation={**setup._ATTEST_FLAGS,'version':'jobsift-standing-free-only-setup-v1',
        'setup_observed_at':(now-timedelta(minutes=31) if case=='stale_setup' else now).isoformat(),
        'key_updated_at':setup.standing.KEY_UPDATE_MINUTE.isoformat(),'provider_records':288,
        'provider_free_limit':100000,'source_revision':1,'source_config_sha256':provisioning_payload_sha256(config),
        'base_registry_sha256':base_sha,'approved_registry_sha256':registry.approved_registry_sha256}
    if case=='wrong_scope': attestation['source_config_sha256']='f'*64
    if case=='changed_registry': attestation['base_registry_sha256']='f'*64
    if case=='bad_credit': attestation['exclusive_job_sift_use']=False
    if case=='writer_key': env['JOBSIFT_INDEX_WRITER_APP_PEM']='synthetic-never-read'
    env[p+'_SETUP_ATTESTATION']=setup._canonical(attestation)
    pin=IndexCheckpointPin('a'*40,'b'*40,'c'*64)
    floor=VerifiedFreeOnlyLedgerObservation(pin.head,
        ProviderFloor(now.date().isoformat(),now.strftime('%Y-%m'),287 if case=='wrong_floor' else 288,3),300,now)
    with patch.object(setup,'verify_source_checkout',return_value=head), \
         patch.object(setup,'verify_manual_owner_run',side_effect=GenesisHeld('fixture') if case=='missing_owner' else None,
                      return_value=(run,head,now.replace(minute=0),now)) as owner, \
         patch.object(setup,'resolve_recurring_predecessor',side_effect=GenesisHeld('fixture') if case=='pending' else None,
                      return_value=(pin,floor)) as read, \
         patch.object(socket.socket,'connect',side_effect=AssertionError('no network')):
        if case=='success':
            envelope,digest=setup.prepare_standing_setup(env,clock=lambda:now)
            owner.assert_called_once(); read.assert_called_once()
            assert read.call_args.kwargs['read_ready_floor'] is True
            assert api_key not in envelope and recipient not in envelope
            assert digest==hashlib.sha256(envelope.encode()).hexdigest()
            bundle=open_policy_record(envelope,checkpoint_key=key,source_head=head)
            source=bundle['source_policy'];cost=bundle['free_only_policy']
            assert source['version']=='jobsift-recurring-source-only-standing-free-v1'
            assert source['account_binding']==cost['account_binding']
            assert source['free_only_policy_sha256']==hashlib.sha256(setup._canonical(cost).encode()).hexdigest()
            assert source['source_config_sha256']==cost['source_config_sha256']==attestation['source_config_sha256']
            assert source['expires_at']==cost['expires_at']==(now+timedelta(days=30)).isoformat()
            assert 'paid_usage_off' not in source and 'profile_control_sha256' not in source
            raw,sha,raw_cost,cost_sha=setup.open_standing_setup_bundle(envelope,
                expected_sha256=digest,checkpoint_key=key,source_head=head)
            assert json.loads(raw)==source and json.loads(raw_cost)==cost
            assert sha==hashlib.sha256(raw).hexdigest() and cost_sha==source['free_only_policy_sha256']
            with pytest.raises(GenesisHeld):
                setup.open_standing_setup_bundle(envelope,expected_sha256='f'*64,checkpoint_key=key,source_head=head)
            scope_run=VerifiedRecurringRun(run,head,now.replace(minute=0),'primary',now)
            account=setup.standing.CurrentRecurringStandingAccountWitness(now,setup.standing.KEY_UPDATE_MINUTE,
                source['environment_id'],True,True,True,True,True)
            source_witness=setup.standing.CurrentRecurringSourceWitness(now,source['source_config_sha256'],
                source['approved_registry_sha256'],source['stored_brief_sha256'],source['stable_brief_sha256'],
                source['source_revision'],source['recipient_sha256'],True,True)
            continuity=CurrentFreeOnlyContinuity(source['account_binding'],setup.standing.KEY_UPDATE_MINUTE,
                source['source_config_sha256'],now,pin.head,floor.floor,300,
                True,True,True,True,True,True,True)
            with (httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as journal,
                  httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as provider,
                  httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False) as employer,
                  patch.object(host,'verify_recurring_run',return_value=scope_run),
                  patch.object(host,'run_recurring_source_only',return_value='fixture') as execute):
                args={'env':{},'account_witness':account,'source_witness':source_witness,'registry':registry,
                    'brief':brief,'journal_client':journal,'provider_client':provider,'employer_client':employer,
                    'installation_token':'fictional-token','account_key':api_key,'checkpoint_key':key,
                    'recipient':recipient,'authorize':lambda *_:True,'clock':lambda:now,
                    'free_only_continuity':continuity,'standing_setup_bundle':envelope,'standing_setup_bundle_sha256':digest}
                assert host.run_protected_source_only(**args)=='fixture'
                execute.assert_called_once()
                with pytest.raises(IndexJournalHeld):
                    host.run_protected_source_only(**(args|{'raw_policy':raw}))
                with pytest.raises(IndexJournalHeld):
                    host.run_protected_source_only(**(args|{'free_only_continuity':None}))
                execute.assert_called_once()
                # Historical setup bytes are immutable, and only the separate owner-pinned
                # verified binding admits the actual new runtime head. No head substitution.
                from job_scout import headcount_standing_runtime_binding as binding
                new_run=VerifiedRecurringRun(run+1,'e'*40,scope_run.original_hour,'primary',now)
                buffer=io.BytesIO()
                with zipfile.ZipFile(buffer,'w') as archive:
                    archive.writestr('jobsift-standing-free-only.enc', envelope)
                    archive.writestr('jobsift-standing-free-only.sha256', digest)
                setup_zip=buffer.getvalue()
                setup_zip_sha=hashlib.sha256(setup_zip).hexdigest()
                binding_record={'version':'jobsift-standing-runtime-binding-v1','repository_id':setup.standing.REPOSITORY_ID,
                    'owner_id':setup.standing.OWNER_ID,'setup_workflow':binding.SETUP_WORKFLOW,'setup_run_id':run,
                    'setup_head':head,'setup_artifact_id':123,'setup_archive_sha256':setup_zip_sha,'bundle_sha256':digest,
                    'source_policy_sha256':sha,'cost_policy_sha256':cost_sha,'runtime_head':new_run.head,
                    'setup_environment_id':source['environment_id'],'runtime_environment_id':999,
                    'runtime_environment_sha256':'1'*64,'journal_rules_sha256':'2'*64,
                    'runtime_workflow':setup.standing.WORKFLOW,'runtime_ref':'refs/heads/main','operation':'source_only',
                    'owner_covenant':'exclusive-free-only-maintain-protection-pause-on-change-v1','daily_usage_check':'one-zero-record-per-utc-day-same-month',
                    'issued_at':now.isoformat(),'expires_at':(now+timedelta(days=1)).isoformat()}
                raw_binding=binding._canonical(binding_record)
                raw_binding_sha=hashlib.sha256(raw_binding).hexdigest()
                metadata={'id':run,'run_attempt':1,'event':'workflow_dispatch','path':binding.SETUP_WORKFLOW,
                    'head_branch':'main','head_sha':head,'status':'completed','conclusion':'success',
                    'repository':{'id':setup.standing.REPOSITORY_ID},'actor':{'id':setup.standing.OWNER_ID},
                    'triggering_actor':{'id':setup.standing.OWNER_ID},
                    'created_at':(now-timedelta(minutes=2)).isoformat(),'updated_at':now.isoformat()}
                artifact_metadata={'id':123,'name':'jobsift-standing-free-only-setup','digest':'sha256:'+setup_zip_sha,
                    'created_at':(now-timedelta(minutes=1)).isoformat(),
                    'workflow_run':{'id':run,'repository_id':setup.standing.REPOSITORY_ID,
                    'head_repository_id':setup.standing.REPOSITORY_ID,'head_branch':'main','head_sha':head}}
                with patch.object(binding,'_api',side_effect=[metadata,artifact_metadata]):
                    receipt,receipt_digest=binding.prepare_runtime_binding_receipt(raw=raw_binding,
                        expected_sha256=raw_binding_sha,bundle_sha256=digest,
                        run=binding.VerifiedRuntimeBindingSetupRun(run+1,new_run.head,new_run.original_hour,now),now=now,
                        client=journal,token='fixture',authorize=lambda *_:True,checkpoint_key=key,setup_archive=setup_zip)
                with patch.object(host,'verify_recurring_run',return_value=new_run), \
                     patch.object(binding,'_api',side_effect=AssertionError('no historical fetch')):
                    with pytest.raises(IndexJournalHeld): host.run_protected_source_only(**args)
                    bound=args|{'account_witness':replace(account,environment_id=999),
                                'runtime_binding_receipt':receipt,'runtime_binding_sha256':receipt_digest,
                                'authorize_runtime_binding':lambda *_:True}
                    assert host.run_protected_source_only(**bound)=='fixture'
                    assert execute.call_args.kwargs['scope'].run is new_run
                    with pytest.raises(IndexJournalHeld): host.run_protected_source_only(**(bound|{'account_witness':account}))
                    with pytest.raises(IndexJournalHeld):
                        host.run_protected_source_only(**(bound|{'authorize_runtime_binding':lambda *_:False}))
                assert execute.call_count==2
            # Run the actual owner-only one-time issuer from a distinct existing
            # protected setup event, with no fake recurring source run identity.
            from job_scout import headcount_standing_runtime_custody as custody_module
            from job_scout import headcount_standing_runtime_setup as issuer
            config={'version':'jobsift-standing-runtime-binding-setup-v2','setup_run_id':run,
                'setup_artifact_id':123,'setup_head':head,'setup_archive_sha256':setup_zip_sha,
                'runtime_head':new_run.head,'runtime_environment_id':32448480455,
                'owner_covenant':'exclusive-free-only-maintain-protection-pause-on-change-v1','daily_usage_check':'one-zero-record-per-utc-day-same-month','expires_at':(now+timedelta(days=1)).isoformat()}
            config_raw=binding._canonical(config).decode()
            event.write_text(json.dumps({'inputs':{'headcount_standing_runtime_binding_setup':'true'}}))
            env2={k:v for k,v in env.items() if k!='HEADCOUNTLABS_API_KEY'}
            env2.update({'GITHUB_SHA':new_run.head,issuer.PREFIX+'_MODE':'true',issuer.PREFIX:config_raw,
                         issuer.PREFIX+'_SHA':hashlib.sha256(config_raw.encode()).hexdigest()})
            # A legacy or mixed record must not silently regain caller-supplied config authority.
            for invalid_config in (config|{'version':'jobsift-standing-runtime-binding-setup-v1'},
                                   config|{'source_config_sha256':source['source_config_sha256']}):
                invalid_raw=binding._canonical(invalid_config).decode()
                with pytest.raises(GenesisHeld):
                    issuer._setup_inputs(env2|{issuer.PREFIX:invalid_raw,
                        issuer.PREFIX+'_SHA':hashlib.sha256(invalid_raw.encode()).hexdigest()})
            with patch.object(issuer,'verify_source_checkout',return_value=new_run.head), \
                 patch.object(issuer,'verify_manual_owner_run',return_value=(run+1,new_run.head,new_run.original_hour,now)), \
                 patch.object(binding,'_api',side_effect=[metadata,artifact_metadata]), \
                 patch.object(custody_module,'read_runtime_environment_metadata',return_value='1'*64), \
                 patch.object(custody_module,'_exact_writer_rules',return_value='2'*64):
                (issued_receipt,issued_digest),(original,original_digest),derived_source_config_sha=issuer.prepare_from_owner_run(
                    env2,clock=lambda:now,download=lambda *_:setup_zip)
                assert original==envelope and original_digest==digest
                assert derived_source_config_sha==source['source_config_sha256']
                assert binding.open_runtime_binding_receipt(envelope=issued_receipt,expected_sha256=issued_digest,
                    bundle_sha256=original_digest,run=new_run,now=now,checkpoint_key=key,
                    authorize=lambda *_:True).runtime_environment_id==32448480455
            # Actual standing host uses the prepared owner receipt, effective key,
            # current environment identity and actual current ledger witness. It
            # never mints a fresh no-shadow or provider-billing assertion.
            from job_scout import headcount_standing_runtime_runner as runtime
            runtime_env={**env2,'JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED':'true','JOBSIFT_NEON_TRANSFER_GUARD':'true',
                'HEADCOUNTLABS_API_KEY':api_key,'JOBSIFT_INDEX_HCL_RUNTIME_BINDING_RECEIPT':issued_receipt,
                'JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA':issued_digest,'JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP':original,
                'JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP_SHA':original_digest,
                'JOBSIFT_INDEX_HCL_RUNTIME_RECIPIENT':recipient,'JOBSIFT_INDEX_HCL_RUNTIME_SOURCE_CONFIG_SHA':source['source_config_sha256']}
            with patch.object(runtime,'verify_source_checkout',return_value=new_run.head), \
                 patch.object(host,'verify_recurring_run',return_value=new_run), \
                 patch.object(runtime,'verify_runtime_environment',return_value=custody_module.VerifiedRuntimeEnvironment(
                     new_run,custody_module.RUNTIME_ID,now,issued_digest,'1'*64)), \
                 patch.object(runtime,'_install_token',return_value='fixture-writer'), \
                 patch.object(runtime,'_api') as revoke, \
                 patch.object(custody_module,'_exact_writer_rules',return_value='2'*64), \
                 patch.object(custody_module,'resolve_recurring_predecessor',return_value=(pin,floor)), \
                 patch.object(host,'run_recurring_source_only',return_value='actual-host-fixture') as execution:
                assert runtime.run_standing_runtime(runtime_env,clock=lambda:now)=='actual-host-fixture'
                actual_scope=execution.call_args.kwargs['scope']
                assert actual_scope.run is new_run and actual_scope.runtime_custody.environment_id==custody_module.RUNTIME_ID
                assert actual_scope.sole_account_consumer_verified is False and actual_scope.paid_usage_off_verified is False
                revoke.assert_called_once()
                assert revoke.call_args.args[2:] == ('DELETE','/installation/token')
            with patch.object(issuer,'verify_manual_owner_run',side_effect=AssertionError('must not read')), pytest.raises(GenesisHeld):
                issuer.prepare_from_owner_run(env2|{'HEADCOUNTLABS_API_KEY':'fake'},clock=lambda:now)
        else:
            with pytest.raises((GenesisHeld,ValueError)):
                setup.prepare_standing_setup(env,clock=lambda:now)
            if case not in {'wrong_floor','pending'}: read.assert_not_called()
