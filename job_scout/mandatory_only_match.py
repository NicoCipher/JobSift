"""Strict managed mandatory-only policy; never promotes the ordinary match label."""
from job_scout.domain.models import (
    JobMatch,
    MatchDecision,
    RemoteStatus,
    RuleIntent,
    SearchBrief,
    UnknownEligibilityPolicy,
)


def blank_optional_preferences(brief: SearchBrief) -> bool:
    """Only the explicit mandatory-only US/remote managed proof may use this policy."""
    return (
        not brief.preferred_terms
        and all(intent is not RuleIntent.PREFER for intent in (
            brief.management_roles, brief.target_market.intent, brief.work_mode.intent,
            brief.work_eligibility.intent, brief.employment_type.intent,
        ))
        and brief.target_market.intent is RuleIntent.MUST
        and brief.target_market.countries == {"United States"}
        and brief.target_market.unknown_policy is not UnknownEligibilityPolicy.ALLOW
        and brief.work_mode.intent is RuleIntent.MUST
        and brief.work_mode.modes == {RemoteStatus.REMOTE}
        and brief.work_mode.unknown_policy is not UnknownEligibilityPolicy.ALLOW
        and brief.posting_freshness.max_age_hours == 72
        and brief.posting_freshness.unknown_policy is UnknownEligibilityPolicy.REJECT
        and all(rule.intent is not RuleIntent.MUST or rule.unknown_policy is not UnknownEligibilityPolicy.ALLOW
                for rule in (brief.work_eligibility, brief.employment_type))
    )


def mandatory_only_match(brief: SearchBrief, match: JobMatch) -> bool:
    return (
        blank_optional_preferences(brief)
        and match.client_id == brief.client_id
        and match.decision is MatchDecision.POSSIBLE_MATCH
        and not match.rejection_reasons
        and not any(reason.startswith("needs review:") for reason in match.matched_reasons)
    )
