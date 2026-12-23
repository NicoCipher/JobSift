import base64
import json
import os
from datetime import datetime, timedelta

import httpx
import pytest
from test_deferred_review_evidence import _ashby
from test_headcountlabs_verify import NOW, US_BRIEF
from test_job34_paired_delivery import Sheet, destination

from job_scout import headcountlabs_verify, workable_private_review
from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.operator_clients import OperatorClientStore
from job_scout.operator_transport import seal_evidence
from job_scout.review_evidence import deferred_ashby_evidence
from job_scout.review_snapshot import deferred_review_snapshot
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.postgres import PostgresRepository
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

KEY = b"x" * 32
URL = "https://apply.workable.com/flosum/j/WORKABLE001"
PAYLOAD = {
    "shortcode": "WORKABLE001", "state": "published", "isInternal": False,
    "workplace": "remote", "remote": True, "title": "Senior Software Engineer",
    "published": (NOW - timedelta(hours=1)).isoformat(),
    "requirements": "<p>Develop production software. All team sessions are virtual.</p>",
    "locations": [{"countryCode": "US", "country": "United States", "hidden": False}],
}


@pytest.fixture
def registration(tmp_path, monkeypatch, backend):
    db = tmp_path / "workable-private.sqlite"
    if backend == "postgres":
        dsn = os.getenv("JOBSIFT_TEST_WORKABLE_PRIVATE_DB", "")
        if not dsn.startswith("postgresql://127.0.0.1:"):
            pytest.skip("disposable native PostgreSQL fixture unavailable")
        repo = PostgresRepository(dsn, initialized_only=True)
        monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "postgres")
        monkeypatch.setenv("NEON_DATABASE_URL", dsn)
    else:
        repo = SQLiteRepository(db)
        monkeypatch.setenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite")
    SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    brief = US_BRIEF.model_copy(deep=True)
    brief.work_mode.reject_recurring_in_person_attendance = True
    brief.client_id = "workable-review-fixture"
    dest = destination(repo, brief.client_id, Sheet("private-workable-fixture"))
    profile = delivery_profile_control_id(brief.client_id, dest.destination_id)
    plan = "manual-workable-review-fixture"
    ClientDeliveryProfileStore(repo).upsert(
        client_id=brief.client_id, destination_id=dest.destination_id, sourcing_plan_id=plan,
        daily_quota=5, timezone="Africa/Lagos", status="active", delivery_mode="review",
    )
    OperatorClientStore(repo).upsert(
        client_id=brief.client_id, display_name="Private customer", destination_id=dest.destination_id,
        destination_name="Fake verified target", sourcing_plan_id=plan, brief=brief,
    )
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(KEY).decode().rstrip("="))
    return repo, db, brief, profile


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_manual_exact_workable_cli_reuses_existing_private_review_and_withdraws(registration, monkeypatch, capsys):
    repo, db, brief, profile = registration
    store = DeferredReviewStore(repo, profile_id=profile, key=KEY)
    old = deferred_ashby_evidence(extract_headcountlabs_lead(
        _ashby(1), region="us", allowed_countries={"US"}, brief=brief,
    ), brief, observed_at=NOW)
    assert old is not None
    assert store.stash(brief=brief, items=(old,), withdrawn=(), observed_at=NOW) == 1
    assert store.read(as_of=NOW) == [old]
    # A preexisting #277 tombstone uses the original Ashby board/UUID format.
    previously_closed = deferred_ashby_evidence(extract_headcountlabs_lead(
        _ashby(2), region="us", allowed_countries={"US"}, brief=brief,
    ), brief, observed_at=NOW)
    assert previously_closed is not None
    store.stash(brief=brief, items=(),
                withdrawn=((previously_closed.board, str(previously_closed.provider_posting_id)),),
                observed_at=NOW)
    mocked = {"status": 200, "body": PAYLOAD, "at": NOW + timedelta(minutes=1)}
    calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return mocked["at"]

    monkeypatch.setattr(workable_private_review, "datetime", Clock)
    real_http = httpx.Client

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(mocked["status"], json=mocked["body"])

    monkeypatch.setattr(workable_private_review.httpx, "Client", lambda **kw: real_http(
        transport=httpx.MockTransport(handler), **kw,
    ))
    argv = [
        "review-workable-exact", "--database", str(db), "--profile-id", profile,
        "--client-id", brief.client_id, "--posting-url", URL,
    ]
    assert headcountlabs_verify.main(argv[:-1] + [URL.replace("flosum", "foreign")]) == 2
    assert headcountlabs_verify.main([*argv[:4], "0" * 16, *argv[5:]]) == 2
    with monkeypatch.context() as isolated:
        isolated.delenv("JOBSIFT_PROVISIONING_KEY")
        assert headcountlabs_verify.main(argv) == 2
    assert calls == []
    # The read used for preflight must authenticate older stored ciphertext
    # before the already-bounded employer request, not just check the table.
    with repo.connect() as connection:
        encrypted = store._read_row(connection)["sealed"]
    with monkeypatch.context() as isolated:
        isolated.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(b"y" * 32).decode().rstrip("="))
        assert headcountlabs_verify.main(argv) == 2
    foreign_scope = seal_evidence(KEY, json.dumps({
        "client_id": "wrong-tenant", "brief": "f" * 64, "rows": [], "withdrawn": [],
    }).encode(), context=f"private-deferred-review-v1:{profile}")
    malformed_authenticated = seal_evidence(KEY, json.dumps({
        "client_id": brief.client_id, "brief": "f" * 64, "rows": [None], "withdrawn": [],
    }).encode(), context=f"private-deferred-review-v1:{profile}")
    for malformed in ("v1.corrupt.invalid.envelope", "z" * 65_537, foreign_scope, malformed_authenticated):
        with repo.connect() as connection:
            connection.execute(
                "UPDATE source_discovery_cursors SET crawl_id=? "
                "WHERE discovery_source='private-deferred-review-v1' AND query_id=?",
                (malformed, profile),
            )
        assert headcountlabs_verify.main(argv) == 2
        assert calls == []
    with repo.connect() as connection:
        connection.execute(
            "UPDATE source_discovery_cursors SET crawl_id=? "
            "WHERE discovery_source='private-deferred-review-v1' AND query_id=?",
            (encrypted, profile),
        )
    configs = OperatorClientStore(repo)
    existing = configs.get(brief.client_id)
    assert existing is not None

    def register_brief(value):
        return configs.upsert(
            client_id=existing.client_id, display_name=existing.display_name,
            destination_id=existing.destination_id, destination_name=existing.destination_name,
            sourcing_plan_id=existing.sourcing_plan_id, brief=value,
        )

    changed = brief.model_copy(update={"target_roles": ["Backend Engineer"]})
    register_brief(changed)
    assert store.load_registered_brief(brief.client_id).target_roles == ["Backend Engineer"]
    assert deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=mocked["at"])["items"] == []
    register_brief(brief)
    assert headcountlabs_verify.main(argv) == 0
    assert calls == ["https://apply.workable.com/api/v2/accounts/flosum/jobs/WORKABLE001"]
    view = deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=mocked["at"])
    assert {item["application_link"] for item in view["items"]} == {URL, old.canonical_url}
    assert deferred_review_snapshot(repo, profile_id="1" * 16, key=KEY, as_of=mocked["at"])["items"] == []
    received = next(item for item in store.read(as_of=mocked["at"]) if item.provider == "workable")
    assert received.original_publication_verified is received.application_acceptance_verified is False
    assert received.employer == "Workable account: flosum"
    assert received.advertised_at == NOW - timedelta(hours=1)
    assert received.expires_at == mocked["at"] + timedelta(hours=6)
    assert received.countries_matching_scope == ("US",)
    legacy_replay = previously_closed.model_copy(update={
        "observed_at": mocked["at"], "expires_at": mocked["at"] + timedelta(hours=6),
    })
    assert store.stash(brief=brief, items=(legacy_replay,), withdrawn=(), observed_at=mocked["at"]) == 0
    assert headcountlabs_verify.main(argv) == 0
    assert next(item for item in store.read(as_of=mocked["at"]) if item.provider == "workable") == received
    mocked.update(status=429, at=NOW + timedelta(minutes=2))
    assert headcountlabs_verify.main(argv) == 2
    assert len(store.read(as_of=mocked["at"])) == 2
    mocked.update(status=410, at=NOW + timedelta(minutes=3))
    assert headcountlabs_verify.main(argv) == 0
    assert store.read(as_of=mocked["at"]) == [old]
    mocked.update(status=200, at=NOW + timedelta(minutes=4))
    assert headcountlabs_verify.main(argv) == 0
    assert store.read(as_of=mocked["at"]) == [old]  # exact replay cannot revive a withdrawn vacancy
    assert not store.read(as_of=NOW + timedelta(hours=6, minutes=5))
    text = capsys.readouterr().out
    assert "private_review_available" in text and URL not in text and brief.client_id not in text
    assert "Senior Software Engineer" not in text and "Private customer" not in text
    with repo.connect() as c:
        for table in ("jobs", "job_matches", "daily_batches", "group_deliveries", "exports"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert URL not in c.execute(
            "SELECT crawl_id FROM source_discovery_cursors WHERE query_id=?", (profile,),
        ).fetchone()[0]


@pytest.mark.parametrize("backend", ["sqlite"])
@pytest.mark.parametrize("change", [
    {"published": (NOW - timedelta(days=4)).isoformat()},
    {"published": NOW.date().isoformat()},
    {"published": (NOW + timedelta(minutes=1)).isoformat()},
    {"published": None},
    {"published_on": (NOW - timedelta(days=4)).date().isoformat()},
    {"created_at": (NOW - timedelta(days=4)).date().isoformat()},
    {"created_at": (NOW + timedelta(minutes=5)).isoformat()},
    {"published_on": (NOW + timedelta(minutes=5)).isoformat()},
    {"title": "Payroll supervisor"},
    {"workplace": "hybrid"},
    {"locations": []},
    {"locations": [{"countryCode": "CA", "country": "Canada", "hidden": False}]},
    {"requirements": "<p>You must travel to our office every Monday.</p>"},
    {"requirements": ""},
])
def test_invalid_exact_observation_never_reaches_private_review(registration, change):
    repo, db, brief, profile = registration
    with httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={**PAYLOAD, **change}),
    )) as client:
        response = workable_private_review.run_manual_workable_review(
            database=db, client_id=brief.client_id, profile_id=profile, posting_url=URL,
            now=NOW, http_client=client,
        )
    assert response == {"mode": "manual_workable_private_review", "status": "held",
                        "employer_requests": 1, "review_links_added": 0}
    assert deferred_review_snapshot(repo, profile_id=profile, key=KEY, as_of=NOW)["items"] == []
