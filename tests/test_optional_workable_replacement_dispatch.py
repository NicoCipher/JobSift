"""Exact Workable cutover dispatch tests with no active workflow caller."""

import hmac
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
import test_optional_workable_claim_rehearsal as fixtures
from test_workable import ROW

from job_scout.collectors.workable import WorkableCollector
from job_scout.workable_canary_runner import CommittedWorkableClaim, collect_workable_canary
from validation.optional_workable_dispatch_v1.dispatch import (
    CoreScope,
    ReservedRoute,
    dispatch_once,
)

ledger = fixtures.ledger
authorized = fixtures.authorized
isolated_repo = fixtures.isolated_repo
TEST_ONLY_SIGNER = b"disposable-workable-route-test"


def sign(value):
    return hmac.digest(TEST_ONLY_SIGNER, value, "sha256")


def authentic(value, signature):
    return hmac.compare_digest(sign(value), signature)


def forbidden(*_args):
    pytest.fail("selected route must not use this dependency")


def test_default_standalone_keeps_real_legacy_bytes_and_rotation():
    paths = []

    def serve(request):
        paths.append(request.url.path)
        return httpx.Response(429)

    def real_standalone():
        with httpx.Client(transport=httpx.MockTransport(serve)) as http:
            return collect_workable_canary(
                logical_cohort=5, board_policy_blob_sha="a" * 40,
                collector=WorkableCollector(http, detail_budget=8), open_repository=forbidden,
            )

    expected = json.dumps(real_standalone(), sort_keys=True).encode()
    actual = json.dumps(dispatch_once(
        standalone=real_standalone, authenticate=forbidden, open_claimant=forbidden,
    ), sort_keys=True).encode()
    assert actual == expected
    assert paths == ["/api/v1/widget/accounts/lawnstarter"] * 2


@pytest.mark.parametrize(
    "case", ["unknown", "mixed", "missing", "bad_signature", "expired", "wrong_core", "auth_error"],
)
def test_reserved_does_not_fall_back_for_missing_invalid_or_unreadable_authority(case):
    now = datetime(2026, 12, 14, 19, tzinfo=UTC)
    scope = CoreScope(5, "fixture-core", "a" * 64)
    route = ReservedRoute(
        scope, "methods", "b" * 40, now - timedelta(minutes=1),
        now if case == "expired" else now + timedelta(minutes=1),
    )
    opts = {
        "standalone": forbidden, "mode": "reserved",
        "expected": CoreScope(5, "other-core", "a" * 64) if case == "wrong_core" else scope,
        "route": None if case == "missing" else route,
        "signature": b"wrong" if case == "bad_signature" else sign(route.signed_bytes()),
        "authenticate": authentic, "open_claimant": forbidden, "collector_factory": forbidden,
        "open_repository": forbidden, "now": lambda: now,
    }
    if case in {"unknown", "mixed"}:
        opts["mode"] = "standalone" if case == "mixed" else "not-a-mode"
    if case == "auth_error":
        def unavailable(*_args):
            raise OSError("fixture authority lost")

        opts["authenticate"] = unavailable
        with pytest.raises(OSError, match="fixture authority lost"):
            dispatch_once(**opts)
    else:
        assert dispatch_once(**opts)["status"] == "reserved_route_held"


@pytest.mark.skipif(
    fixtures.local_pg.POSTGRES_URL != fixtures.local_pg.CI_SERVICE,
    reason="disposable loopback PostgreSQL only",
)
@pytest.mark.parametrize(
    "case", ["exact", "wrong_board", "old_claim", "read_error", "adapter_error", "expires_during_claim"],
)
def test_attested_route_is_exclusive_with_real_durable_claim(ledger, authorized, case):
    clock = datetime.now(UTC)
    scope = CoreScope(*authorized)
    route = ReservedRoute(
        scope, "flosum" if case == "wrong_board" else "methods", "a" * 40,
        clock - timedelta(seconds=1), clock + timedelta(minutes=1),
    )
    paths = []

    def now():
        return clock

    class DurableClaimant:
        def claim_once(self):
            nonlocal clock
            claim = ledger.claim(authorized)
            if case == "read_error" and claim is not None:
                raise OSError("fixture claim reply lost after commit")
            if case == "expires_during_claim":
                clock = route.expires_at
            if claim is None:
                return None
            return CommittedWorkableClaim(
                scope.cohort, claim.board, claim.token,
                route.not_before - timedelta(microseconds=1) if case == "old_claim" else claim.reserved_at,
                "a" * 40,
            )

        def confirm(self, claim, run_id):
            return ledger.complete(claim.token, run_id)

    def adapter(_route):
        if case == "adapter_error":
            raise OSError("fixture adapter unavailable")
        return DurableClaimant()

    def respond(req):
        paths.append(req.url.path)
        return httpx.Response(200, json={"jobs": []})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        opts = {
            "standalone": forbidden, "mode": "reserved", "expected": scope, "route": route,
            "signature": sign(route.signed_bytes()), "authenticate": authentic, "open_claimant": adapter,
            "collector_factory": lambda: WorkableCollector(http, detail_budget=8),
            "open_repository": lambda: ledger.repo,
            "now": now if case == "expires_during_claim" else lambda: datetime.now(UTC),
        }
        if case in {"adapter_error", "read_error"}:
            with pytest.raises(OSError, match="fixture"):
                dispatch_once(**opts)
        elif case in {"wrong_board", "old_claim"}:
            with pytest.raises(ValueError, match="attested Workable route"):
                dispatch_once(**opts)
        elif case == "expires_during_claim":
            assert dispatch_once(**opts)["status"] == "skipped_no_committed_claim"
        else:
            assert dispatch_once(**opts)["completed"] is True
        if case == "expires_during_claim":
            assert dispatch_once(**opts)["status"] == "reserved_route_held"
        elif case != "adapter_error":
            assert dispatch_once(**opts)["status"] == "skipped_no_committed_claim"
    assert paths == (["/api/v1/widget/accounts/methods"] if case == "exact" else [])


@pytest.mark.parametrize(
    ("boundary", "expected_paths"),
    [
        ("factory", []),
        ("between_requests", ["/api/v1/widget/accounts/methods"]),
        ("after_response", ["/api/v1/widget/accounts/methods"]),
    ],
)
def test_expired_route_never_starts_new_egress_or_persistence(boundary, expected_paths):
    clock = datetime(2026, 12, 14, 19, tzinfo=UTC)
    scope = CoreScope(5, "fixture-core", "a" * 64)
    route = ReservedRoute(
        scope, "methods", "b" * 40, clock - timedelta(seconds=1), clock + timedelta(minutes=1),
    )
    claim = CommittedWorkableClaim(
        scope.cohort, route.board, UUID(int=1), clock, route.policy_blob_sha,
    )
    paths = []

    class Claimant:
        def claim_once(self):
            return claim
        confirm = forbidden

    def serve(req):
        nonlocal clock
        paths.append(req.url.path)
        clock = route.expires_at
        rows = [ROW] if boundary == "between_requests" else []
        return httpx.Response(200, json={"jobs": rows})

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        def factory():
            nonlocal clock
            if boundary == "factory":
                clock = route.expires_at
            return WorkableCollector(
                http, detail_budget=8, clock=lambda: route.not_before,
            )

        result = dispatch_once(
            standalone=forbidden, mode="reserved", expected=scope, route=route,
            signature=sign(route.signed_bytes()), authenticate=authentic,
            open_claimant=lambda _route: Claimant(), collector_factory=factory,
            open_repository=forbidden, now=lambda: clock,
        )
    assert result == {"status": "reserved_route_held", "completed": False}
    assert paths == expected_paths
