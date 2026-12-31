"""Exact synthetic Recruitee scope under the existing employer review policy."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from job_scout.headcount_recurring_registry import RecurringRegistrySnapshot
from job_scout.index_recurring_run_scope import VerifiedRecurringRun
from job_scout.managed_employer_access import (
    CurrentEmployerAccess,
    EmployerReview,
    reviewed_coordinates,
)
from job_scout.publication_grant_policy import load_publication_grant_bytes
from job_scout.storage.shared_index_journal import IndexJournalHeld


def test_current_recruitee_board_review_requires_exact_scope(tmp_path):
    now = datetime(2026, 12, 30, 12, 10, tzinfo=UTC)
    expiry = now + timedelta(minutes=5)
    hour = now.replace(minute=0)
    run = VerifiedRecurringRun(123, "d" * 40, hour, "primary", now)
    registry = RecurringRegistrySnapshot((), "a" * 64, None, "b" * 64, "mixed", False, now)
    policy = json.dumps({
        "version": "publication-preparation-v1",
        "grant_id": "12345678-1234-4234-8234-123456789abc",
        "client_id": "fictional-client",
        "profile_id": "fictional-profile",
        "destination_id": "fictional-destination",
        "brief_sha256": "c" * 64,
        "destination_sha256": "d" * 64,
        "provider_boards": [["recruitee", ["fictional-employer"]]],
        "expires_at": expiry.isoformat(),
        "max_requests": 5,
        "board_discovery_enabled": True,
    }).encode()
    grant = load_publication_grant_bytes(
        policy, hashlib.sha256(policy).hexdigest(),
        database=tmp_path / "unused", output=tmp_path / "unused",
        client_id="fictional-client", profile_id="fictional-profile", now=now,
    )
    review = EmployerReview("recruitee", "fictional-employer", "e" * 64, "f" * 64, now, expiry)
    access = CurrentEmployerAccess(run, "us", "b" * 64, policy, "c" * 64, (review,))
    assert reviewed_coordinates(access, run=run, grant=grant, registry=registry, now=now) == {
        ("recruitee", "fictional-employer"),
    }
    for invalid in (
        replace(access, reviews=()),
        replace(access, reviews=(replace(review, board="unapproved-employer"),)),
        replace(access, reviews=(replace(review, board="fictional-employer.example"),)),
        replace(access, reviews=(replace(review, terms_sha256=""),)),
        replace(access, reviews=(replace(review, valid_until=now),)),
        replace(access, publication_policy=policy + b" "),
        replace(access, region="eu"),
    ):
        with pytest.raises((IndexJournalHeld, ValueError)):
            reviewed_coordinates(invalid, run=run, grant=grant, registry=registry, now=now)


@pytest.mark.parametrize("mixed", [False, True])
def test_preparation_consumes_exact_full_review_scope_without_expanding_private_fallback(tmp_path, monkeypatch, mixed):
    from types import SimpleNamespace

    from test_headcountlabs_verify import US_BRIEF

    from job_scout import teamtailor_private_review
    from job_scout.managed_employer_access import _BoundEmployerAccess
    from job_scout.teamtailor_discovery_preparation import TeamtailorDiscoveryPreparation

    now = datetime(2026, 12, 30, 12, 10, tzinfo=UTC)
    expiry = now + timedelta(minutes=5)
    run = VerifiedRecurringRun(123, "d" * 40, now.replace(minute=0), "primary", now)
    registry = RecurringRegistrySnapshot((), "a" * 64, None, "b" * 64, "mixed", False, now)
    scopes = [["recruitee", ["fictional-employer"]]]
    expected_private = set()
    if mixed:
        scopes.append(["teamtailor", ["fictional-public", "fictional-private"]])
        expected_private.add(("teamtailor", "fictional-private"))
    monkeypatch.setattr(teamtailor_private_review, "TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"fictional-public"}))
    raw = json.dumps({
        "version": "publication-preparation-v1",
        "grant_id": "12345678-1234-4234-8234-123456789abc",
        "client_id": "fictional-client",
        "profile_id": "fictional-profile",
        "destination_id": "fictional-destination",
        "brief_sha256": "c" * 64,
        "destination_sha256": "d" * 64,
        "provider_boards": scopes,
        "expires_at": expiry.isoformat(),
        "max_requests": 5,
        "board_discovery_enabled": True,
    }).encode()
    database = tmp_path / "unused"
    grant = load_publication_grant_bytes(raw, hashlib.sha256(raw).hexdigest(),
        database=database, output=tmp_path / "unused",
        client_id="fictional-client", profile_id="fictional-profile", now=now)
    reviews = tuple(EmployerReview(provider, board, "e"*64, "f"*64, now, expiry)
                    for provider, boards in scopes for board in boards)
    current = CurrentEmployerAccess(run, "us", "b"*64, raw, "c"*64, reviews)
    coordinates = reviewed_coordinates(current, run=run, grant=grant, registry=registry, now=now)
    repository = object()
    private_store = SimpleNamespace(repository=repository, profile_id=grant.profile_id)
    monkeypatch.setattr(TeamtailorDiscoveryPreparation, "_registration",
                        lambda self, repo: SimpleNamespace(brief=US_BRIEF))
    # Unit-consumer fixture only: the real authority's reviewed_coordinates
    # above performs exact scope validation, native claim tests remain intact.
    bound = object.__new__(_BoundEmployerAccess)
    bound.repository, bound.grant, bound.claimed, bound.automatic = repository, grant, False, False
    bound.coordinates = coordinates
    prep = TeamtailorDiscoveryPreparation(repository, grant, private_store, database=database,
                                            clock=lambda: now, employer_access=bound)
    assert prep.providers["recruitee"] == frozenset({"fictional-employer"})
    assert prep._private_coordinates == frozenset(expected_private)
    for incorrect in (coordinates - {("recruitee", "fictional-employer")},
                      coordinates | {("recruitee", "unapproved-employer")}):
        bound.coordinates = incorrect
        with pytest.raises(ValueError, match="private employer scope held"):
            TeamtailorDiscoveryPreparation(repository, grant, private_store, database=database,
                                           clock=lambda: now, employer_access=bound)
