from datetime import timedelta

import httpx
import pytest
from test_deferred_review_evidence import _ashby
from test_headcountlabs_verify import NOW
from test_workable_private_review import KEY, registration  # noqa: F401

from job_scout import gem_private_review, headcountlabs_verify
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.review_evidence import deferred_ashby_evidence
from job_scout.review_snapshot import deferred_review_snapshot

URL = "https://jobs.gem.com/gem-fixture/post_001"
API = "https://api.gem.com/job_board/v0/gem-fixture/job_posts/post_001"
PAYLOAD = {
    "id": "post_001", "internal_job_id": "job_001", "requisition_id": "R001",
    "absolute_url": URL, "title": "Senior Software Engineer",
    "location_type": "remote", "location": {"name": "United States - Remote"},
    "content": "<p>Develop production software. All team sessions are virtual.</p>",
    "created_at": (NOW - timedelta(hours=2)).isoformat(),
    "first_published_at": (NOW - timedelta(hours=1)).isoformat(),
    "updated_at": NOW.isoformat(),
}


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_gem_exact_cli_reuses_encrypted_review_and_holds_exact_closure(registration, monkeypatch, capsys):  # noqa: F811
    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    old = deferred_ashby_evidence(extract_headcountlabs_lead(
        _ashby(1), region="us", allowed_countries={"US"}, brief=brief,
    ), brief, observed_at=NOW)
    assert old is not None
    assert store.stash(brief=brief, items=(old,), withdrawn=(), observed_at=NOW) == 1

    mocked = {"status": 200, "body": PAYLOAD}
    calls = []
    real = httpx.Client

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(mocked["status"], json=mocked["body"])

    monkeypatch.setattr(gem_private_review.httpx, "Client", lambda **kw: real(
        transport=httpx.MockTransport(handler), **kw,
    ))
    argv = [
        "review-gem-exact", "--database", str(db), "--profile-id", profile,
        "--client-id", brief.client_id, "--posting-url", URL,
    ]
    from datetime import datetime as RealDateTime
    at = {"now": NOW + timedelta(minutes=1)}

    class Clock(RealDateTime):
        @classmethod
        def now(cls, _tz=None):
            return at["now"]

    monkeypatch.setattr(gem_private_review, "datetime", Clock)
    assert headcountlabs_verify.main(argv) == 2
    assert calls == []
    monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"}))
    assert headcountlabs_verify.main(argv[:-1] + [URL.replace("gem-fixture", "unapproved")]) == 2
    assert headcountlabs_verify.main([*argv[:4], "0" * 16, *argv[5:]]) == 2
    assert calls == []
    assert headcountlabs_verify.main(argv) == 0
    assert calls == [API]
    received = next(item for item in store.read(as_of=at["now"]) if item.provider == "gem")
    assert received.original_publication_verified is False
    assert received.application_acceptance_verified is False
    assert received.advertised_at == NOW - timedelta(hours=1)
    assert received.canonical_url == URL
    view = deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=at["now"])
    assert {item["application_link"] for item in view["items"]} == {URL, old.canonical_url}
    assert headcountlabs_verify.main(argv) == 0
    assert next(item for item in store.read(as_of=at["now"]) if item.provider == "gem") == received
    mocked["status"] = 429
    at["now"] += timedelta(minutes=1)
    assert headcountlabs_verify.main(argv) == 2
    assert len(store.read(as_of=at["now"])) == 2
    mocked["status"] = 410
    at["now"] += timedelta(minutes=1)
    assert headcountlabs_verify.main(argv) == 0
    assert store.read(as_of=at["now"]) == [old]
    mocked["status"] = 200
    at["now"] += timedelta(minutes=1)
    assert headcountlabs_verify.main(argv) == 0
    assert store.read(as_of=at["now"]) == [old]
    text = capsys.readouterr().out
    assert "private_review_available" in text and URL not in text and brief.client_id not in text
    assert "Senior Software Engineer" not in text
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert URL not in c.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE query_id=?", (profile,),
        ).fetchone()[0]


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("change", [
    {"first_published_at": (NOW - timedelta(hours=73)).isoformat()},
    {"first_published_at": NOW.date().isoformat()},
    {"first_published_at": (NOW + timedelta(minutes=1)).isoformat()},
    {"first_published_at": None},
    {"updated_at": (NOW - timedelta(hours=4)).isoformat()},
    {"created_at": (NOW - timedelta(hours=73)).isoformat()},
    {"created_at": (NOW + timedelta(minutes=5)).isoformat()},
    {"title": "Payroll Supervisor"},
    {"location_type": "hybrid"},
    {"location": {"name": "Canada"}},
    {"content": "<p>You must travel to our office every Monday.</p>"},
    {"content": ""},
    {"absolute_url": URL + "/apply"},
    {"id": "another"},
    {"internal_job_id": None},
])
def test_bad_gem_observation_never_reaches_review(registration, monkeypatch, change):  # noqa: F811
    repo, db, brief, profile = registration
    monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"}))
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={**PAYLOAD, **change})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        response = gem_private_review.run_manual_gem_review(
            database=db, client_id=brief.client_id, profile_id=profile, posting_url=URL,
            now=NOW, http_client=client,
        )
    assert response["status"] in {"held", "unavailable"}
    assert calls == [API]
    assert deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=NOW)["items"] == []


@pytest.mark.parametrize("backend", ["sqlite"])
def test_catalog_closure_and_replay_are_provider_scoped(registration, monkeypatch):  # noqa: F811
    from job_scout.domain.models import Job

    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    old = deferred_ashby_evidence(extract_headcountlabs_lead(
        _ashby(1), region="us", allowed_countries={"US"}, brief=brief,
    ), brief, observed_at=NOW)
    assert old is not None
    assert store.stash(brief=brief, items=(old,), withdrawn=(), observed_at=NOW) == 1
    # Gem can use the same visible board/token without adopting an Ashby hold.
    board, post = old.board, str(old.provider_posting_id)
    exact_url = f"https://jobs.gem.com/{board}/{post}"
    payload = {**PAYLOAD, "absolute_url": exact_url, "id": post}
    monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({board}))
    with httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json=payload),
    )) as client:
        assert gem_private_review.run_manual_gem_review(
            database=db, client_id=brief.client_id, profile_id=profile, posting_url=exact_url,
            now=NOW, http_client=client,
        )["status"] == "private_review_available"
        assert len(store.read(as_of=NOW)) == 2
        # Synthetic preexisting catalog data is never written by the manual command.
        repo.upsert_jobs([Job(
            id="fixture-gem-catalog", source="gem", source_job_id=post,
            source_board_id=board, title="Senior Software Engineer", company="Fixture",
            job_url=exact_url, canonical_url=exact_url, content_fingerprint="fixture",
            discovered_at=NOW, last_seen_at=NOW,
        )])
        with repo.connect() as conn:
            conn.execute("UPDATE jobs SET lifecycle='possibly_closed' WHERE id=?", ("fixture-gem-catalog",))
        assert store.read(as_of=NOW) == [old]
        assert gem_private_review.run_manual_gem_review(
            database=db, client_id=brief.client_id, profile_id=profile, posting_url=exact_url,
            now=NOW + timedelta(minutes=1), http_client=client,
        )["status"] == "held"
        with repo.connect() as conn:
            conn.execute("UPDATE jobs SET lifecycle='seen' WHERE id=?", ("fixture-gem-catalog",))
        assert store.read(as_of=NOW + timedelta(minutes=1)) == [old]


@pytest.mark.parametrize("backend", ["sqlite"])
def test_duplicate_keys_and_redirect_do_not_store_or_follow(registration, monkeypatch):  # noqa: F811
    import json

    repo, db, brief, profile = registration
    monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"}))
    for response in (
        httpx.Response(302, headers={"Location": "https://external.invalid/"}),
        httpx.Response(200, headers={"Content-Type": "application/json"},
                       content=json.dumps(PAYLOAD)[:-1] + ', "id": "wrong"}'),
    ):
        calls = []

        def handler(request, observed=calls, reply=response):
            observed.append(str(request.url))
            return reply

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            assert gem_private_review.run_manual_gem_review(
                database=db, client_id=brief.client_id, profile_id=profile, posting_url=URL,
                now=NOW, http_client=client,
            )["status"] == "unavailable"
        assert calls == [API]
        assert not DeferredReviewStore(repo, profile_id=profile, key=KEY).read(as_of=NOW)


@pytest.mark.parametrize("backend", ["sqlite"])
def test_real_scoped_discovery_reuses_manual_observer_without_board_admission(
    registration, monkeypatch, tmp_path, capsys,  # noqa: F811
):
    from pathlib import Path

    from test_headcountlabs_verify import _hcl_record

    from job_scout import headcountlabs, source_discovery
    from job_scout.storage.source_discovery import SourceDiscoveryStore

    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    record = _hcl_record("gem-fixture", URL, "gem", source_posting_id="post_001")
    calls = []
    real = httpx.Client
    runner = headcountlabs.HeadcountLabsDiscovery
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")

    def employer(request):
        calls.append(str(request.url))
        if str(request.url) == API:
            return httpx.Response(200, json=PAYLOAD)
        assert request.url.host == "api.headcountlabs.com"
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [record], "next_cursor": None})

    def make_runner(client, discovery_store, **kwargs):
        return runner(
            client, discovery_store, **kwargs, us_brief=brief, delay_seconds=0, clock=lambda: NOW,
        )

    # Exact source extraction preserves private evidence but never creates a
    # canonical ATS candidate or secondary board-admission record.
    with real(transport=httpx.MockTransport(employer)) as client:
        result = runner(client, SourceDiscoveryStore(repo)).ingest_records(
            [record], region="us", allowed_countries={"US"}, brief=brief,
            base_target_identities=set(), observed_at=NOW, query_id="fixture", snapshot_id="fixture",
        )
        lead = result["_leads"][0]
        assert lead.ats_candidate is None and lead.rejection_reason == "unsupported_source"
        assert lead.private_review_url == URL and result["new_targets"] == 0
        headcountlabs_verify.persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client, approved_companies={},
            deferred_review_store=store,
        )
        assert calls == []  # empty account approval
        monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"}))
        headcountlabs_verify.persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client, approved_companies={},
        )
        assert calls == []  # no explicit store even with approved account

    monkeypatch.setattr(headcountlabs, "load_us_brief", lambda: brief)
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kw: real(
        transport=httpx.MockTransport(employer), **kw,
    ))
    result = source_discovery.run_once(
        database=db, base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path / "gem-report.json", max_health_checks=12, enable_headcountlabs=True,
        now=NOW, headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {
            "discover": lambda self, **_: {"queries_failed": 0},
        })(),
        deferred_review_binding=(brief.client_id, profile, KEY),
    )
    assert sum(url == API for url in calls) == 1
    report = result["headcountlabs"]
    assert report["employer_requests_sent"] == 1
    assert report["verified_jobs"] == report["persisted_jobs"] == 0
    assert len(store.read(as_of=NOW)) == 1 and store.read(as_of=NOW)[0].canonical_url == URL
    assert store.read(as_of=NOW)[0].original_publication_verified is False
    assert URL not in (tmp_path / "gem-report.json").read_text()
    assert URL not in capsys.readouterr().out
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not c.execute(
            "SELECT target_identity FROM source_discovery_targets WHERE target_identity=?",
            ("gem:gem-fixture",),
        ).fetchone()


@pytest.mark.parametrize("backend", ["sqlite"])
def test_gem_automatic_throttle_and_contradictions_hold_without_retry_fanout(
    registration, monkeypatch,  # noqa: F811
):
    from test_headcountlabs_verify import _hcl_record

    repo, _, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({"gem-fixture"}))
    candidate = _hcl_record("gem-first", URL, "gem", source_posting_id="post_001")
    second = _hcl_record("gem-second", URL.replace("post_001", "post_002"), "gem", source_posting_id="post_002")
    wrong = _hcl_record("gem-wrong", URL, "gem", source_posting_id="wrong-id")
    stale = {**candidate, "job_id": "gem-stale", "stale": True}
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(429)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def ingest(records, selected_brief=brief):
            leads = [extract_headcountlabs_lead(
                record, region="us", allowed_countries={"US"}, brief=selected_brief,
            ) for record in records]
            return headcountlabs_verify.persist_admitted_verified_leads(
                leads, repository=repo, brief=selected_brief, now=NOW,
                client=client, approved_companies={}, deferred_review_store=store,
            )
        ingest([candidate], brief.model_copy(update={"target_roles": ["Backend Engineer"]}))
        assert calls == []  # exact registered brief mismatch
        ingest([candidate, stale, wrong])
        assert calls == []  # contradiction for exact same vacancy across index records
        result = ingest([candidate, candidate, second, wrong])
        assert calls == [API]
        assert result["employer_requests_sent"] == 1 and result["retry_required"] == 2
        assert result["duplicate_leads"] == 1
    assert store.read(as_of=NOW) == []


@pytest.mark.parametrize("backend", ["sqlite"])
def test_gem_trusted_negative_only_withdraws_exact_card_not_ashby(registration, monkeypatch):  # noqa: F811
    from test_headcountlabs_verify import _hcl_record

    repo, _, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    ashby = deferred_ashby_evidence(extract_headcountlabs_lead(
        _ashby(1), region="us", allowed_countries={"US"}, brief=brief,
    ), brief, observed_at=NOW)
    assert ashby is not None
    store.stash(brief=brief, items=(ashby,), withdrawn=(), observed_at=NOW)
    board, token = ashby.board, str(ashby.provider_posting_id)
    url = f"https://jobs.gem.com/{board}/{token}"
    record = _hcl_record("gem-exact", url, "gem", source_posting_id=token)
    monkeypatch.setattr(gem_private_review, "GEM_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({board}))
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={**PAYLOAD, "absolute_url": url, "id": token})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def run(rec, at, selected_brief=brief):
            lead = extract_headcountlabs_lead(rec, region="us", allowed_countries={"US"}, brief=selected_brief)
            return headcountlabs_verify.persist_admitted_verified_leads(
                [lead], repository=repo, brief=selected_brief, now=at,
                client=client, approved_companies={}, deferred_review_store=store,
            )
        assert run(record, NOW)["private_deferred_review_stored"] == 1
        assert len(store.read(as_of=NOW)) == 2 and len(calls) == 1
        unknown = {**record, "currentness": "unknown"}
        run(unknown, NOW + timedelta(minutes=1))
        assert len(store.read(as_of=NOW + timedelta(minutes=1))) == 2
        wrong = _hcl_record("gem-wrong", url, "gem", source_posting_id="different")
        wrong["postings"][0]["latest_application_check"] = {"result": "closed"}
        run(wrong, NOW + timedelta(minutes=2))
        assert len(store.read(as_of=NOW + timedelta(minutes=2))) == 2
        closed = _hcl_record("gem-closed", url, "gem", source_posting_id=token)
        closed["postings"][0]["latest_application_check"] = {"result": "closed"}
        run(closed, NOW + timedelta(minutes=3), brief.model_copy(update={"target_roles": ["Backend Engineer"]}))
        assert len(store.read(as_of=NOW + timedelta(minutes=3))) == 2
        assert run(closed, NOW + timedelta(minutes=4))["employer_requests_sent"] == 0
        assert store.read(as_of=NOW + timedelta(minutes=4)) == [ashby] and len(calls) == 1
        run(record, NOW + timedelta(minutes=5))
        assert store.read(as_of=NOW + timedelta(minutes=5)) == [ashby]
