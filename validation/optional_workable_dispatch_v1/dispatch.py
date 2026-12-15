"""Replacement-only Workable dispatch rehearsal; no workflow or issuer."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime

import httpx

from job_scout.collectors.workable import WorkableCollector
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS, canonical_json
from job_scout.workable_canary_runner import (
    CommittedWorkableClaim,
    WorkableClaimant,
    collect_reserved_workable_canary,
)


@dataclass(frozen=True)
class CoreScope:
    cohort: int
    run_id: str
    reference_sha: str


@dataclass(frozen=True)
class ReservedRoute:
    scope: CoreScope
    board: str
    policy_blob_sha: str
    not_before: datetime
    expires_at: datetime
    purpose: str = "inventory"

    def signed_bytes(self) -> bytes:
        fields = asdict(self)
        fields["not_before"] = self.not_before.isoformat()
        fields["expires_at"] = self.expires_at.isoformat()
        # Preserve the existing inventory attestation bytes. A review-only
        # signature binds a distinct purpose and cannot grant inventory writes.
        if self.purpose == "inventory":
            fields.pop("purpose")
        return canonical_json({"version": "optional-workable-reserved-v1", **fields}).encode()

    def current(self, now: datetime) -> bool:
        return (
            all(isinstance(value, datetime) and value.utcoffset() is not None
                for value in (now, self.not_before, self.expires_at))
            and self.not_before <= now < self.expires_at
        )


def _digest(value: str, width: int) -> bool:
    return isinstance(value, str) and len(value) == width and all(
        char in "0123456789abcdef" for char in value
    )


class _RouteExpired(RuntimeError):
    """Local authority ended before a new side effect, not a provider failure."""


def dispatch_once(
    *,
    standalone: Callable[[], dict],
    mode: str = "standalone",
    expected: CoreScope | None = None,
    route: ReservedRoute | None = None,
    signature: bytes | None = None,
    authenticate: Callable[[bytes, bytes], bool] | None = None,
    open_claimant: Callable[[ReservedRoute], WorkableClaimant] | None = None,
    collector_factory: Callable | None = None,
    open_repository: Callable | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict:
    """Choose once; fail closed without standalone fallback after selecting reserved."""
    held = {"status": "reserved_route_held", "completed": False}
    if mode == "standalone":
        if expected is not None or route is not None or signature is not None:
            return held
        return standalone()
    if (
        mode != "reserved" or expected is None or type(route) is not ReservedRoute
        or not signature or authenticate is None or open_claimant is None
        or collector_factory is None or now is None
    ):
        return held

    if route.purpose not in ("inventory", "review_only"):
        return held
    review_only = route.purpose == "review_only"
    if (open_repository is None) != review_only:
        return held

    if (
        route.scope != expected or type(expected.cohort) is not int or expected.cohort < 0
        or not expected.run_id or not _digest(expected.reference_sha, 64)
        or route.board not in WORKABLE_ALLOWED_BOARDS or not _digest(route.policy_blob_sha, 40)
        or not route.current(now())
        or authenticate(route.signed_bytes(), signature) is not True
        or not route.current(now())
    ):
        return held
    claimant = open_claimant(route)

    class ExactRouteClaimant:
        def claim_once(self):
            if not route.current(now()):
                return None
            claim = claimant.claim_once()
            if claim is None:
                return None
            if (
                type(claim) is not CommittedWorkableClaim
                or claim.logical_cohort != expected.cohort or claim.board != route.board
                or claim.board_policy_blob_sha != route.policy_blob_sha
                or not route.not_before <= claim.reserved_at < route.expires_at
            ):
                raise ValueError("Committed claim does not match the attested Workable route")
            if not route.current(now()):
                return None
            return claim

        def confirm(self, claim, inventory_run_id):
            return claimant.confirm(claim, inventory_run_id)


    def require_current() -> None:
        if not route.current(now()):
            raise _RouteExpired

    def before_request(_request: httpx.Request) -> None:
        require_current()

    def guarded_collector() -> WorkableCollector:
        require_current()
        collector = collector_factory()
        try:
            require_current()
            if type(collector) is not WorkableCollector or type(collector.client) is not httpx.Client:
                raise TypeError("Reserved route requires the exact guarded HTTP client")
            collector.client.event_hooks["request"].append(before_request)
        except BaseException:
            collector.close()
            raise
        return collector

    def guarded_repository():
        require_current()
        repository = open_repository()
        require_current()
        return repository

    try:
        result = collect_reserved_workable_canary(
            claimant=ExactRouteClaimant(), collector_factory=guarded_collector,
            open_repository=None if review_only else guarded_repository,
            clock=now, review_only=review_only,
        )
        if review_only:
            require_current()
        return result
    except _RouteExpired:
        return held
