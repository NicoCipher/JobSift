"""Explicit provider discovery-to-existing-Review preparation authority.

The durable handoff is the ordinary prepared DailyBatchRequest, not a new
mailbox, storage system, or a conversion of encrypted uncertain Review cards.
"""

from __future__ import annotations

import re
from collections import Counter
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import httpx

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.live_runner import LiveRunnerConfig, run_once
from job_scout.operator_clients import OperatorClientStore
from job_scout.review_evidence import _exact_ashby_identity, _stable_brief_fingerprint
from job_scout.sourcing_plan import RecentInventorySnapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.teamtailor_identity import exact_teamtailor_coordinates
from job_scout.teamtailor_private_review import approved_teamtailor_coordinates
from job_scout.teamtailor_publication import (
    stage_teamtailor_publication,
    verify_teamtailor_publication,
)


class _RegistrationReads:
    """Only initialized store reads, never a new connection or writer."""

    initialized_only = True

    def __init__(self, connection):
        self._connection = connection

    def connect(self):
        return nullcontext(self._connection)


@contextmanager
def registration_reads(repository):
    """Use one fresh transaction per registration check, never across HTTP."""
    from job_scout.storage.postgres import PostgresRepository

    if type(repository) is not PostgresRepository or repository.initialized_only is not True:
        yield repository
        return
    with repository.connect() as connection:
        connection.execute("SET TRANSACTION READ ONLY")
        yield _RegistrationReads(connection)


@dataclass(frozen=True)
class TeamtailorPreparationGrant:
    """Trusted caller only; normal scheduled discovery has no grant."""

    config: LiveRunnerConfig
    client_id: str
    profile_id: str
    brief_sha256: str
    destination_sha256: str
    boards: frozenset[str]
    expires_at: datetime
    max_requests: int


@dataclass(frozen=True)
class PinpointPreparationGrant(TeamtailorPreparationGrant):
    """Same trusted preparation authority, scoped to Pinpoint variants."""


@dataclass(frozen=True)
class PublicationPreparationGrant:
    """One trusted profile and shared budget, with immutable provider scopes."""

    config: LiveRunnerConfig
    client_id: str
    profile_id: str
    brief_sha256: str
    destination_sha256: str
    provider_boards: tuple[tuple[str, frozenset[str]], ...]
    expires_at: datetime
    max_requests: int
    reservation_id: str | None = None
    reservation_sha256: str | None = None
    board_discovery_enabled: bool = False
    rotation_stride: int = 1
    expected_region: str | None = None


class TeamtailorDiscoveryPreparation:
    def __init__(self, repository, grant, private_store, *, database, clock, observation_clock=None,
                 private_board_fixture=None, employer_access=None, expected_static_profile_sha256=None):
        if type(grant) not in (TeamtailorPreparationGrant, PinpointPreparationGrant, PublicationPreparationGrant):
            raise ValueError("invalid Teamtailor preparation grant")
        config = grant.config
        now = clock()
        static_binding = getattr(private_store, "static_binding", None)
        from job_scout.strict_release_guard import static_automatic_target_matches

        if static_binding is None and expected_static_profile_sha256 is not None:
            raise ValueError("static preparation control requires file scope")
        if static_binding is not None and (
            not isinstance(expected_static_profile_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_static_profile_sha256)
            or not static_automatic_target_matches(static_binding) or type(grant) is not PublicationPreparationGrant or not config.prepare_for_auto_profile
            or config.max_profile_batch_size != 1 or private_board_fixture is not None or employer_access is not None
            or grant.client_id != static_binding.client_id or config.destination_id != static_binding.destination_id
            or grant.brief_sha256 != static_binding.digest
        ):
            raise ValueError("static native preparation scope held")
        self.static_binding = static_binding
        self.expected_static_profile_sha256 = expected_static_profile_sha256
        if (
            type(config) is not LiveRunnerConfig
            or not config.run_once or not config.profile_managed
            or config.validation_only or config.auto_release or config.source_before_delivery
            or config.manual_export or config.discard_prepared
            or config.degraded_refresh is not None or config.priority_greenhouse_evidence is not None
            or config.spreadsheet_id is not None or config.sheet_tab is not None
            or not config.destination_id or config.database_path.resolve() != database.resolve()
            or private_store.repository is not repository or private_store.profile_id != grant.profile_id
            or not isinstance(grant.expires_at, datetime) or grant.expires_at.utcoffset() is None
            or not now < grant.expires_at <= now + timedelta(hours=6)
            or type(grant.max_requests) is not int or not 2 <= grant.max_requests <= 15
        ):
            raise ValueError("invalid Teamtailor preparation grant")
        from job_scout.ashby_board_review import (
            stage_verified_ashby_publication,
            verify_ashby_publication,
        )
        from job_scout.breezy_identity import exact_breezy_coordinates
        from job_scout.breezy_private_review import (
            BREEZY_PRIVATE_REVIEW_ALLOWED_BOARDS,
            approved_breezy_coordinates,
        )
        from job_scout.exact_optional_publication import (
            stage_optional_page_publication,
            verify_breezy_publication,
            verify_personio_publication,
        )
        from job_scout.gem_identity import exact_gem_coordinates
        from job_scout.gem_private_review import (
            GEM_PRIVATE_REVIEW_ALLOWED_BOARDS,
            approved_gem_coordinates,
        )
        from job_scout.gem_publication import stage_gem_publication, verify_gem_publication
        from job_scout.personio_identity import exact_personio_coordinates
        from job_scout.personio_private_review import (
            PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS,
            approved_personio_coordinates,
        )
        from job_scout.pinpoint_identity import exact_pinpoint_coordinates
        from job_scout.pinpoint_private_review import (
            PINPOINT_PRIVATE_REVIEW_ALLOWED_BOARDS,
            approved_pinpoint_coordinates,
        )
        from job_scout.pinpoint_publication import (
            stage_pinpoint_publication,
            verify_pinpoint_publication,
        )
        from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
        from job_scout.recruitee_identity import _BOARD, exact_recruitee_coordinates
        from job_scout.recruitee_publication import (
            stage_recruitee_publication,
            verify_recruitee_publication,
        )
        from job_scout.teamtailor_private_review import TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS
        from job_scout.workable_identity import exact_workable_coordinates
        from job_scout.workable_private_review import (
            WORKABLE_SCOPED_REVIEW_ALLOWED_BOARDS,
            approved_scoped_workable_coordinates,
        )
        from job_scout.workable_publication import stage_workable_publication
        from job_scout.workable_scoped_publication import verify_workable_scoped

        adapters = {
            "workable": (WORKABLE_ALLOWED_BOARDS & WORKABLE_SCOPED_REVIEW_ALLOWED_BOARDS,exact_workable_coordinates,
                         approved_scoped_workable_coordinates,verify_workable_scoped,stage_workable_publication),
            "personio": (PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS,exact_personio_coordinates,
                         approved_personio_coordinates,verify_personio_publication,stage_optional_page_publication),
            "breezy": (BREEZY_PRIVATE_REVIEW_ALLOWED_BOARDS,exact_breezy_coordinates,
                       approved_breezy_coordinates,verify_breezy_publication,stage_optional_page_publication),
            "teamtailor": (TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS, exact_teamtailor_coordinates,
                           approved_teamtailor_coordinates, verify_teamtailor_publication,
                           stage_teamtailor_publication),
            "pinpoint": (PINPOINT_PRIVATE_REVIEW_ALLOWED_BOARDS, exact_pinpoint_coordinates,
                         approved_pinpoint_coordinates, verify_pinpoint_publication,
                         stage_pinpoint_publication),
            "gem": (GEM_PRIVATE_REVIEW_ALLOWED_BOARDS, exact_gem_coordinates,
                    approved_gem_coordinates, verify_gem_publication, stage_gem_publication),
            # Recruitee has no private Review observer allowlist; its explicit
            # exact managed preparation grant is the board authorization.
            "recruitee": (None, exact_recruitee_coordinates, exact_recruitee_coordinates,
                         verify_recruitee_publication, stage_recruitee_publication),
            # Ashby still requires the preapproved board registry and explicit
            # board Review opt-in at source ingress; the grant narrows that scope.
            "ashby": (None, None, None, verify_ashby_publication, stage_verified_ashby_publication),
        }
        if type(grant) is PublicationPreparationGrant:
            scopes = grant.provider_boards
            if type(scopes) is not tuple or not 1 <= len(scopes) <= len(adapters):
                raise ValueError("invalid provider preparation scopes")
        else:
            scopes = (("teamtailor" if type(grant) is TeamtailorPreparationGrant else "pinpoint", grant.boards),)
        self.providers = {}
        missing_private = set()
        for scope in scopes:
            if type(scope) is not tuple or len(scope) != 2:
                raise ValueError("invalid provider preparation scope")
            provider, boards = scope
            if (
                not isinstance(provider, str) or provider in self.providers or provider not in adapters
                or type(boards) is not frozenset or not 1 <= len(boards) <= 3
                or (provider == "recruitee" and not all(
                    isinstance(board, str) and _BOARD.fullmatch(board) for board in boards
                ))
                or (provider == "ashby" and not all(
                    isinstance(board, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", board)
                    for board in boards
                ))
            ):
                raise ValueError("provider boards lack existing scoped Review authorization")
            if provider not in {"recruitee", "ashby"}:
                absent = boards - adapters[provider][0]
                if absent:
                    missing_private.update((provider, board) for board in absent)
            self.providers[provider] = boards
        self._private_fixture = private_board_fixture
        self._private_coordinates = frozenset()
        self._private_fixture_holds = set()
        self._employer_access = employer_access
        if employer_access is not None:
            from job_scout.managed_employer_access import _BoundEmployerAccess

            # The protected caller verifies every exact reviewed coordinate in
            # the grant, including directly supported Recruitee and existing
            # allowlisted boards. Only the missing allowlist entries may use
            # the private coordinate parser; the full grant must still match.
            reviewed_scope = {(provider, board) for provider, boards in self.providers.items() for board in boards}
            if (type(employer_access) is not _BoundEmployerAccess or private_board_fixture is not None
                    or employer_access.repository is not repository or employer_access.claimed
                    or employer_access.coordinates != reviewed_scope
                    or replace(grant, config=employer_access.grant.config) != employer_access.grant
                    or grant.config.destination_id != employer_access.grant.config.destination_id
                    or grant.config.prepare_for_auto_profile is not employer_access.automatic):
                raise ValueError("private employer scope held")
            self._private_coordinates = frozenset(missing_private)
        elif private_board_fixture is not None:
            from job_scout.private_board_fixture_authority import validate_private_board_fixture

            self._private_coordinates = validate_private_board_fixture(
                private_board_fixture, grant, repository, now=now, missing=missing_private,
            )
        elif missing_private:
            raise ValueError("provider boards lack existing scoped Review authorization")
        self.adapters = {provider: adapters[provider][1:] for provider in self.providers}
        self.prepared_counts = Counter()
        self.repository, self.grant, self.store, self.clock = repository, grant, private_store, clock
        self.observation_clock = observation_clock
        self.started_at = now
        self.spent = 0
        self.board_attempted = False
        self.board_scope_count = 0
        self.ideal_board_revisit_hours = 0
        self.board_throttled_providers: set[str] = set()
        self.workable_widgets = {}
        self.page = {}
        self.attempted_coordinates: set[tuple[str, str, str]] = set()
        self.prepared_batch = None
        self.prepared = False
        with registration_reads(self.repository) as reads:
            self.registration = self._registration(reads)
        if self.registration is None:
            raise ValueError("Teamtailor preparation scope not registered")
        from job_scout.workable_private_review import _region_scope

        region = _region_scope(self.registration.brief)
        if employer_access is not None and (not region or region[0] != "us"):
            raise ValueError("private employer scope held")
        self.rotation_stride = getattr(grant, "rotation_stride", 1)
        expected_region = getattr(grant, "expected_region", None)
        if (type(self.rotation_stride) is not int
                or (self.rotation_stride, expected_region) not in ((1, None), (2, "us"), (2, "eu"))
                or expected_region is not None and (region is None or region[0] != expected_region)):
            raise ValueError("publication grant region does not match registered brief")
        board_providers = {"teamtailor", "pinpoint", "recruitee", "personio", "breezy"} | ({"gem"} if region and region[0] == "us" else set())
        if grant.max_requests>=8:
            board_providers.add("workable")
        if private_board_fixture is not None:
            # A separately injected disposable witness never replaces the
            # registered brief/profile or the existing durable grant claim.
            if region is None or region[0] != private_board_fixture.region or not self.active(self.registration.brief):
                raise ValueError("private board fixture authority unavailable")
            from job_scout.storage.source_discovery import SourceDiscoveryStore

            if not SourceDiscoveryStore(repository).claim_publication_grant(
                grant_id=grant.reservation_id, policy_sha256=grant.reservation_sha256,
                expires_at=grant.expires_at, max_requests=grant.max_requests, now=now,
            ):
                raise ValueError("private board fixture authority unavailable")
        self.board_providers=board_providers
        self.board_budget = (
            max(4 if "workable" in self.providers and "workable" in board_providers else 3, grant.max_requests // 2) if type(grant) is PublicationPreparationGrant
            and grant.board_discovery_enabled is True and set(self.providers) & board_providers
            and grant.max_requests >= 5 else 0
        )

    def _registration(self, repository):
        store = self.store
        if repository is not self.repository:
            store = copy(self.store)
            store.repository = repository
        granted = self.grant
        profile_store = ClientDeliveryProfileStore(repository)
        profile = profile_store.get(granted.client_id, granted.config.destination_id)
        managed = OperatorClientStore(repository).get_for_profile(granted.client_id, granted.config.destination_id)
        destination = ClientSheetDestinationStore(repository).get(granted.client_id, granted.config.destination_id)
        registered = store.load_registered_brief(granted.client_id)
        if self.static_binding is not None:
            from job_scout.headcount_precharged_verification import recurring_profile_control_sha256
            from job_scout.strict_release_guard import static_automatic_target_matches

            # Keep the same native verifier and registered writer. The exact
            # file registration is independently checked by the private store.
            if (managed is not None or profile.status != "active" or profile.delivery_mode != "auto"
                    or profile.sourcing_plan_id != self.static_binding.plan_id
                    or destination.config_sha256 != granted.destination_sha256
                    or destination.purpose != "verified" or not destination.column_mapping.get("Job Description")
                    or not static_automatic_target_matches(self.static_binding, destination)
                    or recurring_profile_control_sha256(profile, destination.config_sha256) != self.expected_static_profile_sha256
                    or profile_store.remaining_today(profile, now=self.clock()) <= 0):
                return None
            with repository.connect() as connection:
                registered_scope = store._registered_config(connection, granted.client_id)
            if registered_scope.brief_sha256 != granted.brief_sha256:
                return None
        else:
            registered_scope = managed
        if self.static_binding is None and (
            managed is None or managed.brief.client_id != granted.client_id
            or managed.brief_sha256 != granted.brief_sha256
            or _stable_brief_fingerprint(registered) != _stable_brief_fingerprint(managed.brief)
            or managed.sourcing_plan_id != profile.sourcing_plan_id
            or profile.status != "active"
            or profile.delivery_mode != ("auto" if granted.config.prepare_for_auto_profile else "review")
            or destination.config_sha256 != granted.destination_sha256
            or profile_store.remaining_today(profile, now=self.clock()) <= 0
        ):
            return None
        if "workable" in self.providers:
            from types import SimpleNamespace

            from job_scout.provider_delivery_policy import source_publish_allowed

            if not source_publish_allowed("workable",SimpleNamespace(client_id=granted.client_id,
                    destination_id=granted.config.destination_id,destination=destination.logical_uri,
                    destination_config_sha256=destination.config_sha256)):
                return None
        return registered_scope

    def active(self, brief):
        now = self.clock()
        access = self._employer_access
        if access is not None and access.claimed and not access.allows(self.repository, access.client):
            return False
        if not self.started_at <= now < self.grant.expires_at or self.prepared:
            return False
        if (
            brief.client_id != self.grant.client_id
            or _stable_brief_fingerprint(brief) != _stable_brief_fingerprint(self.registration.brief)
        ):
            return False
        from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS
        from job_scout.storage.daily_batches import BatchConflict

        try:
            with registration_reads(self.repository) as reads:
                current = self._registration(reads)
                if current is None or current.brief_revision != self.registration.brief_revision:
                    return False
                destination = f"client-sheet://{self.grant.config.destination_id}"
                # Do not reconcile or discard any existing pending batch here.
                with reads.connect() as c:
                    return c.execute(
                        "SELECT 1 FROM daily_batches WHERE client_id=? AND destination=? "
                        "AND status!='delivered' AND (status='prepared' OR export_before_sha256 IS NOT NULL "
                        "OR export_after_sha256 IS NOT NULL OR (status='failed' AND delivered_at IS NULL "
                        "AND error LIKE 'prepared posting is no longer fresh at delivery:%')) LIMIT 1",
                        (brief.client_id, destination),
                    ).fetchone() is None
        except (*PRIVATE_REVIEW_ERRORS, BatchConflict, RuntimeError):
            return False

    @property
    def private_fixture_active(self):
        return self._private_fixture is not None

    @property
    def private_scope_active(self):
        return self.private_fixture_active or self._employer_access is not None

    def fixture_transport_allowed(self, client, *, internal_hooks=False):
        if self._employer_access is not None:
            return self._employer_access.allows(self.repository, client)
        if not self.private_fixture_active:
            return True
        from job_scout.private_board_fixture_authority import fixture_client_allowed

        return fixture_client_allowed(client, internal_hooks=internal_hooks)

    def private_coordinates(self, provider, url, *, brief, client):
        if (not self.private_scope_active or provider not in self.adapters
                or not self.fixture_transport_allowed(client)
                or (self.private_fixture_active and not self.active(brief))):
            return None
        parser = self.adapters[provider][0]
        coordinates = parser(url) if parser is not None else None
        if coordinates is None or (provider, coordinates[0]) not in self._private_coordinates:
            return None
        return coordinates

    def hold_private_fixture_coordinate(self, provider, url, *, brief, client):
        coordinates = self.private_coordinates(provider, url, brief=brief, client=client)
        if coordinates is not None:
            self._private_fixture_holds.add((provider, *coordinates))

    def includes(self, provider, board):
        return board in self.providers.get(provider, frozenset())

    def verify(self, lead, brief, *, now, client, remaining_requests, lead_key,
               ashby_state=None, ashby_employer=None):
        provider = lead.source_platform
        if not self.fixture_transport_allowed(client):
            return "identity_unproven", None, 0, False
        if provider not in self.adapters or (provider == "gem" and lead.region != "us"):
            return "identity_unproven", None, 0, False
        coordinate_parser, approved_coordinates, verifier, stager = self.adapters[provider]
        if provider == "ashby":
            from job_scout.ashby_board_review import AshbyBoardReviewState

            identity = _exact_ashby_identity(lead)
            coordinates = (identity[0], str(identity[1])) if identity else None
            if type(ashby_state) is not AshbyBoardReviewState or not isinstance(ashby_employer, str) or not ashby_employer.strip():
                return "identity_unproven", None, 0, False
        else:
            coordinates = approved_coordinates(lead.private_review_url) or self.private_coordinates(
                provider, lead.private_review_url, brief=brief, client=client,
            )
        if coordinates is None or not self.includes(provider, coordinates[0]):
            return "identity_unproven", None, 0, False
        if (provider, *coordinates) in self._private_fixture_holds:
            return "held", None, 0, False
        reserve = self.board_budget if not self.board_attempted else 0
        cap = min(remaining_requests, self.grant.max_requests - self.spent - reserve)
        # An already captured Ashby board requires at most one new exact
        # form request. Cold captures still need both slots within the cap.
        required = 1 if provider == "ashby" and coordinates[0] in ashby_state.captures else 2
        if provider=="workable":
            required=3 if coordinates[0] in self.workable_widgets else 4
        if cap < required or not self.active(brief):
            return "deferred_request_budget", None, 0, True
        from job_scout.scoped_provider_requests import public_stateless_cookies, scoped_job_get_urls

        allowed_urls = scoped_job_get_urls(provider, coordinates, lead.private_review_url)
        actual = 0
        blocked = False

        def fence(request):
            nonlocal actual
            if (
                blocked or actual >= cap
                or not self.fixture_transport_allowed(client, internal_hooks=True)
                or not self.started_at <= self.clock() < self.grant.expires_at
                or (actual > 0 and not self.active(brief))
                or request.method != "GET"
                or "authorization" in request.headers or "cookie" in request.headers
                or str(request.url) not in allowed_urls
                or (provider not in {"gem", "ashby", "workable"} and coordinate_parser(str(request.url), allow_application=True) != coordinates)
            ):
                raise httpx.RequestError("scoped employer request held", request=request)
            actual += 1

        def throttle(response):
            nonlocal blocked
            if response.status_code in (403, 429) or "retry-after" in response.headers:
                blocked = True

        from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS
        from job_scout.storage.daily_batches import BatchConflict

        evidence = []
        client.event_hooks["request"].append(fence)
        client.event_hooks["response"].append(throttle)
        try:
            with public_stateless_cookies(client):
                if provider == "ashby":
                    status, uncertain, _count, job, proof = verifier(
                        lead, brief, employer=ashby_employer, now=now, client=client,
                        repository=self.repository, state=ashby_state, remaining_requests=cap,
                    )
                    if uncertain is not None:
                        evidence.append(uncertain)
                else:
                    status, _count, job, proof = verifier(
                        lead, brief, now=now, client=client, repository=self.repository,
                        authorized_boards=self.providers[provider], remaining_requests=cap,
                        **({"observation_clock": self.observation_clock} if provider == "recruitee"
                           else {"cache":self.workable_widgets,"observation_clock":self.clock} if provider=="workable"
                           else {"capture_review": evidence.append}),
                    )
        except (*PRIVATE_REVIEW_ERRORS, BatchConflict, RuntimeError):
            status, job, proof = "form_request_held", None, None
        finally:
            client.event_hooks["request"].remove(fence)
            client.event_hooks["response"].remove(throttle)
            self.spent += actual
            if actual:
                self.attempted_coordinates.add((provider, *coordinates))
        if provider=="workable" and blocked and job is None and status not in {"form_rate_limited","form_request_held"}:
            status="retry"
        if blocked and job is not None and proof is not None:
            # A parseable response is not permission to accept evidence while
            # the provider is explicitly holding requests. Preserve retry state.
            return "retry", None, actual, True
        if job is not None and proof is not None:
            if self.repository.is_historically_surfaced(
                job, brief.client_id, f"client-sheet://{self.grant.config.destination_id}",
            ):
                return "known_delivery_history", None, actual, False
            if not self.active(brief):
                return "deferred_publication_scope", None, actual, True
            try:
                if provider == "ashby":
                    from job_scout.matching.matcher import match_job

                    staged = stager(self.repository, job, match_job(job, brief), proof, ashby_state, self.clock())
                else:
                    staged = stager(self.repository, job, brief, proof, now=self.clock())
            except (*PRIVATE_REVIEW_ERRORS, BatchConflict, RuntimeError):
                return "deferred_publication_scope", None, actual, True
            if staged:
                self.page[lead_key] = (job, proof)
                return status, None, actual, True  # Require a durable prepared receipt first.
            return "known_edit_or_contradiction", None, actual, False
        if status in {"form_closed_signal", "held", "known_edit_or_contradiction"}:
            return status, None, actual, False
        retry = blocked or status in {"retry", "form_rate_limited", "form_request_held", "budget_held", "publication_clock_unproven"} or (
            provider == "ashby" and (status in {
                "rate_limited", "network_error", "provider_error",
                "deferred_request_budget", "deferred_provider_throttled",
            } or status.startswith("form_http_5"))
        )
        # Do not fetch a second page just to recover an uncertain Review card.
        return status, evidence[0] if len(evidence) == 1 else None, actual, retry

    def collect_board(self, brief, *, client, remaining_requests, excluded, held_providers=(), resume_keys=None):
        """Spend one reserved slice across a bounded board group before shared prepare.

        A list entry only selects a candidate. Its exact employer page and
        form pass the very same proof and history gates as an indexed lead.
        """
        from job_scout.optional_board_publication import collect_gem_board, collect_pinpoint_board
        from job_scout.personio_breezy_board_publication import (
            collect_breezy_board,
            collect_personio_board,
        )
        from job_scout.recruitee_board_publication import collect_recruitee_board
        from job_scout.teamtailor_board_publication import collect_teamtailor_board
        from job_scout.workable_private_review import _region_scope
        from job_scout.workable_scoped_publication import collect_workable_board

        if (not self.board_budget or self.board_attempted or not self.active(brief)
                or not self.fixture_transport_allowed(client)):
            return 0, 0
        self.board_attempted = True
        budget = min(self.board_budget, remaining_requests, self.grant.max_requests - self.spent)
        collectors = {
            "teamtailor": (collect_teamtailor_board, "https://{board}.teamtailor.com/jobs.rss"),
            "pinpoint": (collect_pinpoint_board, "https://{board}.pinpointhq.com/postings.json"),
            "gem": (collect_gem_board, "https://api.gem.com/job_board/v0/{board}/job_posts/"),
            "recruitee": (collect_recruitee_board, "https://{board}.recruitee.com/api/feeds/offers.xml"),
            "personio": (collect_personio_board,"https://{board}/xml?language=en"),
            "breezy": (collect_breezy_board,"https://{board}.breezy.hr/json"),
            "workable": (collect_workable_board,"https://apply.workable.com/api/v1/widget/accounts/{board}"),
        }
        scope = _region_scope(brief)
        boards = sorted((provider, board) for provider, names in self.providers.items()
                        if provider in collectors and provider in self.board_providers and (provider != "gem" or scope[0] == "us")
                        for board in names) if scope else []
        self.board_scope_count = len(boards)
        if not boards:
            return 0, 0
        # Each board needs a list plus a complete exact detail/form attempt
        # (Workable includes one additional detail request). Pack stable groups
        # only within the already reserved allowance, not an expanded budget.
        def minimum(provider):
            return 4 if provider == "workable" else 3

        groups = []
        for coordinate in boards:
            cost = minimum(coordinate[0])
            if not groups or sum(minimum(p) for p, _ in groups[-1]) + cost > self.board_budget:
                groups.append([])
            groups[-1].append(coordinate)
        self.ideal_board_revisit_hours = 8 * len(groups) * self.rotation_stride
        if budget < 3:
            return 0, 0
        slot = int(self.clock().timestamp()) // (8 * 3600) // self.rotation_stride
        visit = slot // len(groups)
        # Preserve the guaranteed primary group and its allocation. If public
        # lists or held candidates leave unused board checks, visit the next
        # authorized groups once in cyclic order until a valid proof is found.
        # Never borrow indexed checks,
        # retry a throttled provider, or change the reserved allowance/cadence.
        primary = slot % len(groups)
        ordered_groups = groups[primary:] + groups[:primary]
        used_total = verified_total = 0
        for group in ordered_groups:
            remaining = budget - used_total
            if verified_total or remaining < 3 or not self.active(brief):
                break
            # A reduced allowance must not always favor the same member.
            if remaining < sum(minimum(p) for p, _ in group):
                offset = visit % len(group)
                group = group[offset:] + group[:offset]
            for i, (provider, board) in enumerate(group):
                if provider in held_providers or provider in self.board_throttled_providers:
                    self.board_throttled_providers.add(provider)
                    continue
                remaining = budget - used_total
                required = minimum(provider)
                # The same invocation may have captured this exact Workable
                # board during indexed verification. Its fresh widget costs
                # zero additional requests, leaving three for detail/page/form.
                # Keep cold group packing and later reservations unchanged.
                cached = self.workable_widgets.get(board) if provider == "workable" else None
                if cached is not None and timedelta(0) <= self.clock() - cached[0] <= timedelta(hours=6):
                    required = 3
                if remaining < required or not self.active(brief):
                    continue
                later = sum(minimum(p) for p, _ in group[i + 1:]
                            if p not in held_providers and p not in self.board_throttled_providers)
                allocation = remaining - later if remaining >= required + later else remaining
                used, verified = self._collect_one_board(
                    brief, client=client, provider=provider, board=board, collector=collectors[provider],
                    budget=allocation, visit=visit, excluded=excluded, resume_keys=resume_keys,
                )
                used_total += used
                verified_total += verified
        return used_total, verified_total

    def _collect_one_board(self, brief, *, client, provider, board, collector, budget, visit, excluded, resume_keys):
        collect, template = collector
        url = template.format(board=board)
        used = 0

        def fence(request):
            nonlocal used
            if (used or not self.active(brief) or not self.fixture_transport_allowed(client, internal_hooks=True)
                    or request.method != "GET"
                    or str(request.url) != url or "authorization" in request.headers or "cookie" in request.headers):
                raise httpx.RequestError("scoped board request held", request=request)
            used += 1

        from job_scout.scoped_provider_requests import public_stateless_cookies

        client.event_hooks["request"].append(fence)
        try:
            with public_stateless_cookies(client):
                status, leads = collect(board, brief=brief, now=self.clock(), client=client,
                                        **({"cache":self.workable_widgets} if provider=="workable" else {}))
        finally:
            client.event_hooks["request"].remove(fence)
            self.spent += used
        if status != "observed":
            if status == "rate_limited":
                self.board_throttled_providers.add(provider)
            return used, 0
        verified = 0
        if leads:
            # Use stable exact coordinates even when a provider reorders rows.
            leads = tuple(sorted(leads,key=lambda lead:(lead.provider_posting_id,lead.private_review_url)))
            # Rotate by this board's visit number, not the global slot. A
            # shared factor of board_count and lead_count must never strand
            # an otherwise eligible stable list member indefinitely.
            offset = visit % len(leads)
            leads = leads[offset:] + leads[:offset]
        for lead in leads:
            if budget - used < (3 if provider=="workable" else 2) or not self.active(brief):
                break
            posting = (lead.private_review_url.rsplit("/", 1)[-1] if provider == "recruitee"
                       else lead.provider_posting_id)
            coordinate = (provider, board, posting)
            if coordinate in excluded or coordinate in self.attempted_coordinates or any(
                job.source == provider and job.source_board_id == board
                and job.source_job_id == posting for job, _ in self.page.values()
            ):
                continue
            key = (resume_keys or {}).get(coordinate, f"direct-board:{provider}:{board}:{lead.provider_posting_id}")
            result, _, requests, _ = self.verify(
                lead, brief, now=self.clock(), client=client, remaining_requests=budget - used, lead_key=key,
            )
            used += requests
            if result in {"employer_publication_verified", "employer_calendar_publication_verified"}:
                verified += 1
            if result in {"retry", "form_rate_limited", "form_request_held"}:
                self.board_throttled_providers.add(provider)
                break
        return used, verified

    def prepare_page(self, brief):
        keys = set(self.page)
        if not keys:
            return set(), 0
        page = self.page
        self.page = {}
        if not self.active(brief):
            return set(), 0
        jobs = tuple(value[0] for value in page.values())
        # Preserve the legacy Ashby proof wire and the discriminated provider
        # tuple in the same existing prepared receipt (not a second publisher).
        from job_scout.posting_freshness import AshbyPublicationProof

        ashby_proofs = tuple(value[1] for value in page.values() if isinstance(value[1], AshbyPublicationProof))
        proofs = tuple(value[1] for value in page.values() if not isinstance(value[1], AshbyPublicationProof))
        config = replace(self.grant.config, include_delivered_selected_jobs=False)
        # A static scope uses the actual current file; do not transform it
        # into a managed operator brief or a Review receipt.
        managed_scope = ({
            "brief_override": brief, "plan_id_override": self.registration.sourcing_plan_id,
            "brief_revision_id_override": f"operator-r{self.registration.brief_revision}",
            "brief_sha256_override": self.registration.brief_sha256,
        } if self.static_binding is None else {})
        result = run_once(
            config, repository=self.repository, **managed_scope,
            recent_inventory_snapshot=RecentInventorySnapshot(
                evaluated_at=self.clock(), retention_hours=config.inventory_retention_hours, jobs=jobs,
            ),
            ashby_publication_proofs=ashby_proofs or None,
            employer_publication_proofs=proofs or None,
        )
        if result.get("action") != "prepared":
            return set(), 0
        store = DailyBatchStore(self.repository)
        batch = store.get(result["batch_id"])
        if (
            batch.request.employer_publication_proofs != (tuple(sorted(proofs, key=lambda proof: proof.job_id)) or None)
            or batch.request.ashby_publication_proofs != (tuple(sorted(ashby_proofs, key=lambda proof: proof.job_id)) or None)
        ):
            return set(), 0
        # The existing runner discards empty Review batches itself.
        if batch.selected_count == 0 or batch.status != "prepared":
            return set(), 0
        self.prepared_batch = batch
        self.prepared = True
        selected = {item.representative_job_id for item in batch.items}
        self.prepared_counts.update(job.source for job, _ in page.values() if job.id in selected)
        return {key for key, (job, _) in page.items() if job.id in selected}, len(selected)
