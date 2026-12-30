import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from test_ashby_board_review import _pid, _row
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record
from test_job34_paired_delivery import Sheet, destination

from job_scout.deferred_review_store import DeferredReviewStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore, delivery_profile_control_id
from job_scout.headcountlabs import HEADCOUNTLABS_DISCOVERY_SOURCE, HeadcountLabsDiscovery
from job_scout.operator_clients import OperatorClientStore
from job_scout.source_discovery import run_once
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore


@pytest.mark.parametrize("variant", ["same", "reorder", "changed", "expired", "retry", "watermark", "next_scheduled"])
def test_active_direct_cap_and_ashby_review(tmp_path, monkeypatch, variant):
    import socket

    def deny(*args, **kwargs):
        raise AssertionError("real network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    db = tmp_path / "db.sqlite3"
    repo = create_repository(db)
    cursor_store = SourceDiscoveryStore(repo)
    DailyBatchStore(repo)
    brief = US_BRIEF
    dest = destination(repo, brief.client_id, Sheet("review"))
    ClientDeliveryProfileStore(repo).upsert(
        client_id=brief.client_id,
        destination_id=dest.destination_id,
        sourcing_plan_id="fixture",
        daily_quota=100,
        timezone="Africa/Lagos",
        status="active",
        delivery_mode="review",
    )
    OperatorClientStore(repo).upsert(
        client_id=brief.client_id,
        display_name="Fixture",
        destination_id=dest.destination_id,
        destination_name="Fake Sheet",
        sourcing_plan_id="fixture",
        brief=brief,
    )
    store = DeferredReviewStore(
        repo,
        profile_id=delivery_profile_control_id(brief.client_id, dest.destination_id),
        key=b"r" * 32,
    )
    # Five distinct registered boards each carry four possible leads.
    boards = ["0g", "0x", "1password", "829studios", "8vc"]
    records = [
        _hcl_record(
            f"ash-{b}-{i}",
            f"https://jobs.ashbyhq.com/{b}/{_pid(i)}",
            "ashby",
            source_posting_id=_pid(i),
        )
        for b in boards
        for i in range(1, 5)
    ]
    records.extend(
        _hcl_record(f"gh-{i}", f"https://job-boards.greenhouse.io/10alabs/jobs/{i}", "greenhouse")
        for i in range(100, 140)
    )
    known = NOW - timedelta(hours=6)
    phase = 0
    calls = []

    def handler(r):
        calls.append((phase, str(r.url)))
        if r.url.host == "api.headcountlabs.com":
            if r.url.path == "/v1/usage/analytics":
                return httpx.Response(200, json={"data": []})
            if r.url.path == "/v1/jobs/count":
                return httpx.Response(
                    200,
                    json={"count": len(records) if not r.url.params.get("updated_since") else 0},
                )
            assert r.url.path == "/v1/jobs"
            assert int(r.url.params["limit"]) == 60
            page = records
            if phase == 1 and variant == "reorder":
                page = list(reversed(records))
            if phase >= 1 and variant == "changed":
                page = list(records)
                page[-1] = dict(
                    page[-1], title={"state": "known", "value": "Senior Backend Software Engineer"}
                )
            envelope = {"data": page, "next_cursor": None}
            if variant == "watermark":
                envelope["snapshot_watermark"] = f"catalog-v{phase}"
            return httpx.Response(200, json=envelope)
        if r.url.host == "api.ashbyhq.com":
            b = r.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"jobs": [_row(i, board=b) for i in range(1, 5)]})
        if r.url.host == "boards-api.greenhouse.io":
            i = int(r.url.path.rsplit("/", 1)[-1])
            if variant == "retry" and phase == 0 and i == 139:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "id": i,
                    "title": "Software Engineer",
                    "absolute_url": f"https://job-boards.greenhouse.io/10alabs/jobs/{i}",
                    "location": {"name": "Remote, United States"},
                    "content": "<p>Remote US software engineer role.</p>",
                    "first_published": known.isoformat(),
                },
            )
        raise AssertionError(str(r.url))

    real_client = httpx.Client
    monkeypatch.setattr(
        "job_scout.source_discovery.httpx.Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    reports = []
    for phase in range(3):
        n = NOW + timedelta(minutes=10 * phase + (610 if phase and variant == "expired" else 470 if phase and variant == "next_scheduled" else 0))
        reports.append(
            run_once(
                database=db,
                base_registry_path=Path("config/source_registries/production_active_v1.json"),
                output=tmp_path / "out.json",
                now=n,
                max_health_checks=240,
                enable_headcountlabs=True,
                enable_ashby_board_review=True,
                deferred_review_stores={brief.client_id: store},
                discovery_factory=lambda *_a, **_k: type(
                    "NoCC", (), {"discover": lambda self, **__: {}}
                )(),
                headcountlabs_factory=lambda *a, **kw: HeadcountLabsDiscovery(
                    *a, delay_seconds=0, **kw
                ),
            )["headcountlabs"]
        )
        if phase == 0:
            before = cursor_store.get_cursor(
                discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
                query_id="region:us",
            )["crawl_id"]
            progress = json.loads(before)
            assert not progress["complete"]
            assert len(progress["page_progress"]["pending"]) == (9 if variant == "retry" else 8)
            assert "https://" not in before and "Senior Software Engineer" not in before
            assert all(len(key) == 64 for key in progress["page_progress"]["pending"])
            if variant == "same":
                # A run with no verifier must not complete a pending page.
                with real_client(transport=httpx.MockTransport(handler)) as index:
                    report = HeadcountLabsDiscovery(
                        index,
                        cursor_store,
                        api_key="fixture-key",
                        enabled=True,
                        delay_seconds=0,
                        max_records_per_run=60,
                        allow_unconfigured_europe=False,
                    ).discover(base_target_identities=set(), observed_at=NOW + timedelta(minutes=1))
                assert report["records_consumed"] == 0
                assert report["retry_required"] == 1
                assert (
                    cursor_store.get_cursor(
                        discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
                        query_id="region:us",
                    )["crawl_id"]
                    == before
                )
    assert reports[0]["persisted_jobs"] == (39 if variant == "retry" else 40)
    assert reports[0]["ashby_board_review_counts"] == {
        "ashby_review_employer_review": 12,
        "ashby_review_deferred_request_budget": 8,
    }
    if variant in {"same", "reorder", "retry", "watermark", "next_scheduled"}:
        assert reports[0]["retry_required"] == (9 if variant == "retry" else 8)
        assert reports[1]["records_consumed"] == 60
        assert reports[1]["retry_required"] == 0
        assert reports[1]["ashby_board_review_counts"] == {"ashby_review_employer_review": 8}
        assert reports[1]["employer_requests_sent"] == (3 if variant == "retry" else 2)
        assert reports[1]["persisted_jobs"] == (1 if variant == "retry" else 0)
        assert reports[2]["records_consumed"] == 0
        items = store.read(as_of=n)
        # Earlier uncertain observations independently expire after six hours.
        # The continuation marker must not extend them or fabricate renewal.
        visible_boards = boards[-2:] if variant == "next_scheduled" else boards
        assert len(items) == 4 * len(visible_boards)
        assert {(item.board, str(item.provider_posting_id)) for item in items} == {
            (board, _pid(i)) for board in visible_boards for i in range(1, 5)
        }
        pages = {p: u for p, u in calls if "/v1/jobs?" in u}
        assert pages[0] == pages[1]  # identical pinned filters and limit
    else:
        assert reports[1]["employer_requests_sent"] == 43
        assert reports[1]["retry_required"] == 8
        assert reports[2]["employer_requests_sent"] == 2
        assert reports[2]["retry_required"] == 0


def test_changed_continuation_restarts_pinned_chunk_without_completing(tmp_path):
    from job_scout.headcountlabs import _lead_resume_key

    store = SourceDiscoveryStore(create_repository(tmp_path / "cursor.sqlite3"))
    phase = 0
    requested = []
    handled = []

    def record(i):
        return _hcl_record(
            f"gh-{i}", f"https://job-boards.greenhouse.io/10alabs/jobs/{i}", "greenhouse"
        )

    def transport(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 4})
        params = dict(request.url.params)
        cursor = params.pop("cursor", None)
        requested.append((phase, cursor, params))
        if cursor is None:
            return httpx.Response(
                200, json={"data": [record(1), record(2)], "next_cursor": "continuation"}
            )
        assert cursor == "continuation"
        return httpx.Response(
            200, json={"data": [record(3), record(4 if phase == 0 else 5)], "next_cursor": None}
        )

    def lead_handler(leads, brief, observed_at, pending):
        handled.append((phase, [lead.job_id for lead in leads], pending))
        if phase == 0 and leads[0].job_id == "gh-3":
            return {"retry_required": 1, "_retry_lead_keys": [_lead_resume_key(leads[-1])]}
        return {}

    def run():
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            return HeadcountLabsDiscovery(
                client,
                store,
                api_key="fixture-key",
                enabled=True,
                delay_seconds=0,
                max_records_per_run=4,
                allow_unconfigured_europe=False,
                lead_handler=lead_handler,
                resume_context="fixture",
            )._discover_region(
                region="us",
                countries=("US",),
                brief=US_BRIEF,
                base_target_identities=set(),
                now=NOW + timedelta(minutes=phase),
                month_used=phase * 4,
                remaining_run_records=4,
                new_page_limit=2,
            )[0]

    first = run()
    assert first["retry_required"] == 1
    phase = 1
    second = run()
    assert second["retry_required"] == 1
    assert second["stopped_reason"] == "employer_verification_pending"
    assert not any(p == 1 for p, _, _ in handled)
    progress = json.loads(
        store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us")[
            "crawl_id"
        ]
    )
    assert not progress["complete"] and progress["cursor"] is None
    assert "page_progress" not in progress
    phase = 2
    final = run()
    assert final["retry_required"] == 0
    assert handled[-2:] == [(2, ["gh-1", "gh-2"], None), (2, ["gh-3", "gh-5"], None)]
    assert all(params == requested[0][2] for _, _, params in requested)
    assert json.loads(
        store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us")[
            "crawl_id"
        ]
    )["complete"]


def test_resumable_handler_preserves_non_canary_provider_fence(tmp_path):
    from job_scout.headcountlabs import extract_headcountlabs_lead
    from job_scout.headcountlabs_verify import persist_admitted_verified_leads

    records = [
        _hcl_record("wk", "https://apply.workable.com/flosum/j/WORKABLE001", "workable"),
        _hcl_record("ash", f"https://jobs.ashbyhq.com/0g/{_pid(1)}", "ashby", source_posting_id=_pid(1)),
    ]
    leads = [extract_headcountlabs_lead(record, region="us", allowed_countries={"US"}) for record in records]
    assert all(lead.ats_candidate for lead in leads)
    approved = {lead.ats_candidate["target_identity"]: "Fixture" for lead in leads}
    def forbidden(_):
        raise AssertionError("disabled provider must not perform an employer request")
    with httpx.Client(transport=httpx.MockTransport(forbidden)) as client:
        result = persist_admitted_verified_leads(
            leads, repository=create_repository(tmp_path / "fence.sqlite3"), brief=US_BRIEF,
            now=NOW, client=client, approved_companies=approved, track_retry_leads=True,
        )
    assert result["deferred_provider"] == 2
    assert result.get("employer_requests_sent", 0) == 0
    assert result.get("persisted_jobs", 0) == 0


def test_watermark_only_continuation_uses_current_next_cursor(tmp_path):
    from job_scout.headcountlabs import _lead_resume_key

    store = SourceDiscoveryStore(create_repository(tmp_path / "watermark.sqlite3"))
    phase = 0
    requested = []
    handled = []

    def record(i):
        return _hcl_record(f"gh-{i}", f"https://job-boards.greenhouse.io/10alabs/jobs/{i}", "greenhouse")

    def transport(request):
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 6})
        cursor = request.url.params.get("cursor")
        requested.append((phase, cursor))
        envelope = {"snapshot_watermark": f"catalog-v{phase}"}
        if cursor is None:
            return httpx.Response(200, json={**envelope, "data": [record(1), record(2)], "next_cursor": "continuation"})
        if cursor == "continuation":
            return httpx.Response(200, json={**envelope, "data": [record(3), record(4)], "next_cursor": "old" if phase == 0 else "fresh"})
        assert cursor == "fresh"
        return httpx.Response(200, json={**envelope, "data": [record(5), record(6)], "next_cursor": None})

    def lead_handler(leads, brief, observed_at, pending):
        handled.append((phase, [lead.job_id for lead in leads], pending))
        if phase == 0 and leads[0].job_id == "gh-3":
            return {"retry_required": 1, "_retry_lead_keys": [_lead_resume_key(leads[-1])]}
        return {}

    def run():
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            return HeadcountLabsDiscovery(client, store, api_key="fixture-key", enabled=True, delay_seconds=0,
                max_records_per_run=4, allow_unconfigured_europe=False, lead_handler=lead_handler,
                resume_context="fixture")._discover_region(
                region="us", countries=("US",), brief=US_BRIEF, base_target_identities=set(),
                now=NOW+timedelta(minutes=phase), month_used=phase*4, remaining_run_records=4,
                new_page_limit=2)[0]

    assert run()["retry_required"] == 1
    phase = 1
    assert run()["retry_required"] == 0
    assert requested[-2:] == [(1, "continuation"), (1, "fresh")]
    assert handled[-2][0:2] == (1, ["gh-3", "gh-4"])
    assert len(handled[-2][2]) == 1
    assert handled[-1] == (1, ["gh-5", "gh-6"], None)
    state = json.loads(store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
        query_id="region:us")["crawl_id"])
    assert state["complete"]


@pytest.mark.parametrize("variant",["same_scope","changed_scope","outside_next_slot"])
def test_paired_regional_next_slot_retries_only_pending_unchanged_leads(tmp_path,variant):
    from job_scout.headcountlabs import _lead_resume_key

    store=SourceDiscoveryStore(create_repository(tmp_path/"paired-cursor.sqlite3"))
    records=[_hcl_record(f"job-{i}",f"https://job-boards.greenhouse.io/10alabs/jobs/{i}","greenhouse") for i in range(1,4)]
    observed=[];attempted=[];phase=0
    def transport(request):
        assert request.url.params.get("country")=="US" or request.url.path=="/v1/usage/analytics"
        if request.url.path=="/v1/usage/analytics":return httpx.Response(200,json={"data":[]})
        if request.url.path=="/v1/jobs/count":return httpx.Response(200,json={"count":len(records)})
        return httpx.Response(200,json={"data":records,"next_cursor":None})
    def handle(leads,brief,at,pending):
        observed.append(pending)
        chosen=[lead for lead in leads if pending is None or _lead_resume_key(lead) in pending]
        attempted.append([lead.job_id for lead in chosen])
        if phase==0:return {"retry_required":1,"_retry_lead_keys":[_lead_resume_key(leads[-1])]}
        return {"retry_required":0}
    def run(at,scope):
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            return HeadcountLabsDiscovery(client,store,api_key="fixture-key",enabled=True,delay_seconds=0,max_records_per_run=3,
                allow_unconfigured_europe=False,lead_handler=handle,resume_context=scope,only_region="us",
                publication_cursor_scope=scope,us_brief=US_BRIEF).discover(base_target_identities=set(),observed_at=at)
    assert run(NOW,"a"*64)["retry_required"]==1
    phase=1
    delay=19 if variant=="outside_next_slot" else 16
    assert run(NOW+timedelta(hours=delay),"b"*64 if variant=="changed_scope" else "a"*64)["retry_required"]==0
    assert attempted[0]==["job-1","job-2","job-3"]
    if variant=="same_scope":
        assert observed[1] is not None and attempted[1]==["job-3"]
    else:
        assert observed[1] is None and attempted[1]==["job-1","job-2","job-3"]


@pytest.mark.parametrize(("delay", "same_scope", "changed_page", "expected_details"), [
    (timedelta(hours=8), True, False, [102]),
    (timedelta(hours=10), True, False, [102]),
    (timedelta(hours=10, seconds=1), True, False, [101, 102]),
    (timedelta(hours=8), False, False, [101, 102]),
    (timedelta(hours=8), True, True, [101, 102]),
])
def test_ordinary_scheduled_resume_retries_only_pending_exact_employer(tmp_path, delay, same_scope, changed_page, expected_details):
    from job_scout.headcountlabs_verify import (
        DirectVerificationRunState,
        persist_admitted_verified_leads,
    )

    repository=create_repository(tmp_path/"ordinary.sqlite3")
    store=SourceDiscoveryStore(repository)
    phase=0
    paths=[]
    employers=[]
    published=NOW-timedelta(hours=1)

    def record(i):
        return _hcl_record(f"gh-{i}",f"https://job-boards.greenhouse.io/fixture/jobs/{i}","greenhouse")

    def transport(request):
        assert request.method=="GET"
        if request.url.host=="api.headcountlabs.com":
            paths.append((phase,request.url.path))
            if request.url.path=="/v1/usage/analytics":
                return httpx.Response(200,json={"data":[]})
            if request.url.path=="/v1/jobs/count":
                return httpx.Response(200,json={"count":2})
            assert request.url.path=="/v1/jobs" and request.url.params["limit"]=="2"
            records=[record(101),record(102)]
            if phase and changed_page:
                records[1]=dict(records[1],title={"state":"known","value":"Senior Backend Software Engineer"})
            return httpx.Response(200,json={"data":records,"next_cursor":None},
                                  headers={"X-Data-Records-Charged":"2"})
        assert request.url.host=="boards-api.greenhouse.io"
        identity=int(request.url.path.rsplit("/",1)[-1])
        employers.append((phase,identity))
        if not phase and identity==102:
            return httpx.Response(503)
        return httpx.Response(200,json={"id":identity,"title":"Software Engineer",
             "absolute_url":f"https://job-boards.greenhouse.io/fixture/jobs/{identity}",
             "location":{"name":"Remote, United States"},"content":"<p>Remote US software engineer role.</p>",
             "first_published":published.isoformat()})

    def run(at, scope):
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            direct=DirectVerificationRunState()
            def handle(leads,brief,observed_at,pending):
                return persist_admitted_verified_leads(
                    leads,repository=repository,brief=brief,now=observed_at,client=client,
                    approved_companies={"greenhouse:fixture":"Fixture"},direct_verification_state=direct,
                    resume_pending=pending,track_retry_leads=True,
                )
            return HeadcountLabsDiscovery(client,store,api_key="fixture-key",enabled=True,
                delay_seconds=0,max_records_per_run=2,allow_unconfigured_europe=False,
                lead_handler=handle,resume_context=scope,us_brief=US_BRIEF).discover(
                    base_target_identities={"greenhouse:fixture"},observed_at=at)

    first=run(NOW,"a"*64)
    assert first["records_consumed"]==2 and first["persisted_jobs"]==1 and first["retry_required"]==1
    assert [identity for turn,identity in employers if turn==0]==[101,102]
    phase=1
    second=run(NOW+delay,"a"*64 if same_scope else "b"*64)
    assert second["records_consumed"]==2 and second["retry_required"]==0
    assert [identity for turn,identity in employers if turn==1]==expected_details
    assert second["persisted_jobs"]==1
    assert sum(path=="/v1/jobs" for _,path in paths)==2
    with repository.connect() as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0]==2
