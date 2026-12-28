"""Dedicated, default-off hourly/manual source-only host.

No database, Sheet writer or managed-delivery authority is present here.
The same verified source slot and quota CAS are used for every trigger.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.domain.models import SearchBrief
from job_scout.headcount_recurring_registry import bind_recurring_registry
from job_scout.headcount_recurring_source import MAX_RECORDS, source_only_local_environment
from job_scout.headcount_source_checkout import verify_source_checkout
from job_scout.headcount_source_only_host import run_protected_source_only
from job_scout.headcount_standing_runtime_custody import (
    establish_current_custody,
    verify_runtime_environment,
)
from job_scout.headcountlabs import resolve_api_key
from job_scout.index_journal_genesis import _api, _install_token, _require, _sha
from job_scout.index_recurring_standing_scope import CurrentRecurringSourceWitness
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.production_registry import load_production_registry, sha256_json
from job_scout.publication_grant_policy import _unique
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.source_run_receipt import source_receipt_bytes


def _client():
    return httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,follow_redirects=False)


def run_standing_runtime(env,*,clock=lambda:datetime.now(UTC)):
    _require(source_only_local_environment() and env.get('JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED')=='true'
             and env.get('JOBSIFT_NEON_TRANSFER_GUARD')=='true')
    head=verify_source_checkout(env,at_approved_checkout=True,before_install=False)
    _require(head==env.get('GITHUB_SHA'))
    key=base64.b64decode(env.get('JOBSIFT_INDEX_JOURNAL_AEAD_KEY',''),validate=True)
    account=resolve_api_key(env.get('HEADCOUNTLABS_API_KEY'))
    _require(len(key)==32 and bool(account))
    bundle=env.get('JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP','')
    bundle_sha=env.get('JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP_SHA','')
    receipt=env.get('JOBSIFT_INDEX_HCL_RUNTIME_BINDING_RECEIPT','')
    receipt_sha=env.get('JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA','')
    _require(0<len(bundle)<=11000 and 0<len(receipt)<=11000 and _sha(bundle_sha,64) and _sha(receipt_sha,64)
             and hashlib.sha256(bundle.encode()).hexdigest()==bundle_sha
             and hashlib.sha256(receipt.encode()).hexdigest()==receipt_sha)
    raw_brief=base64.b64decode(env.get('JOBSIFT_INDEX_HCL_CONTINUATION_MANAGED_BRIEF',''),validate=True)
    _require(0<len(raw_brief)<=8192)
    brief=SearchBrief.model_validate(json.loads(raw_brief,object_pairs_hook=_unique))
    recipient=env.get('JOBSIFT_INDEX_HCL_RUNTIME_RECIPIENT','')
    recipient_sha=hashlib.sha256(recipient.encode()).hexdigest()
    path=Path(env['GITHUB_WORKSPACE'])/'config/source_registries/production_active_v1.json'
    base=load_production_registry(path)
    registry=bind_recurring_registry(base,expected_base_sha256=sha256_json(base.model_dump(mode='json')),
        admitted_snapshot=None,mode='core',observed_at=clock())
    github_token=env.get('GITHUB_TOKEN','')
    verified_environments=[]
    installed_tokens=[]
    with _client() as journal, _client() as provider, _client() as employer:
        def unchanged():
            return (env.get('JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED')=='true'
                and env.get('JOBSIFT_NEON_TRANSFER_GUARD')=='true'
                and env.get('JOBSIFT_INDEX_HCL_RUNTIME_BINDING_RECEIPT')==receipt
                and env.get('JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SHA')==receipt_sha
                and env.get('JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP')==bundle
                and env.get('JOBSIFT_INDEX_HCL_RUNTIME_ORIGINAL_SETUP_SHA')==bundle_sha
                and env.get('GITHUB_SHA')==head and env.get('JOBSIFT_INDEX_HCL_RUNTIME_RECIPIENT')==recipient)

        def authorize_binding(run,actual_receipt,actual_sha):
            # An actual main-only environment, current run identity and independently
            # pinned owner receipt precede even the scoped App token request.
            if actual_receipt!=receipt or actual_sha!=receipt_sha or not unchanged(): return False
            if not verified_environments:
                verified_environments.append(verify_runtime_environment(journal,github_token,env,
                    run=run,receipt_sha256=receipt_sha,clock=clock))
            proof=verified_environments[0]; at=clock()
            return (proof.run is run and proof.receipt_sha256==receipt_sha and proof.observed_at<=at
                    <min(proof.observed_at+timedelta(minutes=30),run.original_hour+timedelta(hours=1)))

        def resolve_custody(run,binding,raw_source,raw_cost):
            _require(authorize_binding(run,receipt,receipt_sha) and not installed_tokens)
            source,cost=json.loads(raw_source),json.loads(raw_cost)
            config={'version':'jobsift-standing-source-config-v1','source_revision':source['source_revision'],
                'stored_brief_sha256':provisioning_payload_sha256(brief.model_dump(mode='json')),
                'stable_brief_sha256':_stable_brief_fingerprint(brief),
                'approved_registry_sha256':registry.approved_registry_sha256,'recipient_sha256':recipient_sha,
                'region':'us','max_records':MAX_RECORDS,'output_mode':'private_verified_report'}
            _require(provisioning_payload_sha256(config)==source['source_config_sha256']==cost['source_config_sha256']
                     and env.get('JOBSIFT_INDEX_HCL_RUNTIME_SOURCE_CONFIG_SHA')==source['source_config_sha256']
                     and all(source[k]==config[k] for k in config if k!='version'))
            token=_install_token(journal,env,clock()); installed_tokens.append(token)
            custody=establish_current_custody(run=run,binding=binding,environment=verified_environments[0],
                source_policy=source,account_key=account,checkpoint_key=key,writer_client=journal,
                writer_token=token,clock=clock,provider_client=provider,authorize=lambda r,b,e:r is run and b is binding
                    and e is verified_environments[0] and authorize_binding(r,receipt,receipt_sha))
            witness=CurrentRecurringSourceWitness(custody.observed_at,source['source_config_sha256'],
                config['approved_registry_sha256'],config['stored_brief_sha256'],config['stable_brief_sha256'],
                config['source_revision'],config['recipient_sha256'],True,True)
            return custody,witness,token

        try:
            return run_protected_source_only(env=env,account_witness=None,source_witness=None,
                registry=registry,brief=brief,journal_client=journal,provider_client=provider,employer_client=employer,
                installation_token=None,account_key=account,checkpoint_key=key,recipient=recipient,
                authorize=lambda r,s,snap: snap is registry and authorize_binding(r,receipt,receipt_sha),clock=clock,
                standing_setup_bundle=bundle,standing_setup_bundle_sha256=bundle_sha,
                runtime_binding_receipt=receipt,runtime_binding_sha256=receipt_sha,authorize_runtime_binding=authorize_binding,
                resolve_runtime_custody=resolve_custody)
        finally:
            if installed_tokens:
                _api(journal,installed_tokens[0],'DELETE','/installation/token',expected=204)


def main():
    try:
        result=run_standing_runtime(os.environ)
        path=Path(os.environ['RUNNER_TEMP']); _require(path.is_absolute() and path.is_dir() and result.receipt is not None)
        outputs=[('jobsift-source-receipt.json',source_receipt_bytes(result.receipt))]
        if result.ciphertext is not None: outputs.append(('jobsift-source-verified-private.enc',result.ciphertext))
        for name,data in outputs:
            fd=os.open(path/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as handle: handle.write(data)
    except Exception:  # noqa: BLE001 -- no links, account data, or payload in public logs.
        raise SystemExit('standing source runtime held') from None
    print('Standing source run recorded; no delivery.')


if __name__=='__main__':
    main()
