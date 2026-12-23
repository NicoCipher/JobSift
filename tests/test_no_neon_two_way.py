from datetime import UTC, datetime, timedelta
from threading import Barrier

from job_scout.domain.models import Job
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.search_brief import load_search_brief
from validation.no_neon_discovery.search import BRIEF
from validation.no_neon_discovery.two_way import (
    BoardWave,
    SearchedLeads,
    VerifiedLead,
    source_two_ways,
)

NOW = datetime(2026, 12, 19, 17, tzinfo=UTC)
BRIEF_VALUE = load_search_brief(BRIEF)
ROOT = "https://job-boards.greenhouse.io/fixture/jobs/"
DUP, NEW, UNKNOWN = (ROOT + s for s in ("101", "102", "103"))


def subject(url):
    posting = url.rsplit("/", 1)[-1]
    job = Job(
        id=posting, source="greenhouse", source_board_id="fixture", source_job_id=posting,
        company="Fixture", title="Senior Software Engineer", description_text="Build backend software.",
        country="United States", eligible_countries={"United States"}, remote_status="remote",
        location_text="Remote, United States", canonical_url=url, job_url=url, apply_url=url,
        content_fingerprint="verified fixture",
    )
    proof = OriginalPublicationProof(
        source="greenhouse", board="fixture", job_id=job.id, provider_posting_id=posting,
        canonical_url=url, content_fingerprint=job.content_fingerprint,
        authority="greenhouse_direct_first_published", evidence_ref="synthetic:exact-proof",
        original_at=NOW - timedelta(hours=3), verified_at=NOW,
    )
    return job, proof


def test_both_routes_start_together_and_job_first_only_gets_incremental_verified_credit():
    both = Barrier(2)
    verify_calls = []

    def board(cap):
        assert cap == 6
        both.wait(timeout=5)
        return BoardWave(2, (DUP,))

    def search(cap):
        assert cap == 1
        both.wait(timeout=5)
        return SearchedLeads(1, (
            DUP, DUP + "?tracking=yes", "https://job-boards.greenhouse.io.evil.test/fixture/jobs/1",
            UNKNOWN, NEW, NEW,
        ))

    def verify(url, cap):
        assert cap == 1
        verify_calls.append(url)
        job, proof = subject(url)
        return VerifiedLead(1, job, proof if url == NEW else None, True)

    result = source_two_ways(
        board_run=board, job_search=search, verify=verify, brief=BRIEF_VALUE, now=NOW,
        total_requests=9, board_requests=6, search_requests=1, verification_requests=2,
    )
    assert verify_calls == [UNKNOWN, NEW]
    assert result["job_first_additional"] == (NEW,)
    assert result["board_verified"] == 1 and result["requests"] == 5
    assert result["links_published"] == 0


def test_job_search_timeout_does_not_discard_board_results():
    def timeout(_cap):
        raise TimeoutError("simulated search deadline")

    def forbidden(*args):
        raise AssertionError("no verification calls on timeout")

    result = source_two_ways(
        board_run=lambda _: BoardWave(1, (DUP,)), job_search=timeout, verify=forbidden,
        brief=BRIEF_VALUE, now=NOW, total_requests=6, board_requests=4,
        search_requests=1, verification_requests=1,
    )
    assert result["job_search_status"] == "timed_out"
    assert result["board_verified"] == 1 and result["requests"] == 2


def test_ranked_two_way_reuses_existing_history_and_deduplicates_by_post_identity(tmp_path):
    from validation.no_neon_discovery.board_history import BoardHistory, VerifiedJobEvidence
    from validation.no_neon_discovery.source_cycle import BoardRead
    from validation.no_neon_discovery.two_way import ranked_two_way

    history = BoardHistory(tmp_path / "history.sqlite")
    history.stage_board("greenhouse", "greenhouse:fixture", first_due=NOW)
    observed = []

    def reader(identity, cap):
        assert (identity, cap) == ("greenhouse:fixture", 1)
        return BoardRead(1, "success", verified=(VerifiedJobEvidence("101", NOW),))

    def verify(url, cap):
        observed.append((url, cap))
        job, proof = subject(url)
        return VerifiedLead(1, job, proof, True)

    outcome = ranked_two_way(
        history, run="parallel", now=NOW, sources={"greenhouse:fixture": "greenhouse"},
        readers={"greenhouse": reader}, per_board_request_cost={"greenhouse": 1},
        provider_caps={"greenhouse": 1}, job_search=lambda _: SearchedLeads(1, (DUP, NEW)),
        verify=verify, brief=BRIEF_VALUE, total_requests=6,
        board_requests=4, search_requests=1, verification_requests=1,
    )
    assert observed == [(NEW, 1)] and outcome["job_first_additional"] == (NEW,)
    assert outcome["board_verified"] == 1 and outcome["requests"] == 3
    assert history.evidence(NOW)[0].verified_recent_unique == 1


def test_uncatalogued_board_lead_is_not_automatically_admitted_or_verified():
    first_link = "https://job-boards.greenhouse.io/new-company/jobs/555"
    result = source_two_ways(
        board_run=lambda _: BoardWave(1, (DUP,)),
        job_search=lambda _: SearchedLeads(1, (DUP, first_link, first_link)),
        verify=lambda *_: (_ for _ in ()).throw(AssertionError("no verification budget")),
        brief=BRIEF_VALUE, now=NOW, total_requests=5, board_requests=4,
        search_requests=1, verification_requests=0,
    )
    assert result["new_board_leads_only"] == (("greenhouse:new-company", first_link),)
    assert result["job_first_additional"] == () and result["links_published"] == 0
