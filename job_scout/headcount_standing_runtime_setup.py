"""One real owner-approved protected binding of the immutable setup to new runtime code.

No provider API, quota writes, DB, delivery, or writer credentials are needed.
This produces an encrypted inert receipt; the standing runtime remains separately held.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import selectors
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.headcount_manual_continuation_scope import verify_manual_owner_run
from job_scout.headcount_recurring_source import source_only_local_environment
from job_scout.headcount_source_checkout import verify_source_checkout
from job_scout.headcount_standing_runtime_binding import (
    SETUP_WORKFLOW,
    VerifiedRuntimeBindingSetupRun,
    _canonical,
    _utc_time,
    extract_standing_setup_archive,
    prepare_runtime_binding_receipt,
)
from job_scout.headcount_standing_setup import open_standing_setup_bundle
from job_scout.index_journal_genesis import _api, _require, _sha
from job_scout.index_recurring_run_scope import OWNER_ID, REPOSITORY, REPOSITORY_ID, WORKFLOW
from job_scout.publication_grant_policy import _unique

PREFIX='JOBSIFT_INDEX_HCL_RUNTIME_BINDING_SETUP'
_SETUP_FIELDS={'version','setup_run_id','setup_artifact_id','setup_head','setup_archive_sha256',
               'runtime_head','runtime_environment_id','owner_covenant','daily_usage_check','expires_at'}


def _setup_inputs(env):
    event_path=Path(env.get('GITHUB_EVENT_PATH',''))
    _require(event_path.is_absolute() and event_path.is_file() and event_path.stat().st_size<=65536)
    inputs=json.loads(event_path.read_text(),object_pairs_hook=_unique).get('inputs')
    _require(type(inputs) is dict and inputs.get('headcount_standing_runtime_binding_setup')=='true'
             and env.get(PREFIX+'_MODE')=='true'
             and all(v in ('false','') for k,v in inputs.items() if k!='headcount_standing_runtime_binding_setup'))
    _require(not any(env.get(k) for k in ('HEADCOUNTLABS_API_KEY','JOBSIFT_INDEX_WRITER_APP_PEM'))
             and source_only_local_environment())
    raw=env.get(PREFIX,'').encode()
    digest=env.get(PREFIX+'_SHA','')
    _require(0<len(raw)<=4096 and _sha(digest,64) and hashlib.sha256(raw).hexdigest()==digest)
    config=json.loads(raw,object_pairs_hook=_unique)
    _require(type(config) is dict and set(config)==_SETUP_FIELDS and _canonical(config)==raw
             and config['version']=='jobsift-standing-runtime-binding-setup-v2'
             and config['owner_covenant']=='exclusive-free-only-maintain-protection-pause-on-change-v1'
             and config['daily_usage_check']=='one-zero-record-per-utc-day-same-month'
             and all(type(config[k]) is int and config[k]>0 for k in ('setup_run_id','setup_artifact_id','runtime_environment_id'))
             and _sha(config['setup_head'],40) and _sha(config['runtime_head'],40)
             and _sha(config['setup_archive_sha256'],64))
    return config,raw,digest


def _download_exact_archive(client, token, config):
    artifact_id=config['setup_artifact_id']
    metadata=_api(client,token,'GET',f'/repos/{REPOSITORY}/actions/artifacts/{artifact_id}',require_uncached=True)
    origin=metadata.get('workflow_run',{})
    _require(metadata.get('id')==artifact_id and metadata.get('name')=='jobsift-standing-free-only-setup'
             and metadata.get('digest')=='sha256:'+config['setup_archive_sha256']
             and type(metadata.get('size_in_bytes')) is int and 0<metadata['size_in_bytes']<=65536
             and metadata.get('expired') is False and origin.get('id')==config['setup_run_id']
             and origin.get('head_repository_id')==REPOSITORY_ID and origin.get('head_sha')==config['setup_head'])
    # GitHub's own CLI handles its authenticated artifact redirect. No auth
    # token, URL or private payload is ever printed; this is an exact one-time
    # bounded download from a previously independently pinned artifact.
    return _read_bounded_output(['gh','api',f'/repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip'],
        env={'PATH':os.environ.get('PATH','/usr/bin:/bin'),'GH_TOKEN':token,'GH_NO_UPDATE_NOTIFIER':'1',
             'GH_PROMPT_DISABLED':'1'},expected=metadata['size_in_bytes'],timeout=30)


def _read_bounded_output(command, *, env, expected, timeout):
    """Exact byte bound while reading; do not buffer stderr or an oversized archive."""
    _require(type(expected) is int and 0<expected<=65536 and 0<timeout<=30)
    deadline=time.monotonic()+timeout
    child=subprocess.Popen(command,env=env,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    raw=bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout,selectors.EVENT_READ)
            while True:
                remaining=deadline-time.monotonic()
                _require(remaining>0 and bool(selector.select(remaining)))
                block=os.read(child.stdout.fileno(),min(8192,expected+1-len(raw)))
                if not block:
                    break
                raw.extend(block)
                _require(len(raw)<=expected)
        remaining=deadline-time.monotonic()
        _require(remaining>0 and child.wait(timeout=remaining)==0 and len(raw)==expected)
        return bytes(raw)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        if child.stdout is not None:
            child.stdout.close()



def prepare_from_owner_run(env,*,clock=lambda:datetime.now(UTC),download=_download_exact_archive):
    config,raw_config,config_sha=_setup_inputs(env)
    head=verify_source_checkout(env,at_approved_checkout=True,before_install=False)
    _require(head==env.get('GITHUB_SHA')==config['runtime_head'] and head!=config['setup_head'])
    key=base64.b64decode(env.get('JOBSIFT_INDEX_JOURNAL_AEAD_KEY',''),validate=True)
    _require(len(key)==32)
    now=clock(); token=env.get('GITHUB_TOKEN','')
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,follow_redirects=False) as github:
        run_id,owner_head,hour,created=verify_manual_owner_run(github,env,now=now)
        _require(owner_head==head and now<min(hour+timedelta(hours=1),created+timedelta(minutes=30)))
        from job_scout.headcount_standing_runtime_custody import (
            RUNTIME_ID,
            _exact_writer_rules,
            read_runtime_environment_metadata,
        )
        _require(config['runtime_environment_id']==RUNTIME_ID)
        environment_sha=read_runtime_environment_metadata(github,token)
        rules_sha=_exact_writer_rules(github,token)
        archive=download(github,token,config)
        envelope,digest=extract_standing_setup_archive(archive,expected_archive_sha256=config['setup_archive_sha256'])
        raw_source,source_sha,raw_cost,cost_sha=open_standing_setup_bundle(envelope,expected_sha256=digest,
            checkpoint_key=key,source_head=config['setup_head'])
        source,cost=json.loads(raw_source),json.loads(raw_cost)
        # The owner pins the exact original archive. Its authenticated policies
        # supply the config digest; asking the owner to reconstruct it adds no
        # independent authority and risks a false mismatch on genuine setup.
        current=clock(); expires=_utc_time(config['expires_at'])
        _require(_sha(source['source_config_sha256'],64) and source['source_config_sha256']!='0'*64
                 and source['source_config_sha256']==cost['source_config_sha256']
                 and now<=current<min(hour+timedelta(hours=1),created+timedelta(minutes=30))
                 and _utc_time(source['issued_at'])<=current<expires<=_utc_time(source['expires_at']))
        run=VerifiedRuntimeBindingSetupRun(run_id,head,hour,current)
        binding={'version':'jobsift-standing-runtime-binding-v1','repository_id':REPOSITORY_ID,'owner_id':OWNER_ID,
            'setup_workflow':SETUP_WORKFLOW,'setup_run_id':config['setup_run_id'],'setup_head':config['setup_head'],
            'setup_artifact_id':config['setup_artifact_id'],'setup_archive_sha256':config['setup_archive_sha256'],
            'bundle_sha256':digest,'source_policy_sha256':source_sha,'cost_policy_sha256':cost_sha,
            'setup_environment_id':source['environment_id'],'runtime_environment_id':config['runtime_environment_id'],
            'runtime_head':head,'runtime_workflow':WORKFLOW,'runtime_ref':'refs/heads/main','operation':'source_only',
            'owner_covenant':config['owner_covenant'],'daily_usage_check':config['daily_usage_check'],
            'runtime_environment_sha256':environment_sha,'journal_rules_sha256':rules_sha,
            'issued_at':current.isoformat(),'expires_at':expires.isoformat()}
        raw=_canonical(binding); pin=hashlib.sha256(raw).hexdigest()

        def authorize(actual,actual_raw,actual_pin):
            # Exact config was independently owner-pinned in a protected env;
            # verify this actual owner run and current timestamp, not a caller flag.
            at=clock()
            return (actual is run and actual_raw==raw and actual_pin==pin
                    and now<=at<min(hour+timedelta(hours=1),created+timedelta(minutes=30))
                    and env.get(PREFIX,'').encode()==raw_config and env.get(PREFIX+'_SHA','')==config_sha)

        return prepare_runtime_binding_receipt(raw=raw,expected_sha256=pin,bundle_sha256=digest,run=run,now=current,
            client=github,token=token,authorize=authorize,checkpoint_key=key,setup_archive=archive), (envelope,digest), source['source_config_sha256']


def main():
    try:
        (receipt,receipt_sha),(bundle,bundle_sha),source_config_sha=prepare_from_owner_run(os.environ)
        path=Path(os.environ['RUNNER_TEMP'])
        _require(path.is_absolute() and path.is_dir())
        for name,value in (('jobsift-standing-runtime-binding.enc',receipt),('jobsift-standing-runtime-binding.sha256',receipt_sha),
                           ('jobsift-standing-original-setup.enc',bundle),('jobsift-standing-original-setup.sha256',bundle_sha),
                           ('jobsift-standing-source-config.sha256',source_config_sha)):
            fd=os.open(path/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'w',encoding='ascii') as handle:
                handle.write(value)
    except Exception:  # noqa: BLE001 -- no raw private inputs or payloads in logs.
        raise SystemExit('protected runtime binding setup held') from None
    print('Protected standing runtime binding prepared; encrypted configuration only.')


if __name__=='__main__':
    main()
