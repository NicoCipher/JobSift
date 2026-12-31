"""Consume current private employer evidence from the protected launcher only.

The existing permission check must authenticate the exact current run, the
operator-pinned publication policy and independent employer ownership, terms
and egress reviews. No public input, index hint, fixture or hash is an issuer.
This does not admit employers to shared discovery or ordinary Review.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from job_scout.headcount_hourly_session import _direct_client
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.publication_grant_policy import load_publication_grant_bytes
from job_scout.storage.postgres_connect import _adapter
from job_scout.storage.shared_index_journal import IndexJournalHeld, _sha
from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant


@dataclass(frozen=True, repr=False)
class EmployerReview:
    provider: str
    board: str
    ownership_sha256: str
    terms_sha256: str
    reviewed_at: datetime
    valid_until: datetime


@dataclass(frozen=True, repr=False)
class CurrentEmployerAccess:
    """Protected launcher's verified result, never a workflow input."""
    run: VerifiedRecurringRun
    region: str
    registry_sha256: str
    publication_policy: bytes
    egress_sha256: str
    reviews: tuple[EmployerReview, ...]


def _valid_board(provider, board):
    from job_scout.gem_identity import _GEM_BOARD
    from job_scout.personio_identity import _ORIGIN
    from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
    from job_scout.recruitee_identity import _BOARD as RECRUITEE_BOARD

    if type(board) is not str or type(provider) is not str:
        return False
    if provider == "workable":
        return board in WORKABLE_ALLOWED_BOARDS
    if provider == "personio":
        return re.fullmatch(_ORIGIN, board) is not None
    if provider == "gem":
        return _GEM_BOARD.fullmatch(board) is not None
    if provider == "recruitee":
        return RECRUITEE_BOARD.fullmatch(board) is not None
    if provider == "teamtailor":
        from job_scout.teamtailor_identity import valid_teamtailor_identity

        return valid_teamtailor_identity(board, "1")
    return (provider in {"breezy", "pinpoint"}
            and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", board) is not None)


def _check(ok):
    if not ok:
        raise IndexJournalHeld("private employer scope held")


def reviewed_coordinates(access, *, run, grant, registry, now, publication=None):
    _check(type(access) is CurrentEmployerAccess and type(run) is VerifiedRecurringRun
           and access.run == run and access.region == "us" and registry.mode == "mixed"
           and access.registry_sha256 == registry.approved_registry_sha256
           and _sha(access.registry_sha256, 64) and _sha(access.egress_sha256, 64)
           and type(access.publication_policy) is bytes and type(access.reviews) is tuple
           and 1 <= len(access.reviews) <= 18 and type(grant) is PublicationPreparationGrant
           and grant.expected_region in (None, "us")
           and run.original_hour <= run.verified_at <= now < grant.expires_at
           <= run.original_hour + timedelta(hours=1))
    if grant.config.prepare_for_auto_profile:
        from job_scout.managed_recurring_verification import _current_publication

        _current_publication(publication, run, grant, registry, now)
    else:
        _check(publication is None)
    parsed = load_publication_grant_bytes(
        access.publication_policy, grant.reservation_sha256, database=grant.config.database_path,
        output=grant.config.reports_dir / "unused", client_id=grant.client_id,
        profile_id=grant.profile_id, now=now,
    )
    _check(parsed == grant)
    expected = {(p, b) for p, boards in grant.provider_boards for b in boards}
    checked = set()
    for item in access.reviews:
        _check(type(item) is EmployerReview and _valid_board(item.provider, item.board)
               and _sha(item.ownership_sha256, 64) and _sha(item.terms_sha256, 64)
               and type(item.reviewed_at) is datetime and item.reviewed_at.tzinfo is UTC
               and type(item.valid_until) is datetime and item.valid_until.tzinfo is UTC
               and item.reviewed_at <= now < grant.expires_at <= item.valid_until
               <= item.reviewed_at + timedelta(hours=48))
        checked.add((item.provider, item.board))
    _check(checked == expected and len(checked) == len(access.reviews))
    return frozenset(checked)


class _BoundEmployerAccess:
    """Bound to one direct client and the already counted operation."""

    def __init__(self, *, repository, client, run, grant, registry, access, authorize, clock,
                 publication=None, authorize_publication=None):
        from job_scout.managed_recurring_verification import _counted

        _counted(repository, grant.expires_at)
        _check(_direct_client(client, client._transport))
        self.coordinates = reviewed_coordinates(
            access, run=run, grant=grant, registry=registry, now=clock(), publication=publication,
        )
        self.automatic = publication is not None
        _check(not self.automatic or callable(authorize_publication))
        self.repository = repository
        self.client = client
        self.transport = client._transport
        self.run = run
        self.grant = grant
        self.session = _adapter.get()
        self.claimed = False
        self.revoked = False

        def current():
            if self.automatic:
                from job_scout.managed_recurring_verification import _current_publication

                _current_publication(publication, run, grant, registry, clock())
                _check(authorize_publication(run, publication, None, self.session) is True)
                _current_publication(publication, run, grant, registry, clock())
            verified = authorize(run, grant, registry)
            return type(verified) is CurrentEmployerAccess and verified == access

        self._authorize = current

    def confirm_claim(self, scope, grant, client):
        _check(not self.claimed and scope.run == self.run and self.client is client
               and grant.reservation_id == self.grant.reservation_id
               and grant.reservation_sha256 == self.grant.reservation_sha256)
        self.claimed = True

    def allows(self, repository, client):
        from job_scout.managed_recurring_verification import _counted

        if self.revoked:
            return False
        self.revoked = True
        _counted(repository, self.grant.expires_at)
        if (not self.claimed or _adapter.get() is not self.session
                or repository is not self.repository or client is not self.client
                or client._transport is not self.transport or client.is_closed
                or not self._authorize()):
            return False
        _counted(repository, self.grant.expires_at)
        if _adapter.get() is not self.session:
            return False
        self.revoked = False
        return True
