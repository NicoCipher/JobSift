"""Content-free labels and count projections for public review diagnostics."""

from collections import Counter

from job_scout.domain.models import CollectionStatus
from validation.optional_publication_evidence import _OBSERVER_REASONS, _VERIFIER_REASONS

LABELS = (
    frozenset(
        [
            "us",
            "eu",
            "US",
            "DE",
            "GB",
            "PL",
            "FR",
            "ES",
            "IT",
            "NL",
            "IE",
            "PT",
            "DK",
            "SE",
            "FI",
            "NO",
            "BE",
            "AT",
            "CH",
            "CZ",
            "RO",
            "HU",
            "GR",
            "LU",
            "SK",
            "SI",
            "HR",
            "EE",
            "LV",
            "LT",
            "BG",
            "CY",
            "MT",
            "all_sources",
            "greenhouse",
            "ashby",
            "lever",
            "smartrecruiters",
            "workday",
            "workable",
            "gem",
            "pinpoint",
            "teamtailor",
            "recruitee",
            "personio",
            "breezy",
            "success",
            "bounded_complete",
            "partial",
            "stopped",
            "skipped",
            "unknown",
            "retry",
            "held",
            "unavailable",
            "observed",
            "unobserved",
            "employer_publication_verified",
            "bounded_sample_stopped",
            "bounded_sample_complete",
            "no_matching_board_hint",
            "no_exact_hint",
            "identity_unproven",
            "evidence_held",
            "exact_endpoint_gone",
            "exact_endpoint_not_found",
            "exact_form_not_found",
            "prior_region_rate_limit",
            "employer_verification_incomplete",
            "network_error",
            "malformed_response",
            "provider_error",
            "rate_limited",
            "quota_exhausted",
            "run_record_cap",
            "quota_or_run_record_cap",
            "missing_api_key",
            "unauthorized",
            "forbidden",
            "invalid_request",
            "selected_for_review",
            "candidate_for_review",
            "suppressed_by_batch_gate",
            "rejected_stale",
            "rejected_unknown_age",
            "rejected_brief",
            "unsupported_source",
            "missing_url",
            "known_index_contradiction",
            "deferred_request_budget",
            "deferred_prior_region_rate_limit",
            "deferred_provider_throttled",
            "deferred_no_single_posting",
            "deferred_request_budget_or_throttled",
            "visible_application_controls",
            "form_rate_limit_held",
            "form_rate_limited",
            "form_request_held",
            "form_redirect_unproven",
            "form_controls_unproven",
            "form_html_unproven",
            "form_body_held",
            "form_closed_signal",
            "budget_held",
            "exact_form_route_unproven",
            "provider_throttle",
            "request_cap",
            "method",
            "unapproved_endpoint",
            "credential_header",
            "duplicate_request",
            "unclassified",
            "index_contradiction",
            "index_prefilter_held",
            "ambiguous_postings",
            "missing_provider_posting",
            "unsupported_host_or_path",
            "conflicting_coordinates",
            "missing_source_posting_id",
            "source_posting_id_mismatch",
            "boardless_only",
            "stale_posting",
            "stale_publication",
            "publication_time_unproven",
            "reviewable_publication_time_unproven",
            "exact_posting_gone",
            "exact_posting_not_found",
        ]
    )
    | _OBSERVER_REASONS
    | _VERIFIER_REASONS
)
LABELS |= frozenset(f"form_http_{code}" for code in range(100, 600))
LABELS |= frozenset(status.value for status in CollectionStatus)
LABELS |= frozenset(
    {
        "IS",
        "not_reached",
        "not_current",
        "stale_index_record",
        "wrong_work_mode",
        "wrong_region",
        "role_miss",
        "unlisted",
        "closed_application",
        "closed_at_employer",
        "prefilter",
        "stale",
        "unknown_posting_age",
        "deferred_missing_posting_id",
        "deferred_exact_route_unproven",
        "deferred_no_single_posting_api",
        "deferred_local_hold",
        "deferred_or_closed",
        "deferred_provider",
        "deferred_unadmitted",
        "deferred_unsupported_source",
        "rejected_closed",
        "rejected_freshness",
        "rejected_prefilter",
        "rejected_unlisted",
        "partial_transport_policy",
        "partial_budget",
        "partial_network",
        "partial_evidence",
        "invalid_list_shape",
        "invalid_or_conflicting_list_identity",
        "detail_identity_or_proof_mismatch",
        "outside_detail_budget",
        "within_budget_not_attempted_after_stop",
        "duplicate_publication",
        "known_index_contradiction",
        "publication_verified",
        "form_controls_unproven",
    }
)
LABELS |= frozenset(
    f"{phase}_{category}"
    for phase in ("list", "detail")
    for category in ("transport_policy", "network", "http", "unreadable_response")
)
# Only finite combinations of fixed producer categories. Unknown raw strings
# are grouped under `other`, never accepted merely because a prefix matches.
OUTCOMES = LABELS
LABELS |= frozenset(
    f"{prefix}_{status}"
    for prefix in (
        "rejected",
        "deferred",
        "failed",
        "ashby",
        "gem",
        "teamtailor",
        "recruitee",
        "pinpoint",
        "breezy",
        "personio",
        "workable",
    )
    for status in OUTCOMES
)


def label(value):
    return value if isinstance(value, str) and value in LABELS else "other"


def count(value):
    return value if type(value) is int and value >= 0 else 0


def counts(value):
    safe = Counter()
    if isinstance(value, dict):
        for key, number in value.items():
            safe[label(key)] += count(number)
    return dict(sorted(safe.items()))


def labels(value):
    return [label(item) for item in value] if isinstance(value, list) else []


def http_codes(value):
    return (
        [item for item in value if type(item) is int and 100 <= item <= 599]
        if isinstance(value, list)
        else []
    )


def regional(value):
    """Never pass through a newly added report field by default."""
    numeric = (
        "indexed_leads",
        "employer_requests_sent",
        "verified_at_employer",
        "eligible_review_count",
        "ashby_employer_review_count",
        "ashby_publication_verified_count",
    )
    categories = ("search_status", "search_stop_reason", "verification_stop_reason")
    maps = ("deferred_counts", "dispositions", "application_proofs")
    return (
        {key: count(value[key]) for key in numeric if key in value}
        | {key: label(value[key]) for key in categories if key in value}
        | {key: counts(value[key]) for key in maps if key in value}
    )
