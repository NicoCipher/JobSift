"""Offline equivalence and rollout fence for the documented HCL fields option."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
from test_headcountlabs_verify import NOW, US_BRIEF, _hcl_record

from job_scout.headcountlabs import (
    HEADCOUNTLABS_DISCOVERY_SOURCE,
    LEAD_LIST_FIELDS,
    LEAD_LIST_PROJECTION,
    HeadcountLabsDiscovery,
    build_title_advanced,
    extract_headcountlabs_lead,
)
from job_scout.source_discovery import run_once
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore


def _records():
    descriptions = [
        row["job"]["descriptionPlain"]
        for row in json.loads(Path("tests/fixtures/ashby_audit_examples.json").read_text())
    ]
    result = []
    for i in range(60):
        record = _hcl_record(
            f"job-{i}", f"https://job-boards.greenhouse.io/10alabs/jobs/{100 + i}", "greenhouse"
        )
        # Real captured employer description text, wrapped in a synthetic
        # Headcount response. Only modeled wire bytes are measured.
        record["description"] = {"state": "known", "value": descriptions[i % len(descriptions)]}
        record["company_id"] = None
        record["job_updated_at"] = NOW.isoformat()
        record["curated_at"] = NOW.isoformat()
        record["job_first_seen_at"] = NOW.isoformat()
        if i % 10 == 0:
            record["currentness"] = "not_current"
        elif i % 10 == 1:
            record["stale"] = True
        elif i % 10 == 2:
            record["work_arrangement"] = {"state": "known", "value": "hybrid"}
        elif i % 10 == 3:
            record["locations"] = [{"state": "known", "value": {"country": "DE"}}]
        elif i % 10 == 4:
            record["title"] = {"state": "known", "value": "Sales Manager"}
        elif i % 10 == 5:
            record["postings"][0]["latest_application_check"] = {"result": "closed"}
        result.append(record)
    return result


def _project(record):
    return {key: record[key] for key in LEAD_LIST_FIELDS}


def test_projection_keeps_full_postings_and_extractor_semantics():
    records = _records()
    ashby = _hcl_record(
        "mixed",
        "https://jobs.ashbyhq.com/0g/01234567-89ab-4cde-8fab-000000000001",
        "ashby",
        source_posting_id="01234567-89ab-4cde-8fab-000000000001",
    )
    ashby["postings"].append(dict(ashby["postings"][0], posting_status="not_listed"))
    records.append(ashby)
    for record in records:
        for region, allowed in [("us", {"US"}), ("eu", {"DE"})]:
            kw = {"region": region, "allowed_countries": allowed, "brief": US_BRIEF}
            assert extract_headcountlabs_lead(record, **kw) == extract_headcountlabs_lead(
                _project(record), **kw
            )
    lead = extract_headcountlabs_lead(ashby, region="us", allowed_countries={"US"}, brief=US_BRIEF)
    assert lead.source_posting_evidence["known_index_contradiction"]


def test_actual_run_once_projection_equivalence_and_legacy_rollover(tmp_path, monkeypatch):
    import socket

    def deny(*args, **kwargs):
        raise AssertionError("real network forbidden")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    real_client = httpx.Client
    records = _records()

    def exercise(legacy):
        db = tmp_path / f"fixture-{legacy}.sqlite3"
        repo = create_repository(db)
        store = SourceDiscoveryStore(repo)
        if legacy:
            store.set_cursor(
                discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
                query_id="region:us",
                crawl_id=json.dumps(
                    {
                        "mode": "filtered-list-v1",
                        "scope": {"countries": ["US"], "title": build_title_advanced(US_BRIEF)},
                        "started_at": NOW.isoformat(),
                        "previous_started_at": None,
                        "chunk": 0,
                        "cursor": None,
                        "page_limit": None,
                        "complete": False,
                    }
                ),
                page=0,
                pages=1,
                updated_at=NOW,
            )
        phase = 0
        wire_bytes = 0

        def handler(request):
            nonlocal wire_bytes
            if request.url.host == "api.headcountlabs.com":
                if request.url.path == "/v1/usage/analytics":
                    return httpx.Response(200, json={"data": []})
                if request.url.path == "/v1/jobs/count":
                    assert "fields" not in request.url.params
                    return httpx.Response(200, json={"count": 60 if phase < 2 else 1})
                assert request.url.path == "/v1/jobs"
                fields = request.url.params.get("fields")
                assert (request.url.params.get("has_application_url") == "true") == (legacy and phase < 2)
                assert fields == (None if legacy and phase < 2 else LEAD_LIST_PROJECTION)
                if phase == 0:
                    page, next_cursor = records[:30], "next"
                elif phase == 1:
                    assert request.url.params["cursor"] == "next"
                    page, next_cursor = records[30:], None
                else:
                    # Legacy URL-filter scope receives exactly one bounded
                    # recent overlap rather than inheriting incomplete coverage.
                    assert bool(request.url.params.get("updated_since")) == (not legacy)
                    page, next_cursor = [records[-1]], None
                if fields:
                    page = [_project(record) for record in page]
                response = httpx.Response(200, json={"data": page, "next_cursor": next_cursor})
                wire_bytes += len(response.content)
                return response
            assert request.url.host == "boards-api.greenhouse.io"
            i = int(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(
                200,
                json={
                    "id": i,
                    "title": "Software Engineer",
                    "absolute_url": f"https://job-boards.greenhouse.io/10alabs/jobs/{i}",
                    "location": {"name": "Remote, United States"},
                    "content": "<p>Remote US software engineer role.</p>",
                    "first_published": (NOW - timedelta(hours=6)).isoformat(),
                },
            )

        monkeypatch.setattr(
            "job_scout.source_discovery.httpx.Client",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        )
        reports = []
        for phase in range(3):
            reports.append(
                run_once(
                    database=db,
                    base_registry_path=Path("config/source_registries/production_active_v1.json"),
                    output=tmp_path / f"report-{legacy}.json",
                    now=NOW + timedelta(minutes=phase),
                    max_health_checks=240,
                    enable_headcountlabs=True,
                    discovery_factory=lambda *_a, **_k: type(
                        "NoCC", (), {"discover": lambda self, **__: {}}
                    )(),
                    headcountlabs_factory=lambda *a, **kw: HeadcountLabsDiscovery(
                        *a, delay_seconds=0, **kw
                    ),
                )["headcountlabs"]
            )
            state = json.loads(
                store.get_cursor(
                    discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
                    query_id="region:us",
                )["crawl_id"]
            )
            assert state.get("projection") == (
                None if legacy and phase < 2 else LEAD_LIST_PROJECTION
            )
            assert bool(state["complete"]) == (phase > 0)
        with repo.connect() as connection:
            ids = {
                r["source_job_id"]
                for r in connection.execute("SELECT source_job_id FROM jobs").fetchall()
            }
        metrics = [
            {
                k: r[k]
                for k in (
                    "records_consumed",
                    "requests_sent",
                    "verified_jobs",
                    "persisted_jobs",
                    "employer_requests_sent",
                    "failures_by_reason",
                    "monthly_records_used",
                )
            }
            for r in reports
        ]
        return metrics, ids, wire_bytes

    old, new = exercise(True), exercise(False)
    assert old[:2] == new[:2]
    assert len(old[1]) == 24
    assert [r["records_consumed"] for r in old[0]] == [30, 30, 1]
    assert [r["monthly_records_used"] for r in old[0]] == [30, 60, 61]
    assert new[2] < old[2]
    print(
        f"UTF8 HCL body bytes legacy={old[2]} projected={new[2]}; ids={len(old[1])}; identical metrics={old[0]}"
    )


def test_missing_projected_required_field_holds_page(tmp_path):
    store = SourceDiscoveryStore(create_repository(tmp_path / "db.sqlite3"))
    calls = []
    record = _project(_records()[-1])
    del record["postings"]

    def transport(request):
        if request.url.path == "/v1/jobs/count":
            return httpx.Response(200, json={"count": 1})
        if request.url.path == "/v1/usage/analytics":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": [record], "next_cursor": None})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = HeadcountLabsDiscovery(
            client,
            store,
            api_key="fixture-key",
            enabled=True,
            delay_seconds=0,
            allow_unconfigured_europe=False,
            lead_handler=lambda *args: calls.append(args) or {},
        ).discover(base_target_identities=set(), observed_at=NOW)
    assert result["status"] == "stopped" and result["reason"] == "malformed_response"
    assert result["records_consumed"] == 1
    assert not calls
    assert (
        store.get_cursor(discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE, query_id="region:us")
        is None
    )


def test_legacy_pending_page_hash_remains_full_until_completion(tmp_path):
    from job_scout.headcountlabs import _lead_resume_key

    store = SourceDiscoveryStore(create_repository(tmp_path / "db.sqlite3"))
    store.set_cursor(
        discovery_source=HEADCOUNTLABS_DISCOVERY_SOURCE,
        query_id="region:us",
        crawl_id=json.dumps(
            {
                "mode": "filtered-list-v1",
                "scope": {"countries": ["US"], "title": build_title_advanced(US_BRIEF)},
                "started_at": NOW.isoformat(),
                "previous_started_at": None,
                "chunk": 0,
                "cursor": None,
                "page_limit": None,
                "complete": False,
            }
        ),
        page=0,
        pages=1,
        updated_at=NOW,
    )
    phase = 0
    processed = []
    records = _records()[-2:]

    def transport(request):
        if request.url.path == "/v1/jobs/count":
            assert "fields" not in request.url.params
            return httpx.Response(200, json={"count": 2})
        assert request.url.path == "/v1/jobs"
        assert request.url.params.get("fields") == (None if phase < 2 else LEAD_LIST_PROJECTION)
        assert (request.url.params.get("has_application_url") == "true") == (phase < 2)
        if phase >= 2:
            assert "updated_since" not in request.url.params  # one legacy->new overlap
        return httpx.Response(
            200,
            json={
                "data": records if phase < 2 else [_project(r) for r in records],
                "next_cursor": None,
            },
        )

    def handle(leads, brief, now, pending):
        processed.append(pending)
        if phase == 0:
            return {"retry_required": 1, "_retry_lead_keys": [_lead_resume_key(leads[-1])]}
        return {}

    for phase in range(3):
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            report = HeadcountLabsDiscovery(
                client,
                store,
                api_key="fixture-key",
                enabled=True,
                delay_seconds=0,
                max_records_per_run=2,
                allow_unconfigured_europe=False,
                lead_handler=handle,
                resume_context="fixture",
            )._discover_region(
                region="us",
                countries=("US",),
                brief=US_BRIEF,
                base_target_identities=set(),
                now=NOW + timedelta(minutes=phase),
                month_used=phase * 2,
                remaining_run_records=2,
            )[0]
        assert report["retry_required"] == (1 if phase == 0 else 0)
    assert processed[0] is None and len(processed[1]) == 1 and processed[2] is None
