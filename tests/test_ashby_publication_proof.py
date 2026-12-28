from datetime import datetime, timedelta

import httpx
import pytest
from test_ashby_board_review import _lead, _row
from test_daily_batch import FakeSheets
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout.ashby_board_review import AshbyBoardReviewState
from job_scout.collectors.ashby import AshbyCollector, _AshbyJob
from job_scout.domain.models import SourceTarget
from job_scout.export.batch_sheets import sheet_destination
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import verify_and_route_leads
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import AshbyPublicationProof
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.postgres import PostgresRepository

__all__ = ["migration_database"]

_FORM = '<form><input type="email"><input type="file" name="resume"><button type="submit">Submit</button></form>'


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    from job_scout.storage import daily_batches, sqlite

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", FrozenDateTime)
    monkeypatch.setattr(sqlite, "datetime", FrozenDateTime)
    return create_repository(tmp_path / "publication.sqlite3")


def _batch(repo):
    with repo.connect() as c:
        row = c.execute("SELECT batch_id FROM daily_batches ORDER BY assembled_at DESC LIMIT 1").fetchone()
    return DailyBatchStore(repo).get(row["batch_id"])


def _route(repo, client, *, leads=None, cap=4, accept=True, destination=None, brief=None):
    return verify_and_route_leads(
        [_lead(1)] if leads is None else leads,
        repository=repo, brief=brief or US_BRIEF, now=NOW, client=client, max_employer_requests=cap,
        destination=destination, ashby_review_state=AshbyBoardReviewState(),
        ashby_review_boards=frozenset({"acme"}), accept_ashby_publication=accept,
    )


@pytest.mark.parametrize(("scenario", "expected", "review", "request_count"), [
    ("valid", 1, 0, 2),
    ("js_only", 0, 1, 2),
    ("closed", 0, 0, 2),
    ("closed_banner", 0, 0, 2),
    ("hidden_banner", 1, 0, 2),
    ("provider_failure", 0, 1, 2),
    ("rate_limited", 0, 1, 2),
    ("stale", 0, 0, 1),
    ("unknown", 0, 0, 1),
    ("wrong_brief", 0, 0, 1),
    ("wrong_application", 0, 0, 1),
    ("wrong_redirect", 0, 1, 2),
    ("budget", 0, 1, 1),
])
def test_exact_opt_in_publication_and_application_runtime(repo, tmp_path, scenario, expected, review, request_count):
    calls = []
    row = _row(1)
    if scenario == "stale":
        row["publishedAt"] = (NOW - timedelta(hours=73)).isoformat()
    elif scenario == "unknown":
        row["publishedAt"] = None
    elif scenario == "wrong_brief":
        row["workplaceType"] = "Hybrid"
    elif scenario == "wrong_application":
        row["applyUrl"] = _row(2)["applyUrl"]

    def handler(request):
        calls.append(str(request.url))
        assert request.method == "GET" and "authorization" not in request.headers
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row, _row(2)]})
        assert str(request.url) == row["applyUrl"]
        if scenario == "closed":
            return httpx.Response(410)
        if scenario in ("closed_banner", "hidden_banner"):
            attr = " hidden" if scenario == "hidden_banner" else ""
            return httpx.Response(200, text=_FORM + f"<p{attr}>This job is no longer open</p>",
                                  headers={"Content-Type":"text/html"})
        if scenario in {"provider_failure", "rate_limited"}:
            return httpx.Response(500 if scenario == "provider_failure" else 429)
        if scenario == "wrong_redirect":
            return httpx.Response(302, headers={"Location": _row(2)["applyUrl"]})
        return httpx.Response(200, text="<script>hydrate()</script>" if scenario == "js_only" else _FORM,
                              headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = _route(repo, client, cap=1 if scenario == "budget" else 4,
                        destination=tmp_path / "review.csv")
    assert len(calls) == result["employer_requests_sent"] == request_count
    assert result["ashby_publication_verified_count"] == result["selected_for_review"] == expected
    assert result["ashby_employer_review_count"] == review
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == expected
    if expected:
        proof = _batch(repo).request.ashby_publication_proofs[0]
        assert isinstance(proof, AshbyPublicationProof)
        assert proof.authority == "ashby_employer_published_at"
        assert proof.published_at == datetime.fromisoformat(row["publishedAt"])
        assert proof.application_url == row["applyUrl"]
        assert proof.form_sha256 and not hasattr(proof, "original_at")


@pytest.mark.parametrize("scenario", ["same_publication_edit", "republished", "closed"])
def test_known_edit_and_actual_republication_distinguished(repo, tmp_path, scenario):
    row = _row(1)
    previous = _row(1, descriptionPlain="Previous backend software engineer posting.")
    if scenario == "republished":
        previous["publishedAt"] = (NOW - timedelta(hours=100)).isoformat()
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        old = AshbyCollector(client)._normalize(_AshbyJob.model_validate(previous), SourceTarget(
            board_id="acme", company="Ashby account: acme",
        ), None).model_copy(update={"discovered_at": NOW, "last_seen_at": NOW})
    repo.upsert_job(old)
    if scenario == "closed":
        with repo.connect() as connection:
            connection.execute("UPDATE jobs SET lifecycle='closed' WHERE id=?", (old.id,))
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = _route(repo, client, destination=tmp_path / "review.csv")
    assert report["selected_for_review"] == (1 if scenario == "republished" else 0)
    assert len(calls) == (2 if scenario == "republished" else 1)


def test_ashby_bound_batch_preserves_other_provider_and_delivery_history(repo):
    # Use independent disposable client so the legacy fake Sheet remains
    # legal; paired production destinations are never accessed.
    brief = US_BRIEF.model_copy(update={"client_id": "ashby-proof-fixture"})
    dest = sheet_destination("example123", "Sheet1")
    posting = "744000151000"
    sr_url = f"https://jobs.smartrecruiters.com/Other/{posting}-engineer"
    sr = extract_headcountlabs_lead(_hcl_record("sr", sr_url, "smartrecruiters"),
                                  region="us", allowed_countries={"US"}, brief=brief)

    def handler(request):
        assert request.method == "GET"
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [_row(1)]})
        if request.url.host == "api.smartrecruiters.com":
            return httpx.Response(200, json={
                "id": posting, "name": "Senior Software Engineer", "active": True,
                "releasedDate": (NOW - timedelta(hours=4)).isoformat(),
                "postingUrl": sr_url, "applyUrl": sr_url + "/apply",
                "company": {"identifier": "Other", "name": "Other"},
                "location": {"country": "us", "remote": True, "city": "Remote"},
                "jobAd": {"sections": {"jobDescription": {"text": "Remote backend software engineering."}}},
            })
        assert request.url.host == "jobs.ashbyhq.com"
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = _route(repo, client, leads=[_lead(1), sr], destination=dest, brief=brief)
    assert report["selected_for_review"] == 2 and report["employer_requests_sent"] == 3
    result = _batch(repo)
    assert result.request.original_publication_proofs is None
    assert len(result.request.ashby_publication_proofs) == 1
    fake = FakeSheets()
    fake.uncertain = True
    failed = finalize_daily_batch(repository=repo, batch_id=result.batch_id, sheets_gateway=fake)
    assert failed.status == "failed"
    delivered = finalize_daily_batch(repository=repo, batch_id=result.batch_id, sheets_gateway=fake)
    assert delivered.status == "delivered" and fake.append_calls == 1
    retry = result.request.model_copy(update={"idempotency_key": "second-day", "evaluation_id": "second-day"})
    duplicate = prepare_daily_batch(repository=repo, request=retry)
    assert duplicate.selected_count == 0


def test_actual_explicit_disposable_verify_live_and_repeat_control(repo, tmp_path):
    from job_scout.headcountlabs_verify import run_live_job_level_check

    calls = []
    row = _row(1)

    def hcl(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        assert request.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [_hcl_record(
            "ashby-proof", row["jobUrl"], "ashby", source_posting_id=row["id"],
        )], "next_cursor": None})

    def ats(request):
        calls.append(str(request.url))
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        assert str(request.url) == row["applyUrl"]
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with (
        httpx.Client(transport=httpx.MockTransport(hcl)) as h,
        httpx.Client(transport=httpx.MockTransport(ats)) as a,
    ):
        with pytest.raises(ValueError, match="explicit scoped"):
            run_live_job_level_check(api_key="fixture", now=NOW, hcl_client=h, ats_client=a,
                                     accept_ashby_publication=True)
        assert not calls
        report = run_live_job_level_check(
            api_key="fixture", now=NOW, hcl_client=h, ats_client=a,
            ashby_review_boards=["acme"], accept_ashby_publication=True,
            check_application_forms=True, max_records=1, max_employer_requests=2,
            output=tmp_path / "report.json",
        )
    assert report["status"] == "success" and report["production_writes"] is False
    assert report["ashby_publication_verified_count"] == report["eligible_review_count"] == 1
    assert report["employer_requests_sent"] == len(calls) == 2
    assert report["repeat_control_selected"] == 0
    assert tuple(report["application_proofs"].values()) == ("visible_application_controls",)


def test_shared_ashby_publication_remains_original_gate_compatible(repo, tmp_path):
    row = _row(1, publishedAt=(NOW - timedelta(hours=72)).isoformat())

    def handler(request):
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = _route(repo, client, destination=tmp_path / "review.csv")
    assert result["selected_for_review"] == 1  # Inclusive exact owner cutoff.
    prepared = _batch(repo)
    old_policy = prepared.request.model_copy(update={
        "idempotency_key": "original-strict", "evaluation_id": "original-strict",
        "original_publication_proofs": (), "ashby_publication_proofs": None,
    })
    assert "ashby_publication_proofs" not in old_policy.model_dump(mode="json")
    held = prepare_daily_batch(repository=repo, request=old_policy)
    assert held.selected_count == 0 and held.counts.unknown_age_suppressed_groups == 1

    wrong_link = prepared.request.ashby_publication_proofs[0].model_copy(update={
        "observed_form_url": _row(2)["applyUrl"],
    })
    wrong = prepared.request.model_copy(update={
        "idempotency_key": "wrong-proof", "evaluation_id": "wrong-proof",
        "ashby_publication_proofs": (wrong_link,),
    })
    assert prepare_daily_batch(repository=repo, request=wrong).selected_count == 0


def test_form_observation_expires_before_actual_append(repo, monkeypatch):
    from job_scout.storage import daily_batches

    brief = US_BRIEF.model_copy(update={"client_id": "ashby-form-expiry"})
    destination = sheet_destination("example123", "Sheet1")

    def handler(request):
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [_row(1)]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = _route(repo, client, brief=brief, destination=destination)
    assert result["selected_for_review"] == 1
    prepared = _batch(repo)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            later = NOW + timedelta(hours=6)
            return later.astimezone(tz) if tz else later.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", Later)
    fake = FakeSheets()
    failed = finalize_daily_batch(repository=repo, batch_id=prepared.batch_id, sheets_gateway=fake)
    assert failed.status == "failed" and fake.append_calls == 0
    assert "posting_age_unknown" in failed.error


def test_shared_exact_ashby_publication_reuses_one_form_across_briefs(repo, tmp_path):
    from job_scout.headcountlabs_verify import _europe_rehearsal_brief

    eu = _europe_rehearsal_brief(US_BRIEF, ["DE"])
    row = _row(1, secondaryLocations=[
        {"location": "Germany", "address": {"addressCountry": "DE"}},
    ])
    e = extract_headcountlabs_lead(
        _hcl_record("eu", row["jobUrl"], "ashby", source_posting_id=row["id"], country="DE"),
        region="eu", allowed_countries={"DE"}, brief=eu,
    )
    calls = []
    state = AshbyBoardReviewState()

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = verify_and_route_leads(
            [_lead(1)], repository=repo, brief=US_BRIEF, now=NOW, client=client,
            destination=tmp_path / "us.csv", max_employer_requests=2, ashby_review_state=state,
            ashby_review_boards=frozenset({"acme"}), accept_ashby_publication=True,
        )
        peer = verify_and_route_leads(
            [e], repository=repo, brief=eu, now=NOW, client=client, destination=tmp_path / "eu.csv",
            max_employer_requests=0, ashby_review_state=state,
            ashby_review_boards=frozenset({"acme"}), accept_ashby_publication=True,
        )
    assert first["selected_for_review"] == peer["selected_for_review"] == 1
    assert first["employer_requests_sent"] == len(calls) == 2 and peer["employer_requests_sent"] == 0
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_real_normal_runner_prepares_explicit_typed_authority_without_production_activation(repo, tmp_path):
    from job_scout.ashby_board_review import verify_ashby_publication
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    brief = US_BRIEF.model_copy(update={"client_id": "trusted-proof-fixture"})
    row = _row(1)

    def handler(request):
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status, evidence, count, job, proof = verify_ashby_publication(
            _lead(1), brief, employer="Acme", now=NOW, client=client,
            repository=repo, state=AshbyBoardReviewState(), remaining_requests=2,
        )
    assert status == "employer_publication_verified" and count == 2
    assert evidence is None and proof is not None and job is not None
    repo.upsert_job(job)  # Disposable only; trusted caller's same exact observation.
    snapshot = load_recent_inventory_snapshot(repository=repo, evaluated_at=NOW)
    config = LiveRunnerConfig(
        plan_path=tmp_path / "unused.json", database_path=tmp_path / "unused.sqlite3",
        csv_path=tmp_path / "unused.csv", reports_dir=tmp_path / "reports",
        spreadsheet_id=None, sheet_tab=None, quota=5, interval_seconds=3600,
        timezone="UTC", auto_release=False, allow_partial=False, run_once=True,
        validation_only=True, source_before_delivery=False,
    )
    result = run_once(
        config, repository=repo, brief_override=brief, plan_id_override="fixture-plan",
        brief_revision_id_override="revision", brief_sha256_override="a" * 64,
        recent_inventory_snapshot=snapshot, ashby_publication_proofs=(proof,),
    )
    assert result["action"] == "validated" and result["selected_count"] == 1
    request = _batch(repo).request
    assert request.ashby_publication_proofs == (proof,)
    assert request.original_publication_proofs is None
    assert request.requires_publication_proof("ashby") and not request.requires_publication_proof("lever")


def test_same_exact_ashby_republication_never_resends_previously_delivered_job(repo):
    brief = US_BRIEF.model_copy(update={"client_id": "ashby-republish-history"})
    destination = sheet_destination("example123", "Sheet1")
    row = _row(1)

    def handler(request):
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = _route(repo, client, brief=brief, destination=destination)
        assert first["selected_for_review"] == 1
        prepared = _batch(repo)
        fake = FakeSheets()
        assert finalize_daily_batch(repository=repo, batch_id=prepared.batch_id, sheets_gateway=fake).status == "delivered"
        # A later employer publication event does not clear the paired/shared
        # identity/history. Same UUID, no duplicate to the existing destination.
        row["publishedAt"] = (NOW - timedelta(hours=2)).isoformat()
        second = verify_and_route_leads(
            [_lead(1)], repository=repo, brief=brief, now=NOW, client=client,
            max_employer_requests=2, destination=destination, idempotency_key="republished",
            ashby_review_state=AshbyBoardReviewState(), ashby_review_boards=frozenset({"acme"}),
            accept_ashby_publication=True,
        )
    assert second["ashby_publication_verified_count"] == 1
    assert second["selected_for_review"] == 0 and fake.append_calls == 1


def test_explicit_ashby_scope_holds_uncertain_match_and_empty_proof(repo, tmp_path):
    from job_scout.domain.models import Job, JobMatch

    def handler(request):
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [_row(1)]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert _route(repo, client, destination=tmp_path / "review.csv")["selected_for_review"] == 1
    prepared = _batch(repo)
    empty = prepared.request.model_copy(update={
        "idempotency_key": "empty-proof", "evaluation_id": "empty-proof",
        "ashby_publication_proofs": (),
    })
    assert prepare_daily_batch(repository=repo, request=empty).selected_count == 0
    with repo.connect() as c:
        payload = c.execute("SELECT payload_json FROM jobs").fetchone()["payload_json"]
    job = Job.model_validate_json(payload)
    repo.save_match(JobMatch(job_id=job.id, client_id=US_BRIEF.client_id, decision="possible_match",
                             evaluated_at=NOW, matcher_version="fixture"))
    weak = prepared.request.model_copy(update={
        "idempotency_key": "weak-match", "evaluation_id": "weak-match",
        "evidence_sha256": DailyBatchStore(repo).evidence_digest(US_BRIEF.client_id, (job.id,)),
    })
    assert prepare_daily_batch(repository=repo, request=weak).selected_count == 0


@pytest.mark.parametrize(("lifecycle", "prior_age", "closure_age", "later_closure", "expected"), [
    ("closed", 100, 24, False, 1),
    ("possibly_closed", 100, 24, False, 1),
    ("closed", 8, 4, False, 0),       # Same publication.
    ("closed", 3, 2, False, 0),       # Older publication.
    ("closed", 100, 2, False, 0),     # Latest closure outranks publication.
    ("closed", 100, 8, False, 0),     # Equal closure/publication held.
    ("closed", 100, 24, True, 0),     # Closure arriving between board and form.
])
def test_exact_ashby_reopening_requires_later_publication_and_no_newer_closure(
    repo, tmp_path, lifecycle, prior_age, closure_age, later_closure, expected,
):
    _exercise_exact_ashby_reopening(repo, tmp_path, lifecycle, prior_age, closure_age, later_closure, expected)


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="disposable loopback PostgreSQL CI service only",
)
@pytest.mark.parametrize(("later_closure", "expected"), [(False, 1), (True, 0)])
def test_native_postgres_exact_ashby_reopening_and_late_closure(
    migration_database, tmp_path, later_closure, expected,
):
    # Exercise the same real staging/selection and in-flight provider response
    # interleave against PostgreSQL JSONB extraction and the advisory writer lock.
    repository = PostgresRepository(migration_database, initialized_only=True)
    _exercise_exact_ashby_reopening(repository, tmp_path, "closed", 100, 24, later_closure, expected)


def _exercise_exact_ashby_reopening(
    repo, tmp_path, lifecycle, prior_age, closure_age, later_closure, expected,
):
    prior_stamp = NOW - timedelta(hours=prior_age)
    closure_at = NOW - timedelta(hours=closure_age)
    previous = _row(1, publishedAt=prior_stamp.isoformat(), descriptionPlain="Previous backend software engineer.")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        prior = AshbyCollector(client)._normalize(_AshbyJob.model_validate(previous), SourceTarget(
            board_id="acme", company="Ashby account: acme",
        ), None).model_copy(update={"discovered_at": prior_stamp, "last_seen_at": prior_stamp})
    repo.upsert_job(prior)
    with repo.connect() as connection:
        connection.execute(
            "UPDATE jobs SET lifecycle=?,last_verified_at=?,last_seen_at=? WHERE id=?",
            (lifecycle, closure_at.isoformat(), prior_stamp.isoformat(), prior.id),
        )
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [_row(1)]})  # Employer republished eight hours ago.
        if later_closure:
            # Reproduce a concurrent authoritative closure arriving after
            # the board observation while the application form is in flight.
            with repo.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE jobs SET lifecycle='closed',last_verified_at=? WHERE id=?",
                    ((NOW + timedelta(seconds=1)).isoformat(), prior.id),
                )
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = _route(repo, client, destination=tmp_path / "review.csv")
    assert report["selected_for_review"] == report["ashby_publication_verified_count"] == expected
    assert len(calls) == (2 if expected or later_closure else 1)
    with repo.connect() as c:
        result = c.execute("SELECT lifecycle,last_verified_at FROM jobs WHERE id=?", (prior.id,)).fetchone()
        assert c.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    if expected:
        assert result["lifecycle"] == "changed"
        assert datetime.fromisoformat(result["last_verified_at"]) == NOW
    else:
        assert result["lifecycle"] == lifecycle
        if later_closure:
            assert datetime.fromisoformat(result["last_verified_at"]) == NOW + timedelta(seconds=1)


def test_reopened_closed_ashby_never_resends_prior_confirmed_delivery(repo, monkeypatch):
    from job_scout.storage import daily_batches

    old_now = NOW - timedelta(hours=30)
    old_publication = old_now - timedelta(hours=1)
    brief = US_BRIEF.model_copy(update={"client_id": "ashby-reopen-history"})
    destination = sheet_destination("example123", "Sheet1")
    row = _row(1, publishedAt=old_publication.isoformat())
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        return httpx.Response(200, text=_FORM, headers={"Content-Type": "text/html"})

    class OldClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return old_now.astimezone(tz) if tz else old_now.replace(tzinfo=None)

    class NewClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", OldClock)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = verify_and_route_leads(
            [_lead(1)], repository=repo, brief=brief, now=old_now, client=client,
            destination=destination, max_employer_requests=2, ashby_review_state=AshbyBoardReviewState(),
            ashby_review_boards=frozenset({"acme"}), accept_ashby_publication=True,
        )
        assert first["selected_for_review"] == 1
        prepared = _batch(repo)
        fake = FakeSheets()
        assert finalize_daily_batch(repository=repo, batch_id=prepared.batch_id, sheets_gateway=fake).status == "delivered"
        job_id = prepared.items[0].representative_job_id
        with repo.connect() as c:
            c.execute(
                "UPDATE jobs SET lifecycle='closed',last_verified_at=? WHERE id=?",
                ((NOW - timedelta(hours=24)).isoformat(), job_id),
            )
        monkeypatch.setattr(daily_batches, "datetime", NewClock)
        row["publishedAt"] = (NOW - timedelta(hours=8)).isoformat()
        second = verify_and_route_leads(
            [_lead(1)], repository=repo, brief=brief, now=NOW, client=client,
            destination=destination, max_employer_requests=2, idempotency_key="reopened",
            ashby_review_state=AshbyBoardReviewState(), ashby_review_boards=frozenset({"acme"}),
            accept_ashby_publication=True,
        )
    assert second["selected_for_review"] == second["ashby_publication_verified_count"] == 0
    assert second["employer_requests_sent"] == 1 and len(calls) == 3 and fake.append_calls == 1
    with repo.connect() as c:
        assert c.execute("SELECT lifecycle FROM jobs WHERE id=?", (job_id,)).fetchone()["lifecycle"] == "closed"


def _ashby_spa_html(posting_id: str, *, is_listed=True, is_confidential=False, deadline=None, extra_desc="ok;done"):
    import json

    app_data = {
        "maintenanceMode": False,
        "posting": {
            "id": posting_id,
            "isListed": is_listed,
            "isConfidential": is_confidential,
            "applicationDeadline": deadline,
            "descriptionHtml": f"<p>{extra_desc}</p>",
        },
    }
    return f"<!doctype html><html><body><script>window.__appData = {json.dumps(app_data)};</script></body></html>"


def _ashby_gql_body(
    posting_id: str,
    *,
    is_listed=True,
    is_confidential=False,
    published_date=None,
    deadline=None,
    email_deactivated=False,
    include_resume=True,
):
    fields = [
        {"isRequired": True, "field": {"path": "_systemfield_name", "type": "String", "isDeactivated": False}},
        {"isRequired": True, "field": {"path": "_systemfield_email", "type": "Email", "isDeactivated": email_deactivated}},
    ]
    if include_resume:
        fields.append(
            {"isRequired": True, "field": {"path": "_systemfield_resume", "type": "File", "isDeactivated": False}}
        )
    return {
        "data": {
            "jobPosting": {
                "id": posting_id,
                "isListed": is_listed,
                "isConfidential": is_confidential,
                "publishedDate": published_date,
                "applicationDeadline": deadline,
                "applicationForm": {"sections": [{"fieldEntries": fields}]},
            }
        }
    }


def test_ashby_spa_form_verifies_via_read_only_graphql_get(repo, tmp_path):
    import hashlib
    import json

    row = _row(1)
    posting_id = row["id"]
    published_day = datetime.fromisoformat(row["publishedAt"]).date().isoformat()
    html = _ashby_spa_html(posting_id, extra_desc="semicolon; inside; html")
    gql_bytes = json.dumps(_ashby_gql_body(posting_id, published_date=published_day)).encode("utf-8")
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        assert request.method == "GET" and "authorization" not in request.headers
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [row]})
        if request.url.path == "/api/non-user-graphql":
            assert request.url.params.get("op") == "ApiJobPosting"
            assert json.loads(request.url.params["variables"]) == {
                "organizationHostedJobsPageName": "acme",
                "jobPostingId": posting_id,
            }
            return httpx.Response(
                200,
                content=gql_bytes,
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
        assert str(request.url) == row["applyUrl"]
        return httpx.Response(200, text=html, headers={"Content-Type": "text/html; charset=utf-8"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        result = _route(repo, client, cap=4, destination=tmp_path / "spa.csv")

    assert result["ashby_publication_verified_count"] == result["selected_for_review"] == 1
    assert result["employer_requests_sent"] == len(calls) == 3
    proof = _batch(repo).request.ashby_publication_proofs[0]
    assert isinstance(proof, AshbyPublicationProof)
    assert proof.observed_form_url == row["applyUrl"]
    assert proof.form_sha256 == hashlib.sha256(html.encode("utf-8") + b"\n" + gql_bytes).hexdigest()


@pytest.mark.parametrize(("case", "expected_status", "expected_requests"), [
    ("budget_one", "budget_held", 1),
    ("html_unlisted", "form_closed_signal", 1),
    ("html_deadline", "form_controls_unproven", 1),
    ("gql_missing_posting", "form_closed_signal", 2),
    ("gql_unlisted", "form_closed_signal", 2),
    ("gql_wrong_id", "form_controls_unproven", 2),
    ("gql_deadline", "form_controls_unproven", 2),
    ("gql_date_mismatch", "form_controls_unproven", 2),
    ("gql_deactivated_email", "form_controls_unproven", 2),
    ("gql_missing_resume", "form_controls_unproven", 2),
    ("gql_errors", "form_controls_unproven", 2),
    ("gql_429", "form_rate_limited", 2),
    ("gql_500", "form_http_500", 2),
    ("gql_non_json", "form_controls_unproven", 2),
    ("gql_network_error", "form_request_held", 2),
])
def test_ashby_spa_form_fails_closed_with_exact_request_count(case, expected_status, expected_requests):
    from job_scout.application_proof import probe_application

    row = _row(1)
    posting_id = row["id"]
    published_at = datetime.fromisoformat(row["publishedAt"])
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as dummy:
        job = AshbyCollector(dummy)._normalize(
            _AshbyJob.model_validate(row), SourceTarget(board_id="acme", company="Acme"), None
        )
    html = _ashby_spa_html(
        posting_id,
        is_listed=case != "html_unlisted",
        deadline="2026-12-30T00:00:00Z" if case == "html_deadline" else None,
    )
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        assert request.method == "GET" and "authorization" not in request.headers
        if request.url.path != "/api/non-user-graphql":
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})
        if case == "gql_network_error":
            raise httpx.ConnectError("connection reset", request=request)
        if case == "gql_429":
            return httpx.Response(429)
        if case == "gql_500":
            return httpx.Response(500)
        if case == "gql_non_json":
            return httpx.Response(200, text="<html>oops</html>", headers={"Content-Type": "text/html"})
        if case == "gql_missing_posting":
            return httpx.Response(200, json={"data": {"jobPosting": None}})
        if case == "gql_errors":
            return httpx.Response(200, json={"errors": [{"message": "failed"}]})
        return httpx.Response(
            200,
            json=_ashby_gql_body(
                "00000000-0000-0000-0000-000000000000" if case == "gql_wrong_id" else posting_id,
                is_listed=case != "gql_unlisted",
                published_date=(
                    (published_at - timedelta(days=5)).date().isoformat()
                    if case == "gql_date_mismatch"
                    else published_at.date().isoformat()
                ),
                deadline="2026-12-30T00:00:00Z" if case == "gql_deadline" else None,
                email_deactivated=case == "gql_deactivated_email",
                include_resume=case != "gql_missing_resume",
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        proof = probe_application(job, client, remaining_requests=1 if case == "budget_one" else 2)

    assert proof.status == expected_status
    assert proof.requests == len(calls) == expected_requests
    assert proof.form_url is None and proof.body_sha256 is None

