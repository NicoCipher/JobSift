import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_deferred_review_evidence import _ashby
from test_headcountlabs_verify import NOW, _hcl_record
from test_workable_private_review import KEY, registration  # noqa: F401

from job_scout import headcountlabs_verify, pinpoint_private_review
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.review_evidence import deferred_ashby_evidence
from job_scout.review_snapshot import deferred_review_snapshot

BOARD = "pinpoint-fixture"
POST = "da09d9d9-2981-48d3-bb05-021850c1ba5a"
URL = f"https://{BOARD}.pinpointhq.com/en/postings/{POST}"
DETAIL = {
    "@type": "JobPosting", "identifier": {"value": POST},
    "title": "Senior Software Engineer",
    "description": "<p>Develop software applications. All team sessions are virtual.</p>",
    "datePosted": (NOW - timedelta(hours=1)).isoformat(),
    "jobLocationType": "TELECOMMUTE",
    "jobLocation": {"address": {"addressCountry": "US"}},
    "applicantLocationRequirements": {"@type": "Country", "name": "United States"},
    "validThrough": (NOW + timedelta(days=5)).isoformat(),
}


def page(detail=None, link=None, *, status=200, headers=None):
    detail = DETAIL if detail is None else detail
    body = (
        '<script type="application/ld+json">' + json.dumps(detail) + '</script>'
        + f'<a href="{link if link is not None else URL + "/applications/new"}">Apply</a>'
    )
    return httpx.Response(status, text=body, headers=headers or {"Content-Type": "text/html"})


def allow(monkeypatch, board=BOARD):
    monkeypatch.setattr(pinpoint_private_review, "PINPOINT_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({board}))


def manual(db, brief, profile, handler, *, url=URL, now=NOW):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return pinpoint_private_review.run_manual_pinpoint_review(
            database=db, client_id=brief.client_id, profile_id=profile, posting_url=url, now=now, http_client=client,
        )


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_manual_exact_pinpoint_cli_replays_and_never_writes_inventory(registration, monkeypatch, capsys):  # noqa: F811
    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    calls = []
    mocked = {"now": NOW, "status": 200}

    class Clock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return mocked["now"]

    monkeypatch.setattr(pinpoint_private_review, "datetime", Clock)
    real_client = httpx.Client

    def handler(req):
        calls.append((req.method, str(req.url)))
        return page(status=mocked["status"])

    monkeypatch.setattr(pinpoint_private_review.httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(handler), **kw,
    ))
    args = [
        "review-pinpoint-exact", "--database", str(db), "--profile-id", profile,
        "--client-id", brief.client_id, "--posting-url", URL,
    ]
    assert headcountlabs_verify.main(args) == 2
    allow(monkeypatch)
    assert headcountlabs_verify.main([*args[:4], "0" * 16, *args[5:]]) == 2
    assert headcountlabs_verify.main(args[:-1] + [URL.replace(BOARD, "foreign")]) == 2
    assert headcountlabs_verify.main(args[:-1] + [URL + "?a=1"]) == 2
    assert calls == []
    assert headcountlabs_verify.main(args) == 0
    assert calls == [("GET", URL)]
    received = store.read(as_of=NOW)
    assert len(received) == 1 and received[0].canonical_url == URL
    assert received[0].provider == "pinpoint" and str(received[0].provider_posting_id) == POST
    assert received[0].original_publication_verified is False
    assert received[0].application_acceptance_verified is False
    assert received[0].advertised_source == "pinpoint_public_page_latest_opening_at"
    assert received[0].advertised_at == NOW - timedelta(hours=1)
    assert deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=NOW)["items"][0]["application_link"] == URL
    assert headcountlabs_verify.main(args) == 0
    assert store.read(as_of=NOW) == received
    mocked.update(now=NOW + timedelta(minutes=1), status=429)
    assert headcountlabs_verify.main(args) == 2
    assert store.read(as_of=mocked["now"]) == received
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
    log = capsys.readouterr().out
    assert "private_review_available" in log and URL not in log and brief.client_id not in log


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("change", [
    {"datePosted": NOW.date().isoformat()}, {"datePosted": None},
    {"datePosted": (NOW - timedelta(hours=73)).isoformat()},
    {"datePosted": (NOW + timedelta(minutes=2)).isoformat()},
    {"validThrough": (NOW - timedelta(hours=1)).isoformat()},
    {"identifier": {"value": "another"}}, {"identifier": {"value": 123}},
    {"url": "https://example.invalid/another"},
    {"title": "Payroll Supervisor"}, {"jobLocationType": "HYBRID"},
    {"applicantLocationRequirements": {"@type": "Country", "name": "Canada"}},
    {"description": "<p>Must work in our office every Monday.</p>"}, {"description": ""},
])
def test_bad_pinpoint_detail_never_reaches_review(registration, monkeypatch, change):  # noqa: F811
    repo, db, brief, profile = registration
    allow(monkeypatch)
    calls = []

    def handler(req):
        calls.append(str(req.url))
        return page({**DETAIL, **change})

    result = manual(db, brief, profile, handler)
    assert result["status"] in {"unavailable", "held"}
    assert calls == [URL]
    assert DeferredReviewStore(repo, profile_id=profile, key=KEY).read(as_of=NOW) == []


@pytest.mark.parametrize("backend", ["sqlite"])
def test_pinpoint_transient_or_ambiguous_detail_preserves_existing_card(registration, monkeypatch):  # noqa: F811
    repo, db, brief, profile = registration
    allow(monkeypatch)
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    assert manual(db, brief, profile, lambda _: page())["status"] == "private_review_available"
    first = store.read(as_of=NOW)
    duplicated = '<script type="application/ld+json">' + json.dumps(DETAIL)[:-1] + ', "identifier": {}}</script>'
    for response in (
        page({"@type": "JobPosting", "identifier": {"value": POST}}),
        page(link="https://external.invalid/applications/new"),
        page(link=URL.replace(POST, "01234567-89ab-4cde-8fab-0123456789ab") + "/applications/new"),
        page(status=404),
        page(status=403, headers={"Retry-After": "120"}),
        httpx.Response(302, headers={"Location": "https://external.invalid"}),
        httpx.Response(200, text=duplicated, headers={"Content-Type": "text/html"}),
        httpx.Response(
            200, text='<script type="application/ld+json">' + json.dumps(DETAIL)
            + f'</script><a href="https://evil.invalid" href="{URL}/applications/new">Apply</a>',
            headers={"Content-Type": "text/html"},
        ),
        httpx.Response(200, text="x" * 2_000_001, headers={"Content-Type": "text/html"}),
    ):
        calls = []
        def handler(req, response=response, calls=calls):
            calls.append(str(req.url))
            return response
        assert manual(db, brief, profile, handler, now=NOW + timedelta(minutes=1))["status"] == "unavailable"
        assert calls == [URL]
        assert store.read(as_of=NOW + timedelta(minutes=1)) == first


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("additional", [
    {"@type": ["Thing", "JobPosting"], "identifier": {"value": "different"}},
    {"@type": "https://schema.org/JobPosting", "identifier": {"value": "different"}},
    {"@graph": [{"@type": "WebPage", "mainEntity": {"@type": "JobPosting", "identifier": {"value": "different"}}}]},
    {"@graph": {"@type": "JobPosting", "identifier": {"value": "different"}}},
    {"@graph": [{"@type": "JobPosting", "identifier": {"value": "different"}}]},
])
def test_additional_structured_job_cannot_hide_behind_exact_job(registration, monkeypatch, additional):  # noqa: F811
    repo, db, brief, profile = registration
    allow(monkeypatch)
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    assert manual(db, brief, profile, lambda _: page())["status"] == "private_review_available"
    prior = store.read(as_of=NOW)
    calls = []

    def handler(req):
        calls.append(str(req.url))
        body = page().text + '<script type="application/ld+json">' + json.dumps(additional) + '</script>'
        return httpx.Response(200, text=body, headers={"Content-Type": "text/html"})

    assert manual(db, brief, profile, handler, now=NOW + timedelta(minutes=1))["status"] == "unavailable"
    assert calls == [URL]
    assert store.read(as_of=NOW + timedelta(minutes=1)) == prior


def record(job_id="pinpoint-one", url=URL, post=POST):
    value = _hcl_record(job_id, url, "pinpoint", source_posting_id=post)
    value["postings"][0]["application_url"]["value"] = url + "/applications/new"
    return value


@pytest.mark.parametrize("backend", ["sqlite"])
def test_real_scoped_discovery_private_pinpoint_no_board_admission(registration, monkeypatch, tmp_path, capsys):  # noqa: F811
    from job_scout import headcountlabs, source_discovery
    from job_scout.storage.source_discovery import SourceDiscoveryStore

    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    value = record()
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
        output=tmp_path / "pinpoint-report.json", max_health_checks=12, enable_headcountlabs=True,
        now=NOW, headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        deferred_review_binding=(brief.client_id, profile, KEY),
    )
    assert sum(url == URL for url in calls) == 1
    report = result["headcountlabs"]
    assert report["employer_requests_sent"] == 1
    assert report["verified_jobs"] == report["persisted_jobs"] == 0
    assert len(store.read(as_of=NOW)) == 1 and store.read(as_of=NOW)[0].canonical_url == URL
    assert URL not in (tmp_path / "pinpoint-report.json").read_text()
    assert URL not in capsys.readouterr().out
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not c.execute(
            "SELECT target_identity FROM source_discovery_targets WHERE target_identity=?",
            (f"pinpoint:{BOARD}",),
        ).fetchone()


@pytest.mark.parametrize("backend", ["sqlite"])
def test_automatic_pinpoint_holds_exact_peer_identity_and_throttle(registration, monkeypatch):  # noqa: F811
    repo, _db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    ashby = deferred_ashby_evidence(extract_headcountlabs_lead(
        _ashby(1), region="us", allowed_countries={"US"}, brief=brief,
    ), brief, observed_at=NOW)
    assert ashby is not None
    store.stash(brief=brief, items=(ashby,), withdrawn=(), observed_at=NOW)
    board, token = ashby.board, str(ashby.provider_posting_id)
    url = f"https://{board}.pinpointhq.com/en/postings/{token}"
    allow(monkeypatch, board)
    calls = []
    state = {"status": 200}

    def handler(req):
        calls.append(str(req.url))
        return page({**DETAIL, "identifier": {"value": token}}, link=url + "/applications/new", status=state["status"])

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

        exact = record(url=url, post=token)
        wrong = record("wrong", url=url, post="numeric-requisition")
        wrong["postings"][0]["latest_application_check"] = {"result": "closed"}
        mismatched = record("other", url=url, post=token)
        mismatched["postings"][0]["application_url"]["value"] = URL + "/applications/new"
        run([wrong, mismatched])
        assert calls == []
        assert run([exact])["private_deferred_review_stored"] == 1
        assert len(store.read(as_of=NOW)) == 2 and calls == [url]
        run([wrong], NOW + timedelta(minutes=1))
        assert len(store.read(as_of=NOW + timedelta(minutes=1))) == 2
        closed = record("closed", url=url, post=token)
        closed["postings"][0]["latest_application_check"] = {"result": "closed"}
        run([closed], NOW + timedelta(minutes=2), brief.model_copy(update={"target_roles": ["Backend Engineer"]}))
        assert len(store.read(as_of=NOW + timedelta(minutes=2))) == 2
        run([exact, closed], NOW + timedelta(minutes=3))
        assert store.read(as_of=NOW + timedelta(minutes=3)) == [ashby] and calls == [url]
        # Distinct postings never fan out after provider throttles.
        state["status"] = 429
        peer = record("different", url=f"https://{board}.pinpointhq.com/en/postings/{POST}", post=POST)
        result = run([exact, exact, peer], NOW + timedelta(minutes=4))
        assert result["employer_requests_sent"] == 1 and result["retry_required"] == 2
        assert result["duplicate_leads"] == 1
        # Another Headcount callback shares the provider cooldown for the run.
        assert run([peer], NOW + timedelta(minutes=5))["employer_requests_sent"] == 0
        assert calls == [url, url]


@pytest.mark.parametrize("backend", ["sqlite"])
def test_exact_pinpoint_observer_accepts_explicit_europe_scope_without_claiming_parent(registration, monkeypatch):  # noqa: F811
    _, _, brief, _ = registration
    allow(monkeypatch)
    eu = brief.model_copy(deep=True)
    eu.target_market.countries = {"PL"}
    detail = {
        **DETAIL, "jobLocation": {"address": {"addressCountry": "PL"}},
        "applicantLocationRequirements": {"@type": "Country", "name": "Poland"},
    }
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(detail))) as client:
        status, evidence, count = pinpoint_private_review.observe_exact_pinpoint_review(
            posting_url=URL, brief=eu, now=NOW, client=client,
        )
    assert (status, count) == ("review", 1)
    assert evidence.region == "eu" and evidence.countries_matching_scope == ("PL",)
    assert evidence.original_publication_verified is False
