import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from test_headcountlabs_verify import NOW, _hcl_record
from test_job34_paired_delivery import Sheet, destination

from job_scout.delivery_destinations import ClientSheetDestinationStore
from job_scout.delivery_profiles import ClientDeliveryProfileStore
from job_scout.domain.models import SearchBrief
from job_scout.headcount_europe import EUROPE_CLIENT_ID
from job_scout.headcountlabs import HeadcountLabsDiscovery
from job_scout.operator_clients import OperatorClientStore
from job_scout.source_discovery import run_once
from job_scout.storage.sqlite import SQLiteRepository

HEADCOUNT = "api.headcountlabs.com"


def configured_scope(repository, tmp_path, binding):
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()
    if binding == "absent":
        return plan_dir

    sheet = destination(repository, EUROPE_CLIENT_ID, Sheet("bound-europe"))
    managed = binding in {"managed", "wrong_managed_plan", "wrong_managed_digest"}
    configured_plan = "managed-fixture" if managed else EUROPE_CLIENT_ID
    ClientDeliveryProfileStore(repository).upsert(
        client_id=EUROPE_CLIENT_ID, destination_id=sheet.destination_id,
        sourcing_plan_id=configured_plan, status="paused" if binding == "paused" else "active",
        delivery_mode="review", daily_quota=100, timezone="Africa/Lagos",
    )
    if binding == "disabled_destination":
        ClientSheetDestinationStore(repository).disable(EUROPE_CLIENT_ID, sheet.destination_id)
    brief = {
        "brief_version": "operator-style-sourcing-brief-v1", "client_id": EUROPE_CLIENT_ID,
        "target_roles": ["Software Engineer"], "preferred_terms": ["software"],
        "target_market": {
            "countries": ["Poland", "Japan"] if binding == "wrong_market" else ["Germany", "PL", "UK"],
            "intent": "must", "unknown_policy": "reject",
        },
        "work_mode": {"modes": ["remote"], "intent": "must", "unknown_policy": "reject"},
        "posting_freshness": {"max_age_hours": 72, "unknown_policy": "reject"},
        "delivery_policy": {"max_jobs_per_employer_per_batch": 2},
    }
    if managed:
        OperatorClientStore(repository).upsert(
            client_id=EUROPE_CLIENT_ID, display_name="Fixture", destination_id=sheet.destination_id,
            destination_name="Fake mapped Sheet",
            sourcing_plan_id="wrong-fixture" if binding == "wrong_managed_plan" else configured_plan,
            brief=SearchBrief.model_validate(brief),
        )
        if binding == "wrong_managed_digest":
            with repository.connect() as connection:
                connection.execute(
                    "UPDATE operator_clients SET brief_sha256=? WHERE client_id=?",
                    ("0" * 64, EUROPE_CLIENT_ID),
                )
    else:
        (tmp_path / "brief.json").write_text(json.dumps(brief))
        (plan_dir / "plan.json").write_text(json.dumps({
            "plan_id": EUROPE_CLIENT_ID, "search_brief": "../brief.json",
            "database": "unused", "csv": "unused",
            "targets": [{"source": "greenhouse", "board": "10alabs", "company": "Fixture"}],
        }))
    return plan_dir


@pytest.mark.parametrize(
    ("binding", "authorized"), [
        ("absent", False), ("paused", False), ("disabled_destination", False),
        ("wrong_market", False), ("wrong_managed_plan", False), ("wrong_managed_digest", False),
        ("file", True), ("managed", True),
    ],
)
def test_normal_headcount_europe_requires_exact_active_profile(tmp_path, monkeypatch, binding, authorized):
    db = tmp_path / "headcount-bound-fixture.db"
    repository = SQLiteRepository(db)
    plan_dir = configured_scope(repository, tmp_path, binding)
    urls = [f"https://job-boards.greenhouse.io/10alabs/jobs/{pid}" for pid in (777, 778)]
    records = [_hcl_record(str(i), url, "greenhouse", country="DE") for i, url in enumerate(urls)]
    calls = []
    checked_details = []
    expected = "DE,GB,PL"

    def handler(request):
        if request.url.host == HEADCOUNT:
            if request.url.path == "/v1/usage/analytics":
                return httpx.Response(200, json={"data": []})
            country = request.url.params["country"]
            calls.append((request.url.path, country))
            if request.url.path == "/v1/jobs/count":
                return httpx.Response(200, json={"count": 0 if country == "US" else 2})
            assert request.url.path == "/v1/jobs"
            assert authorized and country == expected
            return httpx.Response(200, json={"data": records, "next_cursor": None})
        assert authorized and request.url.host == "boards-api.greenhouse.io"
        pid = int(request.url.path.rsplit("/", 1)[-1])
        assert pid in {777, 778}
        checked_details.append(pid)
        return httpx.Response(200, json={
            "id": pid, "title": "Software Engineer", "absolute_url": urls[pid - 777],
            "location": {"name": "Remote, Germany" if pid == 777 else "Remote, United States"},
            "content": "<p>Build backend software.</p>",
            "first_published": (NOW - timedelta(hours=6)).isoformat(),
        })

    real_client = httpx.Client
    monkeypatch.setattr(
        "job_scout.source_discovery.httpx.Client",
        lambda **args: real_client(transport=httpx.MockTransport(handler), **args),
    )
    monkeypatch.setenv("HEADCOUNTLABS_API_KEY", "fixture-key")
    monkeypatch.setenv("JOBSIFT_PLAN_DIR", str(plan_dir))
    discovery = run_once(
        database=db, base_registry_path=Path("config/source_registries/production_active_v1.json"),
        output=tmp_path / "report.json", now=NOW, max_health_checks=40,
        enable_headcountlabs=True,
        discovery_factory=lambda *_a, **_k: type(
            "NoCC", (), {"discover": lambda self, **_: {"queries_failed": 0}},
        )(),
        headcountlabs_factory=lambda *a, **kw: HeadcountLabsDiscovery(*a, delay_seconds=0, **kw),
    )["headcountlabs"]
    assert calls[0] == ("/v1/jobs/count", "US")
    with repository.connect() as connection:
        saved = [row["source_job_id"] for row in connection.execute("SELECT source_job_id FROM jobs")]
    if authorized:
        assert calls == [
            ("/v1/jobs/count", "US"), ("/v1/jobs/count", expected), ("/v1/jobs", expected),
        ]
        assert checked_details == [777, 778]
        assert discovery["regions"]["eu"]["rejected_brief"] == 1
        assert discovery["regions"]["eu"]["persisted_jobs"] == 1
        assert saved == ["777"]
    else:
        assert calls == [("/v1/jobs/count", "US")]
        assert not checked_details
        assert discovery["regions"]["eu"]["reason"] == "no_authorized_active_europe_profile"
        assert saved == []
