"""Consume one admitted recurring source page inside the protected launcher.

The launcher owns current account and employer permissions, credential lifetime
and counted Neon admission. This module grants none of them. Manual, backup
and scheduled invocations use the same journal and the same registered brief.
No dispatch, Sheet write, promotion from Review or fallback database.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.headcount_hourly_session import _direct_client
from job_scout.headcount_precharged_verification import (
    CorePageGrant,
    _require_clear_destination,
    _route_core,
    _route_native,
    recurring_profile_control_sha256,
)
from job_scout.headcount_recurring_source import produce_recurring_page
from job_scout.index_recurring_run_scope import verify_recurring_run
from job_scout.index_recurring_standing_scope import (
    CurrentRecurringProfileWitness,
    parse_standing_headcount_policy,
)
from job_scout.managed_employer_access import CurrentEmployerAccess, _BoundEmployerAccess
from job_scout.operator_clients import OperatorClientStore
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.countable_repository_session import SequentialCountedRepositorySession
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.postgres_connect import _adapter
from job_scout.storage.shared_index_journal import IndexJournalHeld, _sha
from job_scout.storage.source_discovery import PUBLICATION_GRANT_SOURCE
from job_scout.teamtailor_discovery_preparation import (
    PublicationPreparationGrant,
    TeamtailorDiscoveryPreparation,
    registration_reads,
)


@dataclass(frozen=True)
class ManagedPreparation:
    """Only aggregate counts are public. The existing batch is the durable receipt."""
    observed: int
    employer_requests: int
    prepared: int
    batch_id: str | None = field(default=None, repr=False)
    generation_id: str | None = field(default=None, repr=False)
    evaluation_id: str | None = field(default=None, repr=False)

    def release(self, *, repository, approval, authorize):
        """Match the independent release approval to exactly this prepared generation."""
        from job_scout.managed_receipt_release import (
            ManagedReleaseApproval,
            ManagedReleaseHeld,
            release_managed_receipt,
        )

        if (self.prepared != 1 or type(approval) is not ManagedReleaseApproval
                or (self.batch_id, self.generation_id, self.evaluation_id)
                != (approval.batch_id, approval.generation_id, approval.evaluation_id)):
            raise ManagedReleaseHeld("managed receipt release held")
        return release_managed_receipt(
            repository=repository, approval=approval, authorize=authorize, clock=lambda: datetime.now(UTC),
        )


def _require(condition):
    if not condition:
        raise IndexJournalHeld("managed verification held")


def _counted(repository, deadline):
    session = _adapter.get()
    _require(
        type(session) is SequentialCountedRepositorySession
        and session._active and session._same_thread() and not session._failed
        and not session._expired() and session._lease is None
        and datetime.now(UTC) < deadline
        and os.environ.get("JOBSIFT_NEON_TRANSFER_GUARD") == "true"
        and type(repository) is PostgresRepository and repository.initialized_only is True
        and repository.database_url == session._database_url
    )


def _client():
    return httpx.Client(transport=httpx.HTTPTransport(retries=0, trust_env=False),
                        timeout=10, trust_env=False, follow_redirects=False)


def _preflight(repository, grant, registry, now):
    core = type(grant) is CorePageGrant
    _require(core or type(grant) is PublicationPreparationGrant)
    destination_id = grant.destination_id if core else grant.config.destination_id
    _require(
        registry.mode == ("core" if core else "mixed")
        and (not core or grant.approved_registry_sha256 == registry.approved_registry_sha256)
        and (not core or any(key.startswith(("lever:", "smartrecruiters:")) for key, _ in registry.entries))
        and grant.profile_id == delivery_profile_control_id(grant.client_id, destination_id)
        and type(grant.max_requests) is int and 2 <= grant.max_requests <= (5 if core else 15)
        and type(grant.expires_at) is datetime and grant.expires_at.tzinfo is UTC
        and now < grant.expires_at and _sha(grant.reservation_sha256, 64)
        and str(UUID(grant.reservation_id, version=4)) == grant.reservation_id
    )
    profiles = ClientDeliveryProfileStore(repository)
    profile = profiles.get(grant.client_id, destination_id)
    destination = ClientSheetDestinationStore(repository).get(grant.client_id, destination_id)
    managed = OperatorClientStore(repository).get_for_profile(grant.client_id, destination_id)
    _require(
        profile.status == "active" and profile.delivery_mode == "review"
        and destination.status == "ready" and destination.purpose == "verified"
        and destination.config_sha256 == grant.destination_sha256
        and managed is not None and managed.brief.client_id == grant.client_id
        and managed.sourcing_plan_id == profile.sourcing_plan_id
        and profiles.remaining_today(profile, now=now) > 0
    )
    _require_clear_destination(repository, grant.client_id, destination_id)
    # A stale grant should not cost a list request. The authoritative atomic
    # claim still happens once in the common route immediately before ATS I/O.
    with repository.connect() as connection:
        _require(connection.execute(
            "SELECT 1 FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            (PUBLICATION_GRANT_SOURCE, grant.reservation_id),
        ).fetchone() is None)
    return managed, recurring_profile_control_sha256(profile, destination.config_sha256)


def run_admitted_verification(*, repository, env, raw_policy, policy_sha256, account_witness,
                              registry, grant, authorize, installation_token, account_key,
                              checkpoint_key, review_key=None, authorize_ashby_board=None):
    """Trusted launcher only, after independent admission.

    authorize(run, grant, registry) must verify current protected permission
    for this exact invocation, employer budget, registry, managed destination
    and preparation action. It cannot be derived from the list or workflow
    inputs. Private-only grants require a CurrentEmployerAccess response
    from the same protected verifier at every check. Plain True cannot
    authorize a missing allowlist entry. Release remains separate.

    Optional authorize_ashby_board(run, grant, registry) must independently
    authorize the exact single-board search and employer publication policy
    under the existing request cap. An index permission alone never enables it.
    """
    def clock():
        return datetime.now(UTC)

    try:
        _counted(repository, grant.expires_at)
        with _client() as github, _client() as provider, _client() as employer, TemporaryDirectory() as tmp:
            run = verify_recurring_run(github, env, now=clock())
            decision = authorize(run, grant, registry)
            access = None
            if type(decision) is CurrentEmployerAccess:
                access = _BoundEmployerAccess(repository=repository, client=employer, run=run,
                    grant=grant, registry=registry, access=decision, authorize=authorize, clock=clock)
            else:
                _require(decision is True)
            board_permission = None
            if authorize_ashby_board is not None:
                _require(decision is True and callable(authorize_ashby_board)
                         and type(grant) is PublicationPreparationGrant
                         and grant.board_discovery_enabled is True and grant.max_requests >= 5
                         and not grant.config.prepare_for_auto_profile
                         and len(grant.provider_boards) == 1)
                provider_name, boards = grant.provider_boards[0]
                _require(provider_name == "ashby" and len(boards) == 1
                         and f"ashby:{next(iter(boards))}" in registry.approved_companies())

                def board_permission():
                    _counted(repository, grant.expires_at)
                    _require(authorize(run, grant, registry) is True
                             and authorize_ashby_board(run, grant, registry) is True)
                    _counted(repository, grant.expires_at)
                    return True

                board_permission()
            with registration_reads(repository) as reader:
                managed, control = _preflight(reader, grant, registry, clock())
            brief = managed.brief
            preparation = None
            if type(grant) is PublicationPreparationGrant:
                # Only the in-process registered brief and caller's counted
                # repository can be used. Limit the proof run to one row.
                private = DeferredReviewStore(repository, profile_id=grant.profile_id, key=review_key)
                directory = Path(tmp)
                config = replace(grant.config, database_path=directory / "unused",
                                 reports_dir=directory, csv_path=directory / "unused.csv",
                                 plan_path=directory / "unused-plan", quota=1, max_profile_batch_size=1)
                preparation = TeamtailorDiscoveryPreparation(
                    repository, replace(grant, config=config), private,
                    database=config.database_path, clock=clock, observation_clock=clock,
                    employer_access=access,
                )
                _require(preparation.active(brief) and not preparation.private_fixture_active)
            _require(_direct_client(employer, employer._transport))
            witness = CurrentRecurringProfileWitness(
                clock(), control, registry.approved_registry_sha256, managed.brief_sha256,
                _stable_brief_fingerprint(brief), managed.brief_revision, True, True,
            )
            scope = parse_standing_headcount_policy(
                raw_policy, expected_sha256=policy_sha256, run=run, now=clock(),
                account_key=account_key, checkpoint_key=checkpoint_key, brief=brief,
                account_witness=account_witness, profile_witness=witness, registry_snapshot=registry,
            )
            _require(clock() < grant.expires_at <= scope.expires_at)
            _counted(repository, grant.expires_at)
            checked = authorize(run, grant, registry)
            _require(type(checked) is type(decision) and checked == decision)
            _counted(repository, grant.expires_at)
            page = produce_recurring_page(
                scope, journal_client=github, installation_token=installation_token,
                provider_client=provider, account_key=account_key, checkpoint_key=checkpoint_key,
                brief=brief, clock=clock,
            )
            _counted(repository, grant.expires_at)
            checked = authorize(run, grant, registry)
            _require(type(checked) is type(decision) and checked == decision)
            common = {"approved_companies": registry.approved_companies(), "brief": brief,
                          "client": employer, "now": clock()}
            receipts = []
            if preparation is None:
                result = _route_core(page, scope, repository=repository, grant=grant, clock=clock,
                                     prepare_core=True, on_prepared=receipts.append, **common)
            else:
                result = _route_native(page, scope, preparation=preparation,
                                       max_employer_requests=grant.max_requests, prepare_native=True,
                                       authorize_ashby_board=board_permission, **common)
                if preparation.prepared_batch is not None:
                    receipts.append(preparation.prepared_batch)
            sent = result["employer_requests_sent"]
            _require(type(sent) is int and 0 <= sent <= grant.max_requests)
            if not receipts:
                return ManagedPreparation(len(page.leads), sent, 0)
            batch, = receipts
            _require(batch.status == "prepared" and batch.selected_count == 1 and batch.generation_id
                     and batch.request.client_id == grant.client_id
                     and batch.request.destination_config_sha256 == grant.destination_sha256)
            return ManagedPreparation(len(page.leads), sent, 1, batch.batch_id,
                                      batch.generation_id, batch.request.evaluation_id)
    except Exception:  # noqa: BLE001 -- never emit provider, account or registry details.
        raise IndexJournalHeld("managed verification held") from None
