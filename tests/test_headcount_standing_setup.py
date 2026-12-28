"""One distinct owner standing setup, no provider or journal writes."""
import base64
import hashlib
import json
import socket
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
        else:
            with pytest.raises((GenesisHeld,ValueError)):
                setup.prepare_standing_setup(env,clock=lambda:now)
            if case not in {'wrong_floor','pending'}: read.assert_not_called()
