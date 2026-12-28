"""A historical setup is not authorization for a changed runtime head."""
import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from job_scout import headcount_standing_runtime_binding as binding
from job_scout.index_recurring_run_scope import (
    OWNER_ID,
    REPOSITORY_ID,
    WORKFLOW,
)
from job_scout.storage.shared_index_journal import IndexJournalHeld


def data():
    now = datetime(2026, 12, 28, 20, 30, tzinfo=UTC)
    run = binding.VerifiedRuntimeBindingSetupRun(99, 'b'*40, now.replace(minute=0), now)
    record = {'version': 'jobsift-standing-runtime-binding-v1','repository_id': REPOSITORY_ID,
        'owner_id': OWNER_ID,'setup_workflow': binding.SETUP_WORKFLOW,'setup_run_id': 10,
        'setup_head': 'a'*40,'setup_artifact_id': 11,'setup_archive_sha256': 'c'*64,
        'bundle_sha256': 'd'*64, 'source_policy_sha256': 'e'*64,'cost_policy_sha256': 'f'*64,
        'runtime_environment_sha256':'1'*64,'journal_rules_sha256':'2'*64,
        'runtime_head': run.head,'setup_environment_id':123,'runtime_environment_id':456,'runtime_workflow': WORKFLOW,'runtime_ref': 'refs/heads/main',
        'operation': 'source_only','owner_covenant':'exclusive-free-only-maintain-protection-pause-on-change-v1','daily_usage_check':'one-zero-record-per-utc-day-same-month','issued_at': (now-timedelta(minutes=1)).isoformat(),
        'expires_at': (now+timedelta(hours=1)).isoformat()}
    setup = {'id': 10,'run_attempt': 1,'event': 'workflow_dispatch','path': binding.SETUP_WORKFLOW,
             'head_branch': 'main','head_sha': 'a'*40,'status': 'completed','conclusion': 'success',
             'repository': {'id': REPOSITORY_ID},'actor': {'id': OWNER_ID},'triggering_actor': {'id': OWNER_ID},
             'created_at': (now-timedelta(minutes=5)).isoformat(),'updated_at': (now-timedelta(minutes=2)).isoformat()}
    artifact = {'id': 11,'name': 'jobsift-standing-free-only-setup','digest': 'sha256:'+'c'*64,
                'created_at': (now-timedelta(minutes=3)).isoformat(), 'workflow_run': {'id': 10,
                'repository_id': REPOSITORY_ID,'head_repository_id': REPOSITORY_ID,'head_branch': 'main','head_sha':'a'*40}}
    return now,run,record,setup,artifact


@pytest.mark.parametrize('case',['success','wrong-runtime','wrong-setup','wrong-artifact','wrong-owner',
    'expiry','no-approval','wrong-bundle','noncanonical','modified-digest','wrong-action','rerun'])
def test_runtime_binding_requires_independent_authority_and_genuine_provenance(case):
    now,run,record,setup,artifact=data()
    if case=='wrong-runtime': record['runtime_head']='0'*40
    if case=='wrong-setup': setup['head_sha']='0'*40
    if case=='wrong-artifact': artifact['digest']='sha256:'+'0'*64
    if case=='wrong-owner': setup['actor']['id']=1
    if case=='expiry': record['expires_at']=now.isoformat()
    if case=='wrong-bundle': record['bundle_sha256']='0'*64
    if case=='wrong-action': record['operation']='automatic_delivery'
    if case=='rerun': setup['run_attempt']=2
    raw=binding._canonical(record)
    if case=='noncanonical': raw+=b' '
    digest=hashlib.sha256(raw).hexdigest() if case!='modified-digest' else '0'*64
    args={'raw':raw,'expected_sha256':digest,'bundle_sha256':'d'*64,'run':run,'now':now,
          'client':None,'token':'fixture','authorize':lambda *_:case!='no-approval'}
    with patch.object(binding,'_api',side_effect=[setup,artifact]) as api:
        if case=='success':
            result=binding.verify_runtime_binding(**args)
            assert result.setup_head=='a'*40 and result.runtime_head==run.head
            assert result.bundle_sha256=='d'*64 and result.source_policy_sha256=='e'*64
            assert api.call_count==2
        else:
            with pytest.raises(IndexJournalHeld): binding.verify_runtime_binding(**args)
            if case in {'wrong-runtime','expiry','no-approval','wrong-bundle','noncanonical','modified-digest','wrong-action'}:
                api.assert_not_called()



def test_receipt_refuses_unproven_zip_even_with_correct_metadata():
    now,run,record,setup,artifact=data()
    raw=binding._canonical(record)
    with patch.object(binding,'_api',side_effect=[setup,artifact]), pytest.raises(IndexJournalHeld):
        binding.prepare_runtime_binding_receipt(raw=raw,expected_sha256=hashlib.sha256(raw).hexdigest(),
                bundle_sha256='d'*64,run=run,now=now,client=None,token='fixture',authorize=lambda *_:True,
                checkpoint_key=b'\x19'*32,setup_archive=b'unrelated')
