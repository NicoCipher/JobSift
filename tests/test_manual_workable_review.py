"""Exercise the manual entry with synthetic evidence and no persistence or network."""

import hmac
import io
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest

from job_scout import workable_canary_runner as runner
from job_scout.shard_fanin import FanInMetrics
from validation.optional_workable_dispatch_v1.dispatch import ReservedRoute
from validation.optional_workable_dispatch_v1.manual_review import (
    CommittedManualCore,
    ManualRun,
    VerifiedPlanArtifact,
    attested_manual_scope,
    collect_attested_manual_review,
)
from validation.optional_workable_dispatch_v1.review_envelope import ReviewLimits

NOW = datetime(2026, 12, 16, 4, tzinfo=UTC)
EVENT = ManualRun(1356268330, 372329489, 9999899, 321, 321, 1, "workflow_dispatch",
                  "refs/heads/main", "b" * 40)


def evidence(**changes):
    metrics = dict.fromkeys(FanInMetrics.model_fields, 0)
    metrics.update(targets_attempted=4, targets_succeeded=4)
    report = {
        "run_id": "persisted-core",
        "inventory_plan_id": "test-manual-plan",
        "registry_id": "approved-test-registry",
        "registry_sha256": "a" * 64,
        "shard_manifest_sha256": "b" * 64,
        "artifact_set_sha256": "c" * 64,
        "collection_started_at": (NOW - timedelta(minutes=2)).isoformat(),
        "collection_completed_at": (NOW - timedelta(minutes=1)).isoformat(),
        "persisted_at": (NOW - timedelta(seconds=30)).isoformat(),
        "status": "success",
        "replayed": False,
        "hpe_deferred": False,
        "metrics": metrics,
        **changes,
    }
    raw = json.dumps({"fan_in": report}).encode()
    pin = CommittedManualCore(220, "persisted-core", "test-manual-plan", "a" * 64, "b" * 64,
                             "c" * 64, sha256(raw).hexdigest())
    return raw, pin


def prepare(**changes):
    raw, pin = evidence()
    schedule = b'{"should_run":true,"cohort":220,"trigger":"workflow_dispatch"}'
    values = {
        "observed": EVENT, "expected": EVENT, "cohort": 220, "committed": pin,
        "report_bytes": raw, "schedule_bytes": schedule,
        "plan": VerifiedPlanArtifact(EVENT, 14, "f" * 64, sha256(schedule).hexdigest()),
    }
    return {**values, **changes}


@pytest.mark.parametrize("changes", [
    {"ref": "refs/heads/review"},
    {"attempt": 2},
    {"triggering_actor_id": 322},
    {"repository_id": 1},
    {"workflow_id": 1},
    {"event": "schedule"},
    {"commit": None},
])
def test_review_requires_original_main_first_attempt_even_if_expected_matches(changes):
    args = prepare()
    event = replace(EVENT, **changes)
    assert attested_manual_scope(**{**args, "observed": event, "expected": event}, now=NOW) is None


@pytest.mark.parametrize("changes", [
    {"status": "partial"},
    {"replayed": True},
    {"hpe_deferred": True},
    {"artifact_set_sha256": "d" * 64},
    {"run_id": "other-core"},
    {"local_authorization_holds": 1},
    {"persisted_at": (NOW - timedelta(hours=1)).isoformat()},
    {"persisted_at": (NOW + timedelta(seconds=1)).isoformat()},
])
def test_identical_proof_digest_alone_is_not_enough(changes):
    raw, pin = evidence(**changes)
    args = prepare()
    args.update(committed=pin, report_bytes=raw)
    assert attested_manual_scope(**args, now=NOW) is None


@pytest.mark.parametrize("schedule", [
    b'{"should_run":true,"cohort":220,"source":"scheduled"}',
    b'{"should_run":true,"cohort":220,"trigger":"schedule"}',
    b'{"should_run":true,"cohort":219,"trigger":"workflow_dispatch"}',
    b'{"should_run":true,"cohort":220.0,"trigger":"workflow_dispatch"}',
    b'{"should_run":1,"cohort":220,"trigger":"workflow_dispatch"}',
    b'{"should_run":true,"cohort":220,"trigger":"workflow_dispatch","trigger":"workflow_dispatch"}',
    b"[]" + b" " * 1024,
])
def test_manual_event_still_requires_original_manual_plan(schedule):
    args = prepare()
    plan = replace(args["plan"], schedule_sha256=sha256(schedule).hexdigest())
    assert attested_manual_scope(**{**args, "plan": plan, "schedule_bytes": schedule}, now=NOW) is None


def test_plan_artifact_must_belong_to_same_run_and_be_bound_in_reference():
    args = prepare()
    other = replace(args["plan"], run=replace(EVENT, workflow_run_id=9999898))
    assert attested_manual_scope(**{**args, "plan": other}, now=NOW) is None
    assert attested_manual_scope(**{**args, "schedule_bytes": args["schedule_bytes"] + b" "}, now=NOW) is None
    first = attested_manual_scope(**args, now=NOW)
    second = attested_manual_scope(**{**args, "plan": replace(args["plan"], artifact_id=15)}, now=NOW)
    assert first and second and first != second


def test_report_bytes_and_exact_github_event_are_bound():
    args = prepare()
    original = attested_manual_scope(**args, now=NOW)
    assert original is not None
    assert attested_manual_scope(**{**args, "cohort": 221}, now=NOW) is None
    args["report_bytes"] += b" "
    assert attested_manual_scope(**args, now=NOW) is None
    replacement = replace(EVENT, workflow_run_id=9999998)
    args = prepare()
    args.update(observed=replacement, expected=replacement, plan=replace(args["plan"], run=replacement))
    new_scope = attested_manual_scope(**args, now=NOW)
    assert new_scope and new_scope != original


def test_manual_starts_only_one_review_and_cannot_persist(monkeypatch):
    args = prepare()
    scope = attested_manual_scope(**args, now=NOW)
    assert scope is not None
    claim = runner.CommittedWorkableClaim(220, "methods", UUID(int=1), NOW, "d" * 40)
    lease = ReservedRoute(scope, "methods", "d" * 40, NOW - timedelta(seconds=1),
                          NOW + timedelta(seconds=30), purpose="review_only")
    calls = []

    def forbidden(*a, **k):
        pytest.fail("review tried to retain or confirm inventory")

    for name in ("persist_workable_canary", "create_repository", "collect_shard"):
        monkeypatch.setattr(runner, name, forbidden)

    class Claim:
        def claim_once(self):
            calls.append("claim")
            return claim

        confirm = forbidden

    class Reply:
        status = 200
        headers = ()

        def __init__(self):
            self.body = io.BytesIO(b'{"jobs":[]}')

        def read(self, limit):
            return self.body.read(limit)

    @contextmanager
    def fake_response(request):
        calls.append(request.url.path)
        yield Reply()

    def sign(blob):
        return hmac.digest(b"synthetic-only", blob, "sha256")

    parameters = {
        "approved_board": "methods",
        "limits": ReviewLimits(4096, 2048, 4096),
        "route": lease,
        "signature": sign(lease.signed_bytes()),
        "authenticate": lambda blob, proof: hmac.compare_digest(sign(blob), proof),
        "open_claimant": lambda route: Claim(),
        "open_response": fake_response,
        "now": lambda: NOW,
    }
    held = collect_attested_manual_review(
        **{**args, "observed": replace(EVENT, workflow_run_id=9999998)}, **parameters,
    )
    assert held == {"status": "held_scope"} and not calls
    result = collect_attested_manual_review(**args, **parameters)
    assert result == {"status": "reviewed", "board": "methods",
                      "raw_postings": 0, "known_publication": 0}
    assert calls == ["claim", "/api/v1/widget/accounts/methods"]
