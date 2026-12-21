"""End-to-end fixture tests for the single 12-ATS discovery -> check -> verify -> delivery flow."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from job_scout.domain.models import Job, RemoteStatus, SearchBrief
from job_scout.posting_freshness import OriginalPublicationProof
from job_scout.storage.needs_review import NeedsReviewStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.no_neon_discovery.board_history import BoardHistory
from validation.no_neon_discovery.employer_intake import EmployerPage
from validation.no_neon_discovery.provider_routing import ALL_PROVIDERS
from validation.no_neon_discovery.search import BRIEF, DEFAULT_REGISTRY
from validation.no_neon_discovery.source_cycle import BoardRead
from validation.no_neon_discovery.source_routes import ALL_CAP
from validation.no_neon_discovery.unified_pipeline import (
    CandidateVerificationInput,
    is_direct_provider_url,
    run_unified_12_ats_flow,
    verify_candidate_job,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
OWNER = "owner:primary"
BRIEF_VALUE = SearchBrief.model_validate_json(BRIEF.read_text(encoding="utf-8"))
WORKDAY_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "workday_detail_bigcommerce.json"


def _make_job(
    source: str,
    board_id: str,
    job_id: str,
    url: str,
    *,
    title: str = "Senior Backend Software Engineer",
    company: str | None = None,
    location_text: str = "Remote - United States",
    country: str = "United States",
    eligible_countries: set[str] | None = None,
    remote_status: RemoteStatus = RemoteStatus.REMOTE,
    apply_url: str | None = None,
    posted_at: datetime | None = None,
    review_only: bool = False,
) -> Job:
    return Job(
        id=f"{source}:{board_id}:{job_id}",
        source=source,
        source_job_id=job_id,
        source_board_id=board_id,
        title=title,
        company=company or f"Employer {source.title()}",
        description_text="Build backend software services with Python and distributed systems.",
        job_url=url,
        apply_url=apply_url or url,
        canonical_url=url,
        location_text=location_text,
        country=country,
        eligible_countries=eligible_countries if eligible_countries is not None else {country},
        remote_status=remote_status,
        posted_at=posted_at or (NOW - timedelta(hours=12)),
        updated_at=NOW - timedelta(hours=6),
        discovered_at=NOW,
        last_seen_at=NOW,
        content_fingerprint=f"fp-{source}-{job_id}",
        raw_metadata={"review_only": True} if review_only else {},
    )


def _make_proof(job: Job, *, hours_ago: int = 12, authority: str | None = None) -> OriginalPublicationProof:
    original_at = NOW - timedelta(hours=hours_ago)
    return OriginalPublicationProof(
        job_id=job.id,
        source=job.source,
        board=job.source_board_id,
        provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url),
        content_fingerprint=job.content_fingerprint,
        authority=authority or (
            "greenhouse_direct_first_published"
            if job.source == "greenhouse"
            else "employer_verified_first_publication"
        ),
        evidence_ref=f"fixture:{job.source}:{job.source_job_id}",
        original_at=original_at,
        verified_at=NOW,
    )


def _provider_job(identity: str) -> Job:
    source, rest = identity.split(":", 1)
    if source == "greenhouse":
        return _make_job(
            source, rest, "1001", f"https://job-boards.greenhouse.io/{rest}/jobs/1001",
        )
    if source == "ashby":
        return _make_job(
            source, rest, "11111111-1111-1111-1111-111111111111",
            f"https://jobs.ashbyhq.com/{rest}/11111111-1111-1111-1111-111111111111",
        )
    if source == "lever":
        instance, site = rest.split(":", 1)
        host = "jobs.lever.co" if instance == "global" else "jobs.eu.lever.co"
        return _make_job(
            source, rest, "22222222-2222-2222-2222-222222222222",
            f"https://{host}/{site}/22222222-2222-2222-2222-222222222222",
        )
    if source == "smartrecruiters":
        return _make_job(
            source, rest, "744000012345678",
            f"https://jobs.smartrecruiters.com/{rest}/744000012345678-backend-engineer",
        )
    if source == "workday":
        host, _tenant, site = rest.split(":", 2)
        return _make_job(
            source, rest, "REQ-900",
            f"https://{host}/{site}/job/United-States-Remote/Backend-Software-Engineer_REQ-900",
        )
    if source == "workable":
        return _make_job(
            source, rest, "AB12CD34",
            f"https://apply.workable.com/{rest}/j/AB12CD34",
        )
    if source == "personio":
        return _make_job(
            source, rest, "2919628",
            f"https://{rest}/job/2919628",
        )
    if source == "teamtailor":
        return _make_job(
            source, rest, "8909399",
            f"https://{rest}/jobs/8909399-backend-software-engineer",
        )
    if source == "recruitee":
        return _make_job(
            source, rest, "backend-software-engineer",
            f"https://{rest}/o/backend-software-engineer",
        )
    if source == "pinpoint":
        return _make_job(
            source, rest, "33333333-3333-3333-3333-333333333333",
            f"https://{rest}.pinpointhq.com/en/postings/33333333-3333-3333-3333-333333333333",
        )
    if source == "breezy":
        return _make_job(
            source, rest, "abcdef123456",
            f"https://{rest}.breezy.hr/p/abcdef123456-backend-software-engineer",
        )
    if source == "gem":
        return _make_job(
            source, rest, "post-42",
            f"https://jobs.gem.com/{rest}/post-42",
        )
    raise AssertionError(f"unexpected source: {source}")


def test_unified_12_ats_flow_discovers_checks_verifies_and_hands_off_verified_only(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBSIFT_WORKABLE_CANARY_ENABLED", raising=False)
    monkeypatch.delenv("JOBSIFT_WORKABLE_PUBLISH_ENABLED", raising=False)

    history = BoardHistory(tmp_path / "boards.db")
    repo = SQLiteRepository(tmp_path / "jobsift.db")
    review_store = NeedsReviewStore(repo)
    seen_boards: list[str] = []

    def fake_readers(active, brief, now, *, on_review_report=None):
        def make_reader(source):
            def read(identity, ceiling):
                assert ceiling == ALL_CAP[source]
                seen_boards.append(identity)
                if on_review_report is not None:
                    on_review_report(
                        source,
                        identity,
                        {
                            "status": "reviewed_not_delivery_verified",
                            "requests": 1,
                            "review_only": [
                                {
                                    "title": f"Unverified {source} lead",
                                    "url": (
                                        "https://personio.jobs.personio.de/job/999001"
                                        if source == "personio"
                                        else "https://career.teamtailor.com/jobs/999002-lead"
                                        if source == "teamtailor"
                                        else "https://jobs.gem.com/fetch/unverified-1"
                                        if source == "gem"
                                        else "https://jobs.ashbyhq.com/example/44444444-4444-4444-4444-444444444444"
                                    ),
                                    "posting_signal": (now - timedelta(hours=8)).isoformat(),
                                    "review_reason": (
                                        "post_level_date_not_parent_vacancy_proof"
                                        if source == "gem"
                                        else "needs_original_date_proof"
                                    ),
                                }
                            ] if source in {"personio", "teamtailor", "gem"} else [],
                        },
                    )
                return BoardRead(
                    requests=1,
                    status="success",
                    retry_not_before=(now + timedelta(hours=9)) if source == "workday" else None,
                )
            return read

        sources = {pair[0] for pair in active.values()}
        return {s: make_reader(s) for s in sorted(sources)}, {s: ALL_CAP[s] for s in sorted(sources)}

    def verify_inputs(identity: str, _board_row: dict[str, object]) -> CandidateVerificationInput:
        job = _provider_job(identity)
        if job.source == "gem":
            # Also include a second Gem candidate with post-level date only (no proof).
            unproved = _make_job(
                "gem", job.source_board_id, "post-unproved",
                f"https://jobs.gem.com/{job.source_board_id}/post-unproved",
                title="Staff Software Engineer",
            )
            return CandidateVerificationInput(
                jobs=(job, unproved),
                proofs={job.id: _make_proof(job)},
                accepting_jobs=frozenset({job.id, unproved.id}),
            )
        return CandidateVerificationInput(
            jobs=(job,),
            proofs={job.id: _make_proof(job)},
            accepting_jobs=frozenset({job.id}),
        )

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text='<a href="https://jobs.ashbyhq.com/discoveredco">Careers</a>',
        )
    )
    page = EmployerPage(
        company="Discovered Co",
        vetted_host="discovered.example",
        careers_url="https://discovered.example/careers",
    )

    with httpx.Client(transport=transport) as http:
        outcome = run_unified_12_ats_flow(
            board_history=history,
            repository=repo,
            needs_review_store=review_store,
            owner_id=OWNER,
            registry_path=DEFAULT_REGISTRY,
            brief=BRIEF_VALUE,
            now=NOW,
            run="unified-run-1",
            client_id=BRIEF_VALUE.client_id,
            destination=str(tmp_path / "verified-batch.csv"),
            requested_quota=20,
            employer_pages=(page,),
            http=http,
            make_readers=fake_readers,
            verification_provider=verify_inputs,
        )

    assert len(seen_boards) == 12
    assert {b.split(":", 1)[0] for b in seen_boards} == ALL_PROVIDERS
    assert outcome["combined_review"]["discovery_status"] == "success"
    assert outcome["combined_review"]["discovery_requests"] == 1
    assert outcome["verified_count"] == 12
    # Workable's default-off publication fence keeps it out of delivery even when verified.
    batch = outcome["batch"]
    assert batch.counts.provider_paused_suppressed_groups == 1
    assert batch.selected_count == 11
    delivered_sources = {job_id.split(":", 1)[0] for job_id in outcome["delivery_selected_job_ids"]}
    assert delivered_sources == ALL_PROVIDERS - {"workable"}

    # Workday cooldown (9h) is persisted in BoardHistory.
    wd_evidence = [row for row in history.evidence(NOW) if row.source == "workday"]
    wd_board = next(b for b in seen_boards if b.startswith("workday:"))
    assert next(r for r in wd_evidence if r.identity == wd_board).next_check == NOW + timedelta(hours=9)

    # Needs Review keeps unverified leads (including Gem unproved post) strictly out of delivery.
    saved_review = review_store.list_leads(OWNER, now=NOW)
    assert saved_review["total"] == 4
    assert saved_review["delivery_eligible"] is False
    review_urls = {item["url"] for item in saved_review["items"]}
    assert "https://personio.jobs.personio.de/job/999001" in review_urls
    assert "https://career.teamtailor.com/jobs/999002-lead" in review_urls
    assert "https://jobs.gem.com/fetch/unverified-1" in review_urls
    assert "https://jobs.gem.com/fetch/post-unproved" in review_urls
    assert not (review_urls & {str(_provider_job(b).canonical_url) for b in seen_boards})


def test_negative_gates_never_loosen_rules_and_workday_fixture_holds_without_proof(tmp_path):
    # Real Workday detail fixture has "Posted 3 Months Ago" and no original proof -> rejected.
    wd_data = json.loads(WORKDAY_FIXTURE.read_text(encoding="utf-8"))["jobPostingInfo"]
    wd_job = _make_job(
        "workday",
        "bigcommerce.wd12.myworkdayjobs.com:bigcommerce:commerce",
        wd_data["jobReqId"],
        wd_data["externalUrl"],
        title=wd_data["title"],
        company="BigCommerce",
        location_text=wd_data["location"],
        posted_at=NOW - timedelta(days=90),
    )
    ok, reason, _ = verify_candidate_job(
        wd_job, BRIEF_VALUE, now=NOW, proof=None, accepting_jobs={wd_job.id},
    )
    assert ok is False
    assert reason in {"match_reject", "posting_age_unknown"}

    base = _make_job(
        "greenhouse", "acme", "501", "https://job-boards.greenhouse.io/acme/jobs/501",
    )
    cases = [
        ("stale_73h", base, _make_proof(base, hours_ago=73), {base.id}, "stale_posting"),
        ("missing_proof", base, None, {base.id}, "posting_age_unknown"),
        ("not_open", base, _make_proof(base), set(), "role_not_confirmed_open"),
        (
            "non_software",
            base.model_copy(update={"title": "Product Manager"}),
            _make_proof(base.model_copy(update={"title": "Product Manager"})),
            {base.id},
            "match_reject",
        ),
        (
            "wrong_region",
            base.model_copy(update={"country": "United Kingdom", "eligible_countries": {"United Kingdom"}, "location_text": "Remote - UK"}),
            _make_proof(base.model_copy(update={"country": "United Kingdom", "eligible_countries": {"United Kingdom"}, "location_text": "Remote - UK"})),
            {base.id},
            "match_reject",
        ),
        (
            "non_remote",
            base.model_copy(update={"remote_status": RemoteStatus.HYBRID}),
            _make_proof(base.model_copy(update={"remote_status": RemoteStatus.HYBRID})),
            {base.id},
            "match_reject",
        ),
        (
            "http_apply_link",
            base.model_copy(update={"apply_url": "http://job-boards.greenhouse.io/acme/jobs/501"}),
            _make_proof(base.model_copy(update={"apply_url": "http://job-boards.greenhouse.io/acme/jobs/501"})),
            {base.id},
            "invalid_direct_apply_link",
        ),
        (
            "aggregator_apply_link",
            base.model_copy(update={"apply_url": "https://www.linkedin.com/jobs/view/12345"}),
            _make_proof(base.model_copy(update={"apply_url": "https://www.linkedin.com/jobs/view/12345"})),
            {base.id},
            "invalid_direct_apply_link",
        ),
        (
            "rippling_excluded",
            _make_job("rippling", "acme", "1", "https://ats.rippling.com/acme/jobs/1"),
            None,
            {"rippling:acme:1"},
            "excluded_provider",
        ),
        (
            "bamboohr_excluded",
            _make_job("bamboohr", "acme", "1", "https://acme.bamboohr.com/careers/1"),
            None,
            {"bamboohr:acme:1"},
            "excluded_provider",
        ),
    ]
    for label, job, proof, accepting, expected in cases:
        ok, reason, _ = verify_candidate_job(
            job, BRIEF_VALUE, now=NOW, proof=proof, accepting_jobs=accepting,
        )
        assert ok is False, label
        assert reason == expected, f"{label}: got {reason}"

    assert is_direct_provider_url("workday", "acme.wd1.myworkdayjobs.com:acme:careers", "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/Remote/Eng_1")
    assert not is_direct_provider_url("workday", "acme.wd1.myworkdayjobs.com:acme:careers", "https://acme.wd1.myworkdayjobs.com/OtherSite/job/Remote/Eng_1")
    assert not is_direct_provider_url("rippling", "acme", "https://ats.rippling.com/acme/jobs/1")
    assert not is_direct_provider_url("bamboohr", "acme", "https://acme.bamboohr.com/careers/1")

    with pytest.raises(ValueError, match="12 agreed"):
        run_unified_12_ats_flow(
            board_history=BoardHistory(tmp_path / "x.db"),
            repository=SQLiteRepository(tmp_path / "y.db"),
            needs_review_store=NeedsReviewStore(SQLiteRepository(tmp_path / "y.db")),
            owner_id=OWNER,
            registry_path=DEFAULT_REGISTRY,
            brief=BRIEF_VALUE,
            now=NOW,
            run="bad-provider-run",
            client_id=BRIEF_VALUE.client_id,
            destination=str(tmp_path / "bad.csv"),
            requested_quota=5,
            enabled=("greenhouse", "rippling"),
        )


def test_europe_remote_brief_passes_personio_teamtailor_recruitee(tmp_path):
    eu_brief = BRIEF_VALUE.model_copy(
        update={
            "target_market": BRIEF_VALUE.target_market.model_copy(
                update={"countries": ["Germany", "Netherlands", "United Kingdom"]},
            ),
        }
    )
    for source, board_id, job_id, url, country in (
        ("personio", "personio.jobs.personio.de", "101", "https://personio.jobs.personio.de/job/101", "Germany"),
        ("teamtailor", "career.teamtailor.com", "202", "https://career.teamtailor.com/jobs/202-eng", "Netherlands"),
        ("recruitee", "careers.tellent.com", "eng-303", "https://careers.tellent.com/o/eng-303", "Netherlands"),
    ):
        job = _make_job(
            source, board_id, job_id, url,
            location_text=f"Remote - {country}", country=country,
        )
        ok, reason, _ = verify_candidate_job(
            job, eu_brief, now=NOW, proof=_make_proof(job), accepting_jobs={job.id},
        )
        assert ok is True, f"{source}: {reason}"
