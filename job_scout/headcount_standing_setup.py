"""Prepare the distinct standing free-only/source-only configuration.

The existing protected owner workflow provides one explicit dated setup
attestation. The actual journal is independently read and authenticated;
no provider request, journal write, new credential or schedule is authorized.
The output is inert encrypted configuration until separately provisioned.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout import index_recurring_standing_scope as standing
from job_scout.domain.models import SearchBrief
from job_scout.headcount_hourly_runtime_scope import RUNTIME_ENVIRONMENT_ID
from job_scout.headcount_manual_continuation_scope import verify_manual_owner_run
from job_scout.headcount_recurring_registry import bind_recurring_registry
from job_scout.headcount_self_service_scope import open_policy_record, seal_policy_record
from job_scout.headcount_source_checkout import verify_source_checkout
from job_scout.headcount_standing_free_only_policy import (
    VerifiedFreeOnlySetup,
    prepare_standing_free_only_policy,
)
from job_scout.headcountlabs import resolve_api_key
from job_scout.index_journal_genesis import _require
from job_scout.index_recurring_checkpoint import resolve_recurring_predecessor
from job_scout.mandatory_only_match import blank_optional_preferences
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.private_link_report import (
    private_report_workflow_context,
    validate_private_report_recipient,
)
from job_scout.production_registry import load_production_registry, sha256_json
from job_scout.publication_grant_policy import _unique
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_journal import (
    IndexCheckpointPin,
    VerifiedFreeOnlyLedgerObservation,
    _sha,
)

PREFIX='JOBSIFT_INDEX_HCL_STANDING'
_ATTEST_FLAGS={'paid_off_confirmed':True,'exclusive_job_sift_use':True,
    'no_credential_shadow':True,'no_unjournaled_activity':True,'no_unresolved_external_requests':True,
    'exact_writer_and_rules_reviewed':True,'protected_history_continuity':True,'other_sources_held':True,
    'static_registry_only':True,'source_only_no_delivery':True}
_ATTEST_FIELDS=set(_ATTEST_FLAGS)|{'version','setup_observed_at','key_updated_at','provider_records',
    'provider_free_limit','source_revision','source_config_sha256','base_registry_sha256','approved_registry_sha256'}


def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True)


def _event(env):
    path=Path(env.get('GITHUB_EVENT_PATH',''))
    _require(path.is_absolute() and path.is_file() and path.stat().st_size<=64*1024)
    event=json.loads(path.read_text(),object_pairs_hook=_unique)
    _require(type(event) is dict and type(event.get('inputs')) is dict)
    inputs=event['inputs']
    _require(inputs.get('headcount_standing_free_only_setup')=='true'
        and env.get(PREFIX+'_SETUP')=='true'
        and inputs.get('owner_attests_standing_free_only')=='true'
        and env.get(PREFIX+'_OWNER_ATTESTS')=='true'
        and inputs.get('private_link_report_recipient')==env.get(PREFIX+'_RECIPIENT')
        and all(inputs.get(field) in (None,'false') for field in (
            'headcount_self_service_setup','headcount_self_service','owner_attests_current_continuity',
            'headcount_journal_first','headcount_journal_continuation','headcount_january_reset_migration',
            'known_board_review','headcountlabs_usage_diagnostic','headcountlabs_check','headcountlabs_form_check',
            'headcountlabs_optional_index_check','optional_publication_kreative_four','optional_publication_kreative_identity'))
        and all(inputs.get(field) in (None,'') for field in (
            'board_urls','headcountlabs_europe_rehearsal','optional_publication_scopes')))


def _attestation(env,now):
    raw=env.get(PREFIX+'_SETUP_ATTESTATION','')
    _require(type(raw) is str and 0<len(raw.encode())<=8192)
    data=json.loads(raw,object_pairs_hook=_unique)
    _require(type(data) is dict and set(data)==_ATTEST_FIELDS and raw==_canonical(data)
        and data['version']=='jobsift-standing-free-only-setup-v1'
        and all(data[k] is expected for k,expected in _ATTEST_FLAGS.items())
        and all(_sha(data[k],64) for k in ('source_config_sha256','base_registry_sha256','approved_registry_sha256'))
        and type(data['provider_records']) is int and 0<=data['provider_records']<=90000
        and type(data['provider_free_limit']) is int and data['provider_free_limit']==100000
        and type(data['source_revision']) is int and 1<=data['source_revision']<=999999999)
    observed,key_at=(datetime.fromisoformat(data[k]) for k in ('setup_observed_at','key_updated_at'))
    _require(observed.tzinfo is UTC and key_at.tzinfo is UTC and data['setup_observed_at']==observed.isoformat()
        and data['key_updated_at']==key_at.isoformat() and key_at<=observed<=now
        and now-observed<=timedelta(minutes=30) and observed.date()==now.date()
        and key_at.replace(second=0,microsecond=0)==standing.KEY_UPDATE_MINUTE)
    return data,observed,key_at


def _source_configuration(env,attestation,recipient,now):
    # Reuse the already private configured SearchBrief, but never require an
    # active managed delivery profile or its approval/digest.
    prefix='JOBSIFT_INDEX_HCL_CONTINUATION'
    raw=base64.b64decode(env.get(prefix+'_MANAGED_BRIEF',''),validate=True)
    _require(0<len(raw)<=8192)
    data=json.loads(raw,object_pairs_hook=_unique)
    brief=SearchBrief.model_validate(data)
    stored=env.get(prefix+'_BRIEF_SHA','')
    stable=env.get(prefix+'_STABLE_SHA','')
    _require(_sha(stored,64) and _sha(stable,64) and blank_optional_preferences(brief)
        and provisioning_payload_sha256(data)==stored
        and provisioning_payload_sha256(brief.model_dump(mode='json'))==stored
        and _stable_brief_fingerprint(brief)==stable)
    path=Path(env['GITHUB_WORKSPACE'])/'config/source_registries/production_active_v1.json'
    base=load_production_registry(path)
    _require(sha256_json(base.model_dump(mode='json'))==attestation['base_registry_sha256'])
    registry=bind_recurring_registry(base,expected_base_sha256=attestation['base_registry_sha256'],
        admitted_snapshot=None,mode='core',observed_at=now,
        expected_registry_sha256=attestation['approved_registry_sha256'])
    config={'version':'jobsift-standing-source-config-v1','source_revision':attestation['source_revision'],
        'stored_brief_sha256':stored,'stable_brief_sha256':stable,
        'approved_registry_sha256':registry.approved_registry_sha256,
        'recipient_sha256':hashlib.sha256(recipient.encode()).hexdigest(),'region':'us','max_records':standing.MAX_RECORDS,
        'output_mode':'private_verified_report'}
    _require(provisioning_payload_sha256(config)==attestation['source_config_sha256'])
    return config


def prepare_standing_setup(env,*,clock=lambda:datetime.now(UTC)):
    _event(env)
    # Setup must have no writer, database/delivery credential, or ambient DB.
    from job_scout.headcount_recurring_source import source_only_local_environment
    _require(not env.get('JOBSIFT_INDEX_WRITER_APP_PEM') and source_only_local_environment())
    head=verify_source_checkout(env,at_approved_checkout=True,before_install=False)
    _require(head==env.get('GITHUB_SHA'))
    run_id,attempt=private_report_workflow_context(env)
    recipient=env.get(PREFIX+'_RECIPIENT','')
    validate_private_report_recipient(recipient,run_id=run_id,attempt=attempt)
    now=clock()
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,follow_redirects=False) as github:
        verified_id,approved_head,hour,created=verify_manual_owner_run(github,env,now=now)
        _require(verified_id==run_id and approved_head==head and now<min(hour+timedelta(hours=1),created+timedelta(minutes=30)))
        attestation,observed,key_at=_attestation(env,now)
        config=_source_configuration(env,attestation,recipient,now)
        key=base64.b64decode(env.get('JOBSIFT_INDEX_JOURNAL_AEAD_KEY',''),validate=True)
        account_key=resolve_api_key(env.get('HEADCOUNTLABS_API_KEY'))
        _require(bool(account_key) and len(key)==32)
        # Read authenticated public journal metadata only. The existing
        # workflow read token may hold if GitHub denies access; do not request
        # a writer credential or broaden its permissions as a fallback.
        pin,floor=resolve_recurring_predecessor(github,env.get('GITHUB_TOKEN',''),key,
            standing_writer_scope_verified=attestation['exact_writer_and_rules_reviewed'],
            protected_history_continuity_verified=attestation['protected_history_continuity'],
            clock=clock,read_ready_floor=True)
        current=clock()
    _require(type(pin) is IndexCheckpointPin and type(floor) is VerifiedFreeOnlyLedgerObservation
        and now<=floor.observed_at<=current<min(hour+timedelta(hours=1),created+timedelta(minutes=30))
        and floor.checkpoint_head==pin.head and floor.admission_authority is False
        and floor.floor.records==attestation['provider_records']
        and current-observed<=timedelta(minutes=30))
    # Bind the actual current secret without storing its value. Owner records
    # describe the independently confirmed billing state at setup, not an API
    # claim about current paid enrollment on later runs.
    binding=hmac.new(key,account_key.encode(),hashlib.sha256).hexdigest()
    setup=VerifiedFreeOnlySetup(binding,key_at,attestation['source_config_sha256'],observed,
        attestation['provider_records'],attestation['provider_free_limit'],True,True,True)
    expires=current+timedelta(days=30)
    cost=prepare_standing_free_only_policy(setup,issued_at=current,expires_at=expires,
        authorize=lambda value,issued,end:value is setup and issued==current and end==expires)
    source={'version':'jobsift-recurring-source-only-standing-free-v1','source_repository_id':standing.REPOSITORY_ID,
        'owner_id':standing.OWNER_ID,'workflow':standing.WORKFLOW,'approved_head':head,
        'environment_id':RUNTIME_ENVIRONMENT_ID,
        'baseline_run_id':standing.BASELINE_RUN_ID,'baseline_head':standing.BASELINE_HEAD,'baseline_at':standing.BASELINE_AT.isoformat(),
        'secret_name':'HEADCOUNTLABS_API_KEY','key_updated_at':key_at.isoformat(),'app_id':int(standing.APP_ID),
        'installation_id':int(standing.INSTALLATION_ID),'journal_repository_id':int(standing.JOURNAL_REPO_ID),
        'journal_ref':standing.JOURNAL_REF,'journal_root':standing.FIRST_PIN.head,'journal_root_parent':standing.FIRST_PIN.parent,
        'journal_root_digest':standing.FIRST_PIN.ciphertext_sha256,'account_binding':binding,
        'sole_account_consumer':True,'other_sources_held':True,'source_config_sha256':attestation['source_config_sha256'],
        'free_only_policy_sha256':hashlib.sha256(cost).hexdigest(),'issued_at':current.isoformat(),'expires_at':expires.isoformat(),
        **{k:v for k,v in config.items() if k!='version'}}
    _require(set(source)==standing._SOURCE_FREE_FIELDS)
    bundle={'version':'jobsift-standing-free-only-setup-bundle-v1','approved_head':head,
        'source_policy':source,'free_only_policy':json.loads(cost)}
    envelope=seal_policy_record(bundle,checkpoint_key=key,source_head=head)
    return envelope,hashlib.sha256(envelope.encode()).hexdigest()



def open_standing_setup_bundle(envelope, *, expected_sha256, checkpoint_key, source_head):
    """Open only the independently pinned new setup bundle, never legacy authority."""
    _require(type(envelope) is str and _sha(expected_sha256,64)
        and hmac.compare_digest(hashlib.sha256(envelope.encode()).hexdigest(),expected_sha256))
    record=open_policy_record(envelope,checkpoint_key=checkpoint_key,source_head=source_head)
    _require(set(record)=={'version','approved_head','source_policy','free_only_policy'}
        and record['version']=='jobsift-standing-free-only-setup-bundle-v1'
        and record['approved_head']==source_head
        and type(record['source_policy']) is dict and type(record['free_only_policy']) is dict)
    source,cost=record['source_policy'],record['free_only_policy']
    _require(set(source)==standing._SOURCE_FREE_FIELDS
        and source['version']=='jobsift-recurring-source-only-standing-free-v1'
        and source['approved_head']==source_head
        and cost.get('version')=='jobsift-standing-free-only-v1'
        and all(source.get(k)==cost.get(k) for k in ('source_config_sha256','account_binding','issued_at','expires_at')))
    raw_source,raw_cost=_canonical(source).encode(),_canonical(cost).encode()
    cost_digest=hashlib.sha256(raw_cost).hexdigest()
    _require(source['free_only_policy_sha256']==cost_digest)
    return raw_source,hashlib.sha256(raw_source).hexdigest(),raw_cost,cost_digest


def main():
    try:
        artifact,digest=prepare_standing_setup(os.environ)
        output=Path(os.environ['RUNNER_TEMP'])
        _require(output.is_absolute() and output.is_dir())
        for name,value in (('jobsift-standing-free-only.enc',artifact),('jobsift-standing-free-only.sha256',digest)):
            fd=os.open(output/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'w',encoding='ascii') as handle:
                handle.write(value)
    except Exception:  # noqa: BLE001 -- no confidential policy or raw diagnostics.
        raise SystemExit('protected standing setup held') from None
    print('Standing free-only setup prepared; encrypted configuration only.')


if __name__=='__main__':
    main()
