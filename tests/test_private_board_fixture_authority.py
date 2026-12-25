"""Private exact scope reaches existing receipt only in a local mock fixture."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_ashby_publication_proof import repo
from test_headcountlabs_verify import NOW, _hcl_record
from test_teamtailor_board_publication import FEED, OTHER_APPLY, OTHER_URL, feed_item
from test_teamtailor_discovery_preparation import setup
from test_teamtailor_private_review import BOARD, DETAIL, POST, URL, page
from test_teamtailor_publication_proof import ANCHOR, APPLY, FORM
from test_workable_private_review import KEY

from job_scout import teamtailor_private_review
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import persist_admitted_verified_leads
from job_scout.private_board_fixture_authority import (
    FixtureEmployerBoardEvidence,
    TrustedPrivateBoardFixture,
)
from job_scout.publication_grant_policy import load_publication_grant_bytes
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import PUBLICATION_GRANT_SOURCE
from job_scout.teamtailor_discovery_preparation import TeamtailorDiscoveryPreparation

__all__ = ["repo"]


def fixture(repo, monkeypatch, tmp_path, *, provider="teamtailor", board=BOARD, region="us"):
    brief, sheet, destination, old = setup(repo, monkeypatch, tmp_path, eu=region == "eu")
    # Real static production allowlist is empty, not monkeypatched open.
    monkeypatch.setattr(
        teamtailor_private_review, "TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset()
    )
    policy = {
        "version": "publication-preparation-v1",
        "grant_id": str(uuid4()),
        "client_id": old.client_id,
        "profile_id": old.profile_id,
        "destination_id": destination.destination_id,
        "brief_sha256": old.brief_sha256,
        "destination_sha256": old.destination_sha256,
        "provider_boards": [[provider, [board]]],
        "expires_at": old.expires_at.isoformat(),
        "max_requests": 7,
        "board_discovery_enabled": True,
    }
    raw = json.dumps(policy).encode()
    digest = hashlib.sha256(raw).hexdigest()
    grant = load_publication_grant_bytes(
        raw,
        digest,
        database=Path(repo.path),
        output=tmp_path / "report.json",
        client_id=old.client_id,
        profile_id=old.profile_id,
        now=NOW,
    )
    evidence = FixtureEmployerBoardEvidence(
        provider, board, "a" * 64, "b" * 64, NOW, NOW + timedelta(hours=1)
    )
    witness = TrustedPrivateBoardFixture(
        raw, digest, region, "c" * 64, grant.max_requests, (evidence,)
    )
    store = DeferredReviewStore(repo, profile_id=grant.profile_id, key=KEY)
    return brief, sheet, destination, grant, witness, store


def count_claims(repo):
    with repo.connect() as c:
        return c.execute(
            "SELECT COUNT(*) FROM source_discovery_cursors WHERE discovery_source=?",
            (PUBLICATION_GRANT_SOURCE,),
        ).fetchone()[0]


def prepare(repo, grant, store, witness, clock):
    return TeamtailorDiscoveryPreparation(
        repo,
        grant,
        store,
        database=Path(repo.path),
        clock=lambda: clock[0],
        private_board_fixture=witness,
    )


def indexed(brief):
    item = _hcl_record("synthetic-indexed", URL, "teamtailor", country="US", source_posting_id=POST)
    item["postings"][0]["application_url"]["value"] = APPLY
    return extract_headcountlabs_lead(item, region="us", allowed_countries={"US"}, brief=brief)


def routed(preparation, repo, store, brief, client):
    return persist_admitted_verified_leads(
        [indexed(brief)],
        repository=repo,
        brief=brief,
        now=NOW,
        client=client,
        approved_companies={},
        deferred_review_store=store,
        ashby_remaining_requests=7,
        teamtailor_preparation=preparation,
        track_retry_leads=True,
    )


def test_private_fixture_index_and_board_share_bound_receipt_with_empty_static_scope(
    repo, monkeypatch, tmp_path
):
    brief, sheet, dest, grant, witness, store = fixture(repo, monkeypatch, tmp_path)
    clock = [NOW]
    with pytest.raises(ValueError, match="lack existing scoped Review authorization"):
        prepare(repo, grant, store, None, clock)
    assert count_claims(repo) == 0
    preparation = prepare(repo, grant, store, witness, clock)
    assert count_claims(repo) == 1
    calls = []

    def handler(req):
        calls.append(str(req.url))
        assert (
            req.method == "GET"
            and "authorization" not in req.headers
            and "cookie" not in req.headers
        )
        if str(req.url) == URL:
            return page(DETAIL, extra=ANCHOR)
        if str(req.url) == FEED:
            return httpx.Response(
                200, text="<rss><channel>" + feed_item(OTHER_URL) + "</channel></rss>"
            )
        if str(req.url) == OTHER_URL:
            return page(
                {
                    **DETAIL,
                    "identifier": {**DETAIL["identifier"], "value": "123457"},
                    "description": "<p>Develop database services. All team sessions are virtual.</p>",
                },
                extra=f'<a href="{OTHER_APPLY}">Apply</a>',
            )
        if str(req.url) in {APPLY, OTHER_APPLY}:
            return httpx.Response(200, text=FORM, headers={"Content-Type": "text/html"})
        pytest.fail("unexpected fixture GET")

    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        result = routed(preparation, repo, store, brief, client)
        assert result["teamtailor_publication_verified"] == 1
        assert result["employer_requests_sent"] == 2
        assert preparation.collect_board(
            brief, client=client, remaining_requests=5, excluded={("teamtailor", BOARD, POST)}
        ) == (3, 1)
        _, count = preparation.prepare_page(brief)
    assert count == 2 and len(calls) == 5
    assert sheet.append_calls == 0
    assert not teamtailor_private_review.TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS
    batch = DailyBatchStore(repo).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == 2
    assert len(batch.request.employer_publication_proofs) == 2
    assert all(proof.source == "teamtailor" for proof in batch.request.employer_publication_proofs)
    with pytest.raises(ValueError, match="private board fixture authority unavailable"):
        prepare(repo, grant, store, witness, clock)
    assert count_claims(repo) == 1


@pytest.mark.parametrize(
    "case",
    [
        "extra_board",
        "different_provider",
        "wrong_pin",
        "different_policy",
        "wrong_region",
        "zero_ownership",
        "zero_terms",
        "zero_egress",
        "expired",
        "wrong_budget",
        "different_destination",
        "different_client",
        "not_typed",
    ],
)
def test_private_fixture_authority_rejects_wrong_or_unproved_scope_before_claim(
    repo, monkeypatch, tmp_path, case
):
    _, _, _, grant, witness, store = fixture(repo, monkeypatch, tmp_path)
    entry = witness.evidence[0]
    if case == "extra_board":
        witness = replace(witness, evidence=(entry, replace(entry, board="other-fixture")))
    elif case == "different_provider":
        witness = replace(witness, evidence=(replace(entry, provider="pinpoint"),))
    elif case == "wrong_pin":
        witness = replace(witness, policy_sha256="d" * 64)
    elif case == "different_policy":
        witness = replace(witness, policy_bytes=witness.policy_bytes + b" ")
    elif case == "wrong_region":
        witness = replace(witness, region="eu")
    elif case == "zero_ownership":
        witness = replace(witness, evidence=(replace(entry, ownership_sha256="0" * 64),))
    elif case == "zero_terms":
        witness = replace(witness, evidence=(replace(entry, terms_sha256="0" * 64),))
    elif case == "zero_egress":
        witness = replace(witness, egress_scope_sha256="0" * 64)
    elif case == "expired":
        witness = replace(witness, evidence=(replace(entry, valid_until=NOW),))
    elif case == "wrong_budget":
        witness = replace(witness, reserved_requests=6)
    elif case == "different_destination":
        grant = replace(grant, destination_sha256="d" * 64)
    elif case == "different_client":
        grant = replace(grant, client_id="different-fixture")
    else:
        witness = True
    with pytest.raises(ValueError):
        prepare(repo, grant, store, witness, [NOW])
    assert count_claims(repo) == 0


def test_private_fixture_never_uses_real_transport_or_expired_scope(repo, monkeypatch, tmp_path):
    brief, _, _, grant, witness, store = fixture(repo, monkeypatch, tmp_path)
    clock = [NOW]
    preparation = prepare(repo, grant, store, witness, clock)
    with httpx.Client(transport=httpx.HTTPTransport(trust_env=False), trust_env=False) as client:
        assert routed(preparation, repo, store, brief, client)["employer_requests_sent"] == 0
        assert preparation.collect_board(
            brief, client=client, remaining_requests=7, excluded=set()
        ) == (0, 0)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected fixture GET")),
        trust_env=False,
        headers={"X-Api-Key": "synthetic"},
    ) as client:
        assert routed(preparation, repo, store, brief, client)["employer_requests_sent"] == 0
    clock[0] = grant.expires_at
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("expired witness")), trust_env=False
    ) as client:
        assert routed(preparation, repo, store, brief, client)["employer_requests_sent"] == 0
        assert preparation.collect_board(
            brief, client=client, remaining_requests=7, excluded=set()
        ) == (0, 0)


def test_workable_private_fixture_cannot_override_native_allowlist(repo, monkeypatch, tmp_path):
    _, _, _, grant, witness, store = fixture(
        repo, monkeypatch, tmp_path, provider="workable", board="not-native-fixture"
    )
    with pytest.raises(ValueError):
        prepare(repo, grant, store, witness, [NOW])
    assert count_claims(repo) == 0


def test_gem_private_fixture_does_not_authorize_europe(repo, monkeypatch, tmp_path):
    _, _, _, grant, witness, store = fixture(
        repo, monkeypatch, tmp_path, provider="gem", board="fixture", region="eu"
    )
    with pytest.raises(ValueError):
        prepare(repo, grant, store, witness, [NOW])
    assert count_claims(repo) == 0


def test_private_fixture_contradiction_holds_index_and_board_exact_coordinate(
    repo, monkeypatch, tmp_path
):
    brief, _, _, grant, witness, store = fixture(repo, monkeypatch, tmp_path)
    preparation = prepare(repo, grant, store, witness, [NOW])
    positive = indexed(brief)
    negative = replace(
        positive,
        job_id="synthetic-negative",
        rejection_reason="closed_application",
        source_posting_evidence={
            **positive.source_posting_evidence,
            "latest_application_check": {"result": "closed"},
        },
    )
    calls = []

    def handler(req):
        calls.append(str(req.url))
        assert str(req.url) == FEED
        return httpx.Response(200, text="<rss><channel>" + feed_item(URL) + "</channel></rss>")

    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        result = persist_admitted_verified_leads(
            [positive, negative],
            repository=repo,
            brief=brief,
            now=NOW,
            client=client,
            approved_companies={},
            deferred_review_store=store,
            ashby_remaining_requests=7,
            teamtailor_preparation=preparation,
            track_retry_leads=True,
        )
        assert result["employer_requests_sent"] == 0
        assert preparation.collect_board(
            brief, client=client, remaining_requests=7, excluded=set()
        ) == (1, 0)
        assert preparation.prepare_page(brief) == (set(), 0)
    assert calls == [FEED]


def test_fixture_never_repurposes_existing_static_board_scope(repo, monkeypatch, tmp_path):
    _, _, _, grant, witness, store = fixture(repo, monkeypatch, tmp_path)
    monkeypatch.setattr(
        teamtailor_private_review, "TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({BOARD})
    )
    with pytest.raises(ValueError, match="private board fixture authority unavailable"):
        prepare(repo, grant, store, witness, [NOW])
    assert count_claims(repo) == 0


def test_profile_pause_holds_exact_fixture_before_any_get(repo, monkeypatch, tmp_path):
    from job_scout.delivery_profiles import ClientDeliveryProfileStore

    brief, _, dest, grant, witness, store = fixture(repo, monkeypatch, tmp_path)
    preparation = prepare(repo, grant, store, witness, [NOW])
    profiles = ClientDeliveryProfileStore(repo)
    profile = profiles.get(grant.client_id, dest.destination_id)
    profiles.upsert(
        client_id=grant.client_id,
        destination_id=dest.destination_id,
        sourcing_plan_id=profile.sourcing_plan_id,
        daily_quota=profile.daily_quota,
        status="paused",
        delivery_mode=profile.delivery_mode,
        timezone=profile.timezone,
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("paused fixture")), trust_env=False
    ) as client:
        assert routed(preparation, repo, store, brief, client)["employer_requests_sent"] == 0
        assert preparation.collect_board(
            brief, client=client, remaining_requests=7, excluded=set()
        ) == (0, 0)
