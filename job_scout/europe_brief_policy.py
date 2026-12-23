"""Shared, side-effect-free rules for the fixed paired-Europe SearchBrief."""

from job_scout.domain.models import RemoteStatus, RuleIntent, SearchBrief, UnknownEligibilityPolicy
from job_scout.normalization.country_codes import COUNTRY_CODES, country_name

EUROPE_CLIENT_ID = "europe_software_remote_v1"
# Membership validates explicit country choices, not a production default scope.
EUROPE_REGION_COUNTRIES: tuple[str, ...] = (
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR",
    "DE", "GR", "HU", "IS", "IE", "IT", "LV", "LT", "LU", "MT",
    "NL", "NO", "PL", "PT", "RO", "RS", "SK", "SI", "ES", "SE",
    "CH", "UA", "GB",
)


def explicit_europe_countries(brief: SearchBrief | None) -> tuple[str, ...]:
    """Resolve only explicit European countries; never substitute a broad fallback."""
    if brief is None or not brief.target_market.countries:
        return ()
    by_name = {COUNTRY_CODES[code]: code for code in EUROPE_REGION_COUNTRIES}
    countries = {country_name(value) for value in brief.target_market.countries}
    if not countries <= by_name.keys():
        return ()
    return tuple(sorted(code for name, code in by_name.items() if name in countries))


def approved_europe_brief(brief: SearchBrief) -> bool:
    reject = UnknownEligibilityPolicy.REJECT
    return (
        brief.client_id == EUROPE_CLIENT_ID
        and bool(explicit_europe_countries(brief))
        and brief.target_market.intent is RuleIntent.MUST
        and brief.target_market.unknown_policy is reject
        and brief.work_mode.intent is RuleIntent.MUST
        and brief.work_mode.modes == {RemoteStatus.REMOTE}
        and brief.work_mode.unknown_policy is reject
        and brief.management_roles is RuleIntent.AVOID
        and brief.posting_freshness.max_age_hours is not None
        and brief.posting_freshness.max_age_hours <= 72
        and brief.posting_freshness.unknown_policy is reject
        and brief.delivery_policy.max_jobs_per_employer_per_batch == 2
    )
