import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_headcountlabs_verify import NOW, _hcl_record
from test_workable_private_review import KEY, registration  # noqa: F401

from job_scout import headcountlabs_verify, teamtailor_private_review
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.review_evidence import GemReviewEvidence, _stable_brief_fingerprint
from job_scout.review_snapshot import deferred_review_snapshot

BOARD = "teamtailor-fixture"
POST = "123456"
URL = f"https://{BOARD}.teamtailor.com/jobs/{POST}-software-engineer"
DETAIL = {
    "@type": "JobPosting", "identifier": {"@type": "PropertyValue", "name": "Fixture", "value": POST},
    "hiringOrganization": {"@type": "Organization", "name": "Fixture"},
    "title": "Senior Software Engineer", "description": "<p>Develop software. All team sessions are virtual.</p>",
    "datePosted": (NOW - timedelta(hours=1)).isoformat(), "directApply": True,
    "jobLocationType": "TELECOMMUTE",
    "jobLocation": [{"address": {"addressCountry": "US"}}],
    "applicantLocationRequirements": {"@type": "Country", "name": "United States"},
}


def page(detail=None, *, published=None, modified=None, extra="", status=200):
    detail = DETAIL if detail is None else detail
    published = DETAIL["datePosted"] if published is None else published
    modified = NOW.isoformat() if modified is None else modified
    body = (
        '<script type="application/ld+json">' + json.dumps(detail) + '</script>'
        + f'<meta property="article:published_time" content="{published}">'
        + f'<meta property="article:modified_time" content="{modified}">' + extra
    )
    return httpx.Response(status, text=body, headers={"Content-Type": "text/html"})


def allow(monkeypatch, board=BOARD):
    monkeypatch.setattr(teamtailor_private_review, "TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({board}))


def manual(db, brief, profile, handler, *, url=URL, now=NOW):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return teamtailor_private_review.run_manual_teamtailor_review(
            database=db, client_id=brief.client_id, profile_id=profile, posting_url=url, now=now, http_client=client,
        )


def record(job="teamtailor-job", url=URL, token=POST):
    return _hcl_record(job, url, "teamtailor", source_posting_id=token)


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_exact_manual_teamtailor_cli_gates_and_encrypted_replay(registration, monkeypatch, capsys):  # noqa: F811
    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    calls = []
    mocked = {"now": NOW, "status": 200}

    class Clock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return mocked["now"]

    monkeypatch.setattr(teamtailor_private_review, "datetime", Clock)
    real = httpx.Client

    def handler(request):
        calls.append((request.method, str(request.url)))
        return page(status=mocked["status"])

    monkeypatch.setattr(teamtailor_private_review.httpx, "Client", lambda **kw: real(
        transport=httpx.MockTransport(handler), **kw,
    ))
    args = [
        "review-teamtailor-exact", "--database", str(db), "--profile-id", profile,
        "--client-id", brief.client_id, "--posting-url", URL,
    ]
    assert headcountlabs_verify.main(args) == 2
    allow(monkeypatch)
    assert headcountlabs_verify.main([*args[:4], "0" * 16, *args[5:]]) == 2
    assert headcountlabs_verify.main(args[:-1] + [URL + "?ref=x"]) == 2
    assert calls == []
    assert headcountlabs_verify.main(args) == 0
    assert calls == [("GET", URL)]
    observed = store.read(as_of=NOW)
    assert len(observed) == 1 and observed[0].canonical_url == URL
    assert observed[0].provider == "teamtailor" and observed[0].provider_posting_id == POST
    assert observed[0].original_publication_verified is observed[0].application_acceptance_verified is False
    assert observed[0].advertised_at == NOW - timedelta(hours=1)
    assert deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=NOW)["items"][0]["application_link"] == URL
    mocked.update(now=NOW + timedelta(minutes=1), status=429)
    assert headcountlabs_verify.main(args) == 2
    assert store.read(as_of=mocked["now"]) == observed
    mocked.update(now=NOW + timedelta(minutes=2), status=410)
    assert headcountlabs_verify.main(args) == 0
    assert store.read(as_of=mocked["now"]) == []
    mocked.update(now=NOW + timedelta(minutes=3), status=200)
    assert headcountlabs_verify.main(args) == 0
    assert store.read(as_of=mocked["now"]) == []
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert URL not in c.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE query_id=?", (profile,),
        ).fetchone()[0]
    text = capsys.readouterr().out
    assert "private_review_available" in text and URL not in text and brief.client_id not in text


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("change", [
    {"datePosted": NOW.date().isoformat()},
    {"datePosted": (NOW + timedelta(minutes=1)).isoformat()},
    {"datePosted": (NOW - timedelta(days=4)).isoformat()},
    {"identifier": {"value": "another"}},
    {"identifier": {"value": True}},
    {"url": "https://external.invalid"},
    {"directApply": False},
    {"jobLocationType": "HYBRID"},
    {"applicantLocationRequirements": {"@type": "Country", "name": "Slovenia"}},
    {"applicantLocationRequirements": {"@type": "AdministrativeArea", "name": "Europe"}},
    {"title": "Payroll Supervisor"},
    {"description": "<p>Must work in our office every Monday.</p>"},
])
def test_unproven_teamtailor_signals_do_not_reach_review(registration, monkeypatch, change):  # noqa: F811
    repo, db, brief, profile = registration
    allow(monkeypatch)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        detail = {**DETAIL, **change}
        return page(detail, published=detail["datePosted"])

    assert manual(db, brief, profile, handler)["status"] in {"held", "unavailable"}
    assert calls == [URL]
    assert DeferredReviewStore(repo, profile_id=profile, key=KEY).read(as_of=NOW) == []


@pytest.mark.parametrize("backend", ["sqlite"])
def test_teamtailor_conflicting_date_and_second_job_hold_prior_without_refresh(registration, monkeypatch):  # noqa: F811
    repo, db, brief, profile = registration
    allow(monkeypatch)
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    assert manual(db, brief, profile, lambda _: page())["status"] == "private_review_available"
    prior = store.read(as_of=NOW)
    for response in (
        page(published=(NOW - timedelta(hours=2)).isoformat()),
        page(modified=(NOW + timedelta(minutes=5)).isoformat()),
        page(extra='<script type="application/ld+json">' + json.dumps({**DETAIL, "identifier": {"value":"9"}}) + '</script>'),
        page(extra='<link rel="canonical" href="https://external.invalid/another">'),
        page(status=404),
        httpx.Response(302, headers={"Location": "https://external.invalid"}),
    ):
        calls = []

        def handler(request, response=response, calls=calls):
            calls.append(str(request.url))
            return response

        assert manual(db, brief, profile, handler, now=NOW + timedelta(minutes=1))["status"] == "unavailable"
        assert calls == [URL]
        assert store.read(as_of=NOW + timedelta(minutes=1)) == prior


@pytest.mark.parametrize("backend", ["sqlite"])
def test_teamtailor_explicit_country_and_date_not_modified_at(registration, monkeypatch):  # noqa: F811
    _, _, brief, _ = registration
    allow(monkeypatch)
    eu = brief.model_copy(deep=True)
    eu.target_market.countries = {"PL"}
    detail = {
        **DETAIL, "jobLocation": [{"address": {"addressCountry": "PL"}}, {"address": {"addressCountry": "SI"}}],
        "applicantLocationRequirements": {"@type": "Country", "name": "Slovenia"},
    }
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(detail))) as client:
        status, evidence, count = teamtailor_private_review.observe_exact_teamtailor_review(
            posting_url=URL, brief=eu, now=NOW, client=client,
        )
    assert (status, evidence, count) == ("held", None, 1)
    eu.target_market.countries = {"SI"}
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(detail))) as client:
        status, evidence, count = teamtailor_private_review.observe_exact_teamtailor_review(
            posting_url=URL, brief=eu, now=NOW, client=client,
        )
    assert (status, count) == ("review", 1)
    assert evidence.countries_matching_scope == ("SI",)
    old = (NOW - timedelta(days=4)).isoformat()
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(
        {**detail, "datePosted": old}, published=old, modified=NOW.isoformat(),
    ))) as client:
        assert teamtailor_private_review.observe_exact_teamtailor_review(
            posting_url=URL, brief=eu, now=NOW, client=client,
        ) == ("held", None, 1)


@pytest.mark.parametrize("backend", ["sqlite"])
def test_scoped_run_once_teamtailor_no_board_admission(registration, monkeypatch, tmp_path, capsys):  # noqa: F811
    from job_scout import headcountlabs, source_discovery
    from job_scout.storage.source_discovery import SourceDiscoveryStore

    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    value = record()
    value["postings"][0]["application_url"]["value"] = URL + "/applications/new"
    calls = []
    real = httpx.Client
    runner = headcountlabs.HeadcountLabsDiscovery
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")

    def employer(request):
        calls.append(str(request.url))
        if str(request.url) == URL:
            return page()
        assert request.url.host == "api.headcountlabs.com"
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [value], "next_cursor": None})

    def make_runner(client, discovery_store, **kwargs):
        return runner(client, discovery_store, **kwargs, us_brief=brief, delay_seconds=0, clock=lambda: NOW)

    with real(transport=httpx.MockTransport(employer)) as client:
        ingested = runner(client, SourceDiscoveryStore(repo)).ingest_records(
            [value], region="us", allowed_countries={"US"}, brief=brief,
            base_target_identities=set(), observed_at=NOW, query_id="fixture", snapshot_id="fixture",
        )
        lead = ingested["_leads"][0]
        assert lead.ats_candidate is None and lead.rejection_reason == "unsupported_source"
        assert lead.private_review_url == URL and ingested["new_targets"] == 0
        headcountlabs_verify.persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client, approved_companies={},
            deferred_review_store=store,
        )
        assert calls == []
        allow(monkeypatch)
        headcountlabs_verify.persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client, approved_companies={},
        )
        assert calls == []

    monkeypatch.setattr(headcountlabs, "load_us_brief", lambda: brief)
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kw: real(
        transport=httpx.MockTransport(employer), **kw,
    ))
    result = source_discovery.run_once(
        database=db, base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path / "teamtailor-report.json", max_health_checks=12, enable_headcountlabs=True,
        now=NOW, headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        deferred_review_binding=(brief.client_id, profile, KEY),
    )
    assert sum(url == URL for url in calls) == 1
    report = result["headcountlabs"]
    assert report["employer_requests_sent"] == 1
    assert report["verified_jobs"] == report["persisted_jobs"] == 0
    assert len(store.read(as_of=NOW)) == 1 and store.read(as_of=NOW)[0].canonical_url == URL
    assert URL not in (tmp_path / "teamtailor-report.json").read_text()
    assert URL not in capsys.readouterr().out
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not c.execute(
            "SELECT target_identity FROM source_discovery_targets WHERE target_identity=?",
            (f"teamtailor:{BOARD}",),
        ).fetchone()


@pytest.mark.parametrize("backend", ["sqlite"])
def test_automatic_teamtailor_exact_negative_slug_id_and_throttle(registration, monkeypatch):  # noqa: F811
    repo, _db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    old = GemReviewEvidence(
        board=BOARD, provider_posting_id=POST, canonical_url=f"https://jobs.gem.com/{BOARD}/{POST}",
        title="Software Engineer", employer="Gem fixture", client_id=brief.client_id,
        brief_sha256=_stable_brief_fingerprint(brief), region="us", countries_matching_scope=("US",),
        observed_at=NOW, advertised_at=NOW, expires_at=NOW + timedelta(hours=6),
    )
    store.stash(brief=brief, items=(old,), withdrawn=(), observed_at=NOW)
    allow(monkeypatch)
    calls = []
    state = {"status": 200}

    def handler(req):
        calls.append(str(req.url))
        return page(status=state["status"])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        throttled = set()
        def run(records, at=NOW, selected_brief=brief):
            leads = [extract_headcountlabs_lead(
                v, region="us", allowed_countries={"US"}, brief=selected_brief,
            ) for v in records]
            return headcountlabs_verify.persist_admitted_verified_leads(
                leads, repository=repo, brief=selected_brief, now=at,
                client=client, approved_companies={}, deferred_review_store=store,
                private_review_throttled_sources=throttled,
            )

        exact = record()
        wrong = record("wrong", token="999")
        wrong["postings"][0]["latest_application_check"] = {"result": "closed"}
        mismatched = record("different")
        mismatched["postings"][0]["application_url"]["value"] = URL.replace("software-engineer", "another-slug")
        run([wrong, mismatched])
        assert calls == []
        assert run([exact])["private_deferred_review_stored"] == 1
        assert len(store.read(as_of=NOW)) == 2 and calls == [URL]
        run([wrong], NOW + timedelta(minutes=1))
        assert len(store.read(as_of=NOW + timedelta(minutes=1))) == 2
        closed = record("closed", url=URL.replace("software-engineer", "new-slug"))
        closed["postings"][0]["latest_application_check"] = {"result": "closed"}
        run([closed], NOW + timedelta(minutes=2), brief.model_copy(update={"target_roles": ["Backend Engineer"]}))
        assert len(store.read(as_of=NOW + timedelta(minutes=2))) == 2
        run([exact, closed], NOW + timedelta(minutes=3))
        assert store.read(as_of=NOW + timedelta(minutes=3)) == [old] and calls == [URL]
        state["status"] = 429
        peer = record("peer", url=URL.replace(POST, "654321"), token="654321")
        result = run([exact, exact, peer], NOW + timedelta(minutes=4))
        assert result["employer_requests_sent"] == 1 and result["retry_required"] == 2
        assert result["duplicate_leads"] == 1
        assert run([peer], NOW + timedelta(minutes=5))["employer_requests_sent"] == 0
        assert calls == [URL, URL]


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("relative", [False, True])
def test_exact_teamtailor_transient_publication_capture(registration, monkeypatch, relative):  # noqa: F811
    """Synthetic positive: candidate observation, not form acceptance or real yield."""
    repo, _, brief, _ = registration
    allow(monkeypatch)
    expected = URL + "/applications/new"
    href = expected if not relative else f"/jobs/{POST}-software-engineer/applications/new"
    calls, captured = [], []

    def handler(request):
        calls.append((request.method, str(request.url)))
        return page(extra=f'<a href="{href}">Apply</a>')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = teamtailor_private_review.observe_exact_teamtailor_review(
            posting_url=URL, brief=brief, now=NOW, client=client,
            capture_publication=captured.append,
        )
    assert result[0] == "review" and result[2] == 1
    assert calls == [("GET", URL)]
    assert len(captured) == 1
    proof_candidate = captured[0]
    assert proof_candidate.published_at == NOW - timedelta(hours=1)
    assert proof_candidate.modified_at == proof_candidate.observed_at == NOW
    assert proof_candidate.application_url == expected
    assert proof_candidate.job.source_board_id == BOARD
    assert proof_candidate.job.source_job_id == POST
    assert proof_candidate.job.posted_at == proof_candidate.published_at
    assert proof_candidate.job.raw_metadata["review_only"] is True
    assert result[1].application_acceptance_verified is False
    assert result[1].original_publication_verified is False
    with repo.connect() as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("extra", [
    "",
    '<a href="https://foreign.invalid/jobs/123456-software-engineer/applications/new">Apply</a>',
    f'<a href="{URL.replace(BOARD, "other")}/applications/new">Apply</a>',
    f'<a href="{URL.replace(POST, "99")}/applications/new">Apply</a>',
    f'<a href="{URL}/applications/new?token=unknown">Apply</a>',
    f'<a href="{URL}/applications%2fnew">Apply</a>',
    f'<a href="{URL.replace("https://", "//")}/applications/new">Apply</a>',
    f'<base href="https://foreign.invalid"><a href="/jobs/{POST}-software-engineer/applications/new">Apply</a>',
])
def test_teamtailor_missing_or_unsafe_application_anchor_stays_review_only(registration, monkeypatch, extra):  # noqa: F811
    _, _, brief, _ = registration
    allow(monkeypatch)
    captured = []
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(extra=extra))) as client:
        state, evidence, count = teamtailor_private_review.observe_exact_teamtailor_review(
            posting_url=URL, brief=brief, now=NOW, client=client,
            capture_publication=captured.append,
        )
    assert (state, count) == ("review", 1)
    assert evidence.application_acceptance_verified is False
    assert captured == []


@pytest.mark.parametrize("backend", ["sqlite"])
def test_teamtailor_archived_stale_publication_recent_edit_pattern_stays_held(registration, monkeypatch):  # noqa: F811
    """Reproduce the archived old datePosted/new modified-time pattern with synthetic identity."""
    _, _, brief, _ = registration
    allow(monkeypatch)
    old = (NOW - timedelta(days=15)).isoformat()
    captured = []
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(
        {**DETAIL, "datePosted": old}, published=old, modified=NOW.isoformat(),
        extra=f'<a href="{URL}/applications/new">Apply</a>',
    ))) as client:
        state = teamtailor_private_review.observe_exact_teamtailor_review(
            posting_url=URL, brief=brief, now=NOW, client=client,
            capture_publication=captured.append,
        )
    assert state == ("held", None, 1)
    assert captured == []


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("change", [
    {"datePosted": (NOW - timedelta(hours=1)).strftime("%Y-%m-%d")},
    {"datePosted": (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")},
    {"identifier": {"value": "87654"}},
    {"applicantLocationRequirements": {"@type": "Country", "name": "Poland"}},
    {"title": "Warehouse Assistant"},
    {"validThrough": (NOW - timedelta(minutes=1)).isoformat()},
])
def test_teamtailor_transient_capture_cannot_bypass_existing_gates(registration, monkeypatch, change):  # noqa: F811
    _, _, brief, _ = registration
    allow(monkeypatch)
    captured = []
    detail = {**DETAIL, **change}
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(
        detail, published=detail["datePosted"], extra=f'<a href="{URL}/applications/new">Apply</a>',
    ))) as client:
        status, evidence, requests = teamtailor_private_review.observe_exact_teamtailor_review(
            posting_url=URL, brief=brief, now=NOW, client=client,
            capture_publication=captured.append,
        )
    assert status in {"held", "unavailable"}
    assert evidence is None and requests == 1 and captured == []
