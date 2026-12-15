import json
from datetime import timedelta
from html import escape

import pytest
from test_matcher import STRICT_US_PATH, make_job
from test_original_publication_batch import proof
from test_reviewed_greenhouse_manifest import NOW, digest, snapshot
from validation.reviewed_greenhouse_manifest_v1.application import validate_reviewed_application

from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import delivery_posting_freshness_disposition
from job_scout.search_brief import load_search_brief

BOARD = "exampleco"
JOB = 8477852
OWNER = "careers.exampleco.test"
OWNER_URL = f"https://{OWNER}/job?gh_jid={JOB}"
PARAMS = f"for={BOARD}&token={JOB}"
OBSERVED = (
    f"https://boards.greenhouse.io/embed/job_app?{PARAMS}&b=https://other.example/path?id={JOB}"
)
FINAL = f"https://job-boards.greenhouse.io/embed/job_app?{PARAMS}"


def packet(template='<iframe src="{src}" title="Application"></iframe>'):
    captures = {}
    owner = template.format(src=escape(OBSERVED, quote=True)).encode()
    row = {
        "schema": "reviewed-greenhouse-application-v1",
        "reviewed_at": NOW.isoformat(),
        "employer_host": OWNER,
        "board": BOARD,
        "job_id": JOB,
        "owner_page": snapshot(OWNER_URL, owner, captures),
        "observed_iframe": OBSERVED,
        "application": snapshot(
            FINAL + "&b=https://other.example/ignore-me",
            b"<h1>Software engineer</h1><button>Submit Application</button>",
            captures,
        ),
    }
    return row, captures


def validate(row, captures, *, approved=None, now=NOW):
    raw = json.dumps(row).encode()
    return validate_reviewed_application(
        raw, approved_evidence_sha256=approved if approved is not None else digest(raw),
        captures=captures, now=now,
    )


def test_only_observed_latest_vendor_host_and_exact_id_are_retained():
    row, captures = packet()
    result = validate(row, captures)
    assert result.application_url == FINAL
    assert (result.board, result.job_id) == (BOARD, JOB)
    assert result.evidence_sha256 == digest(json.dumps(row).encode())
    assert not hasattr(result, "eligible")
    assert not hasattr(result, "posted_at")
    assert not hasattr(result, "admitted")


@pytest.mark.parametrize("template", [
    "<p>This page has the ID but no employer-owned iframe.</p>",
    '<a href="{src}">not an application embed</a>',
    '<template><iframe src="{src}"></iframe></template>',
    '<div hidden><iframe src="{src}"></iframe></div>',
    '<iframe src="{src}" hidden></iframe>',
    '<iframe src="https://other.example" src="{src}"></iframe>',
    '<iframe srcdoc=\'<iframe src="{src}">\'></iframe>',
])
def test_id_alone_guessed_link_and_inert_markup_are_not_evidence(template):
    row, captures = packet(template)
    with pytest.raises(ValueError, match="direct owner link"):
        validate(row, captures)


@pytest.mark.parametrize(("side", "url"), [
    ("owner_page", f"https://other.example/job?gh_jid={JOB}"),
    ("owner_page", OWNER_URL + f"&gh_jid={JOB}"),
    ("owner_page", f"https://{OWNER}/job?gh_jid=1"),
    ("owner_page", f"https://{OWNER}.other.example/job?gh_jid={JOB}"),
    ("application", FINAL.replace("for=exampleco", "for=other")),
    ("application", FINAL.replace(str(JOB), "1")),
    ("application", FINAL + f"&token={JOB}"),
    ("application", FINAL.replace("greenhouse.io", "greenhouse.io.other.example")),
    ("application", FINAL.replace("job-boards", "job-boards.eu")),
    ("application", FINAL.replace("greenhouse.io", "greenhouse.io:443")),
    ("application", FINAL.replace("greenhouse.io", "greenhouse.io@other.example")),
])
def test_wrong_origin_board_job_or_ambiguous_url_fails_closed(side, url):
    row, captures = packet()
    row[side]["url"] = url
    with pytest.raises(ValueError):
        validate(row, captures)


def test_capture_cannot_be_missing_reapproved_when_stale_or_pinned_by_submitter():
    row, captures = packet()
    with pytest.raises(ValueError, match="independent"):
        validate(row, captures, approved="0" * 64)
    with pytest.raises(ValueError, match="missing"):
        validate(row, {})
    with pytest.raises(ValueError, match="expired"):
        validate(row, captures, now=NOW + timedelta(hours=48))
    row["application"]["status"] = 403
    with pytest.raises(ValueError, match="successful"):
        validate(row, captures)


@pytest.mark.parametrize(("original_age", "description", "status", "decision"), [
    (24, "Collaborate remotely from the US.", None, MatchDecision.STRONG_MATCH),
    (73, "Collaborate remotely from the US.", "stale_posting", MatchDecision.STRONG_MATCH),
    (None, "Collaborate remotely from the US.", "posting_age_unknown", MatchDecision.STRONG_MATCH),
    (
        24, "This US remote role expects staff to join quarterly in-person planning sessions.",
        None, MatchDecision.REJECT,
    ),
])
def test_same_good_route_cannot_override_existing_original_date_or_attendance_gates(
    original_age, description, status, decision,
):
    row, captures = packet()
    route = validate(row, captures)
    # Synthetic first-publish proof is independent of the application receipt. A new provider
    # date on the job (e.g. after updating a listing) is deliberately left in every case.
    job = make_job(
        source="greenhouse", source_board_id=route.board, source_job_id=str(route.job_id),
        job_url=route.application_url, canonical_url=route.application_url,
        posted_at=NOW, eligible_countries=["United States"], description_text=description,
    )
    original = None if original_age is None else proof(job, NOW - timedelta(hours=original_age), NOW)
    assert delivery_posting_freshness_disposition(
        job=job, proof=original, require_original_proof=True, max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=NOW,
    ) == status
    strict = load_search_brief(STRICT_US_PATH)
    strict.work_mode.reject_recurring_in_person_attendance = True
    result = match_job(job, strict)
    assert result.decision is decision
    if decision is MatchDecision.REJECT:
        assert result.rejection_reasons == ["recurring in-person attendance is required or expected"]
