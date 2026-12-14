"""Direct tests for the dormant exact Workable entrypoint."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from test_workable import ROW

from job_scout import workable_canary_runner as canary
from job_scout.collectors.workable import WorkableCollector
from job_scout.storage.inventory_runs import InventoryRunStore
from job_scout.storage.sqlite import SQLiteRepository

NOW = datetime(2026, 12, 14, 19, tzinfo=UTC)
CLAIM = canary.CommittedWorkableClaim(
    5, "methods", UUID("6e27e8ae-383b-4657-9e01-07bc80b74390"), NOW, "a" * 40,
)


def forbidden():
    pytest.fail("must not open collector or repository without a valid committed claim")


class InjectedClaimant:
    def __init__(self, claim):
        self.claim = claim

    def claim_once(self):
        if isinstance(self.claim, Exception):
            raise self.claim
        return self.claim

    def confirm(self, _claim, _run_id):
        pytest.fail("must not confirm without new committed fan-in")


@pytest.mark.parametrize("changes", [
    {"logical_cohort": True},
    {"board": "unknown-board"},
    {"token": "not-a-uuid"},
    {"reserved_at": NOW.replace(tzinfo=None)},
    {"board_policy_blob_sha": "b" * 41},
])
def test_malformed_scope_cannot_become_a_committed_claim(changes):
    with pytest.raises(ValueError, match="Invalid committed Workable claim"):
        replace(CLAIM, **changes)


def test_no_claim_never_selects_the_standalone_rotation():
    assert canary.collect_reserved_workable_canary(
        claimant=InjectedClaimant(None), collector_factory=forbidden, open_repository=forbidden,
    ) == {"status": "skipped_no_committed_claim", "completed": False}


@pytest.mark.parametrize(
    ("claim", "clock", "kind", "message"),
    [
        ({}, lambda: NOW, TypeError, "exact committed Workable claim"),
        (OSError("uncertain claim"), lambda: NOW, OSError, "uncertain claim"),
        (CLAIM, lambda: NOW - timedelta(microseconds=1), ValueError, "cannot start before"),
    ],
)
def test_ambiguous_wrong_or_future_claim_does_not_open_provider(claim, clock, kind, message):
    with pytest.raises(kind, match=message):
        canary.collect_reserved_workable_canary(
            claimant=InjectedClaimant(claim), collector_factory=forbidden,
            open_repository=forbidden, clock=clock,
        )


def test_replayed_fan_in_never_confirms_a_new_optional_observation(tmp_path, monkeypatch):
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    repo = SQLiteRepository(tmp_path / "reserved-workable.db")
    native = canary.persist_workable_canary

    def replayed(**kwargs):
        committed = native(**kwargs)
        assert committed.status == "success"
        return committed.model_copy(update={"replayed": True})

    monkeypatch.setattr(canary, "persist_workable_canary", replayed)
    paths = []

    def respond(req):
        paths.append(req.url.path)
        return httpx.Response(200, json={"jobs": [{**ROW, "created_at": None}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        result = canary.collect_reserved_workable_canary(
            claimant=InjectedClaimant(CLAIM),
            collector_factory=lambda: WorkableCollector(http, detail_budget=8, clock=lambda: NOW),
            open_repository=lambda: repo, clock=lambda: NOW,
        )
    assert paths == ["/api/v1/widget/accounts/methods"]
    assert result["persisted"] is True and result["completed"] is False
    assert result["known_publication"] == 0
    stored = InventoryRunStore(repo).get(result["inventory_run_id"])
    assert stored.plan_id == CLAIM.plan_id
