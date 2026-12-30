"""Exact owner/backup/primary run identity for the existing hourly trigger.

This is a protected recurring issuer boundary, not an instruction to enable a
workflow, grant secret access or contact a job provider. All wake modes map to
one deterministic original UTC-hour quota scope.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_scout.index_journal_genesis import _api, _object, _require, _sha

REPOSITORY = 'NicoCipher/JobSift'
REPOSITORY_ID = 1356268330
OWNER_ID = 155632225
WORKFLOW = '.github/workflows/refresh-live-inventory.yml'


@dataclass(frozen=True)
class VerifiedRecurringRun:
    run_id: int
    head: str
    original_hour: datetime
    mode: str
    verified_at: datetime


def verify_recurring_run(client, env, *, now: datetime) -> VerifiedRecurringRun:
    """Read actual GitHub event/run metadata; never derive a slot from job execution time."""
    _require(type(now) is datetime and now.tzinfo is UTC and env.get('GITHUB_ACTIONS')=='true'
             and env.get('GITHUB_REPOSITORY')==REPOSITORY and env.get('GITHUB_REPOSITORY_ID')==str(REPOSITORY_ID)
             and env.get('GITHUB_REPOSITORY_OWNER_ID')==str(OWNER_ID) and env.get('GITHUB_REF')=='refs/heads/main'
             and env.get('GITHUB_RUN_ATTEMPT')=='1' and env.get('JOBSIFT_RECURRING_INDEX_JOURNAL_ENABLED')=='true'
             and env.get('GITHUB_WORKFLOW_REF')==f'{REPOSITORY}/{WORKFLOW}@refs/heads/main')
    head=env.get('GITHUB_SHA','')
    run=env.get('GITHUB_RUN_ID','')
    _require(_sha(head,40) and head==env.get('GITHUB_WORKFLOW_SHA')
             and re.fullmatch(r'[1-9][0-9]{0,18}',run) is not None)
    event=env.get('GITHUB_EVENT_NAME')
    backup=env.get('JOBSIFT_INDEX_BACKUP_REQUESTED','false')
    slot=env.get('JOBSIFT_INDEX_BACKUP_SLOT','')
    manual=env.get('JOBSIFT_INDEX_MANUAL_REQUESTED','false')
    actor=env.get('GITHUB_ACTOR','')
    _require(type(actor) is str and bool(actor) and actor==env.get('GITHUB_TRIGGERING_ACTOR'))
    expected_id=OWNER_ID
    if event=='schedule':
        _require(backup=='false' and not slot and manual=='false' and actor=='NicoCipher')
        mode='primary'
    elif event=='workflow_dispatch' and backup=='true':
        backup_id=env.get('JOBSIFT_BACKUP_TIMER_ACTOR_ID','')
        _require(manual=='false' and env.get('JOBSIFT_BACKUP_TIMER_ENABLED')=='true'
                 and re.fullmatch(r'[1-9][0-9]{0,18}',backup_id) is not None
                 and int(backup_id)!=OWNER_ID and bool(slot))
        expected_id=int(backup_id)
        mode='backup'
    elif event=='workflow_dispatch':
        _require(backup=='false' and not slot and manual=='true' and actor=='NicoCipher')
        mode='manual'
    else:
        _require(False)
    _require(env.get('GITHUB_ACTOR_ID')==str(expected_id))
    token=env.get('GITHUB_TOKEN','')
    record=_api(client,token,'GET',f'/repos/{REPOSITORY}/actions/runs/{run}')
    _require(type(record.get('id')) is int and str(record['id'])==run and record.get('run_attempt')==1
             and record.get('head_branch')=='main' and record.get('head_sha')==head and record.get('event')==event
             and record.get('path')==WORKFLOW and _object(record.get('repository')).get('id')==REPOSITORY_ID
             and _object(record.get('actor')).get('id')==expected_id and _object(record.get('triggering_actor')).get('id')==expected_id)
    created=datetime.fromisoformat(record['created_at'])
    _require(created.tzinfo is UTC and created<=now)
    original=created.replace(minute=0,second=0,microsecond=0)
    if mode=='primary':
        # Cron is :19 and :49. Delayed creation before :19 cannot safely
        # distinguish the previous hour's delayed spare; hold rather than backfill.
        _require(created.minute>=19)
    if mode=='backup':
        _require(re.fullmatch(r'timer-[0-9]{8}T[0-9]{2}(25|55)Z',slot) is not None
                 and record.get('display_title')==f'JobSift backup timer {slot}')
        stamp=datetime.strptime(slot,'timer-%Y%m%dT%H%MZ').replace(tzinfo=UTC)
        _require(stamp.strftime('timer-%Y%m%dT%H%MZ')==slot and stamp<=created<=now<stamp+timedelta(minutes=20))
        original=stamp.replace(minute=0,second=0,microsecond=0)
    _require(original<=created<=now<original+timedelta(hours=1))
    ref=_api(client,token,'GET',f'/repos/{REPOSITORY}/git/ref/heads/main')
    _require(ref.get('ref')=='refs/heads/main' and _object(ref.get('object')).get('sha')==head)
    return VerifiedRecurringRun(int(run),head,original,mode,now)
