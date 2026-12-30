"""Synthetic owner-policy and authorization proof; no network or external services."""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from job_scout import headcount_self_service_scope as scope
from job_scout.index_journal_genesis import GenesisHeld
from job_scout.storage.shared_index_journal import IndexCheckpointPin


def policy_fixture(now, *, head='c'*40, recipient='synthetic-recipient'):
    key=b'k'*32
    api_key='synthetic-headcount'
    pin=IndexCheckpointPin('a'*40,'b'*40,'d'*64)
    run=scope.VerifiedManualContinuationRun(12345,head,now.replace(minute=0,second=0,microsecond=0),now,pin)
    stored,stable,profile='e'*64,'f'*64,'1'*64
    policy={'version':'jobsift-owner-source-self-service-v1','repository_id':int(scope.REPOSITORY_ID),
        'owner_id':int(scope.OWNER_ID),'workflow':scope.WORKFLOW,'ref':'refs/heads/main','approved_head':head,
        'runtime_environment_id':scope.RUNTIME_ENVIRONMENT_ID,'baseline_run_id':scope.BASELINE_RUN_ID,
        'baseline_head':scope.BASELINE_HEAD,'baseline_at':scope.BASELINE_AT.isoformat(),'journal_root':scope.FIRST_PIN.head,
        'journal_root_parent':scope.FIRST_PIN.parent,'journal_root_digest':scope.FIRST_PIN.ciphertext_sha256,
        'account_binding':scope.account_binding(key,api_key),'stored_sha256':stored,'stable_sha256':stable,
        'profile_control_sha256':profile,'managed_revision':1,'recipient_sha256':hashlib.sha256(recipient.encode()).hexdigest(),
        'region':'us','max_records':50,'max_list_requests':1,'max_employer_requests':5,'other_sources_held':True,
        'no_paid_usage':True,'sole_account_consumer':True,'no_unjournaled_activity':True,
                'no_unresolved_external_requests':True,'no_credential_shadow':True,'source_only':True,
                'january_migration_mode':'owner_explicit_reset_only_2027-01-01',
        'issued_at':(now-timedelta(minutes=1)).isoformat(),'expires_at':(now+timedelta(hours=1)).isoformat()}
    env={'JOBSIFT_INDEX_HCL_SELF_SERVICE_MODE':'true','JOBSIFT_INDEX_HCL_SELF_SERVICE_OWNER_ATTESTS':'true',
         'JOBSIFT_INDEX_HCL_CONTINUATION_MANAGED_REVISION':'1','JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD':head}
    def pin_policy(value):
        raw=scope.seal_policy_record(value,checkpoint_key=key,source_head=value['approved_head'])
        env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY']=raw
        env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY_SHA']=hashlib.sha256(raw.encode()).hexdigest()
    pin_policy(policy)
    args={"created":now,"stored":stored,"stable":stable,"profile":profile,"recipient":recipient,
          "account_key":api_key,"checkpoint_key":key,"source_head":head,"now":now}
    return env,run,policy,pin_policy,args


def test_self_service_policy_reuses_identity_without_per_run_environment_pins():
    env,run,_,_,args=policy_fixture(datetime(2026,12,28,8,10,tzinfo=UTC))
    assert 'profile_control_sha256' not in env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY']
    managed=scope.verify_self_service_policy(env,run,**args)
    assert managed.run == run and managed.managed_revision == 1
    assert managed.deadline == args['now']+timedelta(minutes=30)
    assert not any(k.endswith(('PIN_HEAD','PIN_PARENT','RUN_ID','CONTINUITY')) for k in env)


@pytest.mark.parametrize('failure',['wrong_key','wrong_recipient','changed_profile','expired','revoked','wrong_head',
                                   'other_sources','no_attestation','mixed_mode','wrong_digest','wrong_quota','old_policy','unreconciled_activity','wrong_source_checkout','overlong_binding','tampered_ciphertext','wrong_decryption_key','plaintext_policy'])
def test_self_service_never_accepts_unapproved_policy(failure):
    now=datetime(2026,12,28,8,10,tzinfo=UTC)
    env,run,policy,pin,args=policy_fixture(now)
    if failure=='wrong_key':args['account_key']='different-key'
    if failure=='wrong_recipient':args['recipient']='different'
    if failure=='changed_profile':args['profile']='2'*64
    if failure=='expired':policy['expires_at']=now.isoformat();pin(policy)
    if failure=='revoked':env.pop('JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY')
    if failure=='wrong_head':policy['approved_head']='2'*40;pin(policy)
    if failure=='other_sources':policy['other_sources_held']=False;pin(policy)
    if failure=='no_attestation':env['JOBSIFT_INDEX_HCL_SELF_SERVICE_OWNER_ATTESTS']='false'
    if failure=='mixed_mode':env['JOBSIFT_INDEX_HCL_CONTINUATION_MODE']='true'
    if failure=='wrong_digest':env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY_SHA']='2'*64
    if failure=='wrong_quota':policy['max_records']=51;pin(policy)
    if failure=='old_policy':policy.pop('no_unjournaled_activity');pin(policy)
    if failure=='unreconciled_activity':policy['no_unresolved_external_requests']=False;pin(policy)
    if failure=='wrong_source_checkout':args['source_head']='2'*40
    if failure=='overlong_binding':policy['expires_at']=(now+timedelta(days=31)).isoformat();pin(policy)
    if failure=='wrong_decryption_key':args['checkpoint_key']=b'x'*32
    if failure=='tampered_ciphertext':
        raw=env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY'];raw=raw[:10]+('A' if raw[10]!='A' else 'B')+raw[11:]
        env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY']=raw
        env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY_SHA']=hashlib.sha256(raw.encode()).hexdigest()
    if failure=='plaintext_policy':
        raw=json.dumps(policy,sort_keys=True,separators=(',',':'),ensure_ascii=True)
        env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY']=raw
        env['JOBSIFT_INDEX_HCL_SELF_SERVICE_POLICY_SHA']=hashlib.sha256(raw.encode()).hexdigest()
    with pytest.raises(GenesisHeld):scope.verify_self_service_policy(env,run,**args)


def test_self_service_requires_real_event_and_owner_gate(tmp_path):
    now=datetime(2026,12,28,8,10,tzinfo=UTC)
    env,run,_,_,_=policy_fixture(now)
    event=tmp_path/'event.json';env['GITHUB_EVENT_PATH']=str(event)
    event.write_text(json.dumps({'inputs':{'headcount_self_service':'true','owner_attests_current_continuity':'true'}}))
    with patch.object(scope,'verify_manual_owner_run',return_value=(run.run_id,run.head,run.original_hour,now)) as owner:
        observed,created=scope.verify_self_service_run(None,env,now=now,predecessor=run.predecessor)
        owner.assert_called_once();assert observed==run and created==now
    with patch.object(scope,'verify_manual_owner_run',side_effect=GenesisHeld('owner approval missing')), pytest.raises(GenesisHeld):
        scope.verify_self_service_run(None,env,now=now,predecessor=run.predecessor)
    event.write_text(json.dumps({'inputs':{'headcount_self_service':'true','owner_attests_current_continuity':'false'}}))
    with patch.object(scope,'verify_manual_owner_run') as owner:
        with pytest.raises(GenesisHeld):scope.verify_self_service_run(None,env,now=now,predecessor=run.predecessor)
        owner.assert_not_called()
