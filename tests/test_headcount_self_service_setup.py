"""One-time protected policy issuer, with zero live source or journal calls."""
import base64
import hashlib
import json
import socket
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from job_scout import headcount_self_service_setup as setup
from job_scout.domain.models import SearchBrief
from job_scout.headcount_self_service_scope import open_policy_record
from job_scout.index_journal_genesis import GenesisHeld
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.private_link_report import generate_recipient_key, recipient_public_key
from job_scout.review_evidence import _stable_brief_fingerprint


def fixture(tmp_path):
    now=datetime(2026,12,28,9,15,tzinfo=UTC);head='a'*40;run=12345
    key=b'k'*32;api_key='fictional-protected-key';recipient=recipient_public_key(generate_recipient_key())
    brief=SearchBrief.model_validate({'client_id':'fictional','target_roles':['Software Engineer'],
        'target_market':{'countries':['United States'],'intent':'must','unknown_policy':'review'},
        'work_mode':{'modes':['remote'],'intent':'must','unknown_policy':'review'},
        'posting_freshness':{'max_age_hours':72,'unknown_policy':'reject'}})
    payload=brief.model_dump(mode='json');event=tmp_path/'event.json'
    event.write_text(json.dumps({'inputs':{'headcount_self_service_setup':'true','owner_attests_current_continuity':'true',
                                          'private_link_report_recipient':recipient}}))
    prefix='JOBSIFT_INDEX_HCL_CONTINUATION'
    env={'GITHUB_EVENT_PATH':str(event),'GITHUB_ACTIONS':'true','GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_REPOSITORY':'NicoCipher/JobSift',
         'GITHUB_REPOSITORY_ID':'1356268330','GITHUB_REPOSITORY_OWNER':'NicoCipher','GITHUB_WORKFLOW':'Review source search',
         'GITHUB_WORKFLOW_REF':'NicoCipher/JobSift/.github/workflows/review-source-search.yml@refs/heads/main',
         'GITHUB_REF':'refs/heads/main','GITHUB_SHA':head,'GITHUB_WORKFLOW_SHA':head,'GITHUB_RUN_ID':str(run),'GITHUB_RUN_ATTEMPT':'1',
         'JOBSIFT_INDEX_HCL_SELF_SERVICE_SETUP':'true','JOBSIFT_INDEX_HCL_SELF_SERVICE_OWNER_ATTESTS':'true',
         'JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD':head,'JOBSIFT_INDEX_HCL_SELF_SERVICE_RECIPIENT':recipient,
         'JOBSIFT_INDEX_JOURNAL_AEAD_KEY':base64.b64encode(key).decode(),'HEADCOUNTLABS_API_KEY':api_key,
         prefix+'_MANAGED_BRIEF':base64.b64encode(json.dumps(payload).encode()).decode(),
         prefix+'_BRIEF_SHA':provisioning_payload_sha256(payload),prefix+'_STABLE_SHA':_stable_brief_fingerprint(brief),
         prefix+'_PROFILE_SHA':'b'*64,prefix+'_MANAGED_REVISION':'1'}
    return env,now,head,run,key,api_key,recipient,event


def test_setup_emits_only_encrypted_policy_and_digest(tmp_path):
    env,now,head,run,key,api_key,recipient,_=fixture(tmp_path)
    with patch.object(setup,'verify_source_checkout',return_value=head), \
         patch.object(setup,'verify_manual_owner_run',return_value=(run,head,now.replace(minute=0),now)) as owner, \
         patch.object(socket.socket,'connect',side_effect=AssertionError('no network')), \
         patch('socket.getaddrinfo',side_effect=AssertionError('no DNS')):
        envelope,digest=setup.prepare_policy(env,clock=lambda:now)
        owner.assert_called_once()
    assert digest==hashlib.sha256(envelope.encode()).hexdigest()
    assert api_key not in envelope and recipient not in envelope and 'profile_control_sha256' not in envelope
    policy=open_policy_record(envelope,checkpoint_key=key,source_head=head)
    assert policy['approved_head']==head and policy['source_only'] is True and policy['max_records']==50
    assert policy['expires_at']==(now+timedelta(days=30)).isoformat()


@pytest.mark.parametrize('failure',['no_attest','wrong_mode','other_diagnostic','writer_key','wrong_recipient','old_run','no_approval'])
def test_setup_never_generates_policy_on_unapproved_scope(tmp_path,failure):
    env,now,head,run,_,_,_,event=fixture(tmp_path)
    event_data=json.loads(event.read_text())
    if failure=='no_attest':event_data['inputs']['owner_attests_current_continuity']='false'
    if failure=='wrong_mode':event_data['inputs']['headcount_self_service']='true'
    if failure=='other_diagnostic':event_data['inputs']['headcountlabs_usage_diagnostic']='true'
    if failure=='writer_key':env['JOBSIFT_INDEX_WRITER_APP_PEM']='should-never-load'
    if failure=='wrong_recipient':event_data['inputs']['private_link_report_recipient']='other'
    event.write_text(json.dumps(event_data))
    created=now-timedelta(minutes=31) if failure=='old_run' else now
    with patch.object(setup,'verify_source_checkout',return_value=head), \
         patch.object(setup,'verify_manual_owner_run',side_effect=GenesisHeld('approval missing') if failure=='no_approval' else None,
                      return_value=(run,head,now.replace(minute=0),created)), \
         patch.object(socket.socket,'connect',side_effect=AssertionError('no network')), \
         pytest.raises(GenesisHeld):
        setup.prepare_policy(env,clock=lambda:now)
