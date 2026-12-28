"""One-time owner-approved protected policy preparation; no provider/Neon/Sheet I/O."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.headcount_first_journal_run import _private_brief
from job_scout.headcount_manual_continuation_scope import verify_manual_owner_run
from job_scout.headcount_self_service_scope import build_self_service_policy, seal_policy_record
from job_scout.headcount_source_checkout import verify_source_checkout
from job_scout.headcountlabs import resolve_api_key
from job_scout.index_journal_genesis import _require
from job_scout.private_link_report import (
    private_report_workflow_context,
    validate_private_report_recipient,
)
from job_scout.publication_grant_policy import _unique


def _check_setup_event(env):
    event_path=Path(env.get('GITHUB_EVENT_PATH',''))
    _require(event_path.is_absolute() and event_path.is_file() and event_path.stat().st_size<=64*1024)
    event=json.loads(event_path.read_text(),object_pairs_hook=_unique)
    _require(type(event) is dict and type(event.get('inputs')) is dict)
    inputs=event['inputs']
    _require(inputs.get('headcount_self_service_setup')=='true' and inputs.get('owner_attests_current_continuity')=='true'
             and env.get('JOBSIFT_INDEX_HCL_SELF_SERVICE_SETUP')=='true'
             and env.get('JOBSIFT_INDEX_HCL_SELF_SERVICE_OWNER_ATTESTS')=='true'
             and all(inputs.get(field) in (None,'false') for field in (
                 'headcount_self_service','headcount_journal_first','headcount_journal_continuation','known_board_review',
                 'headcountlabs_usage_diagnostic','headcountlabs_check','headcountlabs_form_check',
                 'headcountlabs_optional_index_check','optional_publication_kreative_four','optional_publication_kreative_identity'))
             and all(inputs.get(field) in (None,'') for field in ('board_urls','headcountlabs_europe_rehearsal','optional_publication_scopes'))
             and inputs.get('private_link_report_recipient')==env.get('JOBSIFT_INDEX_HCL_SELF_SERVICE_RECIPIENT'))


def prepare_policy(env, *, clock=lambda:datetime.now(UTC)):
    # Owner approval and actual current repository identity are checked before
    # using the two already-protected keys. No App writer token is loaded.
    _check_setup_event(env)
    _require(not env.get('JOBSIFT_INDEX_WRITER_APP_PEM'))
    source_head=verify_source_checkout(env,at_approved_checkout=True,before_install=False)
    _require(source_head==env.get('GITHUB_SHA'))
    run_id,attempt=private_report_workflow_context(env)
    recipient=env.get('JOBSIFT_INDEX_HCL_SELF_SERVICE_RECIPIENT','')
    validate_private_report_recipient(recipient,run_id=run_id,attempt=attempt)
    now=clock()
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,follow_redirects=False) as github:
        verified_id,head,original,created=verify_manual_owner_run(github,env,now=now)
    _require(verified_id==run_id and source_head==head and now<min(original+timedelta(hours=1),created+timedelta(minutes=30)))
    _,stored,stable,profile=_private_brief(env,prefix='JOBSIFT_INDEX_HCL_CONTINUATION')
    revision=env.get('JOBSIFT_INDEX_HCL_CONTINUATION_MANAGED_REVISION','')
    _require(type(revision) is str and revision.isascii() and revision.isdecimal() and 1<=len(revision)<=9 and not revision.startswith('0'))
    checkpoint_key=base64.b64decode(env.get('JOBSIFT_INDEX_JOURNAL_AEAD_KEY',''),validate=True)
    account_key=resolve_api_key(env.get('HEADCOUNTLABS_API_KEY'))
    _require(bool(account_key) and len(checkpoint_key)==32)
    policy=build_self_service_policy(source_head=source_head,stored=stored,stable=stable,profile=profile,
        revision=int(revision),recipient=recipient,account_key=account_key,checkpoint_key=checkpoint_key,
        issued_at=now,expires_at=now+timedelta(days=30))
    envelope=seal_policy_record(policy,checkpoint_key=checkpoint_key,source_head=source_head)
    return envelope,hashlib.sha256(envelope.encode()).hexdigest()


def main():
    try:
        envelope,digest=prepare_policy(os.environ)
        output=Path(os.environ['RUNNER_TEMP'])
        _require(output.is_absolute() and output.is_dir())
        for name,value in (('jobsift-self-service-policy.enc',envelope),('jobsift-self-service-policy.sha256',digest)):
            fd=os.open(output/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'w',encoding='ascii') as handle:
                handle.write(value)
    except Exception:  # noqa: BLE001 -- never expose credentials, private policy or diagnostics.
        raise SystemExit('protected self-service setup held') from None
    print('Protected self-service setup prepared; encrypted configuration only, no source request')


if __name__=='__main__':
    main()
