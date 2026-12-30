"""Runtime proof replay for approved per-post Gem age; all provider I/O mocked."""
from datetime import timedelta

import httpx
import pytest
from test_ashby_publication_proof import _batch, repo  # noqa: F401
from test_gem_private_review import API, PAYLOAD, URL
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_postgres_integration import POSTGRES_URL, migration_database

from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.headcountlabs import extract_headcountlabs_lead
from job_scout.headcountlabs_verify import verify_and_route_leads
from job_scout.history import source_identity
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import GemPublicationProof
from job_scout.storage.daily_batches import DailyBatchStore

__all__ = ["migration_database"]

FORM = '<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>'


def lead():
    return extract_headcountlabs_lead(
        _hcl_record("gem-fixture", URL, "gem", source_posting_id="post_001"),
        region="us", allowed_countries={"US"}, brief=US_BRIEF,
    )


def route(repo, client, destination, *, active=True, cap=3, brief=US_BRIEF):  # noqa: F811
    return verify_and_route_leads(
        [lead()], repository=repo, brief=brief, now=NOW, client=client,
        destination=destination, max_employer_requests=cap,
        employer_publication_gem_boards=frozenset({"gem-fixture"}) if active else frozenset(),
    )


@pytest.mark.parametrize("scenario,count,selected", [
    ("positive", 2, 1), ("old_draft", 2, 1), ("exact_cutoff", 2, 1),
    ("disabled", 0, 0), ("date_only", 1, 0),
    ("stale", 1, 0), ("archived_stale_date", 1, 0), ("future", 1, 0), ("wrong_post", 1, 0),
    ("hybrid", 1, 0), ("form_closed", 2, 0), ("no_form", 2, 0),
    ("cross_post_redirect", 2, 0), ("budget", 1, 0),
])
def test_actual_isolated_entrypoint(repo, tmp_path, scenario, count, selected):  # noqa: F811
    payload = dict(PAYLOAD)
    if scenario == "old_draft":
        payload["created_at"] = (NOW-timedelta(days=30)).isoformat()
    elif scenario == "exact_cutoff":
        payload["first_published_at"] = (NOW-timedelta(hours=72)).isoformat()
        payload["created_at"] = (NOW-timedelta(days=30)).isoformat()
    elif scenario == "date_only":
        payload["first_published_at"] = "2026-12-23"
    elif scenario == "stale":
        payload["first_published_at"] = (NOW-timedelta(hours=73)).isoformat()
    elif scenario == "archived_stale_date":
        # Recorded Friday Harbor employer date, replayed without a new request.
        payload["first_published_at"] = "2026-11-23T21:50:06.808Z"
        payload["created_at"] = "2026-11-23T20:00:00Z"  # synthetic chronology control
    elif scenario == "future":
        payload["first_published_at"] = (NOW+timedelta(minutes=1)).isoformat()
    elif scenario == "wrong_post":
        payload["id"] = "post_002"
    elif scenario == "hybrid":
        payload["location_type"] = "hybrid"
    calls = []

    def handler(request):
        calls.append(str(request.url))
        assert request.method == "GET"
        if str(request.url) == API:
            return httpx.Response(200, json=payload)
        assert str(request.url) == URL
        if scenario == "form_closed":
            return httpx.Response(410)
        if scenario == "cross_post_redirect":
            return httpx.Response(302, headers={"location": URL.replace("post_001", "post_002")})
        return httpx.Response(200, text=FORM if scenario != "no_form" else "<script>load()</script>",
                              headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        out = route(repo, client, tmp_path/"review.csv", active=scenario!="disabled",
                    cap=1 if scenario=="budget" else 3)
    assert out["employer_requests_sent"] == len(calls) == count
    assert out["selected_for_review"] == selected
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == selected
    if selected:
        request = _batch(repo).request
        proof = request.employer_publication_proofs[0]
        assert isinstance(proof, GemPublicationProof) and proof.internal_job_id == "job_001"
        assert proof.requisition_id == "R001" and proof.observed_form_url == URL
        assert "ashby_publication_proofs" not in request.model_dump(mode="json")
        # Omitted proof is never a compatible legacy delivery request.
        missing = DailyBatchRequest.model_validate({
            **request.model_dump(), "idempotency_key": "missing", "employer_publication_proofs": None,
        })
        result = prepare_daily_batch(repository=repo, request=missing)
        assert result.selected_count == 0
        asserted = request.model_copy(update={"idempotency_key": "bad-proof",
            "employer_publication_proofs": (proof.model_copy(update={"requisition_id": "other"}),)})
        assert prepare_daily_batch(repository=repo, request=asserted).selected_count == 0


def test_exact_gem_identity_no_alias_guessing():
    assert source_identity(URL) == ("gem", "gem-fixture", "post_001")
    for link in (URL+"/apply", URL+"?source=foo", URL+"#x", URL.replace("post_001", "post%5F001"),
                 URL.replace("jobs.gem.com", "jobs.gem.com.evil.invalid"),
                 URL.replace("jobs.gem.com", "name@jobs.gem.com")):
        assert source_identity(link) == (None, None, None)


def test_gem_alias_after_prepare_blocks_append_and_no_legacy_proof(repo, tmp_path):  # noqa: F811
    def handler(request):
        return (httpx.Response(200, json=PAYLOAD) if str(request.url) == API else
                httpx.Response(200, text=FORM, headers={"content-type": "text/html"}))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = route(repo, client, tmp_path/"review.csv")
    assert result["selected_for_review"] == 1
    batch = _batch(repo)
    with repo.connect() as c:
        row = c.execute("SELECT payload_json FROM jobs").fetchone()
    from job_scout.domain.models import Job
    job = Job.model_validate_json(row["payload_json"])
    alias = Job.model_validate({**job.model_dump(mode="json"),
        "id": "gem-alias", "source_job_id": "other", "canonical_url": URL.replace("post_001", "other"),
        "job_url": URL.replace("post_001", "other"), "apply_url": URL.replace("post_001","other"), "raw_metadata": {
            **job.raw_metadata, "id": "other", "absolute_url": URL.replace("post_001", "other"),
        },
    })
    repo.upsert_job(alias)
    outcome = finalize_daily_batch(repository=repo, batch_id=batch.batch_id)
    assert outcome.status == "failed"
    assert not (tmp_path/"review.csv").exists()
    with repo.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 0


def _positive_handler(request):
    assert request.method == "GET"
    return (httpx.Response(200, json=PAYLOAD) if str(request.url) == API else
            httpx.Response(200, text=FORM, headers={"content-type": "text/html"}))


def test_normal_runner_trusted_proof_stays_preparation_only(repo, tmp_path):  # noqa: F811
    from job_scout.gem_publication import stage_gem_publication, verify_gem_publication
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    brief = US_BRIEF.model_copy(update={"client_id": "gem-trusted-fixture"})
    DailyBatchStore(repo)
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        status, count, job, proof = verify_gem_publication(
            lead(), brief, now=NOW, client=client, repository=repo,
            authorized_boards=frozenset({"gem-fixture"}), remaining_requests=2,
        )
    assert status == "employer_publication_verified" and count == 2
    assert stage_gem_publication(repo, job, brief, proof, now=NOW)
    snapshot = load_recent_inventory_snapshot(repository=repo, evaluated_at=NOW)
    config = LiveRunnerConfig(
        plan_path=tmp_path/"unused.json", database_path=tmp_path/"unused.sqlite3",
        csv_path=tmp_path/"normal.csv", reports_dir=tmp_path/"reports",
        spreadsheet_id=None, sheet_tab=None, quota=5, interval_seconds=3600,
        timezone="UTC", auto_release=False, allow_partial=False, run_once=True,
        validation_only=True, source_before_delivery=False,
    )
    result = run_once(
        config, repository=repo, brief_override=brief, plan_id_override="fixture-plan",
        brief_revision_id_override="revision", brief_sha256_override="a"*64,
        recent_inventory_snapshot=snapshot, employer_publication_proofs=(proof,),
    )
    assert result["action"] == "validated" and result["selected_count"] == 1
    assert _batch(repo).request.employer_publication_proofs == (proof,)
    assert not config.csv_path.exists()


def _positive_final_and_replay(repository, tmp_path):
    from test_daily_batch import FakeSheets

    from job_scout.export.batch_sheets import sheet_destination

    brief = US_BRIEF.model_copy(update={"client_id": "gem-final-fixture"})
    destination = sheet_destination("example123", "Sheet1")
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        result = route(repository, client, destination, brief=brief)
    assert result["selected_for_review"] == 1
    batch = _batch(repository)
    fake = FakeSheets()
    done = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=fake)
    assert done.status == "delivered" and fake.append_calls == 1
    replay = finalize_daily_batch(repository=repository, batch_id=batch.batch_id, sheets_gateway=fake)
    assert replay.status == "delivered" and fake.append_calls == 1
    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        retry = verify_and_route_leads(
            [lead()], repository=repository, brief=brief, now=NOW, client=client,
            destination=destination, idempotency_key="separate-second", max_employer_requests=2,
            employer_publication_gem_boards=frozenset({"gem-fixture"}),
        )
    assert retry["selected_for_review"] == 0
    assert retry["employer_requests_sent"] == 1  # history held before form
    assert fake.append_calls == 1


def test_actual_gem_final_and_repeat(repo, tmp_path):  # noqa: F811
    _positive_final_and_replay(repo, tmp_path)


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
                    reason="requires native GitHub-CI PostgreSQL")
def test_native_gem_final_and_repeat(migration_database, tmp_path, monkeypatch):
    from datetime import datetime

    from job_scout.storage import daily_batches
    from job_scout.storage.postgres import PostgresRepository

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", FrozenDateTime)
    repository = PostgresRepository(migration_database, initialized_only=True)
    _positive_final_and_replay(repository, tmp_path)


@pytest.mark.parametrize("condition", ["changed_content", "changed_date", "closed", "alias"])
def test_known_post_or_parent_conflict_held_before_form(repo, tmp_path, condition):  # noqa: F811
    from job_scout.domain.models import Job

    with httpx.Client(transport=httpx.MockTransport(_positive_handler)) as client:
        result = route(repo, client, tmp_path/"first.csv")
    assert result["selected_for_review"] == 1
    with repo.connect() as c:
        existing = Job.model_validate_json(c.execute("SELECT payload_json FROM jobs").fetchone()[0])
    payload = dict(PAYLOAD)
    if condition == "changed_content":
        payload["content"] += "<p>Updated details</p>"
    elif condition == "changed_date":
        payload["first_published_at"] = (NOW-timedelta(minutes=20)).isoformat()
    elif condition == "closed":
        with repo.connect() as c:
            c.execute("UPDATE jobs SET lifecycle='closed' WHERE id=?", (existing.id,))
    else:
        alias = Job.model_validate({
            **existing.model_dump(mode="json"), "id":"prior-parent-alias", "source_job_id":"alias",
            "canonical_url":URL.replace("post_001","alias"), "job_url":URL.replace("post_001","alias"),
            "apply_url":URL.replace("post_001","alias"), "raw_metadata":{
                **existing.raw_metadata, "id":"alias", "absolute_url":URL.replace("post_001","alias"),
            },
        })
        repo.upsert_job(alias)

    def handler(request):
        assert str(request.url) == API  # no form GET for known contradiction
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = route(repo, client, tmp_path/"second.csv")
    assert result["selected_for_review"] == 0 and result["employer_requests_sent"] == 1
