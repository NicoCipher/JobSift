from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from json import dumps

import httpx
import pytest

from job_scout.source_discovery import SourceAdmissionProbe
from job_scout.storage.discovery_renewal_budget import (
    RenewalBudgetEvidence,
    RenewalOpportunity,
)
from validation.reviewed_greenhouse_fence_v1.fence import (
    Claim,
    FenceRejected,
    ProcessFence,
    plan_for_escrow,
)
from validation.reviewed_greenhouse_manifest_v1.manifest import validate_reviewed_manifest

NOW = datetime(2026, 12, 14, 16, tzinfo=UTC)
EARLIEST_CAPTURE = NOW - timedelta(hours=48) + timedelta(minutes=1)
ESCROW = "Synthetic-Fence"
KEY = "greenhouse:" + ESCROW


@pytest.fixture
def inputs():
    def pin_sha(raw):
        # The fixture supplies both sides of the review, not genuine approval.
        return sha256(raw).hexdigest()

    owner, board = "https://hiring.example/careers", f"https://job-boards.greenhouse.io/{ESCROW}"
    feed = f"https://boards-api.greenhouse.io/v1/boards/{ESCROW}/jobs"
    html = f'<a href="{board}">Jobs</a>'.encode()
    body = dumps({"jobs": [{"id": 1, "absolute_url": f"{board}/jobs/1"}]}).encode()

    def captured(url, media, raw):
        return {
            "url": url, "content_type": media, "status": 200, "sha256": pin_sha(raw),
            "captured_at": EARLIEST_CAPTURE.isoformat(),
        }

    manifest = dumps({
        "schema": "reviewed-greenhouse-manifest-v1", "reviewed_at": NOW.isoformat(),
        "boards": [{
            "owner_host": "hiring.example", "root_url": board, "witness_id": 1,
            "owner_page": captured(owner, "text/html", html),
            "feed": captured(feed, "application/json", body),
        }],
    }).encode()
    pin = pin_sha(manifest)
    reviewed = validate_reviewed_manifest(
        manifest, approved_manifest_sha256=pin,
        captures={pin_sha(html): html, pin_sha(body): body},
        existing_identities=frozenset(), now=NOW,
    )
    identities = [f"greenhouse:Existing-overdue-{i:02}" for i in range(19)]
    identities.append("greenhouse:Existing-protected")
    baseline = [({"target_identity": key}, "expiry_guard") for key in identities]
    previous = [
        {
            "target_identity": key,
            "latest_health_evidence_sha256": "a" * 64,
            "latest_health_checked_at": (
                NOW - timedelta(hours=48)
                + (timedelta(minutes=15) if key.endswith("protected") else -timedelta(hours=1))
            ).isoformat(),
        }
        for key in identities
    ]
    ordinary = [{
        "target_identity": "greenhouse:Existing-unchecked",
        "first_discovered_at": (NOW - timedelta(hours=2)).isoformat(),
    }]
    # Mock of a separately approved coordinator receipt. Existing runtime has no
    # production authority issuer with this exact tuple.
    grant = Claim("generation-2", "window-1", pin, KEY, reviewed.valid_until, "fixture-permit")
    proof = RenewalBudgetEvidence(
        NOW, RenewalOpportunity(NOW, NOW + timedelta(minutes=5), 20), (),
        ("greenhouse:Existing-overdue-18",),
    )
    unchecked = sorted(
        [*ordinary, {"target_identity": KEY, "first_discovered_at": EARLIEST_CAPTURE.isoformat()}],
        key=lambda row: (row["first_discovered_at"], row["target_identity"]),
    )
    return {
        "reviewed": reviewed, "expected_manifest_pin": pin, "supplied_claim": grant,
        "baseline": baseline, "unchecked": unchecked, "previous": previous, "attestation": proof,
        "now": NOW, "limit": 20,
    }


def route(n=200):
    egress = []

    def caller(fence, permit, *, slug=ESCROW):
        def respond(req):
            fence.before_request(permit, req)
            egress.append(req)
            return httpx.Response(n, json={"jobs": [{"id": 1}]})
        with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client:
            return SourceAdmissionProbe(client, delay_seconds=0).probe({
                "source": "greenhouse", "coordinates": {"board": slug},
            })

    return egress, caller


def process(plan, when=NOW):
    return ProcessFence(plan, plan.claim, lambda: when)


def test_fenced_attempt_keeps_protected_and_other_ordinary_work(inputs):
    baseline = inputs["baseline"]
    before = tuple((row["target_identity"], reason) for row, reason in baseline)
    assert KEY not in {identity for identity, _ in before}
    plan = plan_for_escrow(**inputs)
    assert plan.total == 20 and len(plan.retained_ids) == 19
    retained = set(plan.retained_ids)
    assert "greenhouse:Existing-protected" in retained
    assert {identity for identity, _ in before} - retained == {"greenhouse:Existing-overdue-18"}
    fence = process(plan)
    egress, call = route()
    assert call(fence, plan.claim)["classification"] == "active"
    assert len(egress) == 1
    with pytest.raises(FenceRejected):
        call(fence, plan.claim)
    assert len(egress) == 1
    assert tuple((row["target_identity"], reason) for row, reason in baseline) == before


@pytest.mark.parametrize("field", ["generation", "slot_id", "manifest_sha256", "identity", "permit_id"])
def test_wrong_capability_fields_do_not_dispatch(inputs, field):
    plan = plan_for_escrow(**inputs)
    egress, call = route()
    with pytest.raises(FenceRejected):
        call(process(plan), replace(plan.claim, **{field: "wrong"}))
    assert egress == []


@pytest.mark.parametrize("timing", [
    NOW - timedelta(microseconds=1),
    EARLIEST_CAPTURE + timedelta(hours=48),
    NOW + timedelta(minutes=5),
])
def test_early_expired_and_late_no_request(inputs, timing):
    plan = plan_for_escrow(**inputs)
    egress, call = route()
    with pytest.raises(FenceRejected):
        call(process(plan, timing), plan.claim)
    assert egress == []


def test_absent_capability_wrong_route_and_original_expiry_extension_do_not_dispatch(inputs):
    plan = plan_for_escrow(**inputs)
    egress, call = route()
    fence = process(plan)
    with pytest.raises(FenceRejected):
        call(fence, None)
    with pytest.raises(FenceRejected):
        call(fence, plan.claim, slug=ESCROW.lower())
    with pytest.raises(FenceRejected):
        call(fence, replace(plan.claim, original_expiry=NOW + timedelta(days=1)))
    with pytest.raises(FenceRejected):
        plan_for_escrow(**{
            **inputs, "supplied_claim": replace(plan.claim, original_expiry=NOW + timedelta(days=1)),
        })
    assert egress == []


def test_two_competing_callers_cannot_consume_same_slot(inputs):
    plan = plan_for_escrow(**inputs)
    fence = process(plan)
    egress, call = route()

    def consume():
        try:
            call(fence, plan.claim)
        except FenceRejected:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: consume(), range(2))) == [False, True]
    assert len(egress) == 1


def test_retry_after_throttle_is_refused_before_second_physical_attempt(inputs):
    plan = plan_for_escrow(**inputs)
    egress, call = route(429)
    with pytest.raises(FenceRejected):
        call(process(plan), plan.claim)
    assert len(egress) == 1


def test_unattested_or_noncohort_selector_choice_is_not_a_plan(inputs):
    zero = replace(inputs["attestation"], current=replace(inputs["attestation"].current, unused_checks=0))
    for bad in (None, zero):
        with pytest.raises(FenceRejected):
            plan_for_escrow(**{**inputs, "attestation": bad})
    foreign_first = [{"target_identity": "greenhouse:Elsewhere"}, *inputs["unchecked"]]
    with pytest.raises(FenceRejected):
        plan_for_escrow(**{**inputs, "unchecked": foreign_first})


def test_reconstructed_process_demonstrates_why_live_replay_needs_durable_claim(inputs):
    # Intentional incompatible-live counterexample: the second process has no
    # common state and can repeat the mocked request. Nothing is sent anywhere.
    plan = plan_for_escrow(**inputs)
    egress, call = route()
    assert call(process(plan), plan.claim)["classification"] == "active"
    assert call(process(plan), plan.claim)["classification"] == "active"
    assert len(egress) == 2
