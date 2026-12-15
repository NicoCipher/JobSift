"""Explicit, isolated review projection for public Lever requirement evidence."""

from __future__ import annotations

import json
from hashlib import sha256

from job_scout.domain.models import Job, JobMatch, MatchDecision, SearchBrief
from job_scout.matching.attendance import has_bound_lever_public_attendance
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import brief_sha256

_MODE = "lever-public-attendance-review-v1"
_REASON = "recurring in-person attendance is required or expected"


def review_lever_public_requirements(job: Job, brief: SearchBrief) -> tuple[JobMatch, str]:
    """Return a fresh evaluation and exact, isolated scope; never reuse cached matches.

    In a caller-owned review-only rehearsal, persist this match only under
    the returned scope and evaluate again whenever the posting changes.
    No ordinary matcher, collection plan or publisher calls this wrapper.
    """
    match = match_job(job, brief)
    update: dict[str, object] = {"matcher_version": f"{match.matcher_version}+{_MODE}"}
    if brief.work_mode.reject_recurring_in_person_attendance and has_bound_lever_public_attendance(job):
        update["decision"] = MatchDecision.REJECT
        if _REASON not in match.rejection_reasons:
            update["rejection_reasons"] = [*match.rejection_reasons, _REASON]

    scope = sha256(
        json.dumps(
            [_MODE, match.matcher_version, brief_sha256(brief), job.id, job.content_fingerprint],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return match.model_copy(update=update), scope
