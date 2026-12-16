from datetime import UTC, datetime, timedelta

import pytest

from job_scout.domain.models import Job
from job_scout.search_brief import load_search_brief
from validation.review_employer_link import review

URL = "https://job-boards.greenhouse.io/acme/jobs/42"
HTML = f'<a href="{URL}?utm_source=career">Apply</a>'
NOW = datetime(2026, 12, 15, tzinfo=UTC)


def check(*, html=HTML, age=72, opened=URL, builds=True, **changes):
    posted = NOW - timedelta(hours=age)
    data = {
        "id": "example",
        "source": "greenhouse",
        "source_job_id": "42",
        "source_board_id": "acme",
        "company": "Acme",
        "title": "Software Engineer",
        "description_text": "Build mobile applications.",
        "job_url": "https://example.com/job",
        "canonical_url": "https://example.com/job",
        "content_fingerprint": "example",
        "eligible_countries": ["United States"],
        "remote_status": "remote",
        "posted_at": posted,
        "raw_metadata": {"first_published": posted.isoformat()},
    }
    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    return review(
        Job(**(data | changes)), html, brief, NOW, open_url=opened, builds_applications=builds
    )


def test_recover_only_the_observed_posting():
    assert check(html=HTML * 2) == f"candidate: {URL}"
    assert check(opened=None) == f"review: confirm applications open at {URL}"


@pytest.mark.parametrize(
    "changes",
    [
        {"html": HTML.replace("acme", "other")},
        {"html": HTML.replace("42", "43")},
        {"html": HTML.replace(".io", ".io.example.org")},
        {"html": HTML + HTML.replace("greenhouse", "eu.greenhouse")},
        {"html": HTML.replace("/42?", "/42/redirect?")},
        {"age": 72.001},
        {"age": -1},
        {"raw_metadata": {}},
        {"posted_at": None},
        {"opened": URL + "1"},
        {"builds": False},
        {"eligible_countries": ["Canada"]},
        {"remote_status": "unknown"},
        {"remote_status": "hybrid"},
        {"description_text": "You must attend biweekly in-person meetings."},
        {"title": "Sales Engineer"},
    ],
)
def test_no_candidate_on_wrong_or_unconfirmed_evidence(changes):
    assert not check(**changes).startswith("candidate:")
