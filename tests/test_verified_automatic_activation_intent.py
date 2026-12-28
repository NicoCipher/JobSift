"""The new automatic intent never reinterprets an existing Review approval."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from job_scout.delivery_profiles import delivery_profile_control_id
from job_scout.managed_review_resume import (
    ActivateVerifiedAutomaticApproval,
    ManagedReviewResumeHeld,
    ResumeReviewApproval,
    _valid,
    activate_verified_automatic_one,
    resume_review_one,
)


def test_distinct_automatic_intent_cannot_reuse_review():
    now = datetime.now(UTC)
    fields = {"stage_run_id": "123", "stage_head_sha": "a" * 40, "attempt": 1,
              "grant_id": str(uuid4()), "reservation_id": str(uuid4()),
              "expires_at": now + timedelta(minutes=1), "client_id": "fixture-client",
              "profile_id": delivery_profile_control_id("fixture-client", "fixture-dest"),
              "destination_id": "fixture-dest", "destination_sha256": "b" * 64,
              "spreadsheet_id": "fixture-sheet", "sheet_id": 1,
              "sourcing_plan_id": "fixture-plan", "managed_revision": 1,
              "managed_brief_sha256": "c" * 64, "stable_brief_sha256": "d" * 64,
              "paused_control_sha256": "e" * 64}
    review = ResumeReviewApproval(action="resume_review_one", **fields)
    automatic = ActivateVerifiedAutomaticApproval(action="activate_verified_automatic_one", **fields)
    assert _valid(review, now)
    assert _valid(automatic, now)
    assert not _valid(replace(review, action="activate_verified_automatic_one"), now)
    assert not _valid(replace(automatic, action="resume_review_one"), now)
    with pytest.raises(ManagedReviewResumeHeld):
        activate_verified_automatic_one(repository=None, approval=review, authorize=lambda *_: True)
    with pytest.raises(ManagedReviewResumeHeld):
        resume_review_one(repository=None, approval=automatic, authorize=lambda *_: True)
