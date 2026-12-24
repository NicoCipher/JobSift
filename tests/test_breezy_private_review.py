import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_headcountlabs_verify import NOW, _hcl_record
from test_workable_private_review import KEY, registration  # noqa: F401

from job_scout import breezy_private_review, headcountlabs_verify
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.review_evidence import GemReviewEvidence, _stable_brief_fingerprint
from job_scout.review_snapshot import deferred_review_snapshot

BOARD = "breezy-fixture"
POST = "0abc12345678"
URL = f"https://{BOARD}.breezy.hr/p/{POST}-software-engineer"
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
        + f'<a href="{link if link is not None else URL + "/apply"}">Apply</a>'
    )
    return httpx.Response(status, text=body, headers=headers or {"Content-Type": "text/html"})


def allow(monkeypatch, board=BOARD):
    monkeypatch.setattr(breezy_private_review, "BREEZY_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({board}))


def manual(db, brief, profile, handler, *, url=URL, now=NOW):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return breezy_private_review.run_manual_breezy_review(
            database=db, client_id=brief.client_id, profile_id=profile, posting_url=url, now=now, http_client=client,
        )


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_manual_exact_breezy_cli_replays_and_never_writes_inventory(registration, monkeypatch, capsys):  # noqa: F811
    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    calls = []
    mocked = {"now": NOW, "status": 200}

    class Clock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return mocked["now"]

    monkeypatch.setattr(breezy_private_review, "datetime", Clock)
    real_client = httpx.Client

    def handler(req):
        calls.append((req.method, str(req.url)))
        return page(status=mocked["status"])

    monkeypatch.setattr(breezy_private_review.httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(handler), **kw,
    ))
    args = [
        "review-breezy-exact", "--database", str(db), "--profile-id", profile,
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
    assert received[0].provider == "breezy" and str(received[0].provider_posting_id) == POST
    assert received[0].original_publication_verified is False
    assert received[0].application_acceptance_verified is False
    assert received[0].advertised_source == "breezy_public_page_date_posted_unverified_parent"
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
    {"datePosted": None, "published_date": NOW.isoformat()},
    {"identifier": None}, {"identifier": None, "url": None},
    {"datePosted": (NOW - timedelta(hours=73)).isoformat()},
    {"datePosted": (NOW + timedelta(minutes=2)).isoformat()},
    {"validThrough": (NOW - timedelta(hours=1)).isoformat()},
    {"identifier": {"value": "another"}}, {"identifier": {"value": 123}},
    {"url": "https://example.invalid/another"},
    {"title": "Payroll Supervisor"}, {"jobLocationType": "HYBRID"},
    {"jobLocationType": None}, {"jobLocationType": ["TELECOMMUTE"]},
    {"applicantLocationRequirements": [{"@type": "Country", "name": "United States"}] * 41},
    {"applicantLocationRequirements": {"@type": "Country", "name": "Canada"}},
    {"description": "<p>Must work in our office every Monday.</p>"}, {"description": ""},
])
def test_bad_breezy_detail_never_reaches_review(registration, monkeypatch, change):  # noqa: F811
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
def test_breezy_transient_or_ambiguous_detail_preserves_existing_card(registration, monkeypatch):  # noqa: F811
    repo, db, brief, profile = registration
    allow(monkeypatch)
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    assert manual(db, brief, profile, lambda _: page())["status"] == "private_review_available"
    first = store.read(as_of=NOW)
    duplicated = '<script type="application/ld+json">' + json.dumps(DETAIL)[:-1] + ', "identifier": {}}</script>'
    for response in (
        page({"@type": "JobPosting", "identifier": {"value": POST}}),
        page(link="https://external.invalid/apply"),
        page(link=URL.replace(POST, "0abcd2345678") + "/apply"),
        page(status=404),
        page(status=403, headers={"Retry-After": "120"}),
        httpx.Response(302, headers={"Location": "https://external.invalid"}),
        httpx.Response(200, text=duplicated, headers={"Content-Type": "text/html"}),
        httpx.Response(
            200, text='<script type="application/ld+json">' + json.dumps(DETAIL)
            + f'</script><a href="https://evil.invalid" href="{URL}/apply">Apply</a>',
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


def record(job_id="breezy-one", url=URL, post=POST):
    value = _hcl_record(job_id, url, "breezy", source_posting_id=post)
    value["postings"][0]["application_url"]["value"] = url + "/apply"
    return value


@pytest.mark.parametrize("backend", ["sqlite"])
def test_real_scoped_discovery_private_breezy_no_board_admission(registration, monkeypatch, tmp_path, capsys):  # noqa: F811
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
        output=tmp_path / "breezy-report.json", max_health_checks=12, enable_headcountlabs=True,
        now=NOW, headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        deferred_review_binding=(brief.client_id, profile, KEY),
    )
    assert sum(url == URL for url in calls) == 1
    report = result["headcountlabs"]
    assert report["employer_requests_sent"] == 1
    assert report["verified_jobs"] == report["persisted_jobs"] == 0
    assert len(store.read(as_of=NOW)) == 1 and store.read(as_of=NOW)[0].canonical_url == URL
    assert URL not in (tmp_path / "breezy-report.json").read_text()
    assert URL not in capsys.readouterr().out
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not c.execute(
            "SELECT target_identity FROM source_discovery_targets WHERE target_identity=?",
            (f"breezy:{BOARD}",),
        ).fetchone()


@pytest.mark.parametrize("backend", ["sqlite"])
def test_breezy_slug_replay_and_tombstone_protect_peer_provider(registration, monkeypatch):  # noqa: F811
    repo, _, brief, profile = registration
    allow(monkeypatch)
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    peer = GemReviewEvidence(
        board=BOARD, provider_posting_id=POST, canonical_url=f"https://jobs.gem.com/{BOARD}/{POST}",
        title="Senior Software Engineer", employer="Fixture", client_id=brief.client_id,
        brief_sha256=_stable_brief_fingerprint(brief), region="us", countries_matching_scope=("US",),
        observed_at=NOW, advertised_at=NOW-timedelta(hours=1), expires_at=NOW+timedelta(hours=1),
    )
    store.stash(brief=brief, items=(peer,), withdrawn=(), observed_at=NOW)
    second_slug = URL.replace("software-engineer", "developer")
    calls = []
    state = {"status": 200}

    def handler(req):
        url = str(req.url)
        calls.append(url)
        return page(link=url + "/apply", status=state["status"])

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
        wrong = record("wrong", post="wrong-id")
        wrong["postings"][0]["latest_application_check"] = {"result": "closed"}
        mismatched = record("mismatched")
        mismatched["postings"][0]["application_url"]["value"] = second_slug + "/apply"
        run([wrong, mismatched])
        assert calls == []
        assert run([exact])["private_deferred_review_stored"] == 1
        before = store.read(as_of=NOW)
        assert len(before) == 2 and calls == [URL]
        alternate = record("alternate", url=second_slug)
        # Same code and different friendly slug cannot duplicate or refresh the card.
        run([alternate], NOW + timedelta(minutes=1))
        assert store.read(as_of=NOW + timedelta(minutes=1)) == before
        run([wrong], NOW + timedelta(minutes=2))
        assert store.read(as_of=NOW + timedelta(minutes=2)) == before
        closed = record("closed", url=second_slug)
        closed["postings"][0]["latest_application_check"] = {"result": "closed"}
        run([closed], NOW + timedelta(minutes=3), brief.model_copy(update={"target_roles": ["Backend Engineer"]}))
        assert store.read(as_of=NOW + timedelta(minutes=3)) == before
        # Exact closure through another slug blocks the original slug too, not a Gem peer.
        run([exact, closed], NOW + timedelta(minutes=4))
        assert store.read(as_of=NOW + timedelta(minutes=4)) == [peer]
        assert calls == [URL, second_slug]
        run([alternate], NOW + timedelta(minutes=5))
        assert store.read(as_of=NOW + timedelta(minutes=5)) == [peer]
        assert calls == [URL, second_slug, second_slug]
        state["status"] = 429
        other_post = "0abc12345679"
        other_url = URL.replace(POST, other_post)
        different = record("different", url=other_url, post=other_post)
        outcome = run([exact, exact, different], NOW + timedelta(minutes=6))
        assert outcome["employer_requests_sent"] == 1 and outcome["retry_required"] == 2
        assert outcome["duplicate_leads"] == 1
        assert run([different], NOW + timedelta(minutes=7))["employer_requests_sent"] == 0
        assert calls == [URL, second_slug, second_slug, URL]


@pytest.mark.parametrize("backend", ["sqlite"])
def test_breezy_structured_url_binding_or_exact_code_required(registration, monkeypatch):  # noqa: F811
    repo, db, brief, profile = registration
    allow(monkeypatch)
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    url_only = {key: value for key, value in DETAIL.items() if key != "identifier"}
    url_only["url"] = URL
    assert manual(db, brief, profile, lambda _: page(url_only))["status"] == "private_review_available"
    prior = store.read(as_of=NOW)
    wrong_slug = URL.replace("software-engineer", "different-role")
    for response in (
        page({**url_only, "url": wrong_slug}),
        page({**url_only, "identifier": {"value": "0abc12345679"}}),
        page({**DETAIL, "url": wrong_slug}),
        httpx.Response(200, text=page().text + f'<link rel="canonical" href="{wrong_slug}">', headers={"Content-Type":"text/html"}),
        httpx.Response(200, text=page().text + f'<link rel="CANONICAL alternate" href="{wrong_slug}">', headers={"Content-Type":"text/html"}),
        httpx.Response(200, text='<h1>Senior Software Engineer</h1>' + f'<a href="{URL}/apply">Apply</a>', headers={"Content-Type":"text/html"}),
    ):
        calls = []
        def handler(req, response=response, calls=calls):
            calls.append(str(req.url))
            return response
        assert manual(db, brief, profile, handler, now=NOW+timedelta(minutes=1))["status"] == "unavailable"
        assert calls == [URL]
        assert store.read(as_of=NOW+timedelta(minutes=1)) == prior


@pytest.mark.parametrize("backend", ["sqlite"])
def test_exact_breezy_observer_accepts_explicit_europe_scope_without_claiming_parent(registration, monkeypatch):  # noqa: F811
    _, _, brief, _ = registration
    allow(monkeypatch)
    eu = brief.model_copy(deep=True)
    eu.target_market.countries = {"PL"}
    detail = {
        **DETAIL, "jobLocation": {"address": {"addressCountry": "PL"}},
        "applicantLocationRequirements": {"@type": "Country", "name": "Poland"},
    }
    with httpx.Client(transport=httpx.MockTransport(lambda _: page(detail))) as client:
        status, evidence, count = breezy_private_review.observe_exact_breezy_review(
            posting_url=URL, brief=eu, now=NOW, client=client,
        )
    assert (status, count) == ("review", 1)
    assert evidence.region == "eu" and evidence.countries_matching_scope == ("PL",)
    assert evidence.original_publication_verified is False
