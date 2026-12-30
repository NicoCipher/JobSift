"""Personio offset-bearing SSR publication supports its explicit local day."""
from dataclasses import replace
from datetime import UTC, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_optional_exact_publication import FORM
from test_personio_private_review import APPLY, BOARD, PAGE, POST, record, response
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_workable_private_review import KEY

from job_scout import headcountlabs, personio_private_review, source_discovery
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.models import Job, MatchDecision
from job_scout.exact_optional_publication import optional_page_history_hold
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.matching.matcher import match_job
from job_scout.operator_clients import OperatorClientStore
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository


@pytest.mark.parametrize("eu",[False,True])
@pytest.mark.parametrize("board_only",[False,True])
@pytest.mark.parametrize("scenario",[
    "good","negative_offset","utc_day","utc_source","cutoff","stale","older_by_second",
    "wrong_day","future","closed","hidden_form","missing_day","offsetless","invalid_offset","wrong_posting",
])
def test_personio_source_offset_day_reaches_shared_matching(repo,monkeypatch,tmp_path,eu,board_only,scenario):  # noqa: F811
    brief,sheet,dest,grant=mixed_setup(repo,monkeypatch,tmp_path,cap=7 if board_only else 4,eu=eu)
    country = "DE" if eu else "US"
    if eu:
        brief=_europe_rehearsal_brief(brief,["DE"]).model_copy(update={"client_id":grant.client_id})
        profile=ClientDeliveryProfileStore(repo).get(grant.client_id,dest.destination_id)
        managed=OperatorClientStore(repo).upsert(client_id=grant.client_id,display_name="Fixture",
            destination_id=dest.destination_id,destination_name="Fixture",sourcing_plan_id=profile.sourcing_plan_id,brief=brief)
        grant=replace(grant,brief_sha256=managed.brief_sha256)
    grant=replace(grant,provider_boards=(("personio",frozenset({BOARD})),),board_discovery_enabled=board_only)
    monkeypatch.setattr(personio_private_review,"PERSONIO_PRIVATE_REVIEW_ALLOWED_BOARDS",frozenset({BOARD}))
    title="Senior Software Engineer"
    indexed=record(country=country)
    zone=timezone(timedelta(hours=1))
    stamp=(NOW.replace(hour=0,minute=30)-timedelta(hours=1)).astimezone(zone)
    if scenario=="negative_offset":
        stamp=NOW.replace(hour=0,minute=30).astimezone(timezone(timedelta(hours=-1)))
    if scenario=="utc_source":
        stamp=stamp.astimezone(UTC)
    if scenario=="cutoff":
        stamp=(NOW-timedelta(hours=72)).astimezone(timezone(timedelta(hours=-12)))
    if scenario=="stale":
        stamp=(NOW-timedelta(hours=73)).astimezone(zone)
    if scenario=="older_by_second":
        stamp=(NOW-timedelta(hours=72,seconds=1)).astimezone(timezone(timedelta(hours=-12)))
    if scenario=="future":
        stamp=(NOW+timedelta(hours=1)).astimezone(zone)
    if scenario=="invalid_offset":
        stamp=stamp.astimezone(timezone(timedelta(hours=15)))
    day=stamp.date().isoformat()
    if scenario=="utc_day":
        day=stamp.astimezone(UTC).date().isoformat()
    if scenario=="wrong_day":
        day=(stamp+timedelta(days=1)).date().isoformat()
    if scenario=="missing_day":
        day=None
    positives={"good","negative_offset","utc_day","utc_source","cutoff"}
    forms=positives|{"closed","hidden_form"}
    feed=f"https://{BOARD}/xml?language=en"
    calls=[]
    def respond(req):
        calls.append(str(req.url))
        assert req.method=="GET"
        if str(req.url)==feed:
            assert board_only
            return httpx.Response(200,text=f"<workzag-jobs><position><id>{POST}</id><name>{title}</name></position></workzag-jobs>")
        if str(req.url)==PAGE:
            def model_change(model):
                model["job"].update(
                    published_at=stamp.replace(tzinfo=None).isoformat() if scenario=="offsetless" else stamp.isoformat(),
                    created_at=(stamp-timedelta(hours=1)).isoformat(),
                )
                if scenario=="wrong_posting":
                    model["job"]["id"]="999999"
            return response(country=country,detail_change={"datePosted":day},change=model_change)
        if str(req.url)==APPLY:
            assert scenario in forms
            if scenario=="closed":
                return httpx.Response(410)
            form='<div hidden>'+FORM+'</div>' if scenario=="hidden_form" else FORM
            return httpx.Response(200,text=form,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":0 if board_only else 1})
        assert not board_only
        return httpx.Response(200,json={"data":[indexed],"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    def runner(*args,**kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=None if eu else brief,delay_seconds=0,clock=lambda:NOW)
    result=source_discovery.run_once(database=Path(repo.path),base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path/"report.json",max_health_checks=28 if board_only else 16,enable_headcountlabs=True,now=NOW,
        headcountlabs_factory=runner,discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})(),
        deferred_review_binding=(grant.client_id,grant.profile_id,KEY),publication_preparation_grant=grant)
    expected=1 if scenario in positives else 0
    assert result["headcountlabs"]["personio_publication_prepared"]==expected, calls
    employer_calls=[url for url in calls if BOARD in url]
    expected_calls=([feed] if board_only else [])+[PAGE]
    if scenario in forms:
        expected_calls.append(APPLY)
    assert employer_calls==expected_calls and len(employer_calls)<=grant.max_requests
    assert sheet.append_calls==0
    if expected:
        independent=SQLiteRepository(repo.path,initialized_only=True) if not repo.remote_url else repo
        batch=DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count==1 and batch.request.employer_publication_proofs[0].source=="personio"
        with independent.connect() as c:
            row=c.execute("SELECT payload_json FROM jobs WHERE source='personio'").fetchone()
        job=Job.model_validate_json(row["payload_json"])
        assert job.title==title and match_job(job,brief).decision is MatchDecision.STRONG_MATCH
        assert job.posted_at==stamp and job.posted_at.utcoffset()==timedelta(0)
        proof=batch.request.employer_publication_proofs[0]
        expected_offset=timedelta(0) if day==stamp.astimezone(UTC).date().isoformat() else stamp.utcoffset()
        assert proof.published_at==stamp and proof.published_at.utcoffset()==expected_offset
        assert proof.matches(job)
        roundtrip=type(proof).model_validate_json(proof.model_dump_json())
        assert roundtrip.published_at.utcoffset()==expected_offset and roundtrip.matches(job)
        if expected_offset:
            lost_offset=proof.model_copy(update={"published_at":proof.published_at.astimezone(UTC)})
            assert not lost_offset.matches(job)
            changed_raw=job.model_copy(update={"raw_metadata":{**job.raw_metadata,"published_at":stamp.astimezone(UTC).isoformat()}})
            assert not proof.matches(changed_raw)
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert sheet.append_calls==1
        assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        assert sheet.append_calls==1
        # Equivalent timestamp representation is not a new delivered vacancy.
        alternate=stamp.astimezone(UTC) if expected_offset else stamp
        replay_job=job.model_copy(update={"raw_metadata":{**job.raw_metadata,
            "published_at":alternate.isoformat(),"structured_day":alternate.date().isoformat()}})
        with independent.connect() as c:
            assert optional_page_history_hold(c,replay_job)
    else:
        assert DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri) is None


@pytest.mark.skipif(POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
                    reason="native disposable CI PostgreSQL only")
@pytest.mark.parametrize("scenario",["good","utc_day","cutoff","wrong_day"])
def test_native_personio_offset_receipt(repo,migration_database,monkeypatch,tmp_path,scenario):  # noqa: F811
    from job_scout.storage.postgres import PostgresRepository

    actual=PostgresRepository(migration_database,initialized_only=True)
    test_personio_source_offset_day_reaches_shared_matching(actual,monkeypatch,tmp_path,True,True,scenario)
