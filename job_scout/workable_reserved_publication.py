"""Opt-in proof intake within an already committed Workable canary reservation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import httpx

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.live_runner import LiveRunnerConfig, run_once
from job_scout.operator_clients import OperatorClientStore, brief_sha256
from job_scout.provider_delivery_policy import source_publish_allowed
from job_scout.sourcing_plan import RecentInventorySnapshot
from job_scout.storage.daily_batches import BatchConflict
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.workable_publication import stage_workable_publication, verify_workable_publication


@dataclass(frozen=True)
class WorkablePublicationGrant:
    """Explicit claimant authority, not a grant issued from CLI or raw metadata."""

    client_id: str
    destination_id: str
    brief_sha256: str
    expires_at: datetime
    total_request_cap: int
    delivery_mode: Literal["review", "auto"] = "review"


class ReservedRequestGuard:
    """Count actual requests and fence each retry/redirect within the one claim."""

    def __init__(self, *, board, grant, clock, reserved_at):
        self.board, self.grant, self.clock = board, grant, clock
        self.reserved_at = reserved_at
        self.sent = 0
        self.blocked = False
        code = r"[A-Z0-9]{8,24}"
        self.routes = re.compile(
            r"https://apply\.workable\.com/(?:api/v1/widget/accounts/" + re.escape(board)
            + r"|api/v2/accounts/" + re.escape(board) + r"/jobs/" + code
            + r"|" + re.escape(board) + r"/j/" + code + r"(?:/apply)?/?)"
        )

    @property
    def remaining(self):
        return max(0, self.grant.total_request_cap - self.sent)

    def active(self):
        now = self.clock()
        return (not self.blocked and now.utcoffset() is not None
                and self.reserved_at <= now < self.grant.expires_at)

    def before(self, request):
        if (
            not self.active() or self.remaining == 0 or request.method != "GET"
            or self.routes.fullmatch(str(request.url)) is None
            or "authorization" in request.headers or "cookie" in request.headers
        ):
            raise httpx.RequestError("reserved Workable request held", request=request)
        self.sent += 1

    def after(self, response):
        if response.status_code in (403, 429) or "retry-after" in response.headers:
            self.blocked = True


def valid_preparation_config(config, grant):
    return (
        type(config) is LiveRunnerConfig and config.profile_managed
        and config.destination_id == grant.destination_id
        and grant.delivery_mode in ("review", "auto")
        and config.prepare_for_auto_profile == (grant.delivery_mode == "auto")
        and config.run_once and not config.source_before_delivery
        and not config.auto_release and not config.manual_export
        and not config.discard_prepared and not config.validation_only
        and config.degraded_refresh is None and config.priority_greenhouse_evidence is None
        and config.spreadsheet_id is None and config.sheet_tab is None
    )


def prepare_reserved_publication(*, repository, config, grant, board, observations, client, guard):
    """One existing registered Review profile, same captured claim, no publisher."""
    report = {"publication_verified": 0, "publication_selected": 0,
              "publication_action": "publication_scope_hold"}
    if not valid_preparation_config(config, grant) or not guard.active() or guard.remaining < 2:
        return report
    # This newly wired proof path is intentionally local-only until an actual
    # reviewed claimant and transfer-budget/production authority exists.
    if (
        type(repository) is not SQLiteRepository or repository.remote_url
        or Path(repository.path).resolve() != config.database_path.resolve()
    ):
        return report
    with repository.connect() as connection:
        tables = {row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('daily_batches','client_delivery_profiles','operator_clients','client_sheet_destinations')"
        )}
    if len(tables) != 4:
        return report
    try:
        profile_store = ClientDeliveryProfileStore(repository)
        profile = profile_store.get(grant.client_id, grant.destination_id)
        managed = OperatorClientStore(repository).get_for_profile(grant.client_id, grant.destination_id)
        destination = ClientSheetDestinationStore(repository).get(grant.client_id, grant.destination_id)
    except (BatchConflict, ValueError):
        return report
    if (
        managed is None or managed.sourcing_plan_id != profile.sourcing_plan_id
        or managed.brief.client_id != grant.client_id
        or managed.brief_sha256 != grant.brief_sha256
        or brief_sha256(managed.brief) != grant.brief_sha256
        or profile.status != "active" or profile.delivery_mode != grant.delivery_mode
        or profile_store.delivered_today(profile, now=guard.clock()) >= profile.daily_quota
        or not source_publish_allowed("workable", SimpleNamespace(
            client_id=grant.client_id, destination_id=grant.destination_id,
            destination=destination.logical_uri, destination_config_sha256=destination.config_sha256,
        ))
    ):
        return report
    # Don't collect evidence for a batch that cannot prepare. Read-only
    # unresolved probe; the normal runner rechecks/reconciles ownership.
    with repository.connect() as connection:
        if connection.execute(
            "SELECT 1 FROM daily_batches WHERE client_id=? AND destination=? "
            "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
            "OR export_after_sha256 IS NOT NULL) LIMIT 1",
            (grant.client_id, destination.logical_uri),
        ).fetchone():
            return report

    def same_registered_scope():
        # A profile or brief can be changed while the employer responds.
        # A changed/paused profile never consumes this proof grant.
        try:
            latest = OperatorClientStore(repository).get_for_profile(grant.client_id, grant.destination_id)
            current = profile_store.get(grant.client_id, grant.destination_id)
            target = ClientSheetDestinationStore(repository).get(grant.client_id, grant.destination_id)
        except (BatchConflict, ValueError):
            return False
        return (
            latest is not None and latest.brief_revision == managed.brief_revision
            and latest.brief_sha256 == grant.brief_sha256
            and brief_sha256(latest.brief) == grant.brief_sha256
            and latest.sourcing_plan_id == managed.sourcing_plan_id == current.sourcing_plan_id
            and current.status == "active" and current.delivery_mode == grant.delivery_mode
            and target.config_sha256 == destination.config_sha256
        )

    brief = managed.brief
    accepted = []
    proofs = []
    for observation in observations:
        if not guard.active() or guard.remaining < 2 or not same_registered_scope():
            break
        code = observation.widget_row["shortcode"]
        url = f"https://apply.workable.com/{board}/j/{code}"
        status, _, job, proof = verify_workable_publication(
            observation, posting_url=url, brief=brief, now=guard.clock(),
            client=client, repository=repository, authorized_boards=frozenset({board}),
            remaining_requests=guard.remaining,
        )
        if status != "employer_publication_verified" or not guard.active():
            continue
        if not same_registered_scope():
            break
        if stage_workable_publication(repository, job, brief, proof, now=guard.clock()):
            accepted.append(job)
            proofs.append(proof)

    report["publication_verified"] = len(proofs)
    if not proofs or not guard.active() or not same_registered_scope():
        return report
    # Narrow the ordinary shared evaluation to the exact authorized staged
    # rows rather than downloading all inventory a second time.
    snapshot = RecentInventorySnapshot(
        evaluated_at=guard.clock(), retention_hours=config.inventory_retention_hours,
        jobs=tuple(accepted),
    )
    result = run_once(
        config, repository=repository, brief_override=brief,
        plan_id_override=managed.sourcing_plan_id,
        brief_revision_id_override=f"operator-r{managed.brief_revision}",
        brief_sha256_override=managed.brief_sha256, recent_inventory_snapshot=snapshot,
        employer_publication_proofs=tuple(proofs),
    )
    report["publication_action"] = result.get("action", "publication_scope_hold")
    report["publication_selected"] = result.get("selected_count", 0)
    return report
