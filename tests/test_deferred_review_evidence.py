import base64
import json
import os
from datetime import datetime, timedelta
from uuid import UUID

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record

from job_scout.domain.models import Job
from job_scout.headcountlabs import HeadcountLabsDiscovery
from job_scout.headcountlabs_verify import persist_admitted_verified_leads
from job_scout.review_evidence import PrivateReviewHandoff, ReviewEvidence
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore

_KEY = b"r" * 32
_REQUEST = UUID("01234567-89ab-4cde-8fab-0123456789ab")
_GREENHOUSE = "https://job-boards.greenhouse.io/acme/jobs/123"
_ASHBY = "https://jobs.ashbyhq.com/acme/"


def _pid(i):
    return f"01234567-89ab-4cde-8fab-{i:012}"


def _ashby(i, **kwargs):
    source = _hcl_record(
        f"ashby-{i}", f"{_ASHBY}{_pid(i)}/application?utm_source=fixture", "ashby",
        source_posting_id=_pid(i), **kwargs,
    )
    source["private_sample_description"] = "this full description must never be carried"
    return source


def _open(envelope, request=_REQUEST):
    def decode(part):
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    version, nonce, ciphertext, tag = envelope.split(".")
    assert version == "v1"
    return ReviewEvidence.model_validate_json(AESGCM(_KEY).decrypt(
        decode(nonce), decode(ciphertext) + decode(tag),
        ("jobsift-private-discovery-review-v1:" + str(request)).encode(),
    ))


def test_real_ingest_routes_same_board_distinct_uncertain_vacancies_privately_only(tmp_path, capsys):
    repo = create_repository(tmp_path / "review-evidence.sqlite3")
    private = []
    key = base64.urlsafe_b64encode(_KEY).decode().rstrip("=")
    checked = []
    closed = _ashby(3)
    closed["postings"][0]["latest_application_check"] = {"result": "closed"}
    contradicted = _ashby(9)
    contradicted_closed = _ashby(9)
    contradicted_closed["job_id"] = "different-index-id-same-posting"
    contradicted_closed["postings"][0]["latest_application_check"] = {"result": "broken"}
    conflicting_id = _ashby(10)
    conflicting_id["postings"][0]["source_posting_id"] = _pid(11)
    counterfeit = _ashby(12)
    for field in ("application_url", "posting_url"):
        counterfeit["postings"][0][field]["value"] = counterfeit["postings"][0][field]["value"].replace(
            "jobs.ashbyhq.com", "jobs.ashbyhq.com.external.example"
        )
    compound = _ashby(13)
    closed_sibling = compound["postings"][0] | {"latest_application_check": {"result": "closed"}}
    compound["postings"].append(closed_sibling)
    g = _hcl_record("verified-fixture", _GREENHOUSE, "greenhouse")
    records = [
        _ashby(1), _ashby(2), _ashby(1), closed,
        _ashby(4, country="PL"), _ashby(5, title="Payroll Supervisor"),
        _ashby(6, source_posted_at=(NOW - timedelta(hours=73)).isoformat()),
        _ashby(7, source_posted_at=(NOW + timedelta(minutes=1)).isoformat()),
        _ashby(8, source_posted_at=None), contradicted, contradicted_closed, conflicting_id,
        counterfeit, compound, g,
    ]

    def employer(request):
        assert request.url.host == "boards-api.greenhouse.io"
        checked.append(str(request.url))
        return httpx.Response(200, json={
            "id": 123, "title": "Software Engineer", "absolute_url": _GREENHOUSE,
            "location": {"name": "Remote, United States"},
            "content": "<p>Fully remote U.S. software engineering.</p>",
            "first_published": (NOW - timedelta(hours=6)).isoformat(),
        })

    approved = {"ashby:acme": "Acme", "greenhouse:acme": "Acme"}
    with httpx.Client(transport=httpx.MockTransport(employer)) as client:
        runner = HeadcountLabsDiscovery(client, SourceDiscoveryStore(repo))
        ingested = runner.ingest_records(
            records, region="us", allowed_countries={"US"}, brief=US_BRIEF,
            base_target_identities=set(approved), observed_at=NOW, query_id="fixture",
            snapshot_id="isolated-fixture", queue_board_fallback=False,
        )
        leads = ingested.pop("_leads")
        assert ingested["new_targets"] == 0
        assert ingested["failures_by_reason"] == {
            "closed_application": 2, "role_miss": 1, "unsupported_source": 1, "wrong_region": 1,
        }
        # Standard current pipeline has no sink or private output.
        baseline = persist_admitted_verified_leads(
            leads, repository=repo, brief=US_BRIEF, now=NOW, client=client,
            approved_companies=approved,
        )
        assert baseline["persisted_jobs"] == 1
        assert "private_review_handoffs" not in baseline
        assert private == []
        result = persist_admitted_verified_leads(
            leads, repository=repo, brief=US_BRIEF, now=NOW + timedelta(seconds=1), client=client,
            approved_companies=approved,
            private_review_handoff=PrivateReviewHandoff(_REQUEST, key, private.append),
        )

    assert result["private_review_handoffs"] == 2
    assert result["verified_jobs"] == 1
    assert len(checked) == 2  # Greenhouse twice; never fetch an Ashby board or posting.
    assert all(_ASHBY not in envelope and _pid(1) not in envelope for envelope in private)
    a, b = map(_open, private)
    assert {str(a.provider_posting_id), str(b.provider_posting_id)} == {_pid(1), _pid(2)}
    assert all(e.canonical_url == f"{_ASHBY}{e.provider_posting_id}" for e in (a, b))
    assert a.region == "us" and a.countries_matching_scope == ("US",)
    assert a.expires_at <= a.observed_at + timedelta(hours=6)
    assert a.advertised_source == "headcountlabs_source_posted_at_unverified"
    assert a.missing_proof == ("original_publication", "application_acceptance")
    assert not a.original_publication_verified and not a.application_acceptance_verified
    assert "full description" not in a.model_dump_json()
    assert "original_publication_proof" not in a.model_dump_json()
    with pytest.raises(InvalidTag):
        _open(private[0], UUID(int=1))
    with repo.connect() as connection:
        assert [row["source"] for row in connection.execute("SELECT source FROM jobs")] == ["greenhouse"]
        assert connection.execute("SELECT COUNT(*) AS total FROM exports").fetchone()["total"] == 0
    assert capsys.readouterr().out == ""


def test_handoff_holds_an_already_known_employer_closure(tmp_path):
    repo = create_repository(tmp_path / "known-closed.sqlite3")
    key = base64.urlsafe_b64encode(_KEY).decode().rstrip("=")
    seen = []
    sender = PrivateReviewHandoff(_REQUEST, key, seen.append)
    assert key not in repr(sender)
    vacancy = f"{_ASHBY}{_pid(99)}"
    repo.upsert_job(Job(
        id="closed-fixture", source="ashby", source_job_id=_pid(99), source_board_id="acme",
        title="Software Engineer", company="Acme", job_url=vacancy, canonical_url=vacancy,
        content_fingerprint="fixture",
    ))
    with repo.connect() as connection:
        connection.execute("UPDATE jobs SET lifecycle='closed' WHERE id='closed-fixture'")

    def non_network(_request):
        pytest.fail("Ashby deferred handoff must make no employer HTTP request")

    with httpx.Client(transport=httpx.MockTransport(non_network)) as client:
        runner = HeadcountLabsDiscovery(client, SourceDiscoveryStore(repo))
        ingested = runner.ingest_records(
            [_ashby(99)], region="us", allowed_countries={"US"}, brief=US_BRIEF,
            base_target_identities={"ashby:acme"}, observed_at=NOW, query_id="fixture",
            snapshot_id="isolated", queue_board_fallback=False,
        )
        result = persist_admitted_verified_leads(
            ingested["_leads"], repository=repo, brief=US_BRIEF, now=NOW,
            client=client, approved_companies={"ashby:acme": "Acme"}, private_review_handoff=sender,
        )
    assert result["private_review_catalog_holds"] == 1
    assert result["persisted_jobs"] == result["employer_requests_sent"] == 0
    assert seen == []


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_existing_review_projection_replays_deferred_jobs_without_batches(tmp_path, monkeypatch, capsys, backend):
    from test_job34_paired_delivery import Sheet, destination

    from job_scout.deferred_review_store import DeferredReviewStore
    from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
    from job_scout.operator_clients import OperatorClientStore
    from job_scout.review_snapshot import deferred_review_snapshot, main
    from job_scout.storage.daily_batches import DailyBatchStore
    from job_scout.storage.postgres import PostgresRepository
    from job_scout.storage.sqlite import SQLiteRepository

    db = tmp_path / "review-vertical.sqlite"
    if backend == "postgres":
        url = os.getenv("JOBSIFT_TEST_DEFERRED_DB", "")
        if not url.startswith("postgresql://127.0.0.1:"):
            pytest.skip("needs an isolated loopback PostgreSQL fixture")
        monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "postgres")
        monkeypatch.setenv("NEON_DATABASE_URL", url)
        def open_repo():
            return PostgresRepository(url, initialized_only=True)
    else:
        def open_repo():
            return SQLiteRepository(db)
    repo = open_repo()
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    brief = US_BRIEF
    client_id = brief.client_id
    seed_dest = destination(repo, client_id, Sheet("fixture-review-only"))
    plan_id = "fixture-managed-plan"
    profiles = ClientDeliveryProfileStore(repo)
    profiles.upsert(
        client_id=client_id, destination_id=seed_dest.destination_id, sourcing_plan_id=plan_id,
        daily_quota=10, timezone="Africa/Lagos", status="active", delivery_mode="review",
    )
    profile_id = delivery_profile_control_id(client_id, seed_dest.destination_id)
    private = DeferredReviewStore(repo, profile_id=profile_id, key=_KEY)
    approved = {"ashby:acme": "Acme"}

    def inject(pair, at):
        with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network"))) as client:
            runner = HeadcountLabsDiscovery(client, SourceDiscoveryStore(repo))
            result = runner.ingest_records(
                pair, region="us", allowed_countries={"US"}, brief=brief,
                base_target_identities=set(approved), observed_at=at, query_id="fixture",
                snapshot_id="isolated-review", queue_board_fallback=False,
            )
            return persist_admitted_verified_leads(
                result["_leads"], repository=repo, brief=brief, now=at, client=client,
                approved_companies=approved, deferred_review_store=private,
            )

    OperatorClientStore(repo)
    assert inject([_ashby(1)], NOW)["private_deferred_review_unavailable"] == 1

    config = OperatorClientStore(repo)
    config.upsert(
        client_id=client_id, display_name="Fixture Review", destination_id=seed_dest.destination_id,
        destination_name="Fake Sheet", sourcing_plan_id=plan_id, brief=brief,
    )
    assert inject([_ashby(1), _ashby(2), _ashby(1)], NOW)["private_deferred_review_stored"] == 2
    same = inject([_ashby(1)], NOW + timedelta(hours=1))
    assert same["private_deferred_review_stored"] == 0
    reopened = open_repo()
    payload = deferred_review_snapshot(reopened, profile_id=profile_id, key=_KEY, as_of=NOW + timedelta(hours=1))
    assert payload["schema_version"] == "operator-deferred-review-v1"
    assert {"items", "schema_version", "profile_id"} == set(payload)
    assert {item["application_link"] for item in payload["items"]} == {_ASHBY + _pid(1), _ASHBY + _pid(2)}

    closed = _ashby(1)
    closed["postings"][0]["latest_application_check"] = {"result": "closed"}
    inject([closed], NOW + timedelta(hours=2))
    after = deferred_review_snapshot(reopened, profile_id=profile_id, key=_KEY, as_of=NOW + timedelta(hours=2))
    assert [item["application_link"] for item in after["items"]] == [_ASHBY + _pid(2)]
    assert inject([_ashby(1)], NOW + timedelta(hours=3))["private_deferred_review_stored"] == 0
    assert deferred_review_snapshot(reopened, profile_id=profile_id, key=_KEY, as_of=NOW + timedelta(hours=6))["items"] == []
    assert deferred_review_snapshot(reopened, profile_id="a" * 16, key=_KEY, as_of=NOW)["items"] == []
    config.upsert(
        client_id=client_id, display_name="Fixture Review", destination_id=seed_dest.destination_id,
        destination_name="Fake Sheet", sourcing_plan_id=plan_id,
        brief=brief.model_copy(update={"target_roles": ["Backend Engineer"]}),
    )
    assert deferred_review_snapshot(reopened, profile_id=profile_id, key=_KEY, as_of=NOW + timedelta(hours=3))["items"] == []
    config.upsert(
        client_id=client_id, display_name="Fixture Review", destination_id=seed_dest.destination_id,
        destination_name="Fake Sheet", sourcing_plan_id=plan_id, brief=brief,
    )

    monkeypatch.setenv("JOBSIFT_PROFILE_CONTROL_ID", profile_id)
    monkeypatch.setenv("JOBSIFT_REVIEW_REQUEST_ID", str(_REQUEST))
    monkeypatch.setenv("JOBSIFT_REVIEW_EVIDENCE_KIND", "deferred")
    monkeypatch.setenv("JOBSIFT_DATABASE", str(db))
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(_KEY).decode().rstrip("="))
    with pytest.raises(SystemExit, match="not authorized"):
        main()
    monkeypatch.setenv("JOBSIFT_DEFERRED_REVIEW_READ_ENABLED", "1")
    monkeypatch.setenv("JOBSIFT_REVIEW_BATCH_ID", str(_REQUEST))
    with pytest.raises(SystemExit, match="not authorized"):
        main()
    monkeypatch.delenv("JOBSIFT_REVIEW_BATCH_ID")
    class FixedClock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return NOW + timedelta(hours=3)

    monkeypatch.setattr("job_scout.review_snapshot.datetime", FixedClock)
    main()
    public_output = capsys.readouterr().out
    assert "JOBSIFT_SEALED_REVIEW=" in public_output and "ashbyhq.com" not in public_output
    sealed = "".join(line.strip().split(":", 2)[2] for line in public_output.splitlines())
    _version, *parts = sealed.split(".")
    nonce, content, tag = [base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)) for value in parts]
    restored = json.loads(AESGCM(_KEY).decrypt(
        nonce, content + tag, ("jobsift-client-deferred-review-v1:" + str(_REQUEST)).encode(),
    ))
    assert [row["application_link"] for row in restored["items"]] == [_ASHBY + _pid(2)]
    with reopened.connect() as connection:
        assert connection.execute("SELECT count(*) FROM daily_batches").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM group_deliveries").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM exports").fetchone()[0] == 0
        sample = connection.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE discovery_source=? AND query_id=?",
            ("private-deferred-review-v1", profile_id),
        ).fetchone()[0]
        assert "ashbyhq.com" not in sample and "Software Engineer" not in sample

    private.prune(as_of=NOW + timedelta(hours=6))
    assert inject([_ashby(2)], NOW + timedelta(hours=7))["private_deferred_review_stored"] == 0
    with reopened.connect() as connection:
        retained = private._read_row(connection)
        assert retained is not None and private._open(retained["sealed"])[2] == []
    private.prune(as_of=NOW + timedelta(hours=75))
    with reopened.connect() as connection:
        assert private._read_row(connection) is None


    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.review_evidence import deferred_ashby_evidence

    def evidence(ids, *, at, advertised):
        return tuple(
            deferred_ashby_evidence(extract_headcountlabs_lead(
                _ashby(i, source_posted_at=advertised.isoformat()),
                region="us", allowed_countries={"US"}, brief=brief,
            ), brief, observed_at=at)
            for i in ids
        )

    cold_time = NOW + timedelta(hours=80)
    many = evidence(range(50, 91), at=cold_time, advertised=cold_time)
    assert all(many) and len(many) == 41
    tamper_safe = {("acme", _pid(i)) for i in range(1000, 1120)}
    # Capacity overflow on the very first write still persists a scope hold.
    assert private.stash(brief=brief, items=many, withdrawn=tamper_safe, observed_at=cold_time) == 0
    blocked_time = cold_time + timedelta(hours=1)
    with reopened.connect() as connection:
        hold = private._read_row(connection)
        assert hold is not None
    assert private.stash(brief=brief, items=evidence([50], at=blocked_time, advertised=cold_time),
                         withdrawn=(), observed_at=blocked_time) == 0
    assert private.read(as_of=blocked_time) == []

    reopened_time = cold_time + timedelta(hours=73)
    more = evidence(range(50, 91), at=reopened_time, advertised=reopened_time)
    assert private.stash(brief=brief, items=more, withdrawn=(), observed_at=reopened_time) == 40
    observed = private.read(as_of=reopened_time)
    assert len(observed) == 40
    evicted_id = _pid(50)
    assert evicted_id not in {str(item.provider_posting_id) for item in observed}
    replay = reopened_time + timedelta(hours=2)
    assert private.stash(brief=brief, items=evidence([50], at=replay, advertised=reopened_time),
                         withdrawn=(), observed_at=replay) == 0
    assert private.read(as_of=replay) == observed


def test_uncertain_ashby_negative_is_scoped_to_entire_brief_and_exact_posting():
    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.review_evidence import known_ashby_withdrawal

    broad = US_BRIEF.model_copy(update={
        "target_market": US_BRIEF.target_market.model_copy(update={"countries": {"Poland", "Germany"}}),
    })
    item = _ashby(3, country="PL")
    outside_current_chunk = extract_headcountlabs_lead(item, region="eu", allowed_countries={"DE"}, brief=broad)
    assert outside_current_chunk.rejection_reason == "wrong_region"
    assert known_ashby_withdrawal(outside_current_chunk, broad) is None
    outside_whole_brief = extract_headcountlabs_lead(_ashby(3, country="US"), region="eu", allowed_countries={"DE"}, brief=broad)
    assert known_ashby_withdrawal(outside_whole_brief, broad) == ("acme", _pid(3))

    unrelated_same_record = _ashby(4)
    unrelated_same_record["postings"][0]["latest_application_check"] = {"result": "closed"}
    item = _ashby(3)
    item["postings"].append(unrelated_same_record["postings"][0])
    first = extract_headcountlabs_lead(item, region="us", allowed_countries={"US"}, brief=US_BRIEF)
    assert first.provider_posting_id == _pid(3)
    assert known_ashby_withdrawal(first, US_BRIEF) is None


def test_real_discovery_cli_requires_explicit_scope_key_and_routes_only_authorized_jobs(tmp_path, monkeypatch, capsys):
    import shutil
    import sys

    from test_job34_paired_delivery import Sheet, destination

    from job_scout import headcountlabs, source_discovery
    from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
    from job_scout.operator_clients import OperatorClientStore
    from job_scout.review_snapshot import deferred_review_snapshot
    from job_scout.storage.sqlite import SQLiteRepository

    def registered():
        repo = SQLiteRepository(db)
        client_id = US_BRIEF.client_id
        active = destination(repo, client_id, Sheet("local-cli-discovery"))
        plan = "fixture-ui-plan"
        ClientDeliveryProfileStore(repo).upsert(
            client_id=client_id, destination_id=active.destination_id, sourcing_plan_id=plan,
            daily_quota=10, timezone="Africa/Lagos", status="active", delivery_mode="review",
        )
        OperatorClientStore(repo).upsert(
            client_id=client_id, display_name="CLI Review", destination_id=active.destination_id,
            destination_name="CLI Fixture", sourcing_plan_id=plan, brief=US_BRIEF,
        )
        return delivery_profile_control_id(client_id, active.destination_id)

    db = tmp_path / "fixture-cli.sqlite"
    output = tmp_path / "report.json"
    private_url = f"https://jobs.ashbyhq.com/0g/{_pid(77)}"
    matched = _hcl_record("cli-test-job", private_url, "ashby", source_posting_id=_pid(77))
    calls = []

    def mocked(request):
        assert request.url.host == "api.headcountlabs.com"
        path = request.url.path
        calls.append(path)
        if path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        assert request.url.params["country"] == "US"
        if path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        assert path == "/v1/jobs"
        return httpx.Response(200, json={"data": [matched], "next_cursor": None})

    real_client = httpx.Client
    real_runner = headcountlabs.HeadcountLabsDiscovery
    monkeypatch.setattr(source_discovery, "utc_now", lambda: NOW)
    monkeypatch.setattr(source_discovery, "CommonCrawlDiscovery", lambda *_a, **_k: type(
        "LocalNoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}},
    )())
    monkeypatch.setattr(source_discovery.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(mocked), **kw))
    monkeypatch.setattr(headcountlabs, "HeadcountLabsDiscovery", lambda *a, **kw: real_runner(
        *a, **kw, delay_seconds=0, clock=lambda: NOW,
    ))
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    profile = registered()
    cli = [
        "source_discovery", "run", "--database", str(db), "--output", str(output),
        "--base-registry", "config/source_registries/production_active_v1.json", "--enable-headcountlabs",
        "--max-health-checks", "12",
    ]
    private = ["--private-deferred-review-client", US_BRIEF.client_id, "--private-deferred-review-profile", profile]
    monkeypatch.delenv("JOBSIFT_PROVISIONING_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", cli + private)
    with pytest.raises(SystemExit) as missing:
        source_discovery.main()
    assert missing.value.code == 2 and calls == []
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(_KEY).decode().rstrip("="))
    monkeypatch.setattr(sys, "argv", cli + [*private[:-1], "a" * 16])
    with pytest.raises(SystemExit) as wrong:
        source_discovery.main()
    assert wrong.value.code == 2 and calls == []

    # A raw PostgreSQL statement failure must never disclose its diagnostic.
    from psycopg import DatabaseError

    from job_scout.deferred_review_store import DeferredReviewStore

    def private_query_fails(*_args, **_kwargs):
        raise DatabaseError("SENSITIVE CURSOR DETAILS")

    with monkeypatch.context() as isolated:
        isolated.setattr(DeferredReviewStore, "validate_registration", private_query_fails)
        isolated.setattr(sys, "argv", cli + private)
        with pytest.raises(SystemExit) as bad_db:
            source_discovery.main()
        assert bad_db.value.code == 2 and calls == []
    assert "SENSITIVE CURSOR DETAILS" not in capsys.readouterr().err

    ordinary_db = tmp_path / "normal-default-off.sqlite"
    shutil.copy2(db, ordinary_db)
    default_cli = [str(ordinary_db) if value == str(db) else value for value in cli]
    monkeypatch.setattr(sys, "argv", default_cli)
    source_discovery.main()
    assert deferred_review_snapshot(SQLiteRepository(ordinary_db), profile_id=profile, key=_KEY, as_of=NOW)["items"] == []
    calls.clear()

    monkeypatch.setattr(sys, "argv", cli + private)
    with monkeypatch.context() as isolated:
        isolated.setattr(DeferredReviewStore, "prune", private_query_fails)
        source_discovery.main()
    assert json.loads(output.read_text())["headcountlabs"]["private_review_maintenance_incomplete"] == 1
    assert "SENSITIVE CURSOR DETAILS" not in output.read_text()
    found = deferred_review_snapshot(SQLiteRepository(db), profile_id=profile, key=_KEY, as_of=NOW)
    assert calls == ["/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"]
    assert [item["application_link"] for item in found["items"]] == [private_url]
    assert private_url not in output.read_text()
    assert private_url not in capsys.readouterr().out



@pytest.mark.parametrize("postgres", [False, True])
def test_optional_private_db_failure_does_not_block_verified_inventory(tmp_path, capsys, postgres):
    from types import SimpleNamespace

    from psycopg import DatabaseError as PgError

    from job_scout.storage.sqlite import SQLiteRepository

    def deferred_failure(**_kw):
        if postgres:
            raise PgError("private simulated cursor diagnostics")
        import sqlite3
        raise sqlite3.DatabaseError("private simulated cursor diagnostics")

    db = SQLiteRepository(tmp_path / "verified-isolation.sqlite")
    ashby = _ashby(1)
    gh = _hcl_record("greenhouse-fixture", _GREENHOUSE, "greenhouse")
    approved = {"ashby:acme": "Acme", "greenhouse:acme": "Acme"}
    def employer(request):
        assert request.url.host == "boards-api.greenhouse.io"
        return httpx.Response(200, json={
            "id": 123, "title": "Software Engineer", "absolute_url": _GREENHOUSE,
            "location": {"name": "Remote, United States"},
            "content": "<p>Fully remote U.S. software engineering.</p>",
            "first_published": (NOW - timedelta(hours=6)).isoformat(),
        })
    with httpx.Client(transport=httpx.MockTransport(employer)) as client:
        runner = HeadcountLabsDiscovery(client, SourceDiscoveryStore(db))
        result = runner.ingest_records([ashby, gh], region="us", allowed_countries={"US"},
                                       brief=US_BRIEF, base_target_identities=set(approved),
                                       observed_at=NOW, query_id="test", snapshot_id="fixture")
        counts = persist_admitted_verified_leads(
            result["_leads"], repository=db, brief=US_BRIEF, now=NOW, client=client,
            approved_companies=approved, deferred_review_store=SimpleNamespace(stash=deferred_failure),
        )
    assert counts["private_deferred_review_unavailable"] == counts["persisted_jobs"] == 1
    assert "private simulated cursor diagnostics" not in repr(counts)
    assert "private simulated cursor diagnostics" not in capsys.readouterr().out
