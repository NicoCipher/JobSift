"""Tests and 500-row synthetic yield benchmark for terms-gated Farro adapter."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from job_scout.free_index_farro import (
    FARRO_SPEC,
    fetch_farro,
    is_farro_enabled,
    normalize_farro_row,
)
from job_scout.free_job_indexes import deduplicate_leads, verify_free_index_leads
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import SourceDiscoveryStore
from tests.test_free_job_indexes import FRESH_ISO, NOW, STALE_ISO, _eu_brief, _gh_detail, _us_brief


def _store(path: Path) -> SourceDiscoveryStore:
    path.mkdir(parents=True, exist_ok=True)
    return SourceDiscoveryStore(create_repository(path / "farro.db"))


def test_farro_hard_blocked_without_terms_clearance(tmp_path: Path) -> None:
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"jobs": []})

    assert FARRO_SPEC.commercial_permitted is False
    assert FARRO_SPEC.default_enabled is False
    assert is_farro_enabled(explicit=True, terms_cleared=False) is False
    assert is_farro_enabled(explicit=True, terms_cleared=True) is True

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = fetch_farro(client, store=_store(tmp_path), now=NOW, enabled=True, terms_cleared=False)
    client.close()
    assert outcome.skipped_reason == "terms_clearance_required"
    assert outcome.requests_made == 0
    assert calls == 0


def test_farro_etag_304_pagination_429_and_repost_provenance(tmp_path: Path) -> None:
    store = _store(tmp_path)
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
                                "earlier_listings": [{"title": "Full Stack Engineer", "posted_at": STALE_ISO}],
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

    client = httpx.Client(transport=httpx.MockTransport(handler))
    first = fetch_farro(
        client,
        store=store,
        now=NOW,
        queries=(("us", "us"),),
        enabled=True,
        terms_cleared=True,
    )
    assert first.requests_made == 2
    assert len(first.leads) == 2
    assert first.leads[1].discovery_evidence["non_authoritative_earlier_listings_count"] == 1
    assert first.leads[1].discovery_evidence["authoritative_publication_date"] is False

    phase["step"] = 2
    second = fetch_farro(
        client,
        store=store,
        now=NOW + timedelta(minutes=20),
        queries=(("us", "us"),),
        enabled=True,
        terms_cleared=True,
    )
    assert second.not_modified_hits == 1
    assert seen_etags[-1] == '"f-p1"'

    phase["step"] = 3
    third = fetch_farro(
        client,
        store=store,
        now=NOW + timedelta(minutes=40),
        queries=(("us", "us"),),
        enabled=True,
        terms_cleared=True,
    )
    assert third.cooldown_applied is True
    fourth = fetch_farro(
        client,
        store=store,
        now=NOW + timedelta(minutes=41),
        queries=(("us", "us"),),
        enabled=True,
        terms_cleared=True,
    )
    assert fourth.skipped_reason == "cooldown_active"
    assert fourth.requests_made == 0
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
    """500-row synthetic benchmark (5 pages x 100 rows) under cleared-terms test mode."""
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

    total_raw = total_idx_reqs = total_emp_reqs = total_verified = 0
    for idx in range(5):
        region = "europe" if idx >= 3 else "us"
        outcome = fetch_farro(
            httpx.Client(transport=httpx.MockTransport(lambda _r, i=idx: httpx.Response(200, json={"jobs": pages[i], "next_cursor": None}))),
            store=_store(tmp_path / f"s{idx}"),
            now=NOW + timedelta(seconds=idx),
            max_requests=1,
            max_records=100,
            queries=((region, "de" if region == "europe" else "us"),),
            enabled=True,
            terms_cleared=True,
        )
        uniq, _, _ = deduplicate_leads(outcome.leads)
        ver = verify_free_index_leads(
            uniq,
            client=httpx.Client(transport=httpx.MockTransport(emp_handler)),
            now=NOW,
            us_brief=_us_brief(),
            europe_brief=_eu_brief(),
            max_employer_requests=100,
        )
        total_raw += outcome.raw_rows
        total_idx_reqs += outcome.requests_made
        total_emp_reqs += sum(v.employer_requests for v in ver)
        total_verified += sum(1 for v in ver if v.verification_status == "verified_eligible")

    assert total_raw == 500
    assert total_idx_reqs == 5
    assert total_verified == 200
    total_reqs = total_idx_reqs + total_emp_reqs
    print(
        "\nFARRO_BENCHMARK "
        + json.dumps(
            {
                "raw_rows": total_raw,
                "index_requests": total_idx_reqs,
                "employer_requests": total_emp_reqs,
                "total_requests": total_reqs,
                "verified_eligible": total_verified,
                "yield_per_index_request": round(total_verified / total_idx_reqs, 4),
                "yield_per_total_request": round(total_verified / total_reqs, 4),
            },
            sort_keys=True,
        )
    )
    assert idx_handler is not None and UTC is not None and datetime is not None
