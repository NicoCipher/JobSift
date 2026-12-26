"""Emit only fixed aggregate fields from one authorized child; reject inconsistent stages."""
import json
import sys

INDEX_REASONS = {
    "non_object", "nonsoftware_title", "malformed_row", "duplicate",
    "unmapped_url", "needs_employer_url_resolution", "excluded_provider",
    "deferred_missing_posting_id", "deferred_unproven_source_surface",
    "deferred_unproven_source_identity", "non_remote", "wrong_region",
    "deferred_unproven_publication_contract", "deferred_missing_exact_source_attribution",
    "expired", "deferred_unknown_index_status", "deferred_remote_hint_unproven",
    "deferred_conflicting_employer_hint", "deferred_conflicting_remote_hint", "unsupported_provider", "strict_route_unproven",
    "detail_not_sent", "other_index_hold", "detail_cap_unattempted", "unexamined",
}
DETAIL_REASONS = {
    "closed_at_employer", "rate_limited", "network_error", "malformed_response",
    "provider_error", "other_detail_hold", "unknown_posting_age", "future_timestamp",
    "stale_over_72h", "strong", "brief_possible_match", "brief_needs_review",
    "brief_role", "brief_region", "brief_remote", "brief_eligibility",
    "brief_employment_type", "brief_experience", "brief_keywords", "brief_other",
    "unclassified",
}
FORM_REASONS = {
    "visible", "closed", "rate_limited", "response_held", "no_controls",
    "route_unproven", "unsupported_provider", "stale_before", "stale_after",
    "form_not_sent", "form_cap_unattempted", "unexamined",
}


FIELDS = {"source", "mode", "status", "raw_count_known", "raw_records", "reserved_records",
          "index_requests", "detail_requests", "form_requests", "strong_detail_matches",
          "visible_exact_forms", "accepted_body_bytes", "delivery_authorized",
          "index_dispositions", "detail_dispositions", "form_dispositions",
          "ambiguous_detail_attempts", "ambiguous_visible_forms"}
STATUSES = {"brief_held", "index_held", "record_overrun", "employer_held", "form_held",
            "execution_held", "complete"}


def validate(source, rc, value, *, expected_mode=None):
    if expected_mode is None:
        expected_mode = "pegel_ambiguous_proof" if source == "pegel_ambiguous_proof" else "standard"
    if (source not in {"yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"} or type(value) is not dict or set(value) != FIELDS
            or value["source"] != source or value["status"] not in STATUSES
            or expected_mode not in {"standard", "pegel_ambiguous_fixture", "pegel_ambiguous_proof"} or value["mode"] != expected_mode
            or (expected_mode == "pegel_ambiguous_fixture" and source != "pegel")
            or ((expected_mode == "pegel_ambiguous_proof") != (source == "pegel_ambiguous_proof"))
            or value["delivery_authorized"] is not False or type(value["raw_count_known"]) is not bool):
        raise ValueError("held")
    keys = FIELDS - {"source", "mode", "status", "delivery_authorized", "raw_count_known",
                     "index_dispositions", "detail_dispositions", "form_dispositions"}
    if any(type(value[k]) is not int or value[k] < 0 for k in keys):
        raise ValueError("held")
    index, detail, form = (value[k] for k in ("index_requests", "detail_requests", "form_requests"))
    strong, visible = (value[k] for k in ("strong_detail_matches", "visible_exact_forms"))
    raw, reserve, known = value["raw_records"], value["reserved_records"], value["raw_count_known"]
    cap = 10 if source in {"yubhub", "yubhub_gb"} else 12
    status = value["status"]
    ambiguous, ambiguous_visible = value["ambiguous_detail_attempts"], value["ambiguous_visible_forms"]
    if (ambiguous > detail or ambiguous_visible > min(ambiguous, visible)
            or expected_mode == "standard" and (ambiguous or ambiguous_visible)):
        raise ValueError("held")
    if (index > 1 or detail > 4 or form > 2 or strong > detail or visible > min(form, strong)
            or reserve not in {0, cap} or index and reserve != cap or (not known and raw)
            or value["accepted_body_bytes"] > 8_000_000
            or (status == "complete") != (rc == 0) or rc not in {0, 3}):
        raise ValueError("held")
    if (detail or form or strong or visible) and (index != 1 or not known or raw > cap or detail > raw or form > detail):
        raise ValueError("held")
    if status in {"index_held", "brief_held", "record_overrun"} and (detail or form or strong or visible):
        raise ValueError("held")
    if status == "brief_held" and (index or reserve or raw or value["accepted_body_bytes"]):
        raise ValueError("held")
    if status in {"complete", "employer_held", "form_held"} and (index != 1 or not known or raw > cap):
        raise ValueError("held")
    if status == "record_overrun" and (not known or raw <= cap or index != 1):
        raise ValueError("held")
    if status == "employer_held" and (form or visible):
        raise ValueError("held")
    for key, allowed, total in (
        ("index_dispositions", INDEX_REASONS, raw - detail),
        ("detail_dispositions", DETAIL_REASONS, detail),
        ("form_dispositions", FORM_REASONS, None),
    ):
        counts = value[key]
        if (type(counts) is not dict or set(counts) - allowed
                or any(type(n) is not int or n <= 0 for n in counts.values())
                or (total is not None and sum(counts.values()) != total)):
            raise ValueError("held")
    detail_counts, form_counts = value["detail_dispositions"], value["form_dispositions"]
    if status == "complete" and (
        set(detail_counts) & {"network_error", "malformed_response", "provider_error", "rate_limited"}
        or set(form_counts) & {"response_held", "rate_limited"}
    ):
        raise ValueError("held")
    initial_strong = detail_counts.get("strong", 0)
    attempted = sum(form_counts.get(k, 0) for k in (
        "visible", "closed", "rate_limited", "response_held", "no_controls", "stale_after"))
    if (sum(form_counts.values()) != initial_strong or strong > initial_strong
            or (status != "execution_held" and strong != initial_strong - form_counts.get("closed", 0) - form_counts.get("stale_before", 0))
            or visible != form_counts.get("visible", 0)
            or attempted > form
            or (status != "execution_held" and attempted != form)
            or (value["index_dispositions"].get("detail_cap_unattempted") and (status != "complete" or detail != 4))
            or (form_counts.get("form_cap_unattempted") and (status != "complete" or form != 2))):
        raise ValueError("held")
    return value


if __name__ == "__main__":
    source, rc = sys.argv[1:]
    raw = sys.stdin.buffer.read(4097)
    if len(raw) > 4096:
        raise ValueError("held")
    print(json.dumps(validate(source, int(rc), json.loads(raw)), sort_keys=True))
