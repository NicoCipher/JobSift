"""One protected manual Headcount-first runtime identity for the original UTC hour.

The first runtime is pinned to the verified public encrypted genesis commit.
This module authenticates the GitHub workflow record, not a source request;
no provider, database or Sheet access occurs here.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_scout.index_journal_genesis import _api, _object, _require, _sha
from job_scout.storage.shared_index_journal import IndexCheckpointPin

REPOSITORY = "NicoCipher/JobSift"
REPOSITORY_ID = "1356268330"
OWNER_ID = "155632225"
WORKFLOW = ".github/workflows/review-source-search.yml"
# Public Git object identities, independently checked after the protected
# initializer; no plaintext checkpoint, token, or user record is included.
FIRST_PIN = IndexCheckpointPin(
    "441175509121fbbb0544b201ae436eea7ce57878",
    "2ee1fb8f9150018aa813418949d4f97aa9dd9e19",
    "ed242a96ae7bc7e670b3afa990ebc7c57dc14d93e9af2a1b68c3cb53a45e78a4",
)


@dataclass(frozen=True)
class VerifiedFirstHeadcountRun:
    run_id: int
    head: str
    original_hour: datetime
    verified_at: datetime
    predecessor: IndexCheckpointPin


def verify_first_headcount_run(client, env, *, now: datetime) -> VerifiedFirstHeadcountRun:
    """Independently read the actual first-attempt run; never trust a current clock as its slot."""
    head, run = env.get("GITHUB_SHA", ""), env.get("GITHUB_RUN_ID", "")
    _require(type(now) is datetime and now.tzinfo is UTC
             and env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
             and env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REPOSITORY_ID") == REPOSITORY_ID
             and env.get("GITHUB_REPOSITORY_OWNER_ID") == OWNER_ID and env.get("GITHUB_ACTOR_ID") == OWNER_ID
             and env.get("GITHUB_ACTOR") == env.get("GITHUB_TRIGGERING_ACTOR") == "NicoCipher"
             and env.get("GITHUB_REF") == "refs/heads/main" and env.get("GITHUB_RUN_ATTEMPT") == "1"
             and env.get("GITHUB_WORKFLOW_REF") == f"{REPOSITORY}/{WORKFLOW}@refs/heads/main"
             and env.get("JOBSIFT_INDEX_HCL_FIRST_MODE") == "true"
             and _sha(head, 40) and head == env.get("JOBSIFT_INDEX_HCL_FIRST_HEAD") == env.get("GITHUB_WORKFLOW_SHA")
             and run.isascii() and run.isdigit() and 1 <= len(run) <= 20 and not run.startswith("0")
             and run == env.get("JOBSIFT_INDEX_HCL_FIRST_RUN_ID")
             and env.get("JOBSIFT_INDEX_HCL_FIRST_PIN_HEAD") == FIRST_PIN.head
             and env.get("JOBSIFT_INDEX_HCL_FIRST_PIN_PARENT") == FIRST_PIN.parent
             and env.get("JOBSIFT_INDEX_HCL_FIRST_PIN_DIGEST") == FIRST_PIN.ciphertext_sha256)
    token = env.get("GITHUB_TOKEN", "")
    record = _api(client, token, "GET", f"/repos/{REPOSITORY}/actions/runs/{run}")
    _require(type(record.get("id")) is int and str(record["id"]) == run and record.get("run_attempt") == 1
             and record.get("event") == "workflow_dispatch" and record.get("head_branch") == "main"
             and record.get("head_sha") == head and record.get("path") == WORKFLOW
             and _object(record.get("repository")).get("id") == int(REPOSITORY_ID)
             and _object(record.get("actor")).get("id") == int(OWNER_ID)
             and _object(record.get("triggering_actor")).get("id") == int(OWNER_ID))
    created = datetime.fromisoformat(record["created_at"])
    _require(created.tzinfo is UTC and created <= now)
    original = created.replace(minute=0, second=0, microsecond=0)
    _require(original <= now < original + timedelta(hours=1) and original.date() == now.date())
    ref = _api(client, token, "GET", f"/repos/{REPOSITORY}/git/ref/heads/main")
    _require(ref.get("ref") == "refs/heads/main" and _object(ref.get("object")).get("sha") == head)
    return VerifiedFirstHeadcountRun(int(run), head, original, now, FIRST_PIN)



BASELINE_RUN_ID = 52103565584
BASELINE_HEAD = "2a452c95020877131b863462f6d08656095b631b"
BASELINE_AT = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
# The prior independent settings read established this update minute. A fresh
# pre-dispatch metadata read supplies the exact timestamp; no value is copied.
KEY_UPDATE_MINUTE = datetime(2026, 12, 23, 8, 2, tzinfo=UTC)
BASELINE_ENVIRONMENT_ID = 32261640985
RUNTIME_ENVIRONMENT_ID = 32291055275


def _continuity_time(value):
    _require(type(value) is str)
    parsed = datetime.fromisoformat(value)
    _require(parsed.tzinfo is UTC and parsed.isoformat() == value)
    return parsed


def verify_first_headcount_continuity(env, run, *, now: datetime):
    """Validate the one-run owner-protected metadata-only continuity attestation.

    The operator independently rechecks GitHub settings/run history, the
    unchanged effective credential, account usage policy and disabled peers
    before dispatch. This is not provider cryptographic account identity and
    cannot be inferred from the runtime API key's hash alone.
    """
    from job_scout.publication_grant_policy import _unique

    raw = env.get("JOBSIFT_INDEX_HCL_FIRST_CONTINUITY", "")
    _require(type(raw) is str and 0 < len(raw.encode()) <= 4096
             and hashlib.sha256(raw.encode()).hexdigest() == env.get("JOBSIFT_INDEX_HCL_FIRST_CONTINUITY_SHA"))
    evidence = json.loads(raw, object_pairs_hook=_unique)
    _require(type(evidence) is dict and json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=True) == raw)
    expected = remote_continuity_fields(run)
    timestamps = {"key_updated_at", "metadata_checked_at", "paid_off_checked_at"}
    _require(set(evidence) == set(expected) | timestamps and all(
        type(evidence[k]) is type(v) and evidence[k] == v for k, v in expected.items()))
    updated, checked, paid = (_continuity_time(evidence[field]) for field in (
        "key_updated_at", "metadata_checked_at", "paid_off_checked_at"))
    _require(updated.replace(second=0, microsecond=0) == KEY_UPDATE_MINUTE and updated < BASELINE_AT
             and type(now) is datetime and now.tzinfo is UTC and now.date() == BASELINE_AT.date()
             and BASELINE_AT <= checked <= now and BASELINE_AT <= paid <= now
             and now - checked <= timedelta(minutes=30) and now - paid <= timedelta(minutes=30)
             and run.original_hour <= now < run.original_hour + timedelta(hours=1))
    return min(checked + timedelta(minutes=30), paid + timedelta(minutes=30), run.original_hour + timedelta(hours=1))


def remote_continuity_fields(run):
    return {
        "repository_id": int(REPOSITORY_ID), "run_id": run.run_id, "run_head": run.head,
        "run_attempt": 1, "ref": "refs/heads/main", "baseline_run_id": BASELINE_RUN_ID,
        "baseline_head": BASELINE_HEAD, "baseline_at": BASELINE_AT.isoformat(),
        "pin_head": run.predecessor.head, "pin_parent": run.predecessor.parent,
        "pin_digest": run.predecessor.ciphertext_sha256, "secret_name": "HEADCOUNTLABS_API_KEY",
        "baseline_environment_id": BASELINE_ENVIRONMENT_ID, "runtime_environment_id": RUNTIME_ENVIRONMENT_ID,
        "no_baseline_shadow": True, "no_runtime_shadow": True, "sole_account_consumer_confirmed": True,
        "no_intervening_source_run": True, "other_sources_held": True, "paid_usage_off": True,
    }

@dataclass(frozen=True)
class VerifiedManagedSourceScope:
    """Independently pinned prior managed revision for this source observation only."""
    run: VerifiedFirstHeadcountRun
    stored_sha256: str
    stable_sha256: str
    profile_control_sha256: str
    managed_revision: int


def validate_managed_source_scope(scope, brief, repository, client):
    from copy import copy

    import httpx

    from job_scout.domain.models import SearchBrief
    from job_scout.headcount_hourly_session import _direct_client
    from job_scout.headcount_manual_continuation_scope import (
        VerifiedManagedContinuationScope,
        VerifiedManualContinuationRun,
    )
    from job_scout.headcountlabs_verify import _PrivateEmployerRequestCounter
    from job_scout.mandatory_only_match import blank_optional_preferences
    from job_scout.operator_clients import provisioning_payload_sha256
    from job_scout.review_evidence import _stable_brief_fingerprint
    from job_scout.storage.sqlite import SQLiteRepository

    first = (type(scope) is VerifiedManagedSourceScope and type(scope.run) is VerifiedFirstHeadcountRun
             and scope.run.predecessor == FIRST_PIN and type(scope.managed_revision) is int
             and scope.managed_revision == 1)
    continuation = (type(scope) is VerifiedManagedContinuationScope and type(scope.run) is VerifiedManualContinuationRun
                    and type(scope.run.predecessor) is IndexCheckpointPin and scope.run.predecessor != FIRST_PIN
                    and type(scope.managed_revision) is int and scope.managed_revision > 0
                    and _sha(scope.attestation_sha256,64) and type(scope.deadline) is datetime
                    and scope.deadline.tzinfo is UTC)
    if (not (first or continuation)
            or type(brief) is not SearchBrief or type(repository) is not SQLiteRepository or repository.remote_url
            or type(client) is not httpx.Client or client.is_closed or type(client._transport) is not httpx.HTTPTransport
            or not _sha(scope.profile_control_sha256,64) or not _sha(scope.stored_sha256,64) or not _sha(scope.stable_sha256,64)
            or provisioning_payload_sha256(brief.model_dump(mode="json")) != scope.stored_sha256
            or _stable_brief_fingerprint(brief) != scope.stable_sha256 or not blank_optional_preferences(brief)):
        return False
    hour=scope.run.original_hour
    now=datetime.now(UTC)
    deadline=hour+timedelta(hours=1) if first else scope.deadline
    if not hour <= scope.run.verified_at <= now < deadline <= hour+timedelta(hours=1):
        return False
    hooks=client.event_hooks
    if (set(hooks)!={"request","response"} or hooks["response"] or len(hooks["request"])!=1
            or type(hooks["request"][0]) is not _PrivateEmployerRequestCounter):
        return False
    counter=hooks["request"][0]
    if (type(counter.physical) is not dict or type(counter.steps) is not dict
            or counter.physical != {"index":1,"employer":0} or counter.steps != {"detail":0,"form":0}
            or any(type(v) is not int for v in (*counter.physical.values(),*counter.steps.values()))
            or counter.deadline != deadline):
        return False
    view=copy(client)
    view.event_hooks={"request":[],"response":[]}
    return _direct_client(view,client._transport)
