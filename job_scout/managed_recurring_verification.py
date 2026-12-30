"""Consume one admitted recurring source page inside the protected launcher.

The launcher owns current account and employer permissions, credential lifetime
and counted Neon admission. This module grants none of them. Manual, backup
and scheduled invocations use the same journal and the same registered brief.
No dispatch, Sheet write, promotion from Review or fallback database.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_destinations import DELIVERED_ON, ClientSheetDestinationStore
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
from job_scout.index_recurring_run_scope import VerifiedRecurringRun, verify_recurring_run
from job_scout.index_recurring_standing_scope import (
    CurrentRecurringProfileWitness,
    parse_standing_headcount_policy,
)
from job_scout.managed_employer_access import CurrentEmployerAccess, _BoundEmployerAccess
from job_scout.native_prepared_proof import (
    NativePreparationProjection,
    committed_native_projection,
    native_target_digest,
)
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
    delivery_mode: str = "review"

    def release(self, *, repository, approval, authorize):
        """Match the independent release approval to exactly this prepared generation."""
        from job_scout.managed_receipt_release import (
            ManagedAutomaticReleaseApproval,
            ManagedReleaseApproval,
            ManagedReleaseHeld,
            release_managed_receipt,
        )

        expected_approval = (ManagedAutomaticReleaseApproval if self.delivery_mode == "auto"
                             else ManagedReleaseApproval)
        if (self.prepared != 1 or self.delivery_mode not in {"review", "auto"}
                or type(approval) is not expected_approval
                or (self.batch_id, self.generation_id, self.evaluation_id)
                != (approval.batch_id, approval.generation_id, approval.evaluation_id)):
            raise ManagedReleaseHeld("managed receipt release held")
        if self.delivery_mode == "auto" and type(self) is not NativeAutomaticPreparation:
            raise ManagedReleaseHeld("managed receipt release held")
        return release_managed_receipt(
            repository=repository, approval=approval, authorize=authorize, clock=lambda: datetime.now(UTC),
            **({"native_projection": self.native_projection} if type(self) is NativeAutomaticPreparation else {}),
        )


@dataclass(frozen=True, kw_only=True)
class NativeAutomaticPreparation(ManagedPreparation):
    """Internal committed native evidence; never a legacy compact receipt."""

    native_projection: NativePreparationProjection = field(repr=False)



@dataclass(frozen=True,repr=False)
class CurrentStandingAutomaticPublication:
    """Independently authenticated current invocation of an owner standing grant.

    The protected host must establish real standing owner permission, active
    controls, current daily/hourly budget and a consumed shared transfer
    reservation. Construction alone is never that permission.
    """

    owner_policy_sha256: str
    run_id: int
    run_head: str
    original_hour: datetime
    client_id: str
    profile_id: str
    destination_id: str
    destination_sha256: str
    spreadsheet_id: str
    sheet_id: int
    profile_control_sha256: str
    brief_revision: int
    brief_sha256: str
    registry_sha256: str
    preparation_reservation_id: str
    preparation_reservation_sha256: str
    transfer_reservation_id: str
    transfer_reservation_sha256: str
    max_daily_rows: int
    max_hourly_rows: int
    issued_at: datetime
    expires_at: datetime
    action: str


@dataclass(frozen=True)
class AutomaticPublicationOutcome:
    observed: int
    employer_requests: int
    prepared: int
    confirmed_rows: int
    append_attempts: int
    replay_appends: int


def _utc(at):
    return type(at) is datetime and at.tzinfo is UTC


def _uuid(value):
    try:
        return type(value) is str and str(UUID(value,version=4))==value
    except (TypeError,ValueError,AttributeError):
        return False


def _current_publication(authority,run,grant,registry,now):
    _require(type(authority) is CurrentStandingAutomaticPublication
        and type(run) is VerifiedRecurringRun and type(grant) is PublicationPreparationGrant
        and grant.config.prepare_for_auto_profile is True
        and _utc(now) and _utc(authority.original_hour) and _utc(authority.issued_at) and _utc(authority.expires_at)
        and authority.original_hour==run.original_hour
        and run.original_hour<=authority.issued_at<=now<authority.expires_at<=grant.expires_at
        and run.original_hour<=run.verified_at<=now and now-authority.issued_at<=timedelta(minutes=30)
        and authority.expires_at<=run.original_hour+timedelta(hours=1)
        and type(authority.run_id) is int and authority.run_id==run.run_id and authority.run_head==run.head
        and _sha(authority.run_head,40) and _sha(authority.owner_policy_sha256,64)
        and (authority.client_id,authority.profile_id,authority.destination_id,authority.destination_sha256)==
            (grant.client_id,grant.profile_id,grant.config.destination_id,grant.destination_sha256)
        and authority.brief_sha256==grant.brief_sha256 and type(authority.brief_revision) is int and authority.brief_revision>0
        and authority.registry_sha256==registry.approved_registry_sha256
        and (authority.preparation_reservation_id,authority.preparation_reservation_sha256)==
            (grant.reservation_id,grant.reservation_sha256)
        and _uuid(authority.preparation_reservation_id) and _uuid(authority.transfer_reservation_id)
        and all(_sha(value,64) for value in (authority.destination_sha256,authority.profile_control_sha256,
            authority.brief_sha256,authority.registry_sha256,authority.preparation_reservation_sha256,
            authority.transfer_reservation_sha256))
        and type(authority.max_daily_rows) is int and 1<=authority.max_daily_rows<=2000
        and type(authority.max_hourly_rows) is int and 1<=authority.max_hourly_rows<=authority.max_daily_rows
        and type(authority.sheet_id) is int and authority.sheet_id>=0
        and type(authority.spreadsheet_id) is str and bool(authority.spreadsheet_id)
        and authority.action in ('append_one','append_one_with_date'))


def _publication_registration(authority,profile,destination,managed,control):
    _require(profile.status=="active" and profile.delivery_mode=="auto"
        and authority.max_daily_rows==profile.daily_quota and authority.profile_control_sha256==control
        and managed.brief_revision==authority.brief_revision and managed.brief_sha256==authority.brief_sha256
        and (destination.spreadsheet_id,destination.sheet_id)==(authority.spreadsheet_id,authority.sheet_id)
        and authority.action==("append_one_with_date" if DELIVERED_ON in destination.column_mapping else "append_one"))


def _publish_committed_native(*,repository,prepared,authority,run,grant,registry,authorize_publication,
                              claim_publication,clock):
    """Derive the exact operation from committed proof; do not ask per job.

    The separately trusted current standing authorization and durable one-row
    admission are mandatory. This is not an issuer or a second Sheet writer.
    """
    from job_scout.managed_receipt_release import ManagedAutomaticReleaseApproval
    from job_scout.native_prepared_release_check import native_approval_matches

    now=clock()
    _current_publication(authority,run,grant,registry,now)
    _counted(repository,authority.expires_at)
    if type(prepared) is ManagedPreparation and prepared.prepared==0 and prepared.delivery_mode=="auto":
        return AutomaticPublicationOutcome(prepared.observed,prepared.employer_requests,0,0,0,0)
    _require(type(prepared) is NativeAutomaticPreparation and prepared.delivery_mode=="auto" and prepared.prepared==1)
    projection=prepared.native_projection
    _require(type(projection) is NativePreparationProjection and type(projection.target) is ManagedAutomaticReleaseApproval)
    target=projection.target
    _require(projection.target_sha256==native_target_digest(target)
        and (target.client_id,target.profile_id,target.destination_id,target.destination_sha256,target.spreadsheet_id,
            target.sheet_id,target.action)==(authority.client_id,authority.profile_id,authority.destination_id,
            authority.destination_sha256,authority.spreadsheet_id,authority.sheet_id,authority.action)
        and projection.profile_control_sha256==authority.profile_control_sha256
        and projection.brief_revision==authority.brief_revision and projection.brief_sha256==authority.brief_sha256
        and projection.registry_sha256==authority.registry_sha256
        and (projection.reservation_id,projection.reservation_sha256)==
            (authority.preparation_reservation_id,authority.preparation_reservation_sha256))
    approval=replace(target,expires_at=min(target.expires_at,projection.proof.deadline,authority.expires_at))
    _require(native_approval_matches(projection,approval,now))
    session=_adapter.get()
    # Writer itself checks at least 19 leases again before Google append; count
    # its initial receipt/registration/journal reads here as well.
    _require(session._max_leases-session._leases>=23)

    def permission(actual):
        before=clock()
        _current_publication(authority,run,grant,registry,before)
        def current(at):
            return (_adapter.get() is session and session._active and not session._failed and not session._expired()
                and session._same_thread() and type(actual) is ManagedAutomaticReleaseApproval and actual==approval
                and native_approval_matches(projection,actual,at))
        # Actual writer calls authorization while its counted transaction may
        # be active. Do not require a free logical lease in this callback.
        if not current(before) or authorize_publication(run,authority,actual,session) is not True:
            return False
        after=clock()
        _current_publication(authority,run,grant,registry,after)
        return before<=after and current(after)

    _require(permission(approval))
    _require(claim_publication(run,authority,approval,session) is True)
    _require(permission(approval))
    _counted(repository,approval.expires_at)
    outcome=prepared.release(repository=repository,approval=approval,authorize=permission)
    _require(type(outcome) is dict and outcome.get("confirmed_rows")==1
        and type(outcome.get("append_attempts")) is int and 0<=outcome["append_attempts"]<=1
        and outcome.get("replay_appends")==0)
    return AutomaticPublicationOutcome(prepared.observed,prepared.employer_requests,1,1,
        outcome["append_attempts"],0)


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


def _expected_delivery_mode(grant):
    # Compact core remains Review-only. Native auto is a distinct existing
    # explicit publication policy, never inferred from the current profile.
    if type(grant) is CorePageGrant:
        return "review"
    _require(type(grant) is PublicationPreparationGrant)
    _require(type(grant.config.prepare_for_auto_profile) is bool)
    return "auto" if grant.config.prepare_for_auto_profile else "review"


def _preflight(repository, grant, registry, now, *, standing_publication=None):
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
        profile.status == "active" and profile.delivery_mode == _expected_delivery_mode(grant)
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
    control=recurring_profile_control_sha256(profile,destination.config_sha256)
    if standing_publication is not None:
        _publication_registration(standing_publication,profile,destination,managed,control)
    return managed,control,destination


def run_admitted_verification(*, repository, env, raw_policy, policy_sha256, account_witness,
                              registry, grant, authorize, installation_token, account_key,
                              checkpoint_key, review_key=None, authorize_ashby_board=None,
                              standing_publication=None,authorize_publication=None,claim_publication=None):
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
            publication_inputs=(standing_publication,authorize_publication,claim_publication)
            automatic=any(item is not None for item in publication_inputs)
            if automatic:
                _require(all(item is not None for item in publication_inputs)
                    and callable(authorize_publication) and callable(claim_publication))
                _current_publication(standing_publication,run,grant,registry,clock())
                _require(authorize_publication(run,standing_publication,None,_adapter.get()) is True)
                _counted(repository,standing_publication.expires_at)
            decision = authorize(run, grant, registry)
            access = None
            if type(decision) is CurrentEmployerAccess:
                access = _BoundEmployerAccess(repository=repository, client=employer, run=run,
                    grant=grant, registry=registry, access=decision, authorize=authorize, clock=clock,
                    publication=standing_publication, authorize_publication=authorize_publication)
            else:
                _require(decision is True)
            board_permission = None
            if authorize_ashby_board is not None:
                _require(decision is True and callable(authorize_ashby_board)
                         and type(grant) is PublicationPreparationGrant
                         and grant.board_discovery_enabled is True and grant.max_requests >= 5
                         and (not grant.config.prepare_for_auto_profile or automatic)
                         and len(grant.provider_boards) == 1)
                provider_name, boards = grant.provider_boards[0]
                _require(provider_name == "ashby" and len(boards) == 1
                         and f"ashby:{next(iter(boards))}" in registry.approved_companies())

                def board_permission():
                    _counted(repository, grant.expires_at)
                    if automatic:
                        _current_publication(standing_publication, run, grant, registry, clock())
                        _require(authorize_publication(run, standing_publication, None, _adapter.get()) is True)
                        _counted(repository, standing_publication.expires_at)
                    _require(authorize(run, grant, registry) is True
                             and authorize_ashby_board(run, grant, registry) is True)
                    _counted(repository, grant.expires_at)
                    return True

                board_permission()
            with registration_reads(repository) as reader:
                managed,control,destination=_preflight(reader,grant,registry,clock(),
                    **({"standing_publication":standing_publication} if automatic else {}))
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
            if automatic:
                _current_publication(standing_publication,run,grant,registry,clock())
                _require(authorize_publication(run,standing_publication,None,_adapter.get()) is True)
                _counted(repository,standing_publication.expires_at)
                session=_adapter.get()
                _require(session._max_leases-session._leases>=23)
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
            mode = _expected_delivery_mode(grant)
            if not receipts:
                prepared=ManagedPreparation(len(page.leads),sent,0,delivery_mode=mode)
            else:
                batch,=receipts
                prepared=_prepared_result(batch=batch,grant=grant,registry=registry,managed=managed,
                    destination=destination,control=control,observed=len(page.leads),sent=sent,now=clock())
            if automatic:
                final_permission = authorize_publication
                if access is not None:
                    # Check both approvals through final append, including inside
                    # the writer transaction where a free lease is unavailable.
                    def final_permission(actual_run, authority, operation, session):
                        if not access.claimed or access.revoked or session is not access.session:
                            return False
                        current_access = authorize(run, grant, registry)
                        return (type(current_access) is CurrentEmployerAccess and current_access == decision
                                and authorize_publication(actual_run, authority, operation, session) is True)

                return _publish_committed_native(repository=repository,prepared=prepared,authority=standing_publication,
                    run=run,grant=grant,registry=registry,authorize_publication=final_permission,
                    claim_publication=claim_publication,clock=clock)
            return prepared
    except Exception:  # noqa: BLE001 -- never emit provider, account or registry details.
        raise IndexJournalHeld("managed verification held") from None


def _prepared_result(*, batch, grant, registry, managed, destination, control, observed, sent, now):
    """Project the exact committed generation without another registration read."""
    mode = _expected_delivery_mode(grant)
    _require(batch.status == "prepared" and batch.selected_count == 1 and batch.generation_id
             and batch.request.client_id == grant.client_id
             and batch.request.destination_config_sha256 == grant.destination_sha256)
    if mode == "auto":
        _require(batch.request.managed_proof_delivery_mode == "auto"
                 and batch.request.include_needs_review is False
                 and not batch.counts.needs_review_postings)
        projection = committed_native_projection(
            batch=batch, brief=managed.brief, managed_revision=managed.brief_revision,
            destination=destination, profile_id=grant.profile_id,
            profile_control_sha256=control, registry_sha256=registry.approved_registry_sha256,
            grant=grant, now=now,
        )
        return NativeAutomaticPreparation(
            observed, sent, 1, batch.batch_id, batch.generation_id, batch.request.evaluation_id,
            delivery_mode=mode, native_projection=projection,
        )
    _require(batch.request.managed_proof_delivery_mode is None)
    return ManagedPreparation(observed, sent, 1, batch.batch_id, batch.generation_id,
                              batch.request.evaluation_id, delivery_mode=mode)
