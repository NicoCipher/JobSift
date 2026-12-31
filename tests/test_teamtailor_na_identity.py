"""The official NA hostname is a different exact Teamtailor board, not an alias."""
from datetime import timedelta

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, _hcl_record
from test_teamtailor_board_publication import feed_item
from test_teamtailor_private_review import BOARD, DETAIL, POST, URL, page
from test_teamtailor_publication_proof import BRIEF, FORM

from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.managed_employer_access import _valid_board
from job_scout.private_board_fixture_authority import _board
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.teamtailor_board_publication import collect_teamtailor_board
from job_scout.teamtailor_identity import exact_teamtailor_coordinates
from job_scout.teamtailor_publication import (
    stage_teamtailor_publication,
    verify_teamtailor_publication,
)

NA_BOARD = BOARD + ".na"
NA_URL = URL.replace(".teamtailor.com", ".na.teamtailor.com")
NA_APPLY = NA_URL + "/applications/new"
NA_FEED = f"https://{NA_BOARD}.teamtailor.com/jobs.rss"


@pytest.mark.parametrize("suffix", [".eu", ".us", ".na.evil", ".na.na", ".evil"])
def test_only_the_real_na_namespace_is_supported(suffix):
    assert not _valid_board("teamtailor", BOARD + suffix)
    assert not _board("teamtailor", BOARD + suffix)
    assert exact_teamtailor_coordinates(URL.replace(".teamtailor.com", suffix + ".teamtailor.com")) is None


def test_na_identity_is_distinct_from_global():
    assert exact_teamtailor_coordinates(URL) == (BOARD, POST)
    assert exact_teamtailor_coordinates(NA_URL) == (NA_BOARD, POST)
    assert exact_teamtailor_coordinates(NA_APPLY, allow_application=True) == (NA_BOARD, POST)
    assert exact_teamtailor_coordinates(NA_APPLY) is None
    assert _valid_board("teamtailor", NA_BOARD) and _board("teamtailor", NA_BOARD)
    assert not _valid_board("pinpoint", NA_BOARD)
    assert not _valid_board("breezy", NA_BOARD)
    assert exact_teamtailor_coordinates(NA_URL.replace(".com/", ".com:443/")) is None


def test_na_exact_rss_index_and_form_reuse_existing_permission(repo):  # noqa: F811
    DailyBatchStore(repo)
    calls = []
    detail = dict(DETAIL)
    detail["datePosted"] = (NOW - timedelta(hours=1)).isoformat()

    def handler(req):
        calls.append(str(req.url))
        assert req.method == "GET"
        if str(req.url) == NA_FEED:
            return httpx.Response(200, text="<rss><channel>" + feed_item(NA_URL) + "</channel></rss>")
        if str(req.url) == NA_URL:
            return page(detail, extra=f'<a href="{NA_APPLY}">Apply</a>')
        assert str(req.url) == NA_APPLY
        return httpx.Response(200, text=FORM, headers={"content-type": "text/html"})

    record = _hcl_record("na-index", NA_URL, "teamtailor", source_posting_id=POST)
    lead = extract_headcountlabs_lead(record, region="us", allowed_countries={"US"}, brief=BRIEF)
    assert lead.private_review_url == NA_URL
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert verify_teamtailor_publication(
            lead, BRIEF, now=NOW, client=client, repository=repo,
            authorized_boards={BOARD}, remaining_requests=2,
        ) == ("identity_unproven", 0, None, None)
        assert calls == []
        status, leads = collect_teamtailor_board(NA_BOARD, brief=BRIEF, now=NOW, client=client)
        assert status == "observed" and len(leads) == 1
        assert leads[0].board == NA_BOARD and leads[0].private_review_url == NA_URL
        status, used, job, proof = verify_teamtailor_publication(
            leads[0], BRIEF, now=NOW, client=client, repository=repo,
            authorized_boards={NA_BOARD}, remaining_requests=2,
        )
    assert status == "employer_publication_verified" and used == 2
    assert calls == [NA_FEED, NA_URL, NA_APPLY]
    assert proof.matches(job) and job.source_board_id == NA_BOARD
    assert stage_teamtailor_publication(repo, job, BRIEF, proof, now=NOW)
    assert not proof.matches(job.model_copy(update={"source_board_id": BOARD}))
