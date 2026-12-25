"""Synthetic exact Pegel producer to separately versioned recipient, no artifact."""

import json
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from test_pegel_isolated_diagnostic import CANARY, exercise, row

from job_scout.pegel_private_report import (
    open_pegel_private_report,
    seal_pegel_fixture_report,
)
from job_scout.private_link_report import (
    PrivateLinkRow,
    open_private_link_report,
    recipient_public_key,
    seal_private_link_report,
)

KEY = X25519PrivateKey.from_private_bytes(bytes(range(32)))
OTHER = X25519PrivateKey.from_private_bytes(bytes([19]) * 32)
RUN = 987654321
PUBLIC = recipient_public_key(KEY)


def test_actual_fixture_retains_exact_credit_and_observed_form_privately():
    diagnostic, calls = exercise([row(n) for n in (1, 5, 6, 7, 8)], scenario="visible")
    assert diagnostic.report["fixture_visible_forms"] == 2
    envelope = seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1)
    assert envelope is not None
    rows = open_pegel_private_report(KEY, envelope, run_id=RUN, attempt=1)
    assert len(calls) == 6 and len(rows) == 4
    assert {(r.provider, r.url, r.attribution_url, r.application_form_visible) for r in rows} == {
        (r.provider, r.url, r.attribution_url, r.form_visible) for r in diagnostic.selected
    }
    assert all(
        r.source == "pegel" and r.region == "DE" and r.attribution == "Source: Pegel" for r in rows
    )
    assert all(
        r.disposition == ("employer_verified" if r.application_form_visible else "review")
        for r in rows
    )
    assert CANARY.encode() not in envelope
    assert CANARY not in repr(rows) and CANARY not in json.dumps(diagnostic.report)
    assert not any(r.url.encode() in envelope for r in rows)


def test_actual_mixed_known_rejections_preserve_attributed_review_only():
    diagnostic, _ = exercise([row(1), row(1), row(2), row(3), row(4), row(5)])
    envelope = seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1)
    assert envelope is not None
    rows = open_pegel_private_report(KEY, envelope, run_id=RUN, attempt=1)
    assert len(rows) == 1
    assert rows[0].disposition == "review" and not rows[0].application_form_visible
    assert rows[0].attribution_url == f"https://pegel.berlin/jobs/{CANARY}-1"


@pytest.mark.parametrize("scenario", ["unknown", "rate", "form_closed"])
def test_actual_unknown_or_no_eligible_rows_withhold_whole_report(scenario):
    diagnostic, _ = exercise([row(1), row(2)], scenario=scenario)
    assert seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1) is None


def test_known_form_throttle_keeps_only_uncertain_attributed_display():
    diagnostic, _ = exercise([row(1), row(2)], scenario="form_rate")
    envelope = seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1)
    assert envelope is not None
    rows = open_pegel_private_report(KEY, envelope, run_id=RUN, attempt=1)
    assert all(r.disposition == "review" and not r.application_form_visible for r in rows)
    assert diagnostic.report["status"] == "form_rate_limited"


def test_actual_malformed_normalization_withholds_even_otherwise_selected_rows():
    diagnostic, _ = exercise([None, row(1)])
    assert diagnostic.selected and diagnostic.report["dispositions"]["malformed_row"] == 1
    assert seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1) is None


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("source", "yubhub"),
        ("source", "jobseveryhour"),
        ("provider", "ashby"),
        ("region", "US"),
        ("attribution", "Incorrect credit"),
        ("attribution_url", "https://pegel.berlin"),
        ("attribution_url", "https://evil.invalid/jobs/fixture"),
        ("attribution_url", "https://user@pegel.berlin/jobs/fixture"),
        ("attribution_url", "https://pegel.berlin:443/jobs/fixture"),
        ("attribution_url", "https://pegel.berlin/jobs/fixture?token=sensitive"),
        ("attribution_url", "https://pegel.berlin/jobs/../fixture"),
        ("attribution_url", "https://pegel.berlin/jobs/%2e%2e"),
        ("url", "https://pegel.berlin/jobs/fixture"),
        ("url", "https://jobs.smartrecruiters.com/Synthetic/700000000001-software-role?secret=bad"),
        ("form_visible", 1),
        ("form_visible", True),
    ],
)
def test_bad_typed_row_or_form_count_holds_entire_report(field, bad):
    diagnostic, _ = exercise([row(1)])
    forged = replace(diagnostic, selected=(replace(diagnostic.selected[0], **{field: bad}),))
    assert seal_pegel_fixture_report(PUBLIC, forged, run_id=RUN, attempt=1) is None


@pytest.mark.parametrize(
    "case",
    [
        "missing_status",
        "wrong_source",
        "wrong_region",
        "wrong_mode",
        "unknown_status",
        "count",
        "bool_count",
        "delivery",
        "unknown_disposition",
        "malformed_disposition",
        "extra_field",
        "bad_form_count",
        "duplicate",
    ],
)
def test_inconsistent_or_unknown_aggregate_holds(case):
    diagnostic, _ = exercise([row(1)])
    report = dict(diagnostic.report)
    if case == "missing_status":
        report.pop("status")
    elif case == "wrong_source":
        report["source"] = "yubhub"
    elif case == "wrong_region":
        report["scope"] = "US"
    elif case == "wrong_mode":
        report["mode"] = "live"
    elif case == "unknown_status":
        report["status"] = "unknown"
    elif case == "count":
        report["fixture_strong_matches"] = 2
    elif case == "bool_count":
        report["index_requests"] = True
    elif case == "delivery":
        report["delivery_authorized"] = True
    elif case == "unknown_disposition":
        report["dispositions"] = {**report["dispositions"], "unexpected": 1}
    elif case == "malformed_disposition":
        report["dispositions"] = {**report["dispositions"], "malformed_row": 1}
    elif case == "extra_field":
        report["private_candidate_url"] = "https://unknown.invalid/"
    elif case == "bad_form_count":
        report["fixture_visible_forms"] = 1
    if case == "duplicate":
        diagnostic = replace(diagnostic, selected=diagnostic.selected * 2)
    assert (
        seal_pegel_fixture_report(PUBLIC, replace(diagnostic, report=report), run_id=RUN, attempt=1)
        is None
    )


def test_explicit_version_context_and_aead_no_cross_source_or_legacy_fallback():
    diagnostic, _ = exercise([row(1)], scenario="visible")
    envelope = seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1)
    assert envelope is not None
    with pytest.raises(ValueError):
        open_private_link_report(KEY, envelope, run_id=RUN, attempt=1)
    hcl_row = PrivateLinkRow(
        "smartrecruiters", "eu", diagnostic.selected[0].url, "employer_verified", True
    )
    hcl = seal_private_link_report(PUBLIC, (hcl_row,), run_id=RUN, attempt=1)
    with pytest.raises(ValueError):
        open_pegel_private_report(KEY, hcl, run_id=RUN, attempt=1)
    with pytest.raises(ValueError):
        open_pegel_private_report(OTHER, envelope, run_id=RUN, attempt=1)
    with pytest.raises(ValueError):
        open_pegel_private_report(KEY, envelope, run_id=RUN + 1, attempt=1)
    with pytest.raises(ValueError):
        open_pegel_private_report(KEY, envelope, run_id=RUN, attempt=2)
    assert seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=2) is None
    for key, value in [
        ("source", "yubhub"),
        ("region", "US"),
        ("version", "private-link-report-v1"),
        ("purpose", "isolated-job-link-evidence"),
        ("run_id", RUN + 2),
    ]:
        data = json.loads(envelope)
        data[key] = value
        with pytest.raises(ValueError):
            open_pegel_private_report(
                KEY,
                json.dumps(data, sort_keys=True, separators=(",", ":")).encode(),
                run_id=RUN,
                attempt=1,
            )
    data = json.loads(envelope)
    ciphertext = data["ciphertext"]
    data["ciphertext"] = ("A" if ciphertext[0] != "A" else "B") + ciphertext[1:]
    with pytest.raises(ValueError):
        open_pegel_private_report(
            KEY,
            json.dumps(data, sort_keys=True, separators=(",", ":")).encode(),
            run_id=RUN,
            attempt=1,
        )


def test_known_stream_accounting_extension_requires_literal_confirmed_count():
    diagnostic, _ = exercise([row(1)])
    confirmed = replace(diagnostic, report={**diagnostic.report, "raw_count_confirmed": True})
    assert seal_pegel_fixture_report(PUBLIC, confirmed, run_id=RUN, attempt=1) is not None
    for bad in (False, None, 1, "true"):
        held = replace(diagnostic, report={**diagnostic.report, "raw_count_confirmed": bad})
        assert seal_pegel_fixture_report(PUBLIC, held, run_id=RUN, attempt=1) is None


def test_impossible_request_accounting_or_conflicting_credit_holds():
    diagnostic, _ = exercise([row(1), row(5)], scenario="visible")
    assert len(diagnostic.selected) == 2
    impossible = replace(diagnostic, report={**diagnostic.report, "employer_requests": 1})
    assert seal_pegel_fixture_report(PUBLIC, impossible, run_id=RUN, attempt=1) is None
    ambiguous = replace(
        diagnostic,
        selected=(
            diagnostic.selected[0],
            replace(diagnostic.selected[1], attribution_url=diagnostic.selected[0].attribution_url),
        ),
    )
    assert seal_pegel_fixture_report(PUBLIC, ambiguous, run_id=RUN, attempt=1) is None


@pytest.mark.parametrize(
    "update",
    [
        {"fixture_strong_match": 12, "visible_application_controls": 12},
        {"fixture_strong_match": 2},
        {"filtered_non_software": 1},
        {"form_controls_unproven": 2},
        {"form_controls_unproven": 0},
        {"form_controls_unproven": 0, "visible_application_controls": 1},
        {"form_controls_unproven": 0, "form_closed_signal": 1},
        {"form_controls_unproven": 0, "exact_form_route_unproven": 1},
    ],
)
def test_impossible_disposition_partition_withholds(update):
    diagnostic, _ = exercise([row(1)])
    report = {
        **diagnostic.report,
        "dispositions": {**diagnostic.report["dispositions"], **update},
    }
    assert (
        seal_pegel_fixture_report(PUBLIC, replace(diagnostic, report=report), run_id=RUN, attempt=1)
        is None
    )


@pytest.mark.parametrize("field", ["source", "scope", "mode"])
def test_exact_report_coordinate_types_required(field):
    class UntypedAlias:
        def __eq__(self, other):
            return True

    diagnostic, _ = exercise([row(1)])
    report = {**diagnostic.report, field: UntypedAlias()}
    assert (
        seal_pegel_fixture_report(PUBLIC, replace(diagnostic, report=report), run_id=RUN, attempt=1)
        is None
    )


def test_actual_filtered_row_and_closed_employer_keep_exact_partition():
    diagnostic, calls = exercise([row(1), row(3), row(5, title="Nurse")])
    assert len(calls) == 3
    assert diagnostic.report["dispositions"]["filtered_non_software"] == 1
    assert diagnostic.report["dispositions"]["closed_at_employer"] == 1
    assert seal_pegel_fixture_report(PUBLIC, diagnostic, run_id=RUN, attempt=1) is not None
