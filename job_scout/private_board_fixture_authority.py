"""Private optional-board preparation witness, exclusively for disposable fixtures.

Synthetic test support only. Production source authority remains out of scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from job_scout.storage.sqlite import SQLiteRepository

_PRIVATE_PROVIDERS = frozenset({"teamtailor", "pinpoint", "personio", "breezy", "gem", "workable"})
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HTTPX_CLIENT = httpx.Client


@dataclass(frozen=True)
class FixtureEmployerBoardEvidence:
    """Separate test-only assertion of reviewed employer ownership and terms."""

    provider: str
    board: str = field(repr=False)
    ownership_sha256: str = field(repr=False)
    terms_sha256: str = field(repr=False)
    reviewed_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class TrustedPrivateBoardFixture:
    """Explicit injected fixture assertion, not proof from arbitrary hash text."""

    policy_bytes: bytes = field(repr=False)
    policy_sha256: str = field(repr=False)
    region: str
    egress_scope_sha256: str = field(repr=False)
    reserved_requests: int
    evidence: tuple[FixtureEmployerBoardEvidence, ...] = field(repr=False)


def _hash(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) and value != "0" * 64


def _board(provider, board):
    if type(board) is not str:
        return False
    if provider == "personio":
        from job_scout.personio_identity import _ORIGIN

        return re.fullmatch(_ORIGIN, board) is not None
    if provider == "gem":
        from job_scout.gem_identity import _GEM_BOARD

        return _GEM_BOARD.fullmatch(board) is not None
    if provider == "workable":
        from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS

        return board in WORKABLE_ALLOWED_BOARDS
    if provider == "teamtailor":
        from job_scout.teamtailor_identity import valid_teamtailor_identity

        return valid_teamtailor_identity(board, "1")
    return _DNS_LABEL.fullmatch(board) is not None


def fixture_client_allowed(client, *, internal_hooks=False):
    """No live transport, mounts, inherited auth/proxy, or external callbacks."""
    return (
        type(client) is _HTTPX_CLIENT
        and type(client._transport) is httpx.MockTransport
        and client.trust_env is False
        and not client.is_closed
        and not client._mounts
        and client.auth is None
        and not client.params
        and not client.cookies
        and not client.follow_redirects
        and len(client.headers.raw) == 4
        and set(client.headers) == {"accept", "accept-encoding", "connection", "user-agent"}
        and client.headers["accept"] == "*/*"
        and client.headers["connection"] == "keep-alive"
        and client.headers["user-agent"] == f"python-httpx/{httpx.__version__}"
        and set(client.headers["accept-encoding"].split(", ")) <= {"gzip", "deflate", "br", "zstd"}
        and (internal_hooks or not any(client.event_hooks.values()))
    )


def validate_private_board_fixture(fixture, grant, repository, *, now, missing):
    """Reparse the exact existing grant; validate only the missing private gate.

    This fixture does not issue or confer production authority.
    """
    from job_scout.publication_grant_policy import load_publication_grant_bytes
    from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant

    if (
        type(fixture) is not TrustedPrivateBoardFixture
        or type(grant) is not PublicationPreparationGrant
        or type(repository) is not SQLiteRepository
        or repository.remote_url
        or Path(repository.path).resolve() != grant.config.database_path.resolve()
        or type(fixture.policy_bytes) is not bytes
        or not _hash(fixture.policy_sha256)
        or fixture.policy_sha256 != grant.reservation_sha256
        or fixture.region not in {"us", "eu"}
        or (grant.expected_region is not None and grant.expected_region != fixture.region)
        or not _hash(fixture.egress_scope_sha256)
        or type(fixture.reserved_requests) is not int
        or fixture.reserved_requests != grant.max_requests
        or type(fixture.evidence) is not tuple
        or not missing
        or any(provider not in _PRIVATE_PROVIDERS for provider, _ in grant.provider_boards)
        # Do not mix this disposable private-only seam with the existing
        # independently authorized static or optional native board paths.
        or missing
        != {(provider, board) for provider, boards in grant.provider_boards for board in boards}
    ):
        raise ValueError("private board fixture authority unavailable")
    try:
        reparsed = load_publication_grant_bytes(
            fixture.policy_bytes,
            fixture.policy_sha256,
            database=grant.config.database_path,
            output=grant.config.reports_dir / "fixture-policy-output",
            client_id=grant.client_id,
            profile_id=grant.profile_id,
            now=now,
        )
    except (ValueError, TypeError, KeyError, OverflowError):
        raise ValueError("private board fixture authority unavailable") from None
    if reparsed != grant:
        raise ValueError("private board fixture authority unavailable")
    supplied = set()
    for evidence in fixture.evidence:
        if (
            type(evidence) is not FixtureEmployerBoardEvidence
            or type(evidence.provider) is not str
            or evidence.provider not in _PRIVATE_PROVIDERS
            or not _board(evidence.provider, evidence.board)
            or not _hash(evidence.ownership_sha256)
            or not _hash(evidence.terms_sha256)
            or type(evidence.reviewed_at) is not datetime
            or type(evidence.valid_until) is not datetime
            or evidence.reviewed_at.utcoffset() is None
            or evidence.valid_until.utcoffset() is None
            or not evidence.reviewed_at <= now < grant.expires_at <= evidence.valid_until
            or evidence.valid_until > evidence.reviewed_at + timedelta(hours=48)
            or evidence.provider == "gem"
            and fixture.region != "us"
            or (evidence.provider, evidence.board) in supplied
        ):
            raise ValueError("private board fixture authority unavailable")
        supplied.add((evidence.provider, evidence.board))
    if supplied != missing:
        raise ValueError("private board fixture authority unavailable")
    return frozenset(supplied)
