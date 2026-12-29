"""Automatic-mode delivery remains distinct from the existing Review scope."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from job_scout.managed_receipt_release import (
    ManagedAutomaticReleaseApproval,
    ManagedReleaseApproval,
    ManagedReleaseHeld,
    _approval_delivery_mode,
    _matches_prepared_delivery_mode,
)


@pytest.fixture
def approval_fields():
    return {"client_id": "fixture-client", "profile_id": "fixture-profile",
            "destination_id": "fixture-dest", "destination_sha256": "a" * 64,
            "spreadsheet_id": "fixture-sheet", "sheet_id": 1, "batch_id": "fixture-batch",
            "generation_id": "fixture-generation", "evaluation_id": "fixture-eval",
            "expires_at": datetime.now(UTC) + timedelta(minutes=1), "action": "append_one"}


def test_exact_automatic_scope_does_not_reinterpret_review(approval_fields):
    review = ManagedReleaseApproval(**approval_fields)
    automatic = ManagedAutomaticReleaseApproval(**approval_fields)
    assert _approval_delivery_mode(review) == "review"
    assert _approval_delivery_mode(automatic) == "auto"
    with pytest.raises(ManagedReleaseHeld):
        _approval_delivery_mode(replace(automatic, delivery_mode="review"))
    with pytest.raises(ManagedReleaseHeld):
        _approval_delivery_mode(SimpleNamespace(**approval_fields, delivery_mode="auto"))


@pytest.mark.parametrize("marker,include_review,mode,expected", [
    (None, True, "review", True),
    (None, False, "review", True),
    ("auto", False, "review", False),
    (None, False, "auto", False),
    ("auto", True, "auto", False),
    ("auto", False, "auto", True),
    ("review", False, "auto", False),
])
def test_prepared_mode_and_verified_only_auto_are_exact(marker, include_review, mode, expected):
    request = SimpleNamespace(managed_proof_delivery_mode=marker, include_needs_review=include_review)
    assert _matches_prepared_delivery_mode(request, mode) is expected


def test_prepared_receipt_cannot_be_released_under_other_mode(approval_fields):
    from job_scout.managed_recurring_verification import ManagedPreparation

    review = ManagedReleaseApproval(**approval_fields)
    automatic = ManagedAutomaticReleaseApproval(**approval_fields)
    args = (1, 1, 1, review.batch_id, review.generation_id, review.evaluation_id)
    for receipt, wrong in ((ManagedPreparation(*args), automatic),
                           (ManagedPreparation(*args, delivery_mode="auto"), review)):
        with pytest.raises(ManagedReleaseHeld):
            receipt.release(repository=None, approval=wrong, authorize=lambda *_: False)


def test_static_receipt_never_reinterpreted_as_ordinary_or_managed_mode(approval_fields):
    from job_scout.managed_receipt_release import StaticAutomaticReleaseApproval

    approval = StaticAutomaticReleaseApproval(
        **approval_fields, profile_control_sha256="e" * 64, plan_id="sample-plan",
        brief_revision_id="sample-file", brief_sha256="f" * 64, issued_at=datetime.now(UTC),
    )
    assert _approval_delivery_mode(approval) == "static-auto"
    static = SimpleNamespace(static_auto_prepared="static-auto-v1",
                             managed_proof_delivery_mode=None, include_needs_review=False)
    assert _matches_prepared_delivery_mode(static, "static-auto")
    assert not _matches_prepared_delivery_mode(static, "review")
    assert not _matches_prepared_delivery_mode(static, "auto")
    static.include_needs_review = True
    assert not _matches_prepared_delivery_mode(static, "static-auto")
