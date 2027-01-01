"""Strict multi-source sourcing-plan configuration and orchestration."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from job_scout.collectors.ashby import AshbyCollector
from job_scout.collectors.base import JobCollector
from job_scout.collectors.greenhouse import GreenhouseCollector
from job_scout.collectors.lever import LeverCollector
from job_scout.collectors.smartrecruiters import SmartRecruitersCollector
from job_scout.collectors.workday import WorkdayCollector
from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    Job,
    JobLifecycle,
    LeverTargetConfig,
    MatchDecision,
    SearchBrief,
    SourceTarget,
    WorkdayTargetConfig,
)
from job_scout.funnel_diagnostics import ClientFunnelAccumulator, ClientFunnelDiagnostics
from job_scout.greenhouse_request import GreenhouseAttemptDenied
from job_scout.matching.matcher import match_job
from job_scout.matching.payload_projection import postgres_match_payload
from job_scout.normalization.core import normalize_title
from job_scout.orchestration.pipeline import PipelineSummary, run_pipeline
from job_scout.retention import retention_basis
from job_scout.search_brief import load_search_brief
from job_scout.storage.factory import create_repository
from job_scout.storage.inventory_runs import InventoryRunStore

# Backward-compatible module attribute for older callers/tests; runtime uses create_repository.
SQLiteRepository = create_repository


def _non_blank(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


def _coordinate(value: str) -> str:
    value = _non_blank(value)
    if any(character.isspace() for character in value):
        raise ValueError("must not contain whitespace")
    return value


class _PlanTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    company: str
    employer_id: str | None = None

    @field_validator("company")
    @classmethod
    def company_required(cls, value: str) -> str:
        return _non_blank(value)

    @field_validator("employer_id")
    @classmethod
    def employer_id_is_stable(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().casefold()
        if not value or not all(character.isalnum() or character in "._-" for character in value):
            raise ValueError(
                "employer_id must contain only letters, numbers, dots, underscores, or hyphens"
            )
        return value

    @property
    def target_identity(self) -> str:
        raise NotImplementedError

    def source_target(self) -> SourceTarget:
        raise NotImplementedError


class GreenhousePlanTarget(_PlanTarget):
    source: Literal["greenhouse"]
    board: str

    @field_validator("board")
    @classmethod
    def board_required(cls, value: str) -> str:
        return _coordinate(value)

    @property
    def target_identity(self) -> str:
        return f"greenhouse:{self.board}"

    def source_target(self) -> SourceTarget:
        return SourceTarget(
            board_id=self.board, company=self.company, employer_id=self.employer_id
        )


class AshbyPlanTarget(_PlanTarget):
    source: Literal["ashby"]
    board: str

    @field_validator("board")
    @classmethod
    def board_required(cls, value: str) -> str:
        return _coordinate(value)

    @property
    def target_identity(self) -> str:
        return f"ashby:{self.board}"

    def source_target(self) -> SourceTarget:
        return SourceTarget(
            board_id=self.board, company=self.company, employer_id=self.employer_id
        )


class SmartRecruitersPlanTarget(_PlanTarget):
    source: Literal["smartrecruiters"]
    board: str

    @field_validator("board")
    @classmethod
    def board_required(cls, value: str) -> str:
        value = _coordinate(value)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value):
            raise ValueError("invalid SmartRecruiters company identifier")
        return value.casefold()

    @property
    def target_identity(self) -> str:
        return f"smartrecruiters:{self.board}"

    def source_target(self) -> SourceTarget:
        return SourceTarget(
            board_id=self.board.casefold(), company=self.company, employer_id=self.employer_id
        )


class WorkdayPlanTarget(_PlanTarget):
    source: Literal["workday"]
    host: str
    tenant: str
    site: str

    @field_validator("host", "tenant", "site")
    @classmethod
    def coordinates_required(cls, value: str) -> str:
        return _coordinate(value)

    @property
    def config(self) -> WorkdayTargetConfig:
        return WorkdayTargetConfig(host=self.host, tenant=self.tenant, site=self.site)

    @property
    def target_identity(self) -> str:
        return f"workday:{self.config.board_id}"

    def source_target(self) -> SourceTarget:
        config = self.config
        return SourceTarget(
            board_id=config.board_id,
            company=self.company,
            employer_id=self.employer_id,
            workday=config,
        )


class LeverPlanTarget(_PlanTarget):
    source: Literal["lever"]
    instance: Literal["global", "eu"]
    site: str

    @field_validator("site")
    @classmethod
    def site_required(cls, value: str) -> str:
        return _coordinate(value)

    @property
    def config(self) -> LeverTargetConfig:
        return LeverTargetConfig(instance=self.instance, site=self.site)

    @property
    def target_identity(self) -> str:
        return f"lever:{self.config.board_id}"

    def source_target(self) -> SourceTarget:
        config = self.config
        return SourceTarget(
            board_id=config.board_id,
            company=self.company,
            employer_id=self.employer_id,
            lever=config,
        )


PlanTarget = Annotated[
    GreenhousePlanTarget
    | AshbyPlanTarget
    | SmartRecruitersPlanTarget
    | WorkdayPlanTarget
    | LeverPlanTarget,
    Field(discriminator="source"),
]


class SourcingPlan(BaseModel):
    """Where JobSift should look for vacancies for one SearchBrief."""

    model_config = ConfigDict(extra="forbid")

    plan_version: Literal["sourcing-plan-v1"] = "sourcing-plan-v1"
    plan_id: str
    search_brief: str
    database: str
    csv: str
    targets: list[PlanTarget] = Field(min_length=1)

    @field_validator("plan_id")
    @classmethod
    def plan_id_is_path_safe(cls, value: str) -> str:
        value = _non_blank(value)
        if not all(character.isalnum() or character in "._-" for character in value):
            raise ValueError("must contain only letters, numbers, dots, underscores, or hyphens")
        return value

    @field_validator("search_brief", "database", "csv")
    @classmethod
    def path_required(cls, value: str) -> str:
        return _non_blank(value)

    @model_validator(mode="after")
    def distinct_target_identities(self) -> SourcingPlan:
        identities = [target.target_identity for target in self.targets]
        duplicates = sorted({identity for identity in identities if identities.count(identity) > 1})
        if duplicates:
            raise ValueError(f"duplicate target identities: {', '.join(duplicates)}")
        return self


class SourcingTargetReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_identity: str
    source: str
    company: str
    status: str
    received: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    matched: int = 0
    rejected: int = 0
    exported: int = 0
    errors: list[str] = Field(default_factory=list)


class SourcingRunReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_id: str
    started_at: datetime
    completed_at: datetime
    status: Literal["success", "partial", "failure"]
    total_targets: int
    successful_targets: int
    partial_targets: int
    failed_targets: int
    total_received: int
    total_new: int
    total_changed: int
    total_unchanged: int
    total_matched: int
    total_rejected: int
    total_exported: int
    targets: list[SourcingTargetReport]
    report_path: str | None = None


class InventoryTargetReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_identity: str
    source: str
    company: str
    status: str
    received: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    errors: list[str] = Field(default_factory=list)


class InventoryRunReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    plan_id: str
    started_at: datetime
    completed_at: datetime
    status: Literal["success", "partial", "failure"]
    total_targets: int
    successful_targets: int
    partial_targets: int
    failed_targets: int
    total_received: int
    total_new: int
    total_changed: int
    total_unchanged: int
    targets: list[InventoryTargetReport]
    report_path: str | None = None


class InventoryEvaluationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    client_id: str
    evaluated_at: datetime
    total_evaluated: int
    total_matched: int
    total_needs_review: int = 0
    total_rejected: int
    funnel: ClientFunnelDiagnostics


@dataclass(frozen=True)
class RecentInventorySnapshot:
    """One retained payload snapshot that can be reused for every client."""

    evaluated_at: datetime
    retention_hours: int
    jobs: tuple[Job, ...]
    # Matching-only snapshots may omit descriptions only for title misses
    # against this exact role list. Never reuse them with another brief.
    description_projection_roles: tuple[str, ...] | None = None


class _ObservedCollector:
    def __init__(self, collector: JobCollector) -> None:
        self.collector = collector
        self.source = collector.source
        self.result: CollectionResult | None = None

    def collect(self, target: SourceTarget) -> CollectionResult:
        self.result = self.collector.collect(target)
        return self.result


CollectorFactory = Callable[[str], JobCollector]


def default_collector_factory(source: str) -> JobCollector:
    return {
        "greenhouse": GreenhouseCollector,
        "ashby": AshbyCollector,
        "smartrecruiters": SmartRecruitersCollector,
        "workday": WorkdayCollector,
        "lever": LeverCollector,
    }[source]()


def load_sourcing_plan(path: Path) -> SourcingPlan:
    return SourcingPlan.model_validate_json(path.read_text(encoding="utf-8"))


def _resolve_path(value: str, base_dir: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else base_dir / path


def _close_collector(collector: JobCollector) -> None:
    client = getattr(collector, "client", None)
    if client is not None:
        client.close()


def _target_report(
    plan_target: PlanTarget,
    summary: PipelineSummary,
    result: CollectionResult | None,
    extra_error: str | None = None,
) -> SourcingTargetReport:
    errors = list(result.errors) if result is not None else []
    if extra_error:
        errors.append(extra_error)
    return SourcingTargetReport(
        target_identity=plan_target.target_identity,
        source=plan_target.source,
        company=plan_target.company,
        status=summary.status,
        received=summary.received,
        new=summary.new,
        changed=summary.changed,
        unchanged=summary.unchanged,
        matched=summary.matched,
        rejected=summary.rejected,
        exported=summary.exported,
        errors=errors,
    )


def _inventory_target_report(
    plan_target: PlanTarget,
    *,
    status: str,
    received: int = 0,
    states: dict[str, JobLifecycle] | None = None,
    errors: list[str] | None = None,
) -> InventoryTargetReport:
    states = states or {}
    return InventoryTargetReport(
        target_identity=plan_target.target_identity,
        source=plan_target.source,
        company=plan_target.company,
        status=status,
        received=received,
        new=sum(state is JobLifecycle.NEW for state in states.values()),
        changed=sum(state is JobLifecycle.CHANGED for state in states.values()),
        unchanged=sum(state is JobLifecycle.SEEN for state in states.values()),
        errors=list(errors or []),
    )


def collect_inventory_plan(
    plan: SourcingPlan,
    *,
    repository: SQLiteRepository,
    reports_dir: Path | None = None,
    collector_factory: CollectorFactory = default_collector_factory,
) -> InventoryRunReport:
    """Collect shared source inventory without matching or delivery side effects."""
    reports_dir = (reports_dir or Path("runs").resolve()).resolve()
    started_at = datetime.now(UTC)
    run_id = str(uuid5(NAMESPACE_URL, f"inventory:{plan.plan_id}:{started_at.isoformat()}"))
    inventory = InventoryRunStore(repository)
    inventory.create(run_id=run_id, plan_id=plan.plan_id, started_at=started_at)
    target_reports: list[InventoryTargetReport] = []

    for plan_target in plan.targets:
        collector: JobCollector | None = None
        try:
            collector = collector_factory(plan_target.source)
            result = collector.collect(plan_target.source_target())
            states: dict[str, JobLifecycle] = {}
            received = 0
            if result.status in {CollectionStatus.SUCCESS, CollectionStatus.PARTIAL}:
                received = len(result.jobs)
                states = repository.upsert_jobs(result.jobs)
                inventory.add_jobs(
                    run_id=run_id,
                    target_identity=plan_target.target_identity,
                    jobs=result.jobs,
                )
            target_reports.append(
                _inventory_target_report(
                    plan_target,
                    status=result.status.value,
                    received=received,
                    states=states,
                    errors=result.errors,
                )
            )
        except GreenhouseAttemptDenied as hold:
            target_reports.append(_inventory_target_report(
                plan_target, status="local_authorization_hold",
                errors=[f"local authorization hold: {hold.phase.value}"],
            ))
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            target_reports.append(
                _inventory_target_report(
                    plan_target,
                    status=CollectionStatus.PROVIDER_ERROR.value,
                    errors=[f"orchestration error: {type(exc).__name__}: {exc}"],
                )
            )
        finally:
            if collector is not None:
                _close_collector(collector)

    successful = sum(report.status == "success" for report in target_reports)
    partial = sum(report.status in {"partial", "local_authorization_hold"} for report in target_reports)
    failed = len(target_reports) - successful - partial
    status: Literal["success", "partial", "failure"]
    status = (
        "success"
        if not partial and not failed
        else "partial"
        if successful or partial
        else "failure"
    )
    completed_at = datetime.now(UTC)
    inventory.finish(run_id=run_id, status=status, completed_at=completed_at)
    report = InventoryRunReport(
        run_id=run_id,
        plan_id=plan.plan_id,
        started_at=started_at,
        completed_at=completed_at,
        status=status,
        total_targets=len(target_reports),
        successful_targets=successful,
        partial_targets=partial,
        failed_targets=failed,
        total_received=sum(item.received for item in target_reports),
        total_new=sum(item.new for item in target_reports),
        total_changed=sum(item.changed for item in target_reports),
        total_unchanged=sum(item.unchanged for item in target_reports),
        targets=target_reports,
    )
    output = reports_dir / plan.plan_id
    output.mkdir(parents=True, exist_ok=True)
    report_path = output / f"{report.started_at.strftime('%Y%m%dT%H%M%S%fZ')}-inventory.json"
    report.report_path = str(report_path)
    report_path.write_text(
        json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return report


# Matching reads normalized evidence, not rendered HTML or unrelated provider
# metadata. Keep the exact native matcher marker; preserve the original payload
# for malformed omitted fields and JSONB-unsupported values.
_POSTGRES_RUN_MATCH_INVENTORY_SQL = f"""
SELECT j.id, CASE
    WHEN jsonb_typeof(decoded.payload) = 'object'
      AND COALESCE(jsonb_typeof(decoded.payload->'description_html'), 'null') IN ('null', 'string')
      AND COALESCE(jsonb_typeof(decoded.payload->'raw_metadata'), 'object') = 'object'
    THEN ({postgres_match_payload("decoded.payload")})::text
    ELSE j.payload_json
END AS payload_json, j.first_seen_at, e.posted_at AS retention_posted_at
FROM (SELECT DISTINCT job_id FROM inventory_run_jobs WHERE run_id=?) r
JOIN jobs j ON j.id=r.job_id
LEFT JOIN job_retention_evidence e ON e.job_id=j.id
CROSS JOIN LATERAL (
    SELECT CASE WHEN pg_input_is_valid(j.payload_json, 'jsonb')
        THEN j.payload_json::jsonb END AS payload
    OFFSET 0 -- keep decoding once per joined job
) decoded
WHERE j.lifecycle!='closed'
ORDER BY j.id
"""


def evaluate_inventory_run(
    *,
    repository: SQLiteRepository,
    run_id: str,
    brief: SearchBrief,
    retention_hours: int,
    evaluated_at: datetime | None = None,
    match_scope_id: str | None = None,
) -> InventoryEvaluationReport:
    """Evaluate one retained shared-inventory run without recollecting sources."""
    if retention_hours < 1:
        raise ValueError("retention_hours must be at least 1")
    evaluation_time = evaluated_at or datetime.now(UTC)
    evaluation_time = (
        evaluation_time.replace(tzinfo=UTC)
        if evaluation_time.tzinfo is None
        else evaluation_time.astimezone(UTC)
    )
    cutoff = evaluation_time - timedelta(hours=retention_hours)
    funnel = ClientFunnelAccumulator(evaluation_time)
    matched = 0
    needs_review = 0
    rejected = 0
    evaluated = 0
    match_rows: list[tuple[object, ...]] = []
    scoped_rows: list[tuple[object, ...]] = []
    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if getattr(connection, "is_postgres", False):
            cursor = connection.execute(_POSTGRES_RUN_MATCH_INVENTORY_SQL, (run_id,))
        else:
            cursor = connection.execute(
                "SELECT DISTINCT j.id,j.payload_json,j.first_seen_at,"
                "e.posted_at AS retention_posted_at FROM inventory_run_jobs r "
                "JOIN jobs j ON j.id=r.job_id "
                "LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
                "WHERE r.run_id=? AND j.lifecycle!='closed' "
                "ORDER BY j.id",
                (run_id,),
            )
        for row in cursor:
            job = Job.model_validate_json(row["payload_json"])
            retention_posted_at = (
                datetime.fromisoformat(row["retention_posted_at"])
                if row["retention_posted_at"]
                else None
            )
            basis = retention_basis(
                retention_posted_at=retention_posted_at,
                posted_at=job.posted_at,
                first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
            )
            if basis < cutoff:
                continue
            match = match_job(job, brief).model_copy(
                update={"evaluated_at": evaluation_time}
            )
            funnel.observe(job, match)
            match_rows.append(repository._match_row(match))
            if match_scope_id is not None:
                scoped_rows.append(repository._scoped_match_row(match, match_scope_id))
            evaluated += 1
            if match.decision in {
                MatchDecision.STRONG_MATCH,
                MatchDecision.POSSIBLE_MATCH,
            }:
                matched += 1
            elif match.decision is MatchDecision.NEEDS_REVIEW:
                needs_review += 1
            else:
                rejected += 1
        if match_rows:
            connection.executemany(
                "INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                match_rows,
            )
        if scoped_rows:
            connection.executemany(
                "INSERT OR REPLACE INTO scoped_job_matches "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                scoped_rows,
            )

    return InventoryEvaluationReport(
        run_id=run_id,
        client_id=brief.client_id,
        evaluated_at=evaluation_time,
        total_evaluated=evaluated,
        total_matched=matched,
        total_needs_review=needs_review,
        total_rejected=rejected,
        funnel=funnel.snapshot(),
    )


# Shared-inventory matching and funnel diagnostics consume normalized evidence
# and the exact native attendance marker, not the full provider report or HTML.
# Batch assembly still reads unchanged stored jobs. Keep the original payload
# for unexpected types so
# dropping these fields cannot hide a validation failure. The safe projection
# also falls back for valid Python JSON that jsonb cannot represent (e.g. NUL).
_POSTGRES_MATCH_INVENTORY_RETENTION_SQL = """
FROM jobs j
LEFT JOIN job_retention_evidence e ON e.job_id=j.id
CROSS JOIN LATERAL (
    SELECT CASE WHEN pg_input_is_valid(j.payload_json, 'jsonb')
        THEN j.payload_json::jsonb END AS payload
) decoded
WHERE j.lifecycle!='closed'
  AND CASE
      WHEN NULLIF(e.posted_at,'') IS NOT NULL THEN e.posted_at::timestamptz
      -- Keep the rare unclassifiable payload for the typed cutoff below.
      WHEN payload IS NULL THEN 'infinity'::timestamptz
      ELSE COALESCE(NULLIF(payload->>'posted_at',''), j.first_seen_at)::timestamptz
      END >= ?::timestamptz
ORDER BY j.id
"""

_POSTGRES_MATCH_INVENTORY_SQL = f"""
SELECT CASE
    WHEN jsonb_typeof(payload) = 'object'
      AND COALESCE(jsonb_typeof(payload->'description_html'), 'null') IN ('null','string')
      AND COALESCE(jsonb_typeof(payload->'raw_metadata'), 'object') = 'object'
    THEN ({postgres_match_payload("payload")})::text
    ELSE j.payload_json
END AS payload_json,
CASE WHEN NULLIF(e.posted_at,'') IS NOT NULL THEN NULL
     WHEN payload IS NULL THEN j.first_seen_at
END AS fallback_first_seen_at
""" + _POSTGRES_MATCH_INVENTORY_RETENTION_SQL


# The same retention query, with a separate matching-only projection for a
# known immutable brief. Malformed JSON or description types keep the original
# payload and its normal validation error; no unverified field is hidden.
_MATCH_DESCRIPTION_PROJECTION_SAFE = """
jsonb_typeof(payload) = 'object'
  AND COALESCE(jsonb_typeof(payload->'description_html'), 'null') IN ('null','string')
  AND COALESCE(jsonb_typeof(payload->'raw_metadata'), 'object') = 'object'
  AND COALESCE(jsonb_typeof(payload->'description_text'), 'null') IN ('null','string')
"""
_POSTGRES_TITLE_MATCH_INVENTORY_SQL = f"""
SELECT j.id AS storage_id,
CASE WHEN {_MATCH_DESCRIPTION_PROJECTION_SAFE}
    THEN ({postgres_match_payload("payload", omit_stale_text=True)})::text
    ELSE j.payload_json
END AS payload_json,
CASE WHEN {_MATCH_DESCRIPTION_PROJECTION_SAFE}
    THEN jsonb_typeof(payload->'description_text') = 'string'
    ELSE false
END AS description_omitted,
CASE WHEN NULLIF(e.posted_at,'') IS NOT NULL THEN NULL
     WHEN payload IS NULL THEN j.first_seen_at
END AS fallback_first_seen_at
""" + _POSTGRES_MATCH_INVENTORY_RETENTION_SQL


def _typed_projection_job(row, cutoff):
    job = Job.model_validate_json(row["payload_json"])
    if row["fallback_first_seen_at"] is not None and retention_basis(
        retention_posted_at=None,
        posted_at=job.posted_at,
        first_seen_at=datetime.fromisoformat(row["fallback_first_seen_at"]),
    ) < cutoff:
        return None
    return job


def _title_needs_description(title: str, roles: tuple[str, ...]) -> bool:
    # This is solely a read projection of the frozen matcher's first title
    # predicate; the matcher remains the authoritative decision. Keep exact
    # Python normalization and prove parity rather than approximate in SQL.
    normalized = normalize_title(title)
    return any(normalize_title(role) in normalized for role in roles)


def _load_title_match_jobs(connection, *, cutoff, brief: SearchBrief):
    # Both reads refer to the same retained rows, even if a concurrent
    # inventory updates a description between statements.
    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    jobs = []
    hydrate = {}
    roles = tuple(brief.target_roles)
    for row in connection.execute(_POSTGRES_TITLE_MATCH_INVENTORY_SQL, (cutoff.isoformat(),)):
        job = _typed_projection_job(row, cutoff)
        if job is None:
            continue
        if row["description_omitted"] is True and _title_needs_description(job.title, roles):
            hydrate[row["storage_id"]] = len(jobs)
        jobs.append(job)
    if hydrate:
        rows = connection.execute(
            "SELECT id,payload_json::jsonb->>'description_text' AS description_text "
            "FROM jobs WHERE id=ANY(?)",
            (list(hydrate),),
        ).fetchall()
        received = set()
        for row in rows:
            identity, text = row["id"], row["description_text"]
            if identity not in hydrate or identity in received or not isinstance(text, str):
                raise ValueError("matching description snapshot did not agree with its original rows")
            index = hydrate[identity]
            jobs[index] = jobs[index].model_copy(update={"description_text": text})
            received.add(identity)
        if received != set(hydrate):
            raise ValueError("matching description snapshot was incomplete")
    return jobs


def load_recent_inventory_snapshot(
    *,
    repository: SQLiteRepository,
    retention_hours: int = 72,
    evaluated_at: datetime | None = None,
    matching_brief: SearchBrief | None = None,
) -> RecentInventorySnapshot:
    """Load the recent matching snapshot once so active clients share one read."""
    if retention_hours < 1:
        raise ValueError("retention_hours must be at least 1")
    evaluation_time = evaluated_at or datetime.now(UTC)
    evaluation_time = (
        evaluation_time.replace(tzinfo=UTC)
        if evaluation_time.tzinfo is None
        else evaluation_time.astimezone(UTC)
    )
    cutoff = evaluation_time - timedelta(hours=retention_hours)
    jobs: list[Job] = []
    projection_roles = None

    with repository.connect() as connection:
        if getattr(connection, "is_postgres", False) and matching_brief is not None:
            projection_roles = tuple(matching_brief.target_roles)
            jobs = _load_title_match_jobs(connection, cutoff=cutoff, brief=matching_brief)
        elif getattr(connection, "is_postgres", False):
            # Do the retention cut inside Neon so stale JSON payloads never cross
            # the wire. TEXT timestamps are canonical ISO-8601 values in this
            # schema, so timestamptz casts preserve the existing retention rule.
            cursor = connection.execute(
                _POSTGRES_MATCH_INVENTORY_SQL,
                (cutoff.isoformat(),),
            )
            for row in cursor:
                # Preserve the typed cutoff for non-JSONB-compatible payloads.
                job = _typed_projection_job(row, cutoff)
                if job is not None:
                    jobs.append(job)
        else:
            # Keep SQLite semantics independent of JSON SQL extensions.
            cursor = connection.execute(
                "SELECT j.payload_json,j.first_seen_at,"
                "e.posted_at AS retention_posted_at "
                "FROM jobs j LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
                "WHERE j.lifecycle!='closed' ORDER BY j.id"
            )
            for row in cursor:
                job = Job.model_validate_json(row["payload_json"])
                retention_posted_at = (
                    datetime.fromisoformat(row["retention_posted_at"])
                    if row["retention_posted_at"]
                    else None
                )
                basis = retention_basis(
                    retention_posted_at=retention_posted_at,
                    posted_at=job.posted_at,
                    first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
                )
                if basis >= cutoff:
                    jobs.append(job)

    return RecentInventorySnapshot(
        evaluated_at=evaluation_time,
        retention_hours=retention_hours,
        jobs=tuple(jobs),
        description_projection_roles=projection_roles,
    )


def evaluate_recent_inventory(
    *,
    repository: SQLiteRepository,
    brief: SearchBrief,
    retention_hours: int = 72,
    evaluated_at: datetime | None = None,
    match_scope_id: str | None = None,
    snapshot: RecentInventorySnapshot | None = None,
) -> tuple[InventoryEvaluationReport, tuple[str, ...]]:
    """Evaluate the currently retained shared inventory for one client.

    Collection is intentionally separate. Only active payloads whose shared
    retention basis is inside the retention window participate; posting freshness
    is still enforced later by daily-batch assembly using the SearchBrief policy.
    """
    if retention_hours < 1:
        raise ValueError("retention_hours must be at least 1")
    evaluation_time = evaluated_at or datetime.now(UTC)
    evaluation_time = (
        evaluation_time.replace(tzinfo=UTC)
        if evaluation_time.tzinfo is None
        else evaluation_time.astimezone(UTC)
    )
    cutoff = evaluation_time - timedelta(hours=retention_hours)
    if snapshot is not None:
        if snapshot.retention_hours != retention_hours:
            raise ValueError("snapshot retention window does not match evaluation")
        if snapshot.evaluated_at != evaluation_time:
            raise ValueError("snapshot time does not match evaluation time")
        if snapshot.description_projection_roles is not None and snapshot.description_projection_roles != tuple(brief.target_roles):
            raise ValueError("matching-only snapshot role list does not match evaluation")

    funnel = ClientFunnelAccumulator(evaluation_time)
    matched = 0
    needs_review = 0
    rejected = 0
    evaluated = 0
    candidate_job_ids: list[str] = []
    match_rows: list[tuple[object, ...]] = []
    scoped_rows: list[tuple[object, ...]] = []
    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if snapshot is None:
            if getattr(connection, "is_postgres", False):
                cursor = connection.execute(
                    _POSTGRES_MATCH_INVENTORY_SQL,
                    (cutoff.isoformat(),),
                )
                jobs = tuple(
                    Job.model_validate_json(row["payload_json"]) for row in cursor
                )
            else:
                cursor = connection.execute(
                    "SELECT j.payload_json,j.first_seen_at,"
                    "e.posted_at AS retention_posted_at "
                    "FROM jobs j LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
                    "WHERE j.lifecycle!='closed' ORDER BY j.id"
                )
                retained_jobs: list[Job] = []
                for row in cursor:
                    job = Job.model_validate_json(row["payload_json"])
                    retention_posted_at = (
                        datetime.fromisoformat(row["retention_posted_at"])
                        if row["retention_posted_at"]
                        else None
                    )
                    basis = retention_basis(
                        retention_posted_at=retention_posted_at,
                        posted_at=job.posted_at,
                        first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
                    )
                    if basis >= cutoff:
                        retained_jobs.append(job)
                jobs = tuple(retained_jobs)
        else:
            jobs = snapshot.jobs

        for job in jobs:
            match = match_job(job, brief).model_copy(
                update={"evaluated_at": evaluation_time}
            )
            funnel.observe(job, match)
            match_rows.append(repository._match_row(match))
            if match_scope_id is not None:
                scoped_rows.append(repository._scoped_match_row(match, match_scope_id))
            evaluated += 1
            if match.decision in {
                MatchDecision.STRONG_MATCH,
                MatchDecision.POSSIBLE_MATCH,
            }:
                matched += 1
                candidate_job_ids.append(job.id)
            elif match.decision is MatchDecision.NEEDS_REVIEW:
                needs_review += 1
                candidate_job_ids.append(job.id)
            else:
                rejected += 1
        if match_rows:
            connection.executemany(
                "INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                match_rows,
            )
        if scoped_rows:
            connection.executemany(
                "INSERT OR REPLACE INTO scoped_job_matches "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                scoped_rows,
            )

    scope_id = f"shared-inventory:{cutoff.isoformat()}:{evaluation_time.isoformat()}"
    return (
        InventoryEvaluationReport(
            run_id=scope_id,
            client_id=brief.client_id,
            evaluated_at=evaluation_time,
            total_evaluated=evaluated,
            total_matched=matched,
            total_needs_review=needs_review,
            total_rejected=rejected,
            funnel=funnel.snapshot(),
        ),
        tuple(candidate_job_ids),
    )


def run_sourcing_plan(
    plan: SourcingPlan,
    *,
    base_dir: Path | None = None,
    reports_dir: Path | None = None,
    collector_factory: CollectorFactory = default_collector_factory,
) -> SourcingRunReport:
    """Run every configured target sequentially through the existing pipeline."""
    base_dir = (base_dir or Path.cwd()).resolve()
    reports_dir = (reports_dir or Path("runs").resolve()).resolve()
    started_at = datetime.now(UTC)
    brief = load_search_brief(_resolve_path(plan.search_brief, base_dir))
    database_path = _resolve_path(plan.database, base_dir)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    repository = create_repository(database_path)
    csv_path = _resolve_path(plan.csv, base_dir)
    target_reports: list[SourcingTargetReport] = []

    for plan_target in plan.targets:
        collector: JobCollector | None = None
        observer: _ObservedCollector | None = None
        try:
            collector = collector_factory(plan_target.source)
            observer = _ObservedCollector(collector)
            summary = run_pipeline(
                collector=observer,
                target=plan_target.source_target(),
                profile=brief,
                repository=repository,
                csv_path=csv_path,
            )
            target_reports.append(_target_report(plan_target, summary, observer.result))
        except GreenhouseAttemptDenied as hold:
            target_reports.append(_target_report(
                plan_target, PipelineSummary(status="local_authorization_hold"), None,
                f"local authorization hold: {hold.phase.value}",
            ))
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            # Keep operational target errors from stopping later targets.
            target_reports.append(
                _target_report(
                    plan_target,
                    PipelineSummary(status="provider_error"),
                    observer.result if observer else None,
                    f"orchestration error: {type(exc).__name__}: {exc}",
                )
            )
        finally:
            if collector is not None:
                _close_collector(collector)

    successful = sum(report.status == "success" for report in target_reports)
    partial = sum(report.status in {"partial", "local_authorization_hold"} for report in target_reports)
    failed = len(target_reports) - successful - partial
    status: Literal["success", "partial", "failure"]
    status = (
        "success"
        if not partial and not failed
        else "partial"
        if successful or partial
        else "failure"
    )
    totals = {
        name: sum(getattr(report, name) for report in target_reports)
        for name in ("received", "new", "changed", "unchanged", "matched", "rejected", "exported")
    }
    report = SourcingRunReport(
        plan_id=plan.plan_id,
        started_at=started_at,
        completed_at=datetime.now(UTC),
        status=status,
        total_targets=len(target_reports),
        successful_targets=successful,
        partial_targets=partial,
        failed_targets=failed,
        total_received=totals["received"],
        total_new=totals["new"],
        total_changed=totals["changed"],
        total_unchanged=totals["unchanged"],
        total_matched=totals["matched"],
        total_rejected=totals["rejected"],
        total_exported=totals["exported"],
        targets=target_reports,
    )
    output = reports_dir / plan.plan_id
    output.mkdir(parents=True, exist_ok=True)
    report_path = output / f"{report.started_at.strftime('%Y%m%dT%H%M%S%fZ')}.json"
    report.report_path = str(report_path)
    report_path.write_text(
        json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return report
