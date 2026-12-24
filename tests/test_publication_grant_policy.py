"""No real grant or employer/Sheet traffic; exact scoped CLI and durable claim."""
import base64
import json
import sqlite3
import sys
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from multiprocessing import get_context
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


def test_exact_cli_prepares_and_independent_release_never_replays_grant(repo, monkeypatch, tmp_path):  # noqa: F811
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
    monkeypatch.setattr(sys,"argv",argv+["0"*64])
    with pytest.raises(SystemExit): source_discovery.main()
    assert calls==[]
    # Auth scope must be verified before spending the nonce.
    bad=dict(policy,destination_sha256="a"*64)
    path.write_text(json.dumps(bad))
    monkeypatch.setattr(sys,"argv",argv+[sha256(path.read_bytes()).hexdigest()])
    with pytest.raises(SystemExit): source_discovery.main()
    store=SourceDiscoveryStore(repo)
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
        with pytest.raises(SystemExit): source_discovery.main()
    with pytest.raises(SystemExit): source_discovery.main()
    assert not calls

    # Only a separately issued, new nonce can authorize a fresh attempt.
    policy["grant_id"]=str(uuid4())
    path.write_text(json.dumps(policy))
    digest=sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(sys,"argv",argv+[digest])
    source_discovery.main()
    assert [url for url in calls if "teamtailor.com" in url]==[URL,APPLY]
    assert sheet.append_calls==0
    independent=SQLiteRepository(repo.path,initialized_only=True)
    batch=DailyBatchStore(independent).recover_unresolved(brief.client_id,dest.logical_uri)
    assert batch.selected_count==1
    assert finalize_daily_batch(repository=independent,batch_id=batch.batch_id,sheets_gateway=sheet).status=="delivered"
    before=list(calls)
    with pytest.raises(SystemExit): source_discovery.main()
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
    with pytest.raises(SystemExit): source_discovery.main()
    assert attempts==[policy["grant_id"]] and calls==before and _eu_sheet.append_calls==0
