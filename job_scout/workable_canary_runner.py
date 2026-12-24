"""One bounded Workable observation; never invokes the Sheet publisher."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol
from uuid import UUID

import httpx

from job_scout.ats_canary import persist_workable_canary
from job_scout.collectors.workable import WorkableCollector
from job_scout.domain.models import CollectionStatus
from job_scout.production_registry import (
    WORKABLE_ALLOWED_BOARDS,
    ProductionSourceRegistry,
    ProductionTarget,
    build_shard_manifest,
    sha256_json,
)
from job_scout.shard_collection import collect_shard
from job_scout.shard_fanin import FanInReport
from job_scout.storage.factory import create_repository
from job_scout.workable_reserved_publication import (
    ReservedRequestGuard,
    WorkablePublicationGrant,
    prepare_reserved_publication,
    valid_preparation_config,
)

_NATIVE_DETAIL_BUDGET = 8
_COMPANIES = {
    "flosum": "Flosum",
    "lawnstarter": "LawnStarter",
    "methods": "Methods",
    "moneyfarm": "Moneyfarm",
}


@dataclass(frozen=True)
class CommittedWorkableClaim:
    """Exact selection returned by a trusted claimant after committing ownership.

    This value is a boundary contract, not an issuer or a credential. No
    operational claimant is configured by this module.
    """

    logical_cohort: int
    board: str
    token: UUID
    reserved_at: datetime
    board_policy_blob_sha: str
    publication_grant: WorkablePublicationGrant | None = None

    def __post_init__(self) -> None:
        if (
            type(self.logical_cohort) is not int or self.logical_cohort < 0
            or not isinstance(self.board, str) or self.board not in WORKABLE_ALLOWED_BOARDS
            or not isinstance(self.token, UUID)
            or not isinstance(self.reserved_at, datetime)
            or self.reserved_at.utcoffset() is None
            or not isinstance(self.board_policy_blob_sha, str)
            or len(self.board_policy_blob_sha) != 40
            or any(c not in "0123456789abcdef" for c in self.board_policy_blob_sha)
        ):
            raise ValueError("Invalid committed Workable claim")
        grant = self.publication_grant
        if grant is not None and (
            type(grant) is not WorkablePublicationGrant
            or not isinstance(grant.client_id, str) or not grant.client_id.strip()
            or not isinstance(grant.destination_id, str) or not grant.destination_id.strip()
            or not isinstance(grant.brief_sha256, str) or len(grant.brief_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in grant.brief_sha256)
            or not isinstance(grant.expires_at, datetime) or grant.expires_at.utcoffset() is None
            or not self.reserved_at < grant.expires_at <= self.reserved_at + timedelta(seconds=50)
            or grant.delivery_mode not in ("review", "auto")
            or type(grant.total_request_cap) is not int
            or not 3 <= grant.total_request_cap <= _NATIVE_DETAIL_BUDGET + 1
        ):
            raise ValueError("Invalid committed Workable publication grant")

    @property
    def plan_id(self) -> str:
        return f"workable-reserved-{self.logical_cohort}-{self.token}"


class WorkableClaimant(Protocol):
    """Return ownership only after commit, never reissue after an attempt.

    Confirmation independently verifies a committed run for the exact claim.
    """

    def claim_once(self) -> CommittedWorkableClaim | None: ...

    def confirm(self, claim: CommittedWorkableClaim, inventory_run_id: str) -> bool: ...


def collect_reserved_workable_canary(
    *,
    claimant: WorkableClaimant,
    collector_factory: Callable[[], WorkableCollector],
    open_repository: Callable,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    publication_config=None,
) -> dict:
    """Collect only the board in an injected committed claim; never use rotation.

    An absent claim holds before creating a client or opening storage. Errors,
    partial collection and uncertain replies never select another board or use
    the standalone path. Confirmation is delegated to the same trusted claimant.
    The CLI has no route to this entrypoint. A caller may explicitly supply a
    preparation-only configuration, but only a claimant's matching publication
    grant enables bounded proof requests after the existing successful fan-in.
    """
    claim = claimant.claim_once()
    if claim is None:
        return {"status": "skipped_no_committed_claim", "completed": False}
    if type(claim) is not CommittedWorkableClaim:
        raise TypeError("An exact committed Workable claim is required")

    started_at = clock()
    if started_at.utcoffset() is None or started_at < claim.reserved_at:
        raise ValueError("Reserved Workable observation cannot start before its claim")

    grant = claim.publication_grant
    if publication_config is not None and (
        grant is None or not valid_preparation_config(publication_config, grant)
        or started_at >= grant.expires_at
    ):
        return {"status": "skipped_publication_authority", "completed": False}
    collector = collector_factory()
    capture = publication_config is not None
    if capture and type(collector) is not WorkableCollector:
        raise ValueError("publication capture requires the native Workable collector")
    observed = []
    repos = []

    def existing_repository():
        repo = open_repository()
        repos.append(repo)
        return repo

    guard = ReservedRequestGuard(
        board=claim.board, grant=grant, clock=clock, reserved_at=claim.reserved_at,
    ) if capture else None
    try:
        if guard is not None:
            collector.client.event_hooks["request"].append(guard.before)
            collector.client.event_hooks["response"].append(guard.after)
        metrics, committed = _collect_exact_workable_board(
            logical_cohort=claim.logical_cohort,
            board=claim.board,
            board_policy_blob_sha=claim.board_policy_blob_sha,
            collector=collector,
            open_repository=existing_repository if capture else open_repository,
            clock=clock,
            claim=claim,
            started_at=started_at,
            publication_observer=observed.append if capture else None,
            close_collector=not capture,
        )
        completed = (
            committed is not None
            and committed.status == "success"
            and not committed.replayed
            and not committed.hpe_deferred
            and claimant.confirm(claim, committed.run_id) is True
        )
        if guard is not None:
            metrics.update(publication_action="publication_scope_hold", publication_verified=0,
                           publication_selected=0)
            if completed and len(repos) == 1 and guard.active():
                metrics.update(prepare_reserved_publication(
                    repository=repos[0], config=publication_config, grant=grant,
                    board=claim.board, observations=observed, client=collector.client, guard=guard,
                ))
            metrics["authorized_employer_requests"] = guard.sent
        return {**metrics, "cohort": claim.logical_cohort, "completed": completed}
    finally:
        if guard is not None:
            collector.client.event_hooks["request"].remove(guard.before)
            collector.client.event_hooks["response"].remove(guard.after)
            collector.close()


def collect_workable_canary(
    *,
    logical_cohort: int,
    board_policy_blob_sha: str,
    collector,
    open_repository: Callable,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict:
    """Use actual current provider evidence, not the frozen base registry.

    The supplied repository factory is not opened for an incomplete response.
    No authority over a primary provider or existing canary closures is granted.
    Ordinary inventory fan-in and the existing publisher remain unchanged.
    """
    if type(logical_cohort) is not int or logical_cohort < 0:
        raise ValueError("Invalid Workable canary cohort")
    if len(board_policy_blob_sha) != 40 or not all(
        c in "0123456789abcdef" for c in board_policy_blob_sha
    ):
        raise ValueError("A pinned board-policy Git blob is required")
    if set(_COMPANIES) != WORKABLE_ALLOWED_BOARDS:
        raise RuntimeError("Workable canary scope differs from reviewed board allowlist")
    ordered = sorted(_COMPANIES)
    board = ordered[logical_cohort % len(ordered)]
    metrics, _ = _collect_exact_workable_board(
        logical_cohort=logical_cohort, board=board, board_policy_blob_sha=board_policy_blob_sha,
        collector=collector, open_repository=open_repository, clock=clock,
    )
    return metrics


def _collect_exact_workable_board(
    *,
    logical_cohort: int,
    board: str,
    board_policy_blob_sha: str,
    collector,
    open_repository: Callable,
    clock: Callable[[], datetime],
    claim: CommittedWorkableClaim | None = None,
    started_at: datetime | None = None,
    publication_observer=None,
    close_collector: bool = True,
) -> tuple[dict, FanInReport | None]:
    source = "workable"
    observed_started = clock() if started_at is None else started_at
    target = ProductionTarget(
        target_identity=f"{source}:{board}",
        source=source,
        coordinates={"board": board},
        company_hint=_COMPANIES[board],
    )
    try:
        if claim is not None and (
            type(collector) is not WorkableCollector
            or type(collector.detail_budget) is not int
            or not 0 <= collector.detail_budget <= _NATIVE_DETAIL_BUDGET
        ):
            raise ValueError("use the unchanged native Workable detail budget")
        if publication_observer is None:
            observed = collector.collect(target.source_target())
        else:
            observed = collector.collect(target.source_target(), publication_observer=publication_observer)
    finally:
        if close_collector:
            collector.close()
    observed_completed = clock()
    if claim is not None and (
        observed_completed.utcoffset() is None or observed_completed < observed_started
    ):
        raise ValueError("Invalid reserved Workable observation time")
    if observed.source != source or observed.target != target.source_target():
        raise ValueError("Workable canary result provenance mismatch")
    metrics = {
        "source": source,
        "board": board,
        "status": observed.status.value,
        "raw_postings": observed.raw_postings_received,
        "known_publication": sum(job.posted_at is not None for job in observed.jobs),
        "persisted": False,
        "detail_budget_exhausted": bool(getattr(collector, "detail_budget_exhausted", False)),
    }
    if observed.status is not CollectionStatus.SUCCESS:
        return metrics, None
    evidence = {
        "board": board,
        "response": observed.model_dump(mode="json"),
        "observed_at": observed_completed.isoformat(),
    }
    digest = sha256_json(evidence)
    registry = ProductionSourceRegistry(
        registry_id=(
            claim.plan_id if claim is not None else f"workable-canary-{logical_cohort}-{digest[:16]}"
        ),
        target_universe_git_blob_sha=board_policy_blob_sha,
        health_manifest_sha256=digest,
        health_evidence_updated_at=observed_completed.isoformat(),
        target_counts_by_source={source: 1},
        targets=[
            target.model_copy(
                update={
                    "health_current_postings": len(observed.jobs),
                    "health_inventory_exact": True,
                }
            )
        ],
    )
    manifest = build_shard_manifest(registry, shard_counts_by_source={source: 1})

    class CapturedObservation:
        client = None

        def collect(self, expected_target):
            if expected_target != observed.target:
                raise ValueError("Workable canary target changed between collection and fan-in")
            return observed

    times = iter((observed_started, observed_started, observed_completed, observed_completed))
    artifact = collect_shard(
        registry=registry,
        manifest=manifest,
        shard_id=manifest.shards[0].shard_id,
        collector_factory=lambda _source: CapturedObservation(),
        now=lambda: next(times),
    )
    result = persist_workable_canary(
        repository=open_repository(),
        registry=registry,
        manifest=manifest,
        artifact=artifact,
    )
    return {
        **metrics,
        "persisted": result is not None,
        "inventory_run_id": result.run_id if result else None,
    }, result


def core_cohort_completed(receipt: object, cohort: int) -> bool:
    return (
        isinstance(receipt, dict)
        and type(receipt.get("cohort")) is int
        and receipt["cohort"] == cohort
        and receipt.get("marked_completed") is True
        and receipt.get("fan_in_status") == "success"
        and receipt.get("hpe_deferred") is False
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cohort", type=int, required=True)
    parser.add_argument("--board-policy-blob-sha", required=True)
    parser.add_argument("--primary-completion", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args()
    receipt = json.loads(args.primary_completion.read_text(encoding="utf-8"))
    if not core_cohort_completed(receipt, args.cohort):
        print(json.dumps({"status": "skipped_primary_not_completed"}))
        return
    with httpx.Client(
        timeout=httpx.Timeout(5, connect=3),
        follow_redirects=False,
        headers={"User-Agent": "JobSift source verification (public read only)"},
    ) as client:
        result = collect_workable_canary(
            logical_cohort=args.cohort,
            board_policy_blob_sha=args.board_policy_blob_sha,
            collector=WorkableCollector(client, detail_budget=_NATIVE_DETAIL_BUDGET),
            open_repository=lambda: create_repository(args.database),
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
