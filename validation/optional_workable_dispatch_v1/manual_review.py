"""Offline candidate: admit a manual run only to the existing no-write Workable review.

The host must independently verify GitHub metadata and the committed fan-in reference.
Do not supply an environment variable, run input, or unsigned artifact as authority.
There is no workflow, issuer, network client, database writer, or publisher here.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from hashlib import sha256

from pydantic import ValidationError

from job_scout.production_registry import canonical_json
from job_scout.shard_fanin import FanInReport
from validation.optional_workable_dispatch_v1.dispatch import CoreScope, ReservedRoute
from validation.optional_workable_dispatch_v1.review_envelope import ReviewLimits, collect_review

_MAX_PROOF_BYTES = 64 * 1024
_MAX_SCHEDULE_BYTES = 1024
_REPOSITORY_ID = 1356268330
_INVENTORY_WORKFLOW_ID = 372329489
_MAX_CORE_AGE = timedelta(minutes=30)


@dataclass(frozen=True)
class ManualRun:
    repository_id: int
    workflow_id: int
    workflow_run_id: int
    actor_id: int
    triggering_actor_id: int
    attempt: int
    event: str
    ref: str
    commit: str


@dataclass(frozen=True)
class VerifiedPlanArtifact:
    """Metadata from an independently verified original run artifact."""

    run: ManualRun
    artifact_id: int
    artifact_sha256: str
    schedule_sha256: str


@dataclass(frozen=True)
class CommittedManualCore:
    cohort: int
    inventory_run_id: str
    plan_id: str
    registry_sha256: str
    manifest_sha256: str
    artifact_set_sha256: str
    report_sha256: str


def _unique_fields(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate report field")
    return result


def _is_confirmed_manual_plan(
    plan: VerifiedPlanArtifact, run: ManualRun, cohort: int, schedule_bytes: bytes,
) -> bool:
    if (
        type(plan) is not VerifiedPlanArtifact
        or type(plan.run) is not ManualRun
        or plan.run != run
        or type(plan.artifact_id) is not int
        or plan.artifact_id <= 0
        or any(not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None
               for digest in (plan.artifact_sha256, plan.schedule_sha256))
        or type(schedule_bytes) is not bytes
        or not 1 <= len(schedule_bytes) <= _MAX_SCHEDULE_BYTES
        or sha256(schedule_bytes).hexdigest() != plan.schedule_sha256
    ):
        return False
    try:
        schedule = json.loads(schedule_bytes.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, UnicodeError):
        return False
    return (
        isinstance(schedule, dict)
        and set(schedule) == {"should_run", "cohort", "trigger"}
        and schedule["should_run"] is True
        and type(schedule["cohort"]) is int
        and schedule["cohort"] == cohort
        and schedule["trigger"] == "workflow_dispatch"
    )


def attested_manual_scope(
    *,
    observed: ManualRun,
    expected: ManualRun,
    cohort: int,
    committed: CommittedManualCore,
    report_bytes: bytes,
    plan: VerifiedPlanArtifact,
    schedule_bytes: bytes,
    now: datetime,
) -> CoreScope | None:
    """Bind one exact manual attempt and committed healthy core to the signed route."""
    if (
        type(observed) is not ManualRun
        or type(expected) is not ManualRun
        or observed != expected
        or observed.event != "workflow_dispatch"
        or observed.ref != "refs/heads/main"
        or any(type(value) is not int or value <= 0 for value in (
            observed.repository_id, observed.workflow_id, observed.workflow_run_id,
            observed.actor_id, observed.triggering_actor_id, observed.attempt,
        ))
        or observed.repository_id != _REPOSITORY_ID
        or observed.workflow_id != _INVENTORY_WORKFLOW_ID
        or observed.attempt != 1
        or observed.actor_id != observed.triggering_actor_id
        or not isinstance(observed.commit, str)
        or re.fullmatch(r"[a-f0-9]{40}", observed.commit) is None
        or type(cohort) is not int
        or cohort < 0
        or not _is_confirmed_manual_plan(plan, observed, cohort, schedule_bytes)
        or type(committed) is not CommittedManualCore
        or type(committed.cohort) is not int or committed.cohort != cohort
        or type(report_bytes) is not bytes
        or not 1 <= len(report_bytes) <= _MAX_PROOF_BYTES
        or sha256(report_bytes).hexdigest() != committed.report_sha256
        or not isinstance(now, datetime) or now.utcoffset() is None
    ):
        return None
    try:
        document = json.loads(report_bytes, object_pairs_hook=_unique_fields)
        if not isinstance(document, dict) or not isinstance(document.get("fan_in"), dict):
            return None
        fields = document["fan_in"]
        if fields.get("replayed") is not False or fields.get("hpe_deferred", False) is not False:
            return None
        report = FanInReport.model_validate(fields)
    except (ValidationError, ValueError, UnicodeError):
        return None
    times = (report.collection_started_at, report.collection_completed_at, report.persisted_at)
    metrics = report.metrics
    if (
        any(value.utcoffset() is None for value in times)
        or not times[0] <= times[1] <= times[2] <= now
        or now - times[2] >= _MAX_CORE_AGE
        or report.status != "success"
        or report.local_authorization_holds
        or metrics.targets_attempted == 0
        or metrics.targets_failed or metrics.targets_partial
        or metrics.targets_succeeded != metrics.targets_attempted
        or (
            report.run_id, report.inventory_plan_id, report.registry_sha256,
            report.shard_manifest_sha256, report.artifact_set_sha256,
        ) != (
            committed.inventory_run_id, committed.plan_id, committed.registry_sha256,
            committed.manifest_sha256, committed.artifact_set_sha256,
        )
        or not committed.inventory_run_id or not committed.plan_id
        or any(not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None for digest in (
            committed.registry_sha256, committed.manifest_sha256, committed.artifact_set_sha256,
        ))
    ):
        return None
    reference = sha256(canonical_json({
        "version": "manual-workable-review-core-v2",
        "plan_artifact": asdict(plan),
        "run": asdict(observed),
        "committed_core": asdict(committed),
        "cohort": cohort,
    }).encode()).hexdigest()
    return CoreScope(cohort, committed.inventory_run_id, reference)


def collect_attested_manual_review(
    *, observed: ManualRun, expected: ManualRun, cohort: int, committed: CommittedManualCore,
    report_bytes: bytes, plan: VerifiedPlanArtifact, schedule_bytes: bytes, approved_board: str, limits: ReviewLimits, route: ReservedRoute,
    signature: bytes, authenticate: Callable, open_claimant: Callable, open_response: Callable,
    now: Callable[[], datetime],
) -> dict:
    scope = attested_manual_scope(
        observed=observed, expected=expected, cohort=cohort, committed=committed,
        report_bytes=report_bytes, plan=plan, schedule_bytes=schedule_bytes, now=now(),
    )
    if scope is None:
        return {"status": "held_scope"}
    return collect_review(
        approved_board=approved_board, limits=limits, expected=scope, route=route,
        signature=signature, authenticate=authenticate, open_claimant=open_claimant,
        open_response=open_response, now=now,
    )
