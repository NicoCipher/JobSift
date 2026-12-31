"""Production Workday index-first collection.

The production adapter uses the read-only Workday list index to avoid hydrating an
entire board when only a small client-relevant subset can pass the deterministic
matcher title gate. Negative filtering is allowed only after complete index
coverage. Incomplete index evidence normally falls back to the legacy full
collector; a narrowly scoped capped slice may supply positive evidence only.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from job_scout.collectors.workday import HPE_BOARD_ID, HPE_REQUEST_SPACING_SECONDS, WorkdayCollector
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.models import (
    CollectionResult,
    CollectionStatus,
    Job,
    SearchBrief,
    SourceTarget,
)
from job_scout.operator_clients import OperatorClientStore
from job_scout.production_registry import ProductionSourceRegistry, ProductionTarget
from job_scout.search_brief import load_search_brief
from job_scout.sourcing_plan import load_sourcing_plan
from job_scout.workday_index import (
    CAP_TOTAL,
    FIRST_LISTING_SHAPE_ERRORS,
    TERMINAL_LISTING_STATUSES,
    UNSAFE_CAP_PARTITION_ERRORS,
    WorkdayIndexScanner,
    WorkdayIndexTargetResult,
    definitely_older_than_72h,
    role_title_candidate,
)
from job_scout.workday_index import (
    LIMIT as WORKDAY_INDEX_PAGE_LIMIT,
)

HPE_POST_SCAN_DETAIL_COOLDOWN_SECONDS = 20.0
MGB_BOARD_ID = "massgeneralbrigham.wd1.myworkdayjobs.com:massgeneralbrigham:mgbexternal"
MGB_PILOT_MAX_DETAILS = 4
_FIRST_PAGE_DIAGNOSTIC_BOARDS = frozenset({
    "alto.wd1.myworkdayjobs.com:alto:Alto_External_Career_Site",
    "alto.wd1.myworkdayjobs.com:alto:FuzeHealthCareerSite",
})


def _first_page_failure_class(
    index: WorkdayIndexTargetResult,
) -> Literal["http_other_4xx", "http_unexpected_status", "transport", "invalid_shape"] | None:
    """Return a bounded label, never the provider's error or exception text."""
    if index.broad_total is not None or len(index.errors) != 1:
        return None
    prefix = "broad offset 0: "
    error = index.errors[0]
    if not error.startswith(prefix):
        return None
    if index.status is CollectionStatus.NETWORK_FAILURE:
        return "transport"
    if index.status is CollectionStatus.PARSE_FAILURE:
        return "invalid_shape"
    match = re.fullmatch(r"HTTP ([1-4][0-9]{2})", error.removeprefix(prefix))
    if index.status is not CollectionStatus.PROVIDER_ERROR or match is None:
        return None
    code = int(match[1])
    if code in {200, 401, 403, 404, 429}:  # measured elsewhere or not a failure
        return None
    return "http_other_4xx" if code >= 400 else "http_unexpected_status"


class WorkdayBriefBinding(BaseModel):
    """Immutable binding for one active profile SearchBrief."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str | None = None
    brief_json: str | None = None
    sha256: str

    @model_validator(mode="after")
    def exactly_one_source(self) -> WorkdayBriefBinding:
        if (self.path is None) == (self.brief_json is None):
            raise ValueError("Workday SearchBrief binding needs exactly one source")
        return self



class WorkdayRetainedCandidateBinding(BaseModel):
    """Retained Workday provider identities that could still match an active brief."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    board_id: str
    source_job_ids: list[str]

def resolve_retained_workday_candidate_bindings(
    *,
    repository,
    briefs: list[SearchBrief],
) -> list[WorkdayRetainedCandidateBinding]:
    """Freeze only retained Workday identities whose stored title can still match."""
    if not briefs:
        return []

    grouped: dict[str, set[str]] = defaultdict(set)
    with repository.connect() as connection:
        if getattr(connection, "is_postgres", False):
            # Planning only needs provenance plus title. Keep large descriptions
            # and provider metadata inside Neon instead of transferring full JSON.
            rows = connection.execute(
                "SELECT source_board_id,source_job_id,"
                "payload_json::jsonb->>'source' AS payload_source,"
                "payload_json::jsonb->>'source_board_id' AS payload_board_id,"
                "payload_json::jsonb->>'source_job_id' AS payload_source_job_id,"
                "payload_json::jsonb->>'title' AS title "
                "FROM jobs WHERE source='workday' AND lifecycle!='closed' "
                "ORDER BY source_board_id,source_job_id"
            ).fetchall()
            for row in rows:
                if (
                    row["payload_source"] != "workday"
                    or row["payload_board_id"] != row["source_board_id"]
                    or row["payload_source_job_id"] != row["source_job_id"]
                    or not row["title"]
                ):
                    raise ValueError(
                        "retained Workday job provenance is inconsistent"
                    )
                if any(
                    role_title_candidate(row["title"], brief) for brief in briefs
                ):
                    grouped[row["source_board_id"]].add(row["source_job_id"])
        else:
            rows = connection.execute(
                "SELECT source_board_id,source_job_id,payload_json FROM jobs "
                "WHERE source='workday' AND lifecycle!='closed' "
                "ORDER BY source_board_id,source_job_id"
            ).fetchall()
            for row in rows:
                job = Job.model_validate_json(row["payload_json"])
                if (
                    job.source != "workday"
                    or job.source_board_id != row["source_board_id"]
                    or job.source_job_id != row["source_job_id"]
                ):
                    raise ValueError(
                        "retained Workday job provenance is inconsistent"
                    )
                if any(role_title_candidate(job.title, brief) for brief in briefs):
                    grouped[job.source_board_id].add(job.source_job_id)

    return [
        WorkdayRetainedCandidateBinding(
            board_id=board_id,
            source_job_ids=sorted(source_job_ids),
        )
        for board_id, source_job_ids in sorted(grouped.items())
    ]


def _repo_relative(path: Path, repo_root: Path) -> str:
    resolved_root = repo_root.resolve()
    resolved = path.resolve()
    try:
        return resolved.relative_to(resolved_root).as_posix()
    except ValueError as exc:
        raise ValueError("active SearchBrief must live inside the repository") from exc


def resolve_active_workday_brief_bindings(
    *,
    repository,
    plan_dir: Path,
    repo_root: Path,
) -> list[WorkdayBriefBinding]:
    """Bind active delivery profiles to exact SearchBrief repository bytes."""

    profiles = ClientDeliveryProfileStore(repository).active()
    if not profiles:
        return []

    operator_clients = OperatorClientStore(repository)
    operator_clients_by_profile = {
        (client.client_id, client.destination_id): client
        for client in operator_clients.list()
    }
    plans_by_id: dict[str, list[tuple[Path, object]]] = {}
    for path in sorted(plan_dir.glob("*.json")):
        plan = load_sourcing_plan(path)
        plans_by_id.setdefault(plan.plan_id, []).append((path.resolve(), plan))

    bindings: dict[str, WorkdayBriefBinding] = {}
    for profile in profiles:
        managed = operator_clients_by_profile.get(
            (profile.client_id, profile.destination_id)
        )
        if managed is not None:
            if managed.sourcing_plan_id != profile.sourcing_plan_id:
                raise ValueError(
                    "operator client sourcing identity does not match active profile"
                )
            inline = managed.brief.model_dump_json()
            digest = hashlib.sha256(inline.encode()).hexdigest()
            binding_key = f"operator:{profile.client_id}"
            binding = WorkdayBriefBinding(
                brief_json=inline,
                sha256=digest,
            )
        else:
            matches = plans_by_id.get(profile.sourcing_plan_id, [])
            if len(matches) != 1:
                raise ValueError(
                    "expected exactly one sourcing plan for active profile "
                    f"{profile.sourcing_plan_id!r}; found {len(matches)}"
                )
            plan_path, plan = matches[0]
            brief_path = (plan_path.parent / plan.search_brief).resolve()
            brief = load_search_brief(brief_path)
            if brief.client_id != profile.client_id:
                raise ValueError(
                    "active delivery profile client does not match its sourcing-plan SearchBrief"
                )
            relative = _repo_relative(brief_path, repo_root)
            digest = hashlib.sha256(brief_path.read_bytes()).hexdigest()
            binding_key = relative
            binding = WorkdayBriefBinding(path=relative, sha256=digest)

        existing = bindings.get(binding_key)
        if existing is not None and existing != binding:
            raise ValueError("active SearchBrief binding resolved to conflicting bytes")
        bindings[binding_key] = binding

    return [bindings[key] for key in sorted(bindings)]


def verify_active_workday_brief_bindings(
    *,
    repository,
    plan_dir: Path,
    repo_root: Path,
    expected: list[WorkdayBriefBinding],
) -> None:
    """Fail closed when active client coverage changed after refresh planning."""

    current = resolve_active_workday_brief_bindings(
        repository=repository,
        plan_dir=plan_dir,
        repo_root=repo_root,
    )
    if current != expected:
        raise ValueError(
            "active Workday SearchBrief snapshot changed after refresh planning"
        )


def load_bound_workday_briefs(
    bindings: list[WorkdayBriefBinding],
    *,
    repo_root: Path,
) -> list[SearchBrief]:
    """Load only the SearchBrief bytes frozen into the refresh plan."""

    briefs: list[SearchBrief] = []
    root = repo_root.resolve()
    for binding in bindings:
        if binding.brief_json is not None:
            digest = hashlib.sha256(binding.brief_json.encode()).hexdigest()
            if digest != binding.sha256:
                raise ValueError("inline Workday SearchBrief changed after planning")
            briefs.append(SearchBrief.model_validate_json(binding.brief_json))
            continue

        assert binding.path is not None
        path = (root / binding.path).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError("Workday SearchBrief binding escapes the repository") from exc
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != binding.sha256:
            raise ValueError(f"Workday SearchBrief binding changed after planning: {binding.path}")
        briefs.append(load_search_brief(path))
    return briefs


class IndexFirstWorkdayCollector:
    """Collect a Workday target using complete index coverage by default."""

    source = "workday"

    def __init__(
        self,
        *,
        registry: ProductionSourceRegistry,
        briefs: list[SearchBrief],
        detail_concurrency: int,
        scanner_factory: Callable[[], WorkdayIndexScanner] = WorkdayIndexScanner,
        hydration_factory: Callable[[int], WorkdayCollector] | None = None,
        enable_mgb_capped_pilot: bool = False,
    ) -> None:
        self.briefs = list(briefs)
        self.detail_concurrency = detail_concurrency
        self.enable_mgb_capped_pilot = enable_mgb_capped_pilot
        self.scanner_factory = scanner_factory
        self.hydration_factory = hydration_factory or (
            lambda concurrency: WorkdayCollector(
                detail_concurrency=concurrency, defer_unpaced_hydration_on_429=True,
            )
        )
        self.targets_by_board: dict[str, ProductionTarget] = {}
        for production_target in registry.targets:
            if production_target.source != "workday":
                continue
            board_id = production_target.source_target().board_id
            if board_id in self.targets_by_board:
                raise ValueError("duplicate Workday board in refresh registry")
            self.targets_by_board[board_id] = production_target
        self.last_counts: dict[str, int | float | str | bool | None] = {}

    @staticmethod
    def _close(value) -> None:
        close = getattr(value, "close", None)
        if callable(close):
            close()
            return
        client = getattr(value, "client", None)
        if client is not None:
            client.close()

    def _hydrator(self, *, serial: bool = False) -> WorkdayCollector:
        return self.hydration_factory(1 if serial else self.detail_concurrency)

    def collect(self, target: SourceTarget) -> CollectionResult:
        production_target = self.targets_by_board.get(target.board_id)
        if production_target is None:
            raise ValueError("Workday refresh target is outside the planned production registry")

        is_hpe = target.board_id == HPE_BOARD_ID
        scans = 1
        scanner = self.scanner_factory()
        try:
            index = scanner.scan(production_target)
            if is_hpe and index.status is CollectionStatus.PARTIAL:
                # A moving board can drop or repeat a row between pages. Start
                # one fresh index rather than hydrating from conflicting evidence.
                # RATE_LIMITED is not retried here: the page retry already ran.
                time.sleep(HPE_REQUEST_SPACING_SECONDS)
                index = scanner.scan(production_target)
                scans += 1
        finally:
            self._close(scanner)

        index_counts = {
            "collection_mode": "index_first",
            "active_briefs": len(self.briefs),
            "index_status": index.status.value,
            "index_broad_total": index.broad_total,
            "index_provider_rows_seen": index.provider_rows_seen,
            "index_unique_postings": len(index.postings),
            "index_coverage_mode": index.coverage_mode,
        }

        if index.errors:
            # Keep bounded first-stage evidence even when the fallback owns the
            # final status. Do not persist error text, URLs or response bodies.
            http_codes = [
                int(match.group(1))
                for error in index.errors
                if (match := re.search(r" offset [0-9]+: HTTP ([45][0-9]{2})(?= |$)", error))
            ]
            index_counts["index_http_429_errors"] = http_codes.count(429)
            index_counts["index_http_5xx_errors"] = sum(code >= 500 for code in http_codes)
            if target.board_id in _FIRST_PAGE_DIAGNOSTIC_BOARDS:
                category = _first_page_failure_class(index)
                if category is not None:
                    index_counts["index_first_page_failure_class"] = category

        if is_hpe:
            index_counts["index_scans"] = scans
        malformed_first_page = (
            index.status is CollectionStatus.PARSE_FAILURE
            and len(index.errors) == 1
            and index.errors[0] in FIRST_LISTING_SHAPE_ERRORS
        )
        if (
            (is_hpe and index.status is not CollectionStatus.SUCCESS)
            or index.status in TERMINAL_LISTING_STATUSES
            or malformed_first_page
        ):
            # Do not reread the same terminal failure or an invalid first listing.
            # A non-success artifact still blocks any retained-job invalidation.
            self.last_counts = {
                **index_counts,
                "fallback_full_collection": False,
                "index_errors": len(index.errors),
                "index_deferred": True,
            }
            return CollectionResult(
                source=self.source,
                target=target,
                status=index.status,
                errors=index.errors,
                raw_postings_received=index.provider_rows_seen,
            )
        # Three live scans collected the full capped slice, then the legacy
        # fallback immediately hit 429. Use observed paths as positive evidence
        # only when partition metadata, not an interrupted list fetch, is the gap.
        capped_mgb_slice = (
            self.enable_mgb_capped_pilot
            and target.board_id == MGB_BOARD_ID
            and index.status is CollectionStatus.PARTIAL
            and index.coverage_mode == "capped_partial"
            and index.broad_total == index.provider_rows_seen == len(index.postings) == CAP_TOTAL
            and len(index.errors) == 1
            and index.errors[0] in UNSAFE_CAP_PARTITION_ERRORS
        )
        if capped_mgb_slice:
            index_counts["partial_index_positive_only"] = True
        if index.status is not CollectionStatus.SUCCESS and not capped_mgb_slice:
            # Negative filtering is unsafe when list coverage is incomplete. Preserve
            # the old semantics instead of silently losing unseen candidate paths.
            hydrator = self._hydrator()
            try:
                result = hydrator.collect(target)
                details = getattr(hydrator, "last_counts", {})
            finally:
                self._close(hydrator)
            self.last_counts = {
                **index_counts,
                "fallback_full_collection": True,
                "index_errors": len(index.errors),
                **(details if isinstance(details, dict) else {}),
            }
            return result

        candidate_paths: list[str] = []
        stale_skipped = 0
        title_skipped = 0
        uncertain_title_hydrated = 0

        for posting in index.postings:
            if definitely_older_than_72h(posting.posted_on):
                stale_skipped += 1
                continue
            if not self.briefs:
                title_skipped += 1
                continue
            if posting.title is None:
                uncertain_title_hydrated += 1
                candidate_paths.append(posting.external_path)
                continue
            if any(role_title_candidate(posting.title, brief) for brief in self.briefs):
                candidate_paths.append(posting.external_path)
            else:
                title_skipped += 1

        # Empty candidate paths from a capped slice are not proof of absence.
        observed_status = (
            CollectionStatus.PARTIAL if capped_mgb_slice else CollectionStatus.SUCCESS
        )
        observed_errors = index.errors if capped_mgb_slice else []
        if not candidate_paths:
            self.last_counts = {
                **index_counts,
                "fallback_full_collection": False,
                "index_stale_skipped": stale_skipped,
                "index_title_skipped": title_skipped,
                "uncertain_title_hydrated": uncertain_title_hydrated,
                "candidate_paths": 0,
                "detail_attempts": 0,
                "normalized": 0,
            }
            return CollectionResult(
                source=self.source,
                target=target,
                status=observed_status,
                errors=observed_errors,
                raw_postings_received=len(index.postings),
            )

        if is_hpe and index.provider_rows_seen > WORKDAY_INDEX_PAGE_LIMIT:
            # Space the first detail request away from a long list request series.
            # This is HPE only; neither incomplete scans nor empty candidate sets
            # reach the detail collector.
            time.sleep(HPE_POST_SCAN_DETAIL_COOLDOWN_SECONDS)
            index_counts["hpe_post_scan_cooldown_seconds"] = (
                HPE_POST_SCAN_DETAIL_COOLDOWN_SECONDS
            )
        if capped_mgb_slice:
            index_counts["partial_index_detail_deferred"] = max(
                0, len(candidate_paths) - MGB_PILOT_MAX_DETAILS
            )
            candidate_paths = candidate_paths[:MGB_PILOT_MAX_DETAILS]
        hydrator = self._hydrator(serial=capped_mgb_slice)
        try:
            result = hydrator.hydrate_paths(target, candidate_paths)
            details = getattr(hydrator, "last_counts", {})
        finally:
            self._close(hydrator)

        self.last_counts = {
            **index_counts,
            "fallback_full_collection": False,
            "index_stale_skipped": stale_skipped,
            "index_title_skipped": title_skipped,
            "uncertain_title_hydrated": uncertain_title_hydrated,
            "candidate_paths": len(candidate_paths),
            **(details if isinstance(details, dict) else {}),
        }
        return CollectionResult(
            source=result.source,
            target=result.target,
            status=(
                observed_status if result.status is CollectionStatus.SUCCESS else result.status
            ),
            jobs=result.jobs,
            errors=[*observed_errors, *result.errors],
            raw_postings_received=len(index.postings),
        )

