from datetime import UTC, datetime, timedelta

import pytest

from job_scout.domain.models import Job, RemoteStatus
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.search_brief import load_search_brief
from validation.no_neon_discovery.search import BRIEF
from validation.no_neon_discovery.source_evidence import verified_board_yield

NOW = datetime(2026, 12, 19, 16, tzinfo=UTC)
BOARD = "greenhouse:fixture"
URL = "https://job-boards.greenhouse.io/fixture/jobs/101"


def subject(**changes):
    return Job.model_validate({
        "id": "fixture-101", "source": "greenhouse", "source_job_id": "101",
        "source_board_id": "fixture", "title": "Senior Software Engineer", "company": "Fixture",
        "description_text": "Build backend software. Fully remote in the United States.",
        "job_url": URL, "canonical_url": URL, "apply_url": URL,
        "location_text": "Remote, United States", "country": "United States",
        "eligible_countries": {"United States"}, "remote_status": RemoteStatus.REMOTE,
        "content_fingerprint": "fixture-version-one", "posted_at": NOW,
    } | changes)


def evidence(job, *, original=None, **changes):
    return OriginalPublicationProof(**({
        "job_id": job.id, "source": job.source, "board": job.source_board_id,
        "provider_posting_id": job.source_job_id, "canonical_url": str(job.canonical_url),
        "content_fingerprint": job.content_fingerprint, "authority": "greenhouse_direct_first_published",
        "evidence_ref": "synthetic:exact-first-publication", "verified_at": NOW,
        "original_at": original if original is not None else NOW - timedelta(hours=1),
    } | changes))


def tally(job, proof, *, jobs=None, open_ids=None, board=BOARD):
    return verified_board_yield(
        board, jobs if jobs is not None else [job], load_search_brief(BRIEF),
        now=NOW, proofs={job.id: proof} if proof else {},
        accepting_jobs={job.id} if open_ids is None else open_ids,
    )


def test_exact_authoritative_fresh_open_match_counts_once():
    job = subject()
    result = tally(job, evidence(job), jobs=[job, job])
    assert len(result) == 1 and result[0].identity == "101"


@pytest.mark.parametrize("failure", ["missing", "stale", "different-version", "closed", "review", "wrong-board"])
def test_only_verified_same_posting_can_affect_rank(failure):
    job = subject(raw_metadata={"review_only": True}) if failure == "review" else subject()
    proof = {
        "missing": None,
        "stale": evidence(job, original=NOW - timedelta(hours=73)),
        "different-version": evidence(job, content_fingerprint="old"),
    }.get(failure, evidence(job))
    assert not tally(
        job, proof, open_ids=set() if failure == "closed" else None,
        board="greenhouse:other" if failure == "wrong-board" else BOARD,
    )


def test_contradictory_job_version_never_earns_credit():
    job = subject()
    assert not tally(job, evidence(job), jobs=[job, job.model_copy(update={"title": "Other role"})])


# These are deliberately fictional inputs, including the verifier's open signal.
_POST = "aabbccdd-1234-4444-8888-111122223333"
_WD = "https://fixture.wd5.myworkdayjobs.com/en-US/Careers/job/Remote/Engineer_R-99"
_ROUTES = [
    ("greenhouse", "fixture", "101", URL, URL),
    ("workday", "fixture.wd5.myworkdayjobs.com:fixture:Careers", "R-99", _WD, _WD + "/apply"),
    ("ashby", "fixture", _POST, f"https://jobs.ashbyhq.com/fixture/{_POST}",
     f"https://jobs.ashbyhq.com/fixture/{_POST}/application"),
    ("lever", "global:fixture", _POST, f"https://jobs.lever.co/fixture/{_POST}",
     f"https://jobs.lever.co/fixture/{_POST}/apply"),
]


@pytest.mark.parametrize("source,board,posting,canonical,application", _ROUTES)
def test_acceptance_is_bound_to_the_exact_employer_link(source, board, posting, canonical, application):
    def credit(apply, provider_id=posting, *, opened=True):
        job = subject(source=source, source_board_id=board, source_job_id=provider_id,
                      job_url=canonical, canonical_url=canonical, apply_url=apply)
        proof = evidence(job, authority="employer_verified_first_publication")
        return tally(job, proof, board=f"{source}:{board}", open_ids={job.id} if opened else set())

    assert credit(application)
    assert not credit(application, opened=False)
    assert not credit(None)
    assert not credit("https://example.org/careers")
    assert not credit(application.replace(posting, "102" if posting == "101" else "R-100"))
    assert not credit(application, provider_id="other")
    assert not credit(application + "?redirect=elsewhere")
    if source == "workday":
        assert not credit(application.replace("/Engineer_", "/Different_"))
    if source == "lever":
        assert not credit(application.replace("jobs.lever", "jobs.eu.lever"))


def test_each_supported_route_requires_an_exact_link_even_with_upstream_acceptance():
    from test_private_link_report import URLS

    from job_scout.history import source_identity
    from validation.no_neon_discovery.source_evidence import _bound_application

    assert len(URLS) == 12
    for source, application in URLS.items():
        provider, board, posting = source_identity(application)
        assert provider == source
        canonical = application.partition("?")[0]
        for suffix in ("/apply", "/applications/new", "/application", "/c/new"):
            canonical = canonical.removesuffix(suffix)
        values = {
            "source": source, "source_board_id": board, "source_job_id": posting,
            "job_url": canonical, "canonical_url": canonical,
        }
        assert _bound_application(subject(**values, apply_url=application)), source
        assert not _bound_application(subject(**values, apply_url="https://example.org/jobs")), source
