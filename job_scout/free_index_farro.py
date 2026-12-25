"""Isolated, terms-gated Farro Listings API adapter (JOB-5 / secondary free index).

Farro (https://api.farro.im/v1/jobs) is keyless, OpenAPI 3.1, zero-log private, supports
``ETag`` / ``If-None-Match`` -> ``304 Not Modified``, returns direct employer ``apply_url`` +
``source``, and exposes ``earlier_listings`` repost history.

However, Farro explicitly licenses ``/v1/stats`` under CC BY 4.0 and ``/v1/labor`` as public
domain, while **not** explicitly stating commercial redistribution rights for ``/v1/jobs``.
Accordingly, live fetching is hard-blocked. Caller flags cannot establish independently
verified commercial terms or an actual shared reservation. The private fixture-only
rehearsal below accepts isolated mock transport and in-memory fixture cursor state only;
it does not authorize a source, employer request, or delivery.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from job_scout.free_job_indexes import (
    DEFAULT_USER_AGENT,
    MAX_RESPONSE_BYTES,
    FreeIndexLead,
    FreeIndexSpec,
    SourceFetchOutcome,
    _classify_official_url,
    _cooldown_active,
    _feed_cache_key,
    _fixture_client,
    _parse_retry_after,
    _read_json_cursor,
    _set_cooldown,
    _software_title_hint,
    _write_json_cursor,
)
from job_scout.source_discovery import candidate_from_url
from job_scout.storage.shared_index_quota import MAX_RUN_RECORDS
from job_scout.storage.source_discovery import SourceDiscoveryStore

FARRO_BASE = "https://api.farro.im"
FARRO_DEFAULT_COOLDOWN_SECONDS = 60
FARRO_DEFAULT_TIMEOUT_SECONDS = 15.0
FARRO_DEFAULT_QUERIES: tuple[tuple[str, str], ...] = (
    ("us", "us"),
    ("europe", "gb"),
    ("europe", "de"),
    ("europe", "fr"),
    ("europe", "nl"),
    ("europe", "pl"),
)

FARRO_SPEC = FreeIndexSpec(
    source="farro",
    display_name="Farro Jobs",
    license_id="UNSPECIFIED-JOBS-ENDPOINT",
    commercial_permitted=False,  # Hard gate pending explicit /v1/jobs commercial clearance.
    terms_status="commercial_clearance_required",
    attribution_text="Source: Farro",
    attribution_url="https://farro.im/api",
    rate_limit_rpm=100,
    default_cooldown_seconds=FARRO_DEFAULT_COOLDOWN_SECONDS,
    min_feed_interval_seconds=900,
    requires_employer_url_resolution=False,
    stores_descriptions=False,
    default_enabled=False,
    env_flag="JOBSIFT_FREE_INDEX_FARRO_ENABLED",
    terms_url="https://farro.im/api",
)


def is_farro_enabled(*, explicit: bool | None = None, terms_cleared: bool = False) -> bool:
    """No live eligibility until independently proven terms and shared admission exist."""
    del explicit, terms_cleared  # Neither caller booleans nor environment flags are proof.
    return False


def normalize_farro_row(
    row: Mapping[str, Any],
    *,
    region: str,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> FreeIndexLead:
    """Normalize one Farro ``/v1/jobs`` item, keeping timestamps strictly non-authoritative."""
    raw_id = str(row.get("id") or "").strip()
    title = str(row.get("title") or "").strip()
    company = str(row.get("company") or "").strip()
    location = str(row.get("location")).strip() if row.get("location") else None
    workplace = str(row.get("workplace") or "").strip().casefold()
    remote_hint: bool | None = (
        True if workplace == "remote" else (False if workplace in {"hybrid", "onsite"} else None)
    )
    earlier = row.get("earlier_listings")
    earlier_count = len(earlier) if isinstance(earlier, list) else 0

    official_url, ats_candidate, posting_id, external_path, status = _classify_official_url(
        row.get("apply_url"), candidate_extractor=candidate_extractor
    )
    if status == "ready_for_verification" and remote_hint is False:
        status = "non_remote"

    return FreeIndexLead(
        origin_source="farro",
        record_id=raw_id or "missing",
        region=region,
        employer=company,
        title=title,
        location=location,
        remote_hint=remote_hint,
        official_url=official_url,
        intermediary_url=None,
        ats_candidate=ats_candidate,
        provider_posting_id=posting_id,
        external_path=external_path,
        attribution_text=FARRO_SPEC.attribution_text,
        attribution_url=FARRO_SPEC.attribution_url,
        status=status,
        discovery_evidence={
            "index_source": "farro",
            "license": FARRO_SPEC.license_id,
            "terms_status": FARRO_SPEC.terms_status,
            "attribution": FARRO_SPEC.attribution_text,
            "attribution_url": FARRO_SPEC.attribution_url,
            "non_authoritative_index_date": row.get("posted_at") or row.get("first_seen"),
            "non_authoritative_earlier_listings_count": earlier_count,
            "authoritative_publication_date": False,
        },
    )


def fetch_farro(
    client: httpx.Client,
    *,
    store: SourceDiscoveryStore | None = None,
    now: datetime,
    max_requests: int = 6,
    max_records: int = MAX_RUN_RECORDS,
    queries: Sequence[tuple[str, str]] = FARRO_DEFAULT_QUERIES,
    posted_within_days: int = 3,
    enabled: bool | None = None,
    terms_cleared: bool = False,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> SourceFetchOutcome:
    """Live entrypoint remains unavailable, without reading/writing cursor state.

    Even literal ``True`` cannot replace independent commercial clearance and
    the existing shared pre-request reservation/admission requirements.
    """
    return SourceFetchOutcome(
        source="farro", enabled=False, skipped_reason="terms_clearance_required"
    )


class _FarroFixtureCursor:
    """In-memory implementation of only the existing cursor helper interface.

    This stub is not a new runtime repository, and cannot hold or write a real
    SourceDiscoveryStore. It exists for consecutive synthetic ETag/cooldown
    calls without any database access.
    """

    def __init__(self):
        self._rows = {}

    def get_cursor(self, *, discovery_source, query_id):
        return self._rows.get((discovery_source, query_id))

    def set_cursor(self, *, discovery_source, query_id, crawl_id, page, pages, updated_at):
        self._rows[(discovery_source, query_id)] = {
            "crawl_id": crawl_id,
            "page": page,
            "pages": pages,
            "updated_at": updated_at,
        }


def _rehearse_farro(
    client: httpx.Client,
    *,
    store: _FarroFixtureCursor | None = None,
    now: datetime,
    max_requests: int = 6,
    max_records: int = MAX_RUN_RECORDS,
    queries: Sequence[tuple[str, str]] = FARRO_DEFAULT_QUERIES,
    posted_within_days: int = 3,
    candidate_extractor: Callable[[str], dict[str, Any] | None] = candidate_from_url,
) -> SourceFetchOutcome:
    """Fixture-only ETag/pagination/cooldown rehearsal; no live adapter exists.

    A test constructs an exact MockTransport and private in-memory stub; no
    real HTTP transport, proxy, mounted transport, auth, hooks or database
    cursor is accepted. The test harness must also deny sockets.
    """
    if not (
        _fixture_client(client)
        and not client.follow_redirects
        and not client.is_closed
        and candidate_extractor is candidate_from_url
        and (store is None or type(store) is _FarroFixtureCursor)
    ):
        return SourceFetchOutcome(
            source="farro", enabled=False, skipped_reason="synthetic_rehearsal_required"
        )
    if _cooldown_active(store, "farro", now):
        return SourceFetchOutcome(source="farro", enabled=True, skipped_reason="cooldown_active")

    requests_made = 0
    bytes_transferred = 0
    not_modified = 0
    raw_rows = 0
    leads: list[FreeIndexLead] = []
    statuses: Counter[str] = Counter()
    cooldown_applied = False
    last_error: str | None = None

    for region, country_code in queries:
        cursor: str | None = None
        while requests_made < max_requests and raw_rows < max_records:
            params: dict[str, Any] = {
                "region": country_code,
                "workplace": "remote",
                "posted_within": max(1, min(posted_within_days, 90)),
                "limit": min(100, max(1, max_records - raw_rows)),
            }
            if cursor:
                params["cursor"] = cursor
            url = f"{FARRO_BASE}/v1/jobs"
            cache_key = _feed_cache_key(str(httpx.URL(url, params=params)))
            headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"}
            cached = _read_json_cursor(store, "farro", cache_key)
            etag = cached.get("etag") if cached else None
            if isinstance(etag, str) and etag.strip():
                headers["If-None-Match"] = etag.strip()

            # A prior response can mutate HTTPX cookies. Recheck before each
            # page, preserving already-counted results but making no further GET.
            if not _fixture_client(client) or client.follow_redirects or client.is_closed:
                last_error = "synthetic_rehearsal_required"
                return SourceFetchOutcome(
                    source="farro",
                    enabled=True,
                    requests_made=requests_made,
                    bytes_transferred=bytes_transferred,
                    not_modified_hits=not_modified,
                    raw_rows=raw_rows,
                    leads=tuple(leads),
                    error=last_error,
                    cooldown_applied=cooldown_applied,
                    status_counts=dict(sorted(statuses.items())),
                )
            try:
                response = client.get(
                    url,
                    params=params,
                    headers=headers,
                    follow_redirects=False,
                    timeout=FARRO_DEFAULT_TIMEOUT_SECONDS,
                )
            except httpx.RequestError as exc:
                requests_made += 1
                last_error = f"network_error:{type(exc).__name__}"
                break

            requests_made += 1
            bytes_transferred += len(response.content)
            if response.status_code == 304:
                not_modified += 1
                _write_json_cursor(
                    store,
                    "farro",
                    cache_key,
                    {"etag": etag, "last_fetched_at": now.astimezone(UTC).isoformat()},
                    now=now,
                )
                break
            if response.status_code == 429:
                seconds = _parse_retry_after(
                    response.headers.get("Retry-After"), now, FARRO_DEFAULT_COOLDOWN_SECONDS
                )
                _set_cooldown(store, "farro", now=now, seconds=seconds, reason="http_429")
                cooldown_applied = True
                last_error = "rate_limited_429"
                break
            if response.status_code != 200:
                last_error = f"http_{response.status_code}"
                break
            if len(response.content) > MAX_RESPONSE_BYTES:
                last_error = "response_too_large"
                break
            try:
                payload = response.json()
            except ValueError:
                last_error = "malformed_json"
                break

            jobs = payload.get("jobs") if isinstance(payload, Mapping) else None
            if not isinstance(jobs, list):
                last_error = "malformed_payload"
                break

            new_etag = response.headers.get("ETag") or etag
            _write_json_cursor(
                store,
                "farro",
                cache_key,
                {
                    "etag": new_etag if isinstance(new_etag, str) else None,
                    "last_fetched_at": now.astimezone(UTC).isoformat(),
                    "next_refresh_after": (now.astimezone(UTC) + timedelta(minutes=15)).isoformat(),
                },
                now=now,
            )

            remaining = max(0, max_records - raw_rows)
            raw_rows += len(jobs)  # Every received row counts, even malformed or filtered.
            for item in jobs[:remaining]:
                if not isinstance(item, Mapping):
                    statuses["malformed_row"] += 1
                    continue
                if not _software_title_hint(str(item.get("title") or "")):
                    statuses["filtered_non_software"] += 1
                    continue
                lead = normalize_farro_row(
                    item, region=region, candidate_extractor=candidate_extractor
                )
                leads.append(
                    replace(
                        lead,
                        discovery_evidence={**lead.discovery_evidence, "synthetic_rehearsal": True},
                    )
                )
                statuses[lead.status] += 1

            next_cursor = payload.get("next_cursor") if isinstance(payload, Mapping) else None
            if not isinstance(next_cursor, str) or not next_cursor.strip():
                break
            cursor = next_cursor.strip()

        if cooldown_applied:
            break

    return SourceFetchOutcome(
        source="farro",
        enabled=True,
        requests_made=requests_made,
        bytes_transferred=bytes_transferred,
        not_modified_hits=not_modified,
        raw_rows=raw_rows,
        leads=tuple(leads),
        error=last_error,
        cooldown_applied=cooldown_applied,
        status_counts=dict(sorted(statuses.items())),
    )
