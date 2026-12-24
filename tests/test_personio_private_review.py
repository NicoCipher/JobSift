"""Synthetic exact Personio evidence via existing private Review; no actual live links."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_workable_private_review import KEY, registration  # noqa: F401

from job_scout import headcountlabs, personio_private_review, source_discovery
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import _europe_rehearsal_brief, persist_admitted_verified_leads
from job_scout.history import source_identity
from job_scout.review_snapshot import deferred_review_snapshot

BOARD = "fixture.jobs.personio.de"
POST = "1234567"
PAGE = f"https://{BOARD}/job/{POST}?language=en"
APPLY = f"https://{BOARD}/job/{POST}/apply?language=en"


def response(*, post=POST, age=1, change=None, detail_change=None, status=200, extra="", country="US", lang="en"):
    country_label = {"US": "United States", "DE": "Germany"}[country]
    published = NOW-timedelta(hours=age)
    public = f"https://{BOARD}/job/{post}?language={lang}"
    form = f"https://{BOARD}/job/{post}/apply?language={lang}"
    job = {
        "id": post, "name": "Senior Software Engineer",
        "published_at": published.isoformat(), "created_at": (published-timedelta(hours=1)).isoformat(),
        "main_office": f"Remote ({country_label})",
    }
    settings = {"company_id": 1234, "company_name": "Fixture Employer"}
    model = {"currentHost": BOARD, "job": job, "careerSiteSettings": settings, "preview_id": "$undefined"}
    if change:
        change(model)
    detail = {
        "@type": "JobPosting", "identifier": {"name": "Fixture Employer", "value": f"{post}-1234"},
        "hiringOrganization": {"name": "Fixture Employer"}, "datePosted": published.date().isoformat(),
        "title": "Senior Software Engineer",
        "description": f"Develop software applications. Work from home anywhere in {country_label}. All meetings virtual.",
        "jobLocation": {"address": {"addressLocality": "Remote", "addressCountry": country}},
    }
    if detail_change:
        detail.update(detail_change)
    # Non-model text can contain fabricated JSON keys; length framing must
    # exclude it from the model search. Actual archive has byte-length text rows.
    text = 'fake text example: {"job":{"published_at":"invalid"}}'
    stream = f"1:T{len(text.encode()):x},{text}2:"+json.dumps(model)+"\n"
    body = (
        '<link rel="canonical" href="'+public+'">'
        '<script type="application/ld+json">'+json.dumps(detail)+'</script>'
        '<script>self.__next_f.push('+json.dumps([1, stream])+')</script>'
        f'<a href="{form}">Apply</a>'+extra
    )
    return httpx.Response(status, text=body, headers={"content-type": "text/html"})


def record(post=POST, *, country="US", lang="en"):
    url = f"https://{BOARD}/job/{post}?language={lang}"
    item = _hcl_record("personio-fixture-"+post, url, "personio", source_posting_id=post, country=country)
    item["postings"][0]["application_url"]["value"] = f"https://{BOARD}/job/{post}/apply?language={lang}"
    return item


def allowed(monkeypatch):
    monkeypatch.setattr(personio_private_review, "PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS", frozenset({BOARD}))


def manual(db, brief, profile, handler, *, url=PAGE, now=NOW):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return personio_private_review.run_manual_personio_review(
            database=db, client_id=brief.client_id, profile_id=profile,
            posting_url=url, now=now, http_client=client,
        )


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_personio_manual_same_encrypted_review_no_inventory_or_sheet(registration, monkeypatch):  # noqa: F811
    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    calls = []

    def handler(req):
        assert req.method == "GET"
        calls.append(str(req.url))
        return response()

    assert manual(db, brief, profile, handler)["status"] == "unavailable"
    assert not calls
    allowed(monkeypatch)
    assert manual(db, brief, profile, handler)["status"] == "private_review_available"
    assert calls == [PAGE]
    item, = store.read(as_of=NOW)
    assert item.provider == "personio" and item.employer_company_id == "1234"
    assert not item.original_publication_verified and not item.application_acceptance_verified
    assert item.advertised_at == NOW-timedelta(hours=1)
    assert deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=NOW)["items"][0]["application_link"] == PAGE
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        raw = c.execute("SELECT crawl_id FROM source_discovery_cursors WHERE query_id=?", (profile,)).fetchone()[0]
        assert PAGE not in raw and "Fixture Employer" not in raw and "work from home" not in raw.lower()
    # Locale alias maps to same exact provider identity, without readding or expiry reset.
    assert manual(db, brief, profile, lambda _: response(lang="de", detail_change={"description": "Different localized wording. Work from home anywhere in United States. Build applications."}), url=PAGE.replace("language=en", "language=de"),
                  now=NOW+timedelta(minutes=1))["status"] == "private_review_available"
    assert store.read(as_of=NOW+timedelta(minutes=1)) == [item]
    assert manual(db, brief, profile, lambda _: response(status=410),
                  now=NOW+timedelta(minutes=2))["status"] == "held"
    assert not store.read(as_of=NOW+timedelta(minutes=2))
    assert manual(db, brief, profile, handler, now=NOW+timedelta(minutes=3))["status"] == "held"


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("scenario", ["stale", "future", "wrong_id", "wrong_company", "wrong_origin",
                                      "preview", "date_only", "date_conflict", "bad_form", "wrong_country",
                                      "hybrid", "redirect", "bad_flight", "competing_model"])
def test_personio_publishing_evidence_is_exact_and_conservative(registration, monkeypatch, scenario):  # noqa: F811
    repo, db, brief, profile = registration
    allowed(monkeypatch)
    kwargs = {}
    if scenario in {"stale", "future"}:
        kwargs["age"] = 76 if scenario == "stale" else -1
    elif scenario == "wrong_id":
        kwargs["change"] = lambda m: m["job"].update(id="123")
    elif scenario == "wrong_company":
        kwargs["change"] = lambda m: m["careerSiteSettings"].update(company_id=9999)
    elif scenario == "wrong_origin":
        kwargs["change"] = lambda m: m.update(currentHost=BOARD.replace(".de", ".com"))
    elif scenario == "preview":
        kwargs["change"] = lambda m: m.update(preview_id="preview")
    elif scenario == "date_only":
        kwargs["change"] = lambda m: m["job"].update(published_at=NOW.date().isoformat())
    elif scenario == "date_conflict":
        kwargs["detail_change"] = {"datePosted": (NOW-timedelta(days=2)).date().isoformat()}
    elif scenario == "bad_form":
        kwargs["extra"] = '<a href="https://foreign.jobs.personio.de/job/1234567/apply">Apply</a>'
    elif scenario == "wrong_country":
        kwargs["country"] = "DE"
    elif scenario == "hybrid":
        kwargs["detail_change"] = {"description": "Software development; two office days. Work from home sometimes."}
    elif scenario == "redirect":
        kwargs["status"] = 302
    elif scenario == "bad_flight":
        kwargs["extra"] = '<script>self.__next_f.push([1,"5:T100,broken"])</script>'
    elif scenario == "competing_model":
        kwargs["extra"] = '<script>self.__next_f.push([1,"4:{\\"job\\":{\\"published_at\\":\\"invalid\\"}}\\n"])</script>'
    assert manual(db, brief, profile, lambda _: response(**kwargs))["status"] in ("unavailable", "held")
    assert DeferredReviewStore(repo, profile_id=profile, key=KEY).read(as_of=NOW) == []


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("conflict", ["edit", "date", "copy", "history"])
def test_personio_known_edit_copy_history_is_held(registration, monkeypatch, conflict):  # noqa: F811
    repo, db, brief, profile = registration
    allowed(monkeypatch)
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    assert manual(db, brief, profile, lambda _: response())["status"] == "private_review_available"
    when = NOW+timedelta(minutes=1)
    if conflict == "edit":
        result = manual(db, brief, profile, lambda _: response(detail_change={
            "description": "Develop different software. Work from home anywhere in United States. All meetings virtual."
        }), now=when)
    elif conflict == "date":
        result = manual(db, brief, profile, lambda _: response(age=0.5), now=when)
    elif conflict == "copy":
        result = manual(db, brief, profile, lambda _: response(post="7654321"),
                        url=PAGE.replace(POST, "7654321"), now=when)
    else:
        # Historical exact alias matching also suppresses a pre-existing card.
        from job_scout.history import HistoricalRecord

        repo.import_historical_records(client_id=brief.client_id, workbook_sha256="a"*64, records=[
            HistoricalRecord(APPLY, APPLY, *source_identity(APPLY), "Fixture", "Fixture", "unknown", "test", 1),
        ])
        assert store.read(as_of=when) == []
        result = manual(db, brief, profile, lambda _: response(), now=when)
    assert result["status"] == "held"
    assert store.read(as_of=when) == []


@pytest.mark.parametrize("backend", ["sqlite"])
def test_actual_scoped_headcount_entrypoint_never_admits_personio_board(registration, monkeypatch, tmp_path):  # noqa: F811
    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    value = record()
    lead = extract_headcountlabs_lead(value, region="us", allowed_countries={"US"}, brief=brief)
    assert lead.ats_candidate is None and lead.rejection_reason == "unsupported_source"
    assert lead.private_review_url == PAGE
    real = httpx.Client
    calls = []

    def employer(req):
        assert req.method == "GET"
        calls.append(str(req.url))
        if str(req.url) == PAGE:
            return response()
        assert req.url.host == "api.headcountlabs.com"
        if req.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if req.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        assert req.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [value], "next_cursor": None})

    with real(transport=httpx.MockTransport(employer)) as client:
        result = persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client,
            approved_companies={}, deferred_review_store=store, ashby_remaining_requests=2,
        )
    assert not calls and result["verified_jobs"] == 0
    allowed(monkeypatch)
    with real(transport=httpx.MockTransport(employer)) as client:
        result = persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client,
            approved_companies={}, deferred_review_store=store, ashby_remaining_requests=0,
        )
    assert not calls and result["retry_required"] == 1
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    runner = headcountlabs.HeadcountLabsDiscovery
    monkeypatch.setattr(headcountlabs, "load_us_brief", lambda: brief)
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kw: real(
        transport=httpx.MockTransport(employer), **kw,
    ))

    def make_runner(client, store, **kwargs):
        return runner(client, store, **kwargs, us_brief=brief, delay_seconds=0, clock=lambda: NOW)

    out = tmp_path/"report.json"
    result = source_discovery.run_once(
        database=Path(db), base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=out, max_health_checks=12, enable_headcountlabs=True, now=NOW, headcountlabs_factory=make_runner,
        discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}})(),
        deferred_review_binding=(brief.client_id, profile, KEY),
    )
    assert [url for url in calls if "personio." in url] == [PAGE]
    assert result["headcountlabs"]["employer_requests_sent"] == 1
    assert result["headcountlabs"]["verified_jobs"] == 0
    assert store.read(as_of=NOW)[0].canonical_url == PAGE
    assert PAGE not in out.read_text()
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    # A corroborated exact negative index result retracts without another GET.
    value["postings"][0]["latest_application_check"] = {"result": "closed"}
    negative = extract_headcountlabs_lead(value, region="us", allowed_countries={"US"}, brief=brief)
    calls.clear()
    with real(transport=httpx.MockTransport(employer)) as client:
        persist_admitted_verified_leads(
            [negative], repository=repo, brief=brief, now=NOW+timedelta(minutes=1), client=client,
            approved_companies={}, deferred_review_store=store, ashby_remaining_requests=2,
        )
    assert not calls and not store.read(as_of=NOW+timedelta(minutes=1))


def test_personio_europe_exact_declared_germany_only(monkeypatch):
    allowed(monkeypatch)
    brief = _europe_rehearsal_brief(US_BRIEF, ["DE"])
    with httpx.Client(transport=httpx.MockTransport(lambda _: response(country="DE"))) as client:
        status, evidence, count = personio_private_review.observe_exact_personio_review(
            posting_url=PAGE, brief=brief, now=NOW, client=client,
        )
    assert status == "review" and count == 1
    assert evidence.region == "eu" and evidence.countries_matching_scope == ("DE",)


def test_personio_exact_scope_aliases_and_foreign_rejection():
    assert source_identity(PAGE) == source_identity(APPLY) == source_identity(PAGE.replace("language=en", "language=de"))
    assert source_identity(PAGE.replace(".de/", ".com/")) != source_identity(PAGE)
    for url in (PAGE+"&foo=1", PAGE.replace("language=en", "language=fr"), PAGE.replace("https://", "https://foreign@"),
                PAGE.replace(POST, "%2F"+POST), PAGE.replace(POST, "0"+POST)):
        assert source_identity(url) == (None, None, None)


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub PostgreSQL",
)
def test_personio_exact_native_disposable_history_and_withdrawal(monkeypatch, tmp_path, migration_database):  # noqa: F811
    from test_teamtailor_discovery_preparation import setup

    from job_scout.history import HistoricalRecord
    from job_scout.storage.postgres import PostgresRepository

    repo = PostgresRepository(migration_database, initialized_only=True)
    brief, _, _, grant = setup(repo, monkeypatch, tmp_path, eu=True)
    # Existing managed fixture uses Poland; choose its explicit Poland country
    # for exact source scope and make the synthetic SSR fixture US-free.
    # Use a separate explicit Germany brief registration through same profile.
    from job_scout.operator_clients import OperatorClientStore

    brief = _europe_rehearsal_brief(US_BRIEF, ["DE"])
    OperatorClientStore(repo).upsert(
        client_id=brief.client_id, display_name="Fixture", destination_id=grant.config.destination_id,
        destination_name="Fixture", sourcing_plan_id="fixture-teamtailor-managed", brief=brief,
    )
    store = DeferredReviewStore(repo, profile_id=grant.profile_id, key=KEY)
    allowed(monkeypatch)
    lead = extract_headcountlabs_lead(record(country="DE"), region="eu", allowed_countries={"DE"}, brief=brief)
    with httpx.Client(transport=httpx.MockTransport(lambda _: response(country="DE"))) as client:
        persist_admitted_verified_leads(
            [lead], repository=repo, brief=brief, now=NOW, client=client,
            approved_companies={}, deferred_review_store=store, ashby_remaining_requests=1,
        )
    assert len(store.read(as_of=NOW)) == 1
    repo.import_historical_records(client_id=brief.client_id, workbook_sha256="b"*64, records=[
        HistoricalRecord(APPLY, APPLY, *source_identity(APPLY), "Fixture", "Fixture", "unknown", "fixture", 1),
    ])
    assert store.read(as_of=NOW+timedelta(minutes=1)) == []
