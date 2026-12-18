"""Review-only checks when matching saved inventory for delivery."""

from job_scout.domain.models import (
    Job,
    JobMatch,
    MatchDecision,
    RemoteStatus,
    RuleIntent,
    SearchBrief,
)
from job_scout.matching.attendance import has_ambiguous_travel_requirement
from job_scout.matching.matcher import match_job


def match_job_for_inventory(job: Job, brief: SearchBrief) -> JobMatch:
    """Hold unclear travel without changing the frozen source matcher."""
    match = match_job(job, brief)
    if (
        brief.work_mode.intent is RuleIntent.MUST
        and brief.work_mode.reject_recurring_in_person_attendance
        and job.remote_status is RemoteStatus.REMOTE
        and match.decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
        and has_ambiguous_travel_requirement(job.description_text or "")
    ):
        return match.model_copy(update={
            "decision": MatchDecision.NEEDS_REVIEW,
            "matched_reasons": [
                *match.matched_reasons,
                "needs review: travel may be required; whether it recurs is unclear",
            ],
        })
    return match
