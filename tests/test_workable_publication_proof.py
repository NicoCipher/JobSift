"""Isolated capture -> verified Workable proof -> existing receipt tests."""
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, US_BRIEF
from test_job34_paired_delivery import Sheet, destination
from test_postgres_integration import POSTGRES_URL, migration_database
from test_workable_private_review import PAYLOAD, URL
from test_workable_publication_observation import DETAIL, TARGET, WIDGET

from job_scout.collectors.workable import WorkableCollector
from job_scout.domain.daily_batch import DailyBatchRequest
from job_scout.domain.models import Job
from job_scout.orchestration.daily_batch import finalize_daily_batch, prepare_daily_batch
from job_scout.posting_freshness import WorkablePublicationProof
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.workable_publication import stage_workable_publication, verify_workable_publication

__all__ = ["migration_database"]

FORM = '<form><input type="email"><input type="file" name="resume"><button type="submit">Apply</button></form>'
VACANCY = f'<a href="{URL}/apply">Apply now</a>'
BRIEF = US_BRIEF.model_copy(update={"client_id": "workable-proof-fixture"})


class Fixture:
    def __init__(self, *, widget=None, detail=None, page=VACANCY, form=FORM):
        self.calls = []
        self.day = (NOW-timedelta(hours=1)).date().isoformat()
        self.row = {
            "shortcode": "WORKABLE001", "title": "Senior Software Engineer",
            "created_at": self.day, "published_on": self.day,
            "employment_type": "Full-time", "locations": PAYLOAD["locations"],
        } | (widget or {})
        self.detail = PAYLOAD | (detail or {})
        self.page, self.form = page, form

    def handler(self, request):
        assert request.method == "GET"
        url = str(request.url)
        self.calls.append(url)
        if url == WIDGET:
            return httpx.Response(200, json={"jobs": [self.row]})
        if url == DETAIL:
            return httpx.Response(200, json=self.detail)
        assert url in {URL, URL+"/apply"}
        return httpx.Response(200, text=self.page if url == URL else self.form,
                              headers={"content-type": "text/html"})

    def capture(self, client, *, enabled=True):
        observations = []
        result = WorkableCollector(client, clock=lambda: NOW, detail_budget=1).collect(
            TARGET, publication_observer=observations.append if enabled else None,
        )
        return result, observations


def _verify(observation, repository, client, *, budget=2, board="flosum", url=URL):
    return verify_workable_publication(
        observation, posting_url=url, brief=BRIEF, now=NOW, client=client,
        repository=repository, authorized_boards=frozenset({board}), remaining_requests=budget,
    )


def _request(repository, dest, job, proof, *, key="workable-proof"):
    return DailyBatchRequest(
        client_id=BRIEF.client_id, destination=dest.logical_uri, destination_id=dest.destination_id,
        destination_config_sha256=dest.config_sha256, requested_quota=1, idempotency_key=key,
        candidate_job_ids=(job.id,), evidence_scope_id="fixture", evaluation_id=key,
        evidence_sha256=DailyBatchStore(repository).evidence_digest(BRIEF.client_id, (job.id,)),
        max_posting_age_hours=72, unknown_posting_age_policy="reject", freshness_evaluated_at=NOW,
        employer_publication_proofs=(proof,) if proof is not None else None,
    )


def _scope(repository, monkeypatch):
    gateway = Sheet("workable-proof-fixture")
    dest = destination(repository, BRIEF.client_id, gateway)
    for key, val in {
        "JOBSIFT_WORKABLE_CANARY_ENABLED": "true", "JOBSIFT_WORKABLE_PUBLISH_ENABLED": "true",
        "JOBSIFT_WORKABLE_PUBLISH_CLIENT_ID": BRIEF.client_id,
        "JOBSIFT_WORKABLE_PUBLISH_DESTINATION_ID": dest.destination_id,
    }.items():
        monkeypatch.setenv(key, val)
    return gateway, dest


def _stage(repository, *, fixture=None, native=False):
    DailyBatchStore(repository)
    fixture = fixture or Fixture()
    with httpx.Client(transport=httpx.MockTransport(fixture.handler)) as client:
        native_result, observations = fixture.capture(client)
        assert len(observations) == 1 and fixture.calls == [WIDGET, DETAIL]
        if native:
            repository.upsert_jobs(native_result.jobs)
        status, count, job, proof = _verify(observations[0], repository, client)
        assert (status, count) == ("employer_publication_verified", 2)
    assert fixture.calls == [WIDGET, DETAIL, URL, URL+"/apply"]
    assert isinstance(proof, WorkablePublicationProof)
    assert stage_workable_publication(repository, job, BRIEF, proof, now=NOW)
    return job, proof, native_result.jobs[0]


def _final_replay(repository, monkeypatch):
    gateway, dest = _scope(repository, monkeypatch)
    job, proof, _ = _stage(repository, native=True)
    assert proof.publication_at == NOW-timedelta(hours=1)
    no_proof = prepare_daily_batch(repository=repository, request=_request(
        repository, dest, job, None, key="legacy-without-proof",
    ))
    assert no_proof.selected_count == 0
    batch = prepare_daily_batch(repository=repository, request=_request(repository,dest,job,proof))
    assert batch.selected_count == 1
    gateway.uncertain = True
    result = finalize_daily_batch(repository=repository,batch_id=batch.batch_id,sheets_gateway=gateway)
    assert result.status == "failed" and gateway.append_calls == 1 and len(gateway.values) == 2
    again = finalize_daily_batch(repository=repository,batch_id=batch.batch_id,sheets_gateway=gateway)
    assert again.status == "delivered" and gateway.append_calls == 1 and len(gateway.values) == 2
    next_result = prepare_daily_batch(repository=repository,request=_request(
        repository,dest,job,proof,key="next-run",
    ))
    assert next_result.selected_count == 0
    for empty in (no_proof,next_result):
        DailyBatchStore(repository).discard_prepared(empty.batch_id,expected_generation_id=empty.generation_id)
    repository.prune_stale_inventory(now=NOW+timedelta(hours=80))
    with repository.connect() as c:
        retained=Job.model_validate_json(c.execute("SELECT payload_json FROM jobs WHERE id=?",(job.id,)).fetchone()[0])
    assert retained.raw_metadata == {"employer_publication_required": True}
    assert retained.description_text is None


def test_actual_native_capture_default_off_and_final_duplicate_safe(repo, monkeypatch):  # noqa: F811
    baseline = Fixture()
    with httpx.Client(transport=httpx.MockTransport(baseline.handler)) as client:
        result, observations = baseline.capture(client, enabled=False)
        assert result.jobs and not observations and baseline.calls == [WIDGET, DETAIL]
    _final_replay(repo, monkeypatch)


@pytest.mark.parametrize("case", ["missing_widget", "boardless", "wrong_board", "changed_day", "unknown_date",
                                  "no_anchor", "hidden_form", "budget"])
def test_missing_or_contradictory_evidence_holds_without_unbounded_requests(repo, case):  # noqa: F811
    DailyBatchStore(repo)
    fixture = Fixture(page="<p>No apply</p>" if case=="no_anchor" else VACANCY,
                      form="<template>"+FORM+"</template>" if case=="hidden_form" else FORM)
    with httpx.Client(transport=httpx.MockTransport(fixture.handler)) as client:
        _, observed = fixture.capture(client)
        capture = observed[0]
        if case == "missing_widget":
            capture = replace(capture, widget_row={})
        if case == "changed_day":
            capture = replace(capture, widget_row={**capture.widget_row,"published_on":"2020-01-01"})
        if case == "unknown_date":
            capture = replace(capture, detail_response=httpx.Response(
                200,json={**PAYLOAD,"published":NOW.date().isoformat()},request=httpx.Request("GET",DETAIL),
            ))
        status, requests, job, proof = _verify(
            capture,repo,client,budget=1 if case=="budget" else 2,
            board="methods" if case=="wrong_board" else "flosum",
            url="https://apply.workable.com/j/WORKABLE001/apply" if case=="boardless" else URL,
        )
    assert job is None and proof is None and status!="employer_publication_verified"
    expected = 1 if case=="no_anchor" else 2 if case=="hidden_form" else 0
    assert requests == expected and len(fixture.calls)==2+expected


def _marker_survives(repository, monkeypatch):
    gateway, dest = _scope(repository, monkeypatch)
    job, proof, native_job = _stage(repository)
    prepared=prepare_daily_batch(repository=repository,request=_request(repository,dest,job,proof))
    assert prepared.selected_count == 1
    # Actual subsequent legacy native canary result overwrites detailed evidence.
    repository.upsert_jobs([native_job])
    # A fresh legacy object has no marker; even the single-row upsert preserves
    # the stored value (the bulk implementation mutates its input object).
    native_again=Job.model_validate({**native_job.model_dump(mode="json"), "raw_metadata":{
        k:v for k,v in native_job.raw_metadata.items() if k!="employer_publication_required"
    }})
    repository.upsert_job(native_again)
    with repository.connect() as c:
        current=Job.model_validate_json(c.execute("SELECT payload_json FROM jobs WHERE id=?",(job.id,)).fetchone()[0])
    assert current.raw_metadata.get("employer_publication_required") is True
    assert not proof.matches(current)
    assert not repository.select_deliveries([native_job], BRIEF.client_id, "legacy.csv")
    missing=prepare_daily_batch(repository=repository,request=_request(
        repository,dest,current,None,key="legacy-refresh",
    ))
    assert missing.selected_count==0
    result=finalize_daily_batch(repository=repository,batch_id=prepared.batch_id,sheets_gateway=gateway)
    assert result.status=="failed" and len(gateway.values)==1


def test_new_workable_proof_marker_not_erased_by_native_update(repo,monkeypatch):  # noqa: F811
    _marker_survives(repo,monkeypatch)


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
                    reason="requires native GitHub-CI PostgreSQL")
@pytest.mark.parametrize("scenario", ["final","marker"])
def test_native_workable_receipt_and_marker(migration_database,monkeypatch,scenario):
    from job_scout.storage import daily_batches
    from job_scout.storage.postgres import PostgresRepository

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", FrozenDateTime)
    repository=PostgresRepository(migration_database,initialized_only=True)
    (_final_replay if scenario=="final" else _marker_survives)(repository,monkeypatch)


def test_existing_normal_runner_trusted_workable_preparation(repo, monkeypatch, tmp_path):  # noqa: F811
    from job_scout.delivery_profiles import ClientDeliveryProfileStore
    from job_scout.live_runner import LiveRunnerConfig, run_once
    from job_scout.sourcing_plan import load_recent_inventory_snapshot

    gateway, dest = _scope(repo, monkeypatch)
    _job, proof, _ = _stage(repo)
    ClientDeliveryProfileStore(repo).upsert(
        client_id=BRIEF.client_id,destination_id=dest.destination_id,sourcing_plan_id="fixture-plan",
        daily_quota=5,timezone="UTC",status="active",delivery_mode="review",
    )
    config=LiveRunnerConfig(
        plan_path=tmp_path/"unused.json",database_path=tmp_path/"unused.sqlite",
        csv_path=tmp_path/"unused.csv",reports_dir=tmp_path/"reports",
        spreadsheet_id=None,sheet_tab=None,quota=5,interval_seconds=3600,timezone="UTC",
        auto_release=False,allow_partial=False,run_once=True,source_before_delivery=False,
        destination_id=dest.destination_id,profile_managed=True,
    )
    result=run_once(
        config,repository=repo,brief_override=BRIEF,plan_id_override="fixture-plan",
        brief_revision_id_override="revision",brief_sha256_override="a"*64,
        recent_inventory_snapshot=load_recent_inventory_snapshot(repository=repo,evaluated_at=NOW),
        employer_publication_proofs=(proof,),
    )
    assert result["action"]=="prepared" and result["selected_count"]==1
    prepared=DailyBatchStore(repo).get(result["batch_id"])
    assert prepared.request.employer_publication_proofs==(proof,)
    assert gateway.append_calls==0 and not config.csv_path.exists()


@pytest.mark.parametrize("history", ["old_day", "changed_content", "closed"])
def test_prior_workable_contradiction_holds_before_form(repo,history):  # noqa: F811
    DailyBatchStore(repo)
    fixture=Fixture()
    with httpx.Client(transport=httpx.MockTransport(fixture.handler)) as client:
        native, observed=fixture.capture(client)
        prior=native.jobs[0]
        if history=="old_day":
            prior=prior.model_copy(update={"posted_at":prior.posted_at-timedelta(days=1)})
        elif history=="changed_content":
            prior=prior.model_copy(update={"description_text":"Prior changed work"})
        repo.upsert_job(prior)
        if history=="closed":
            with repo.connect() as c:
                c.execute("UPDATE jobs SET lifecycle='closed' WHERE id=?",(prior.id,))
        status,count,job,proof=_verify(observed[0],repo,client)
    assert status=="known_edit_or_contradiction" and count==1
    assert fixture.calls==[WIDGET,DETAIL,URL] and job is None and proof is None
