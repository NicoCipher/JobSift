"""Tests and 500-row synthetic yield benchmark for terms-gated Farro adapter."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_free_job_indexes import FRESH_ISO, NOW, STALE_ISO, _eu_brief, _gh_detail, _us_brief

from job_scout.free_index_farro import (
    FARRO_SPEC,
    _FarroFixtureCursor,
    _rehearse_farro,
    fetch_farro,
    is_farro_enabled,
    normalize_farro_row,
)
from job_scout.free_job_indexes import deduplicate_leads, verify_free_index_leads
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository


def _store() -> _FarroFixtureCursor:
    return _FarroFixtureCursor()


def test_farro_hard_blocked_without_terms_clearance(tmp_path: Path, monkeypatch) -> None:
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"jobs": []})

    assert FARRO_SPEC.commercial_permitted is False
    assert FARRO_SPEC.default_enabled is False
    assert is_farro_enabled(explicit=True, terms_cleared=False) is False
    assert is_farro_enabled(explicit=True, terms_cleared="no") is False
    assert is_farro_enabled(explicit=True, terms_cleared=True) is False

    monkeypatch.setenv("JOBSIFT_FREE_INDEXES_ENABLED", "true")
    monkeypatch.setenv(FARRO_SPEC.env_flag, "true")
    assert is_farro_enabled(terms_cleared=True) is False
    store = _store()
    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        for terms in (False, "no", True, 1):
            for enabled in (None, True, "yes"):
                outcome = fetch_farro(
                    client, store=store, now=NOW, enabled=enabled, terms_cleared=terms
                )
                assert outcome.skipped_reason == "terms_clearance_required"
                assert outcome.enabled is False and outcome.requests_made == 0 and not outcome.leads
    assert calls == 0 and store._rows == {}

    class NoAccessCursor:
        def __getattr__(self, name):
            pytest.fail("live Farro entrypoint accessed cursor state")

    with httpx.Client(
        transport=httpx.HTTPTransport(retries=0, trust_env=False), trust_env=False
    ) as real:
        blocked = fetch_farro(
            real, store=NoAccessCursor(), now=NOW, enabled=True, terms_cleared=True
        )
        assert blocked.skipped_reason == "terms_clearance_required" and blocked.requests_made == 0


def test_farro_etag_304_pagination_429_and_repost_provenance(tmp_path: Path) -> None:
    store = _store()
    seen_etags: list[str | None] = []
    phase = {"step": 1}

    def handler(req: httpx.Request) -> httpx.Response:
        seen_etags.append(req.headers.get("If-None-Match"))
        if phase["step"] == 1:
            if req.url.params.get("cursor") == "p2":
                return httpx.Response(
                    200,
                    headers={"ETag": '"f-p2"'},
                    json={
                        "jobs": [
                            {
                                "id": "greenhouse:b:2",
                                "title": "Full Stack Engineer",
                                "company": "Beta",
                                "location": "Remote, United States",
                                "workplace": "remote",
                                "apply_url": "https://job-boards.greenhouse.io/beta/jobs/2002",
                                "posted_at": FRESH_ISO,
                                "first_seen": FRESH_ISO,
                                "earlier_listings": [
                                    {"title": "Full Stack Engineer", "posted_at": STALE_ISO}
                                ],
                            }
                        ],
                        "next_cursor": None,
                    },
                )
            return httpx.Response(
                200,
                headers={"ETag": '"f-p1"'},
                json={
                    "jobs": [
                        {
                            "id": "greenhouse:a:1",
                            "title": "Senior Backend Engineer",
                            "company": "Acme",
                            "location": "Remote, United States",
                            "workplace": "remote",
                            "apply_url": "https://job-boards.greenhouse.io/acme/jobs/1001",
                            "posted_at": FRESH_ISO,
                            "first_seen": FRESH_ISO,
                            "earlier_listings": [],
                        }
                    ],
                    "next_cursor": "p2",
                },
            )
        if phase["step"] == 2:
            return httpx.Response(304)
        return httpx.Response(429, headers={"Retry-After": "120"})

    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    first = _rehearse_farro(
        client,
        store=store,
        now=NOW,
        queries=(("us", "us"),),
    )
    assert first.requests_made == 2
    assert len(first.leads) == 2
    assert first.leads[1].discovery_evidence["non_authoritative_earlier_listings_count"] == 1
    assert first.leads[1].discovery_evidence["authoritative_publication_date"] is False
    assert all(lead.discovery_evidence["synthetic_rehearsal"] is True for lead in first.leads)

    phase["step"] = 2
    second = _rehearse_farro(
        client,
        store=store,
        now=NOW + timedelta(minutes=20),
        queries=(("us", "us"),),
    )
    assert second.not_modified_hits == 1
    assert seen_etags[-1] == '"f-p1"'

    phase["step"] = 3
    third = _rehearse_farro(
        client,
        store=store,
        now=NOW + timedelta(minutes=40),
        queries=(("us", "us"),),
    )
    assert third.cooldown_applied is True
    fourth = _rehearse_farro(
        client,
        store=store,
        now=NOW + timedelta(minutes=41),
        queries=(("us", "us"),),
    )
    assert fourth.skipped_reason == "cooldown_active"
    assert fourth.requests_made == 0
    phase["step"] = 2
    fifth = _rehearse_farro(
        client, store=store, now=NOW + timedelta(minutes=42), queries=(("us", "us"),)
    )
    assert fifth.requests_made == 1 and fifth.not_modified_hits == 1 and seen_etags[-1] == '"f-p1"'
    client.close()

    # Non-remote roles are held before ATS calls.
    onsite = normalize_farro_row(
        {
            "id": "x",
            "title": "Software Engineer",
            "company": "Acme",
            "workplace": "onsite",
            "apply_url": "https://job-boards.greenhouse.io/acme/jobs/9",
        },
        region="us",
    )
    assert onsite.status == "non_remote"


def test_farro_synthetic_scale_yield_per_request(tmp_path: Path) -> None:
    """500-row synthetic benchmark (5 pages x 100 rows) using fixture-only transport."""
    payloads: dict[str, tuple[int, dict[str, Any] | None]] = {}
    pages: list[list[dict[str, Any]]] = [[] for _ in range(5)]

    for i in range(500):
        page_idx = i // 100
        pid = 50_000 + i
        board = f"frco{i % 25}"
        region = "europe" if i >= 300 else "us"
        loc = "Remote, Germany" if region == "europe" else "Remote, United States"
        mod = i % 10
        if mod < 4:
            title = "Senior Backend Engineer"
            payloads[f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{pid}"] = (
                200,
                _gh_detail(pid, title, loc, FRESH_ISO, board=board, first_published=FRESH_ISO),
            )
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        elif mod < 6:
            title = "Software Engineer"
            payloads[f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{pid}"] = (
                200,
                _gh_detail(pid, title, loc, FRESH_ISO, board=board, first_published=STALE_ISO),
            )
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        elif mod < 8:
            title = "Full Stack Engineer"
            payloads[f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{pid}"] = (404, None)
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        else:
            title = "Account Executive"
            url = f"https://job-boards.greenhouse.io/{board}/jobs/{pid}"
        pages[page_idx].append(
            {
                "id": f"greenhouse:{board}:{pid}",
                "title": title,
                "company": board,
                "location": loc,
                "workplace": "remote",
                "apply_url": url,
                "posted_at": FRESH_ISO,
                "earlier_listings": [],
            }
        )

    def idx_handler(req: httpx.Request) -> httpx.Response:
        c = req.url.params.get("cursor")
        idx = int(c) if c else 0
        next_c = str(idx + 1) if idx + 1 < len(pages) else None
        return httpx.Response(200, json={"jobs": pages[idx], "next_cursor": next_c})

    def emp_handler(req: httpx.Request) -> httpx.Response:
        st, body = payloads.get(str(req.url), (404, None))
        return httpx.Response(st, json=body) if body is not None else httpx.Response(st)

    total_raw = total_idx_reqs = total_emp_reqs = total_strong = 0
    for idx in range(5):
        region = "europe" if idx >= 3 else "us"
        outcome = _rehearse_farro(
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r, i=idx: httpx.Response(
                        200, json={"jobs": pages[i], "next_cursor": None}
                    )
                ),
                trust_env=False,
            ),
            store=_store(),
            now=NOW + timedelta(seconds=idx),
            max_requests=1,
            max_records=100,
            queries=((region, "de" if region == "europe" else "us"),),
        )
        uniq, _, _ = deduplicate_leads(outcome.leads)
        ver = verify_free_index_leads(
            uniq,
            client=httpx.Client(transport=httpx.MockTransport(emp_handler), trust_env=False),
            now=NOW,
            us_brief=_us_brief(),
            europe_brief=_eu_brief(),
            max_employer_requests=100,
        )
        total_raw += outcome.raw_rows
        total_idx_reqs += outcome.requests_made
        total_emp_reqs += sum(v.employer_requests for v in ver)
        total_strong += sum(1 for v in ver if v.verification_status == "fixture_strong_match")

    assert total_raw == 500
    assert total_idx_reqs == 5
    assert total_strong == 200
    total_reqs = total_idx_reqs + total_emp_reqs
    print(
        "\nFARRO_SYNTHETIC_BENCHMARK "
        + json.dumps(
            {
                "raw_rows": total_raw,
                "index_requests": total_idx_reqs,
                "employer_requests": total_emp_reqs,
                "total_requests": total_reqs,
                "fixture_strong_match": total_strong,
                "yield_per_index_request": round(total_strong / total_idx_reqs, 4),
                "yield_per_total_request": round(total_strong / total_reqs, 4),
            },
            sort_keys=True,
        )
    )
    assert idx_handler is not None and UTC is not None and datetime is not None


@pytest.mark.parametrize(
    "mode",
    [
        "real_transport",
        "ambient_env",
        "mounted",
        "hooks",
        "cookies",
        "real_store",
        "api_key",
        "proxy_auth",
        "params",
        "custom_user_agent",
        "extractor",
        "redirects",
    ],
)
def test_farro_fixture_rehearsal_cannot_use_real_transport_or_remote_state(tmp_path, mode):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"jobs": []})

    options = {"transport": httpx.MockTransport(handler), "trust_env": False}
    store = _store()
    extra = {}
    if mode == "real_transport":
        options["transport"] = httpx.HTTPTransport(retries=0, trust_env=False)
    elif mode == "ambient_env":
        options["trust_env"] = True
    elif mode == "mounted":
        options["mounts"] = {"https://api.farro.im": httpx.MockTransport(handler)}
    elif mode == "hooks":
        options["event_hooks"] = {"request": [lambda request: None]}
    elif mode == "cookies":
        options["cookies"] = {"fixture": "synthetic"}
    elif mode == "api_key":
        options["headers"] = {"X-Api-Key": "synthetic"}
    elif mode == "proxy_auth":
        options["headers"] = {"Proxy-Authorization": "synthetic"}
    elif mode == "params":
        options["params"] = {"token": "synthetic"}
    elif mode == "custom_user_agent":
        options["headers"] = {"User-Agent": "synthetic"}
    elif mode == "extractor":
        extra["candidate_extractor"] = lambda _url: pytest.fail("unexpected callback")
    elif mode == "redirects":
        options["follow_redirects"] = True
    else:
        # Even a real *local* SourceDiscoveryStore is forbidden to the fixture
        # hook. Use a disposable SQLite example without any external DB.
        store = SourceDiscoveryStore(SQLiteRepository(tmp_path / "not-fixture-cursor.sqlite3"))
    with httpx.Client(**options) as client:
        outcome = _rehearse_farro(client, store=store, now=NOW, queries=(("us", "us"),), **extra)
        assert outcome.skipped_reason == "synthetic_rehearsal_required" and not outcome.enabled
        assert outcome.requests_made == 0 and not outcome.leads
    assert not calls
    if mode == "real_store":
        with store.repository.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM source_discovery_cursors").fetchone()[0]
                == 0
            )


@pytest.mark.parametrize("rows_count,cap,expected_normalized", [(3, 1, 0), (3, 3, 1)])
def test_farro_counts_all_received_rows_even_malformed_or_filtered(
    rows_count, cap, expected_normalized
):
    calls = []
    row = {
        "id": "synthetic",
        "title": "Software Engineer",
        "company": "Fixture",
        "workplace": "remote",
        "apply_url": "https://job-boards.greenhouse.io/fixture/jobs/1",
    }

    def handler(request):
        calls.append(int(request.url.params["limit"]))
        return httpx.Response(
            200, json={"jobs": [None, {"title": "Account Executive"}, row], "next_cursor": "next"}
        )

    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        result = _rehearse_farro(
            client,
            now=NOW,
            max_records=cap,
            max_requests=5,
            queries=(("us", "us"), ("europe", "de")),
        )
    assert result.raw_rows == rows_count
    assert len(result.leads) == expected_normalized
    assert calls == [cap]


def test_farro_set_cookie_response_holds_next_page_without_losing_accounted_rows():
    calls = []
    store = _store()
    row = {
        "id": "synthetic",
        "title": "Software Engineer",
        "company": "Fixture",
        "workplace": "remote",
        "apply_url": "https://job-boards.greenhouse.io/fixture/jobs/1",
    }

    def handler(request):
        calls.append("cookie" in request.headers)
        return httpx.Response(
            200,
            headers={"Set-Cookie": "synthetic=placeholder; Path=/; Secure", "ETag": '"fixture"'},
            json={"jobs": [row], "next_cursor": "next"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        outcome = _rehearse_farro(client, store=store, now=NOW, max_records=5, max_requests=3)
    assert outcome.error == "synthetic_rehearsal_required"
    assert calls == [False]
    assert outcome.requests_made == 1 and outcome.raw_rows == 1 and len(outcome.leads) == 1
    assert outcome.bytes_transferred > 0
    assert len(store._rows) == 1
