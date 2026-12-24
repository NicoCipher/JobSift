"""No real grant or employer/Sheet traffic; exact scoped CLI and durable claim."""
import base64
import json
import sqlite3
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from multiprocessing import get_context
from pathlib import Path
from stat import S_IMODE
from uuid import uuid4

import httpx
import pytest
from test_ashby_publication_proof import repo  # noqa: F401
from test_headcountlabs_verify import NOW, _hcl_record
from test_mixed_publication_preparation import REAL_CLIENT, mixed_setup
from test_postgres_integration import POSTGRES_URL, migration_database  # noqa: F401
from test_teamtailor_private_review import BOARD, DETAIL, POST, URL, page
from test_teamtailor_publication_proof import ANCHOR, APPLY, FORM
from test_workable_private_review import KEY

from job_scout import headcountlabs, source_discovery
from job_scout.orchestration.daily_batch import finalize_daily_batch
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


def _concurrent_claim(database, grant_id, barrier, answers):
    store = SourceDiscoveryStore(SQLiteRepository(database))
    barrier.wait()
    answers.put(store.claim_publication_grant(
        grant_id=grant_id, policy_sha256="a"*64, expires_at=NOW+timedelta(hours=1),
        max_requests=8, now=NOW,
    ))


def test_cross_process_same_grant_spends_once_even_after_restart(tmp_path):
    database = tmp_path / "race.sqlite3"
    store = SourceDiscoveryStore(SQLiteRepository(database))
    identity = str(uuid4())
    ctx = get_context("fork")
    barrier, answers = ctx.Barrier(2), ctx.Queue()
    processes = [ctx.Process(target=_concurrent_claim, args=(database,identity,barrier,answers))
                 for _ in range(2)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(10)
        assert process.exitcode == 0
    assert sorted(answers.get(timeout=3) for _ in processes) == [False, True]
    # A changed digest cannot reset an already charged reservation.
    assert not store.claim_publication_grant(
        grant_id=identity, policy_sha256="b"*64, expires_at=NOW+timedelta(hours=1),
        max_requests=15, now=NOW+timedelta(minutes=1),
    )
    with store.repository.connect() as c:
        row = c.execute("SELECT crawl_id FROM source_discovery_cursors "
                        "WHERE discovery_source='publication-grant-v1' AND query_id=?",
                        (identity,)).fetchone()
    assert json.loads(row[0])["reserved_requests"] == 8
    store.prune_evidence(now=NOW+timedelta(days=60))
    store.prune_inactive_targets(now=NOW+timedelta(days=60))
    with pytest.raises(ValueError, match="immutable"):
        store.set_cursor(discovery_source="publication-grant-v1", query_id=identity,
                         crawl_id="reset", page=0, pages=1, updated_at=NOW)
    assert json.loads(store.get_cursor(discovery_source="publication-grant-v1",
                                      query_id=identity)["crawl_id"])["reserved_requests"] == 8
    with store.repository.connect() as c:
        c.execute("UPDATE source_discovery_cursors SET crawl_id='malformed-marker' "
                  "WHERE discovery_source='publication-grant-v1' AND query_id=?", (identity,))
    # Even corrupt content is occupied, never interpreted as a refundable grant.
    assert not store.claim_publication_grant(
        grant_id=identity, policy_sha256="b"*64, expires_at=NOW+timedelta(hours=1),
        max_requests=15, now=NOW,
    )


def _postgres_claim(database, grant_id, barrier, answers):
    from job_scout.storage.postgres import PostgresRepository

    store = SourceDiscoveryStore(PostgresRepository(database, initialized_only=True))
    barrier.wait()
    answers.put(store.claim_publication_grant(
        grant_id=grant_id, policy_sha256="a"*64, expires_at=NOW+timedelta(hours=1),
        max_requests=8, now=NOW,
    ))


@pytest.mark.skipif(
    POSTGRES_URL != "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    reason="requires native disposable GitHub-CI PostgreSQL",
)
def test_native_postgres_cross_process_grant_claim(migration_database):  # noqa: F811
    from job_scout.storage.postgres import PostgresRepository

    store = SourceDiscoveryStore(PostgresRepository(migration_database, initialized_only=True))
    identity = str(uuid4())
    ctx = get_context("fork")
    barrier, answers = ctx.Barrier(2), ctx.Queue()
    processes = [ctx.Process(target=_postgres_claim,
                             args=(migration_database, identity, barrier, answers))
                 for _ in range(2)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(15)
        assert process.exitcode == 0
    assert sorted(answers.get(timeout=3) for _ in processes) == [False, True]
    assert not store.claim_publication_grant(
        grant_id=identity, policy_sha256="b"*64, expires_at=NOW+timedelta(hours=1),
        max_requests=15, now=NOW+timedelta(minutes=1),
    )


@pytest.mark.parametrize("hosted", [False, True])
def test_exact_cli_prepares_and_independent_release_never_replays_grant(repo, monkeypatch, tmp_path, hosted):  # noqa: F811
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, cap=3)
    grant = replace(grant, provider_boards=(("teamtailor", frozenset({BOARD})),))
    policy = {
        "version":"publication-preparation-v1", "grant_id":str(uuid4()),
        "client_id":grant.client_id, "profile_id":grant.profile_id,
        "destination_id":dest.destination_id, "brief_sha256":grant.brief_sha256,
        "destination_sha256":dest.config_sha256, "provider_boards":[["teamtailor",[BOARD]]],
        "expires_at":grant.expires_at.isoformat(), "max_requests":3,
    }
    path=tmp_path/"policy.json"
    path.write_text(json.dumps(policy))
    digest=sha256(path.read_bytes()).hexdigest()
    monkeypatch.setenv("JOBSIFT_PROVISIONING_KEY", base64.urlsafe_b64encode(KEY).decode().rstrip("="))
    monkeypatch.setattr(source_discovery,"utc_now",lambda: NOW)
    calls=[]
    record=_hcl_record("fixture-teamtailor",URL,"teamtailor",country="US",source_posting_id=POST)
    record["postings"][0]["application_url"]["value"]=APPLY
    detail={**DETAIL,"applicantLocationRequirements":{"@type":"Country","name":"United States"}}
    def response(req):
        calls.append(str(req.url))
        if str(req.url)==URL:
            return page(detail,extra=ANCHOR)
        if str(req.url)==APPLY:
            return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":
            return httpx.Response(200,json={"data":[]})
        if req.url.path=="/v1/jobs/count":
            return httpx.Response(200,json={"count":1})
        assert req.url.path=="/v1/jobs"
        return httpx.Response(200,json={"data":[record],"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",
                        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(response),**kw))
    real=source_discovery.run_once
    def runner(*args, **kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args, **kwargs, us_brief=brief,
                                                   delay_seconds=0, clock=lambda:NOW)
    def run_once(**kwargs):
        return real(**kwargs,now=NOW,headcountlabs_factory=runner,
                    discovery_factory=lambda *_a, **_k:type("NoCC",(),{"discover":lambda self,**__: {}})())
    monkeypatch.setattr(source_discovery,"run_once",run_once)
    argv=["source_discovery","run","--database",str(repo.path),"--base-registry",
          "config/source_registries/production_active_v1.json","--output",str(tmp_path/"result.json"),
          "--max-health-checks","12","--enable-headcountlabs",
          "--private-deferred-review-client",brief.client_id,
          "--private-deferred-review-profile",grant.profile_id,
          "--publication-preparation-policy",str(path),"--publication-preparation-sha256"]
    if hosted:
        # The hosted entrypoint still uses the existing CLI. Inject a disposable
        # SQLite repository behind the explicitly hosted DB config; no real PG
        # or secrets are contacted here.
        (tmp_path / "config").symlink_to(Path("config").resolve(), target_is_directory=True)
        monkeypatch.chdir(tmp_path)
        for name, value in {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ATTEMPT": "1", "JOBSIFT_PUBLICATION_REQUESTED": "true",
            "JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED": "false",
            "JOBSIFT_HEADCOUNTLABS_ENABLED": "true", "JOBSIFT_PERSISTENCE_BACKEND": "postgres",
            "NEON_DATABASE_URL": "postgresql://fixture.invalid/never",
            "RUNNER_TEMP": str(tmp_path), "JOBSIFT_DATABASE": str(repo.path),
        }.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(source_discovery, "create_repository", lambda _: repo)
        from job_scout import scoped_publication_workflow as hosted_workflow

        original_load = hosted_workflow.load_publication_grant

        def private_exact_file(filename, pinned, **kwargs):
            assert S_IMODE(filename.stat().st_mode) == 0o600
            assert S_IMODE(filename.parent.stat().st_mode) == 0o700
            assert filename.read_bytes() == path.read_bytes()
            return original_load(filename, pinned, **kwargs)

        monkeypatch.setattr(hosted_workflow, "load_publication_grant", private_exact_file)

    def invoke():
        if not hosted:
            return source_discovery.main()
        from job_scout.scoped_publication_workflow import main

        monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_B64", base64.b64encode(path.read_bytes()).decode("ascii"))
        monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_SHA256", sys.argv[-1])
        try:
            return main()
        finally:
            assert not list(tmp_path.glob("jobsift-publication-*"))

    monkeypatch.setattr(sys,"argv",argv+["0"*64])
    with pytest.raises(SystemExit): invoke()
    assert calls==[]
    # Auth scope must be verified before spending the nonce.
    bad=dict(policy,destination_sha256="a"*64)
    path.write_text(json.dumps(bad))
    monkeypatch.setattr(sys,"argv",argv+[sha256(path.read_bytes()).hexdigest()])
    with pytest.raises(SystemExit): invoke()
    store=SourceDiscoveryStore(repo)
    assert store.get_cursor(discovery_source="publication-grant-v1",query_id=policy["grant_id"]) is None
    assert not calls

    # A paired-policy slot cannot claim a brief from the other region.
    wrong_region=dict(policy,rotation_stride=2,expected_region="eu")
    path.write_text(json.dumps(wrong_region))
    monkeypatch.setattr(sys,"argv",argv+[sha256(path.read_bytes()).hexdigest()])
    with pytest.raises(SystemExit): invoke()
    assert store.get_cursor(discovery_source="publication-grant-v1",query_id=policy["grant_id"]) is None
    assert not calls

    # An ambiguous commit is charged, but cannot lead to provider requests.
    path.write_text(json.dumps(policy))
    monkeypatch.setattr(sys,"argv",argv+[digest])
    original_claim=SourceDiscoveryStore.claim_publication_grant
    def uncertain_commit(self, **kwargs):
        assert original_claim(self, **kwargs)
        raise sqlite3.OperationalError("synthetic lost commit response")
    with monkeypatch.context() as scoped:
        scoped.setattr(SourceDiscoveryStore,"claim_publication_grant",uncertain_commit)
        with pytest.raises(SystemExit): invoke()
    with pytest.raises(SystemExit): invoke()
    assert not calls

    # Only a separately issued, new nonce can authorize a fresh attempt.
    policy["grant_id"]=str(uuid4())
    path.write_text(json.dumps(policy))
    digest=sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(sys,"argv",argv+[digest])
    invoke()
    assert [url for url in calls if "teamtailor.com" in url]==[URL,APPLY]
    assert sheet.append_calls==0
    if hosted:
        rendered = Path("source-discovery-result/report.json").read_text()
        for private in (URL, APPLY, grant.profile_id, digest, policy["grant_id"], brief.client_id):
            assert private not in rendered
    independent=SQLiteRepository(repo.path,initialized_only=True)
    batch=DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
    assert batch.selected_count==1
    assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
    before=list(calls)
    with pytest.raises(SystemExit): invoke()
    assert calls==before and sheet.append_calls==1

    # Same consumed nonce under the other valid registered region cannot replay.
    from test_job34_paired_delivery import Sheet, destination

    from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
    from job_scout.headcountlabs_verify import _europe_rehearsal_brief
    from job_scout.operator_clients import OperatorClientStore

    eu_brief=_europe_rehearsal_brief(brief,["PL"])
    _eu_sheet=Sheet("second-region")
    eu_dest=destination(repo,eu_brief.client_id,_eu_sheet)
    ClientDeliveryProfileStore(repo).upsert(
        client_id=eu_brief.client_id,destination_id=eu_dest.destination_id,
        sourcing_plan_id="fixture-managed-europe",daily_quota=5,timezone="UTC",status="active",delivery_mode="review",
    )
    eu_managed=OperatorClientStore(repo).upsert(
        client_id=eu_brief.client_id,display_name="Fixture Europe",destination_id=eu_dest.destination_id,
        destination_name="Fixture Europe",sourcing_plan_id="fixture-managed-europe",brief=eu_brief,
    )
    eu_profile=delivery_profile_control_id(eu_brief.client_id,eu_dest.destination_id)
    policy.update(client_id=eu_brief.client_id,profile_id=eu_profile,
                  destination_id=eu_dest.destination_id,brief_sha256=eu_managed.brief_sha256,
                  destination_sha256=eu_dest.config_sha256)
    path.write_text(json.dumps(policy))
    argv[argv.index("--private-deferred-review-client")+1]=eu_brief.client_id
    argv[argv.index("--private-deferred-review-profile")+1]=eu_profile
    monkeypatch.setattr(sys,"argv",argv+[sha256(path.read_bytes()).hexdigest()])
    attempts=[]
    def colliding_claim(self, **kwargs):
        attempts.append(kwargs["grant_id"])
        return original_claim(self, **kwargs)
    monkeypatch.setattr(SourceDiscoveryStore,"claim_publication_grant",colliding_claim)
    with pytest.raises(SystemExit): invoke()
    assert attempts==[policy["grant_id"]] and calls==before and _eu_sheet.append_calls==0


@pytest.mark.parametrize("board_only", [False, True])
@pytest.mark.parametrize("auto_profile", [False, True])
def test_scheduled_entrypoint_prepares_real_disposable_batch_once(repo, monkeypatch, tmp_path, board_only, auto_profile):  # noqa: F811
    """Existing scheduled wrapper -> real CLI -> mock employer -> durable Review."""
    from job_scout import scoped_publication_workflow
    from job_scout.publication_grant_policy import scheduled_slot_policy
    from job_scout.storage import daily_batches, sqlite

    now = NOW + timedelta(minutes=50)

    class SlotDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(daily_batches, "datetime", SlotDateTime)
    monkeypatch.setattr(sqlite, "datetime", SlotDateTime)
    brief, sheet, dest, grant = mixed_setup(repo, monkeypatch, tmp_path, cap=3)
    from job_scout import delivery_profiles, live_runner
    from job_scout.orchestration import daily_batch as delivery

    monkeypatch.setattr(live_runner, "datetime", SlotDateTime)
    monkeypatch.setattr(delivery_profiles, "datetime", SlotDateTime)
    if auto_profile:
        profile_store = delivery_profiles.ClientDeliveryProfileStore(repo)
        profile = profile_store.get(brief.client_id, dest.destination_id)
        profile_store.upsert(client_id=profile.client_id, destination_id=profile.destination_id,
            sourcing_plan_id=profile.sourcing_plan_id, daily_quota=profile.daily_quota,
            timezone=profile.timezone, status="active", delivery_mode="auto")
    def no_gateway(*_args, **_kwargs):
        pytest.fail("acquisition must never instantiate a Sheet gateway")
    monkeypatch.setattr(live_runner, "GoogleSheetsGateway", no_gateway)
    monkeypatch.setattr(delivery, "GoogleSheetsGateway", no_gateway)
    policy = {
        "version": "publication-preparation-recurring-v1", "client_id": grant.client_id,
        "profile_id": grant.profile_id, "destination_id": dest.destination_id,
        "brief_sha256": grant.brief_sha256, "destination_sha256": dest.config_sha256,
        "provider_boards": [["teamtailor", [BOARD]]], "max_requests": 3,
        "valid_from": NOW.isoformat(), "valid_until": (NOW + timedelta(days=1)).isoformat(),
    }
    if board_only:
        policy.update(board_discovery_enabled=True, max_requests=6)
    if auto_profile:
        policy["delivery_mode"] = "auto"
    raw = json.dumps(policy).encode()
    slot_grant = json.loads(scheduled_slot_policy(raw, now=now))
    (tmp_path / "config").symlink_to(Path("config").resolve(), target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "GITHUB_EVENT_NAME": "schedule", "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
        "JOBSIFT_PUBLICATION_REQUESTED": "false", "JOBSIFT_DISCOVERY_CRON": "43 0,8,16 * * *",
        "JOBSIFT_SCHEDULED_PUBLICATION_ENABLED": "true", "JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED": "false",
        "JOBSIFT_HEADCOUNTLABS_ENABLED": "true", "JOBSIFT_PERSISTENCE_BACKEND": "postgres",
        "JOBSIFT_PROVISIONING_KEY": base64.urlsafe_b64encode(KEY).decode().rstrip("="),
        "NEON_DATABASE_URL": "postgresql://fixture.invalid/never", "RUNNER_TEMP": str(tmp_path),
        "JOBSIFT_DATABASE": str(repo.path),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(source_discovery, "utc_now", lambda: now)
    monkeypatch.setattr(source_discovery, "create_repository", lambda _: repo)
    record = _hcl_record("fixture-scheduled-teamtailor", URL, "teamtailor", country="US", source_posting_id=POST)
    record["postings"][0]["application_url"]["value"] = APPLY
    detail = {**DETAIL, "applicantLocationRequirements": {"@type": "Country", "name": "United States"}}
    calls = []

    feed = f"https://{BOARD}.teamtailor.com/jobs.rss"

    def respond(req):
        calls.append(str(req.url))
        assert req.method == "GET"
        if str(req.url) == feed:
            from test_teamtailor_board_publication import feed_item

            assert board_only
            return httpx.Response(200, text="<rss><channel>" + feed_item(URL) + "</channel></rss>")
        if str(req.url) == URL:
            return page(detail, extra=ANCHOR)
        if str(req.url) == APPLY:
            return httpx.Response(200, text=FORM, headers={"content-type": "text/html"})
        assert req.url.host == "api.headcountlabs.com"
        if req.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if req.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 0 if board_only else 1})
        assert req.url.path == "/v1/jobs"
        return httpx.Response(200, json={"data": [] if board_only else [record], "next_cursor": None})

    monkeypatch.setattr(source_discovery.httpx, "Client",
                        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(respond), **kw))
    real = source_discovery.run_once

    def runner(*args, **kwargs):
        return headcountlabs.HeadcountLabsDiscovery(*args, **kwargs, us_brief=brief,
                                                    delay_seconds=0, clock=lambda: now)

    def run_once(**kwargs):
        return real(**kwargs, now=now, headcountlabs_factory=runner,
                    discovery_factory=lambda *_a, **_k: type("NoCC", (), {"discover": lambda self, **__: {}})())

    monkeypatch.setattr(source_discovery, "run_once", run_once)

    def invoke():
        monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_B64", base64.b64encode(raw).decode())
        monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_SHA256", sha256(raw).hexdigest())
        return scoped_publication_workflow.main()

    invoke()
    assert [url for url in calls if "teamtailor.com" in url] == ([feed] if board_only else []) + [URL, APPLY]
    assert SourceDiscoveryStore(repo).get_cursor(discovery_source="publication-grant-v1", query_id=slot_grant["grant_id"])
    assert sheet.append_calls == 0
    independent = SQLiteRepository(repo.path, initialized_only=True)
    batch = DailyBatchStore(independent).recover_unresolved(brief.client_id, dest.logical_uri)
    assert batch.selected_count == 1
    assert batch.request.managed_proof_delivery_mode == ("auto" if auto_profile else None)
    if auto_profile:
        assert not batch.request.include_needs_review
        monkeypatch.setattr(live_runner, "GoogleSheetsGateway", lambda: sheet)
        monkeypatch.setattr(delivery, "GoogleSheetsGateway", lambda: sheet)
        managed = delivery_profiles.ClientDeliveryProfileStore(independent).get(brief.client_id, dest.destination_id)
        live_runner.run_once(grant.config, repository=independent, brief_override=brief,
            plan_id_override=managed.sourcing_plan_id, brief_revision_id_override=batch.request.brief_revision_id,
            brief_sha256_override=batch.request.brief_sha256)
        assert DailyBatchStore(independent).get(batch.batch_id).status == "delivered"
    else:
        assert finalize_daily_batch(repository=independent, batch_id=batch.batch_id, sheets_gateway=sheet).status == "delivered"
    before = list(calls)
    with pytest.raises(SystemExit, match="rejected or failed"):
        invoke()
    assert calls == before and sheet.append_calls == 1
    assert not list(tmp_path.glob("jobsift-publication-*"))


@pytest.mark.parametrize("board_only",[False,True])
def test_paired_existing_slots_prepare_each_region_once_without_skipping_index(repo,monkeypatch,tmp_path,board_only):  # noqa: F811
    from test_teamtailor_board_publication import feed_item

    from job_scout import (
        delivery_profiles,
        headcountlabs,
        live_runner,
        scoped_publication_workflow,
        teamtailor_private_review,
    )
    from job_scout.headcount_europe import load_active_europe_brief
    from job_scout.headcountlabs import build_title_advanced
    from job_scout.orchestration import daily_batch as delivery
    from job_scout.publication_grant_policy import scheduled_slot_policy
    from job_scout.storage import daily_batches, sqlite

    us,us_sheet,us_dest,us_grant=mixed_setup(repo,monkeypatch,tmp_path,cap=6)
    from test_job34_paired_delivery import Sheet, destination

    from job_scout.headcountlabs_verify import _europe_rehearsal_brief
    from job_scout.operator_clients import OperatorClientStore

    eu=_europe_rehearsal_brief(us,["PL"])
    eu_sheet=Sheet("paired-slot-eu")
    eu_dest=destination(repo,eu.client_id,eu_sheet)
    eu_plan="fixture-paired-slot-europe"
    delivery_profiles.ClientDeliveryProfileStore(repo).upsert(client_id=eu.client_id,destination_id=eu_dest.destination_id,
        sourcing_plan_id=eu_plan,daily_quota=5,timezone="UTC",status="active",delivery_mode="review")
    eu_managed=OperatorClientStore(repo).upsert(client_id=eu.client_id,display_name="Fixture EU",destination_id=eu_dest.destination_id,
        destination_name="Fixture EU",sourcing_plan_id=eu_plan,brief=eu)
    eu_grant=replace(us_grant,client_id=eu.client_id,profile_id=delivery_profiles.delivery_profile_control_id(eu.client_id,eu_dest.destination_id),
        config=replace(us_grant.config,destination_id=eu_dest.destination_id),brief_sha256=eu_managed.brief_sha256,destination_sha256=eu_dest.config_sha256)
    monkeypatch.setattr(headcountlabs,"load_us_brief",lambda:us)
    assert load_active_europe_brief(repo,plan_dir=Path("config/sourcing_plans")) is not None
    eu_board="teamtailor-eu-fixture"
    monkeypatch.setattr(teamtailor_private_review,"TEAMTAILOR_PRIVATE_REVIEW_ALLOWED_BOARDS",frozenset({BOARD,eu_board}))
    slots={"us":(us,us_sheet,us_dest,us_grant,BOARD,POST,"US","United States"),
           "eu":(eu,eu_sheet,eu_dest,eu_grant,eu_board,"123457","PL","Poland")}
    now={"value":NOW+timedelta(minutes=50)}
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return now["value"].astimezone(tz) if tz else now["value"].replace(tzinfo=None)
    for module in (daily_batches,sqlite,live_runner,delivery_profiles):monkeypatch.setattr(module,"datetime",Clock)
    def no_gateway(*_a,**_k):pytest.fail("acquisition cannot write to a sheet")
    monkeypatch.setattr(live_runner,"GoogleSheetsGateway",no_gateway)
    monkeypatch.setattr(delivery,"GoogleSheetsGateway",no_gateway)
    policy={"version":"publication-preparation-recurring-v2","valid_from":NOW.isoformat(),
            "valid_until":(NOW+timedelta(days=1)).isoformat(),"max_requests":6,"scopes":[
        {"region":region,"client_id":grant.client_id,"profile_id":grant.profile_id,"destination_id":dest.destination_id,
         "brief_sha256":grant.brief_sha256,"destination_sha256":dest.config_sha256,
         "provider_boards":[["teamtailor",[board]]],"board_discovery_enabled":board_only}
        for region,(_brief,_sheet,dest,grant,board,_post,_country,_name) in slots.items()]}
    raw=json.dumps(policy).encode()
    store=SourceDiscoveryStore(repo)
    # Normal earlier index cursors did not have this exact publication scope.
    for region,(brief,_sheet,_dest,_grant,_board,_post,country,_name) in slots.items():
        store.set_cursor(discovery_source="headcountlabs",query_id=f"region:{region}",crawl_id=json.dumps({
            "mode":"filtered-list-v1","scope":{"countries":[country],"title":build_title_advanced(brief)},
            "started_at":NOW.isoformat(),"complete":True}),page=0,pages=1,updated_at=NOW)
    (tmp_path/"config").symlink_to(Path("config").resolve(),target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    for key,value in {"GITHUB_EVENT_NAME":"schedule","GITHUB_REF":"refs/heads/main","GITHUB_RUN_ATTEMPT":"1",
        "JOBSIFT_PUBLICATION_REQUESTED":"false","JOBSIFT_DISCOVERY_CRON":"43 0,8,16 * * *",
        "JOBSIFT_SCHEDULED_PUBLICATION_ENABLED":"true","JOBSIFT_REVIEWED_GREENHOUSE_REQUESTED":"false",
        "JOBSIFT_HEADCOUNTLABS_ENABLED":"true","JOBSIFT_PERSISTENCE_BACKEND":"postgres",
        "JOBSIFT_PROVISIONING_KEY":base64.urlsafe_b64encode(KEY).decode().rstrip("="),
        "NEON_DATABASE_URL":"postgresql://fixture.invalid/never","RUNNER_TEMP":str(tmp_path),"JOBSIFT_DATABASE":str(repo.path)}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(source_discovery,"utc_now",lambda:now["value"])
    monkeypatch.setattr(source_discovery,"create_repository",lambda _:repo)
    active={};calls=[]
    def respond(req):
        region=active["region"];_brief,_sheet,_dest,_grant,board,post,country,name=slots[region]
        url=f"https://{board}.teamtailor.com/jobs/{post}-software-engineer";apply=url+"/applications/new"
        calls.append(str(req.url));assert req.method=="GET"
        if str(req.url)==f"https://{board}.teamtailor.com/jobs.rss":
            assert board_only
            return httpx.Response(200,text="<rss><channel>"+feed_item(url)+"</channel></rss>")
        if str(req.url)==url:
            return page({**DETAIL,"identifier":{"value":post},"applicantLocationRequirements":{"@type":"Country","name":name},
                         "jobLocation":[{"address":{"addressCountry":country}}]},extra=f'<a href="{apply}">Apply</a>')
        if str(req.url)==apply:return httpx.Response(200,text=FORM,headers={"content-type":"text/html"})
        assert req.url.host=="api.headcountlabs.com"
        if req.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        assert req.url.params["country"]==country and "updated_since" not in req.url.params
        if req.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":0 if board_only else 1})
        assert not board_only and req.url.path=="/v1/jobs"
        record=_hcl_record(f"paired-{region}",url,"teamtailor",country=country,source_posting_id=post)
        record["postings"][0]["application_url"]["value"]=apply
        return httpx.Response(200,json={"data":[record],"next_cursor":None})
    monkeypatch.setattr(source_discovery.httpx,"Client",lambda **kw:REAL_CLIENT(transport=httpx.MockTransport(respond),**kw))
    real=source_discovery.run_once
    def runner(*args,**kwargs):return headcountlabs.HeadcountLabsDiscovery(*args,**kwargs,us_brief=us,delay_seconds=0,clock=lambda:now["value"])
    def run_once(**kwargs):return real(**kwargs,now=now["value"],headcountlabs_factory=runner,
        discovery_factory=lambda *_a,**_k:type("NoCC",(),{"discover":lambda self,**_: {}})())
    monkeypatch.setattr(source_discovery,"run_once",run_once)
    def invoke():
        monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_B64",base64.b64encode(raw).decode())
        monkeypatch.setenv("JOBSIFT_PUBLICATION_POLICY_SHA256",sha256(raw).hexdigest())
        scoped_publication_workflow.main()
    seen=set()
    for _ in range(2):
        slot=json.loads(scheduled_slot_policy(raw,now=now["value"]))
        region=slot["expected_region"];active["region"]=region;seen.add(region)
        brief,sheet,dest,_grant,board,_post,_country,_name=slots[region]
        peer="eu" if region=="us" else "us"
        peer_cursor=store.get_cursor(discovery_source="headcountlabs",query_id=f"region:{peer}")
        before=len(calls);invoke()
        assert store.get_cursor(discovery_source="headcountlabs",query_id=f"region:{peer}")==peer_cursor
        employer=[u for u in calls[before:] if "teamtailor.com" in u]
        assert len(employer)==(3 if board_only else 2)
        assert all(board in u for u in employer)
        assert store.get_cursor(discovery_source="publication-grant-v1",query_id=slot["grant_id"])
        report=json.loads(Path("source-discovery-result/report.json").read_text())
        assert report["headcountlabs"]["regions"][peer]["reason"]=="other_scope_slot"
        if board_only:assert report["headcountlabs"]["ideal_board_revisit_hours"]==16
        batch=DailyBatchStore(repo).recover_unresolved(brief.client_id,dest.logical_uri)
        assert batch.selected_count==1 and sheet.append_calls==0
        assert finalize_daily_batch(repository=repo,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
        before=list(calls)
        with pytest.raises(SystemExit,match="rejected or failed"):invoke()
        assert calls==before and sheet.append_calls==1
        now["value"]+=timedelta(hours=8)
    assert seen=={"us","eu"} and us_sheet.append_calls==eu_sheet.append_calls==1
