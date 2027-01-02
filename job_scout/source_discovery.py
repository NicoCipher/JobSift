"""Continuous canonical ATS target discovery with provider-authoritative admission."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import time
import zlib
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

import httpx

from job_scout.greenhouse_request import GreenhouseAttemptDenied, LocalHoldPhase, greenhouse_request
from job_scout.production_registry import (
    ProductionSourceRegistry,
    ProductionTarget,
    load_production_registry,
    sha256_json,
)
from job_scout.reviewed_greenhouse_seeds import (
    REVIEWED_GREENHOUSE_BATCH,
    REVIEWED_GREENHOUSE_CHECKED_AT,
    REVIEWED_GREENHOUSE_DISCOVERY_SOURCE,
    REVIEWED_GREENHOUSE_MAX_AGE,
    REVIEWED_GREENHOUSE_SEEDS,
    review_is_current,
)
from job_scout.reviewed_workable_seeds import (
    REVIEWED_WORKABLE_BATCH,
    REVIEWED_WORKABLE_BOARDS,
    REVIEWED_WORKABLE_CHECKED_AT,
    reviewed_candidate_values,
)
from job_scout.reviewed_workable_seeds import review_is_current as workable_review_is_current
from job_scout.storage.discovery_renewal_budget import RenewalBudgetEvidence, validated_evidence
from job_scout.storage.factory import create_repository
from job_scout.storage.source_discovery import (
    MAX_ADMISSION_HEALTH_AGE_HOURS,
    MAX_HEALTH_CHECKS,
    SourceDiscoveryStore,
)
from job_scout.target_universe import HistoricalLink, derive_link

# Backward-compatible module attribute for older callers/tests; runtime uses create_repository.
SQLiteRepository = create_repository

from job_scout.deferred_review_store import PRIVATE_REVIEW_ERRORS, PrivateReviewUnavailable

if TYPE_CHECKING:
    from job_scout.deferred_review_store import DeferredReviewStore


COMMON_CRAWL_COLLECTIONS = "https://index.commoncrawl.org/collinfo.json"
DISCOVERY_SOURCE = "commoncrawl-cdx"
# Ordinary CDX responses must fit within a bounded raw and decoded page.
COMMON_CRAWL_MAX_BODY_BYTES = 16 * 1024 * 1024
COMMON_CRAWL_MAX_PAGE_RECORDS = 50_000
DISCOVERY_USER_AGENT = "JobSift-SourceDiscovery/1.0 (+https://github.com/NicoCipher/JobSift)"
HEALTH_USER_AGENT = "JobSift-SourceAdmission/1.0 (+https://github.com/NicoCipher/JobSift)"

@dataclass(frozen=True)
class DiscoveryQuery:
    query_id: str
    pattern: str


DISCOVERY_QUERIES = (
    DiscoveryQuery("greenhouse-global", "job-boards.greenhouse.io/*"),
    DiscoveryQuery("greenhouse-eu", "job-boards.eu.greenhouse.io/*"),
    DiscoveryQuery("greenhouse-legacy", "boards.greenhouse.io/*"),
    DiscoveryQuery("greenhouse-legacy-eu", "boards.eu.greenhouse.io/*"),
    DiscoveryQuery("ashby", "jobs.ashbyhq.com/*"),
    DiscoveryQuery("lever-global", "jobs.lever.co/*"),
    DiscoveryQuery("lever-eu", "jobs.eu.lever.co/*"),
    DiscoveryQuery("smartrecruiters", "jobs.smartrecruiters.com/*"),
    DiscoveryQuery("workday", "*.myworkdayjobs.com"),
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _company_hint(source: str, coordinates: dict[str, str]) -> str:
    if source in {"greenhouse", "ashby", "smartrecruiters"}:
        return coordinates["board"]
    if source == "lever":
        return coordinates["site"]
    return coordinates["tenant"]


def candidate_from_url(url: str) -> dict[str, Any] | None:
    """Extract only coordinates already supported by JobSift's canonical URL parser."""
    link = HistoricalLink(
        sheet="live-source-discovery",
        row=1,
        url=url,
        order=0,
    )
    derivation = derive_link(link)
    if derivation.classification != "supported_target":
        return None
    if not derivation.source or not derivation.coordinates or not derivation.identity:
        raise ValueError("supported discovery URL is missing canonical target coordinates")
    hint = _company_hint(derivation.source, derivation.coordinates)
    # Reuse the production model as the strict coordinate/identity validator.
    validated = ProductionTarget(
        target_identity=derivation.identity,
        source=derivation.source,
        coordinates=derivation.coordinates,
        company_hint=hint,
    )
    return {
        "target_identity": validated.target_identity,
        "source": validated.source,
        "coordinates": validated.coordinates,
        "company_hint": validated.company_hint,
    }


def overlay_admitted_targets(
    base: ProductionSourceRegistry,
    admitted: list[ProductionTarget],
) -> tuple[ProductionSourceRegistry, dict[str, Any]]:
    """Overlay health-current live targets without changing frozen baseline evidence."""
    by_identity = {target.target_identity: target for target in base.targets}
    dynamic: list[ProductionTarget] = []
    for target in admitted:
        existing = by_identity.get(target.target_identity)
        if existing is not None:
            if existing.source != target.source or existing.coordinates != target.coordinates:
                raise ValueError("live admission conflicts with frozen production target")
            continue
        by_identity[target.target_identity] = target
        dynamic.append(target)

    dynamic.sort(key=lambda target: target.target_identity)
    dynamic_digest = sha256_json(
        [target.model_dump(mode="json") for target in dynamic]
    )
    targets = sorted(by_identity.values(), key=lambda target: target.target_identity)
    counts = dict(sorted(Counter(target.source for target in targets).items()))
    registry_id = (
        base.registry_id
        if not dynamic
        else f"{base.registry_id}-live-{dynamic_digest[:16]}"
    )
    runtime = ProductionSourceRegistry(
        registry_id=registry_id,
        target_universe_git_blob_sha=base.target_universe_git_blob_sha,
        health_manifest_sha256=base.health_manifest_sha256,
        health_evidence_updated_at=base.health_evidence_updated_at,
        approval_policy=base.approval_policy,
        target_counts_by_source=counts,
        targets=targets,
    )
    return runtime, {
        "baseline_registry_id": base.registry_id,
        "baseline_targets": len(base.targets),
        "dynamic_admitted_targets": len(dynamic),
        "dynamic_admission_sha256": dynamic_digest,
        "runtime_registry_id": runtime.registry_id,
        "runtime_registry_sha256": sha256_json(runtime.model_dump(mode="json")),
        "runtime_targets": len(runtime.targets),
        "runtime_target_counts_by_source": runtime.target_counts_by_source,
    }


class CommonCrawlBudgetExhausted(RuntimeError):
    """Ordinary stage time elapsed; do not advance any unfinished page."""


class CommonCrawlDiscovery:
    """Read bounded, distributed pages from the latest Common Crawl CDX index."""

    def __init__(
        self,
        client: httpx.Client,
        store: SourceDiscoveryStore,
        *,
        delay_seconds: float = 2.0,
        retries: int = 2,
        queries: tuple[DiscoveryQuery, ...] = DISCOVERY_QUERIES,
        initial_pass: int = 0,
        rotate_query_order: bool = False,
        deadline: float | None = None,
        stage_progress: Callable[[str, int], None] | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.delay_seconds = delay_seconds
        self.retries = retries
        self.queries = queries
        self.initial_pass = initial_pass
        self.rotate_query_order = rotate_query_order
        self.deadline = deadline
        self.stage_progress = stage_progress

    def _check_runtime(self) -> None:
        if self.deadline is not None and monotonic() >= self.deadline:
            raise CommonCrawlBudgetExhausted("Common Crawl runtime allocation exhausted")

    def _phase(self, stage: str, completed_queries: int) -> None:
        if self.stage_progress is not None:
            self.stage_progress(stage, completed_queries)

    def _pause(self, multiplier: int = 1) -> None:
        self._check_runtime()
        if self.delay_seconds:
            delay = self.delay_seconds * multiplier
            if self.deadline is not None:
                delay = min(delay, max(0, self.deadline - monotonic()))
            if delay:
                time.sleep(delay)
        self._check_runtime()

    def _get_once(self, url: str, *, params: Any) -> httpx.Response:
        if self.deadline is None:
            return self.client.get(url, params=params)
        self._check_runtime()
        # The HTTP timeout is per I/O operation, not a wall-clock deadline.
        # Check raw streaming chunks as well, before accepting a full page.
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            self._check_runtime()
        timeout = httpx.Timeout(min(30.0, remaining))
        with self.client.stream(
            "GET", url, params=params, timeout=timeout,
            headers={"Accept-Encoding": "gzip, identity"},
        ) as response:
            self._check_runtime()
            # Error/empty status needs no response body. No retry behavior changes.
            if not 200 <= response.status_code < 300:
                return response
            limit = COMMON_CRAWL_MAX_BODY_BYTES
            if response.is_stream_consumed:
                # Buffered test transports may already have decoded the body.
                if len(response.content) > limit:
                    raise ValueError("Common Crawl response exceeds byte limit")
                return response
            encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            if encoding not in {"identity", "gzip"}:
                raise ValueError("Common Crawl response encoding unsupported")
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
            raw_size = 0
            body = bytearray()
            for chunk in response.iter_raw():
                self._check_runtime()
                raw_size += len(chunk)
                if raw_size > limit:
                    raise ValueError("Common Crawl response exceeds byte limit")
                try:
                    decoded = decoder.decompress(chunk, limit - len(body) + 1) if decoder else chunk
                except zlib.error:
                    raise ValueError("Common Crawl response encoding invalid") from None
                if len(body) + len(decoded) > limit or (decoder and decoder.unconsumed_tail):
                    raise ValueError("Common Crawl response exceeds byte limit")
                if decoder and decoder.unused_data:
                    raise ValueError("Common Crawl response encoding invalid")
                body.extend(decoded)
            self._check_runtime()
            if decoder and not decoder.eof:
                raise ValueError("Common Crawl response encoding incomplete")
            headers = httpx.Headers(response.headers)
            headers.pop("content-encoding", None)
            headers.pop("content-length", None)
            return httpx.Response(
                response.status_code, headers=headers,
                content=bytes(body), request=response.request,
            )

    def _get(
        self,
        url: str,
        *,
        params: Any = None,
        allow_not_found: bool = False,
    ) -> httpx.Response:
        last_error: str | None = None
        response: httpx.Response | None = None
        for attempt in range(1, self.retries + 2):
            self._check_runtime()
            try:
                response = self._get_once(url, params=params)
            except httpx.RequestError as exc:
                self._check_runtime()
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt <= self.retries:
                    self._pause(attempt)
                    continue
                raise RuntimeError(
                    f"Common Crawl index unavailable: {last_error}"
                ) from exc

            self._check_runtime()
            if response.status_code == 404 and allow_not_found:
                self._pause()
                return response
            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                if attempt <= self.retries:
                    self._pause(attempt)
                    continue
                raise RuntimeError(
                    f"Common Crawl index unavailable: {last_error}"
                )
            self._pause()
            response.raise_for_status()
            return response

        raise RuntimeError(
            f"Common Crawl index unavailable: {last_error or 'unknown error'}"
        )

    def latest_collection(self) -> tuple[str, str]:
        response = self._get(COMMON_CRAWL_COLLECTIONS)
        payload = response.json()
        if not isinstance(payload, list) or not payload:
            raise ValueError("Common Crawl collection list is empty or malformed")
        record = payload[0]
        crawl_id = record.get("id") if isinstance(record, dict) else None
        endpoint = record.get("cdx-api") if isinstance(record, dict) else None
        if not isinstance(crawl_id, str) or not isinstance(endpoint, str):
            raise TypeError("Common Crawl latest collection lacks CDX metadata")
        endpoint = endpoint.replace(
            "http://index.commoncrawl.org/",
            "https://index.commoncrawl.org/",
            1,
        )
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or parsed.hostname != "index.commoncrawl.org":
            raise ValueError("Common Crawl CDX endpoint is outside the approved origin")
        return crawl_id, endpoint

    def _page_count(self, endpoint: str, query: DiscoveryQuery) -> int:
        response = self._get(
            endpoint,
            params={
                "url": query.pattern,
                "output": "json",
                "pageSize": 1,
                "showNumPages": "true",
            },
        )
        payload = response.json()
        pages = payload.get("pages") if isinstance(payload, dict) else None
        if not isinstance(pages, int) or pages < 1:
            raise ValueError(f"Common Crawl page count is invalid for {query.query_id}")
        return pages

    @staticmethod
    def _initial_page(*, crawl_id: str, query_id: str, pages: int) -> int:
        if pages == 1:
            return 0
        digest = hashlib.sha256(f"{crawl_id}:{query_id}".encode()).hexdigest()
        return int(digest[:16], 16) % pages

    @staticmethod
    def _page_stride(*, query_id: str, pages: int) -> int:
        if pages == 1:
            return 1
        digest = hashlib.sha256(query_id.encode()).hexdigest()
        stride = int(digest[:16], 16) % pages or 1
        while math.gcd(stride, pages) != 1:
            stride = (stride + 1) % pages or 1
        return stride

    def _page(self, endpoint: str, query: DiscoveryQuery, page: int) -> list[dict[str, Any]]:
        params = [
            ("url", query.pattern),
            ("output", "json"),
            ("pageSize", "1"),
            ("page", str(page)),
            ("filter", "=status:200"),
            ("filter", "=mime:text/html"),
            ("collapse", "urlkey"),
            ("fields", "url,timestamp,status,mime"),
        ]
        response = self._get(
            endpoint,
            params=params,
            allow_not_found=True,
        )
        if response.status_code == 404:
            return []
        values: list[dict[str, Any]] = []
        for line in response.text.splitlines():
            self._check_runtime()
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError as exc:
                raise ValueError(
                    f"Common Crawl returned malformed JSON for {query.query_id}"
                ) from exc
            if not isinstance(value, dict) or not isinstance(value.get("url"), str):
                raise TypeError(
                    f"Common Crawl returned malformed record for {query.query_id}"
                )
            if self.deadline is not None and len(values) >= COMMON_CRAWL_MAX_PAGE_RECORDS:
                raise ValueError("Common Crawl page exceeds record limit")
            values.append(value)
        return values

    def discover(
        self,
        *,
        base_target_identities: set[str],
        observed_at: datetime,
    ) -> dict[str, Any]:
        totals = Counter()
        if self.deadline is not None:
            totals.update(queries_succeeded=0, queries_failed=0, queries_skipped=0)
        source_counts = Counter()
        query_reports: list[dict[str, Any]] = []
        unique_run_targets: set[str] = set()
        consecutive_unavailable_failures = 0

        queries = self.queries
        if self.rotate_query_order and queries:
            # Give every provider a first turn across normal discovery slots.
            # The day component avoids repeating a subset if only one daily
            # slot runs; same-slot replay retains the identical order.
            instant = observed_at.astimezone(UTC)
            slot = int(instant.timestamp()) // (8 * 60 * 60)
            offset = (slot + instant.date().toordinal()) % len(queries)
            queries = queries[offset:] + queries[:offset]

        def defer_tail(start_index: int, *, page_committed: bool = False) -> None:
            for offset, deferred_query in enumerate(queries[start_index:]):
                query_reports.append({
                    "query_id": deferred_query.query_id, "status": "skipped",
                    "reason": "runtime_budget_after_page_commit"
                    if page_committed and offset == 0 else "runtime_budget",
                })
                totals["queries_skipped"] += 1

        self._phase("cc_collection", 0)
        try:
            crawl_id, endpoint = self.latest_collection()
        except CommonCrawlBudgetExhausted:
            defer_tail(0)
            return {
                "source": DISCOVERY_SOURCE,
                **dict(totals),
                "unique_supported_targets_seen": 0,
                "supported_urls_by_source": {},
                "queries": query_reports,
            }

        for query_index, query in enumerate(queries):
            try:
                self._check_runtime()
                self._phase("cc_cursor_read", totals["queries_succeeded"])
                cursor = self.store.get_cursor(
                    discovery_source=DISCOVERY_SOURCE,
                    query_id=query.query_id,
                )
                self._check_runtime()
                if cursor is None or cursor["crawl_id"] != crawl_id:
                    self._phase("cc_page_count", totals["queries_succeeded"])
                    pages = self._page_count(endpoint, query)
                    page = self._initial_page(
                        crawl_id=crawl_id,
                        query_id=query.query_id,
                        pages=pages,
                    )
                    # A fresh disposable store has no prior cursor. Walk the same
                    # coprime stride as the persistent discovery path.
                    if self.initial_pass:
                        stride = self._page_stride(query_id=query.query_id, pages=pages)
                        page = (page + self.initial_pass * stride) % pages
                else:
                    pages = int(cursor["pages"])
                    page = int(cursor["page"])
                self._phase("cc_page_fetch", totals["queries_succeeded"])
                records = self._page(endpoint, query, page)
                self._check_runtime()
            except CommonCrawlBudgetExhausted:
                defer_tail(query_index)
                break
            except (httpx.HTTPError, RuntimeError, TypeError, ValueError) as exc:
                query_reports.append(
                    {
                        "query_id": query.query_id,
                        "status": "failed",
                        "error": str(exc),
                    }
                )
                totals["queries_failed"] += 1
                if (
                    isinstance(exc, RuntimeError)
                    and str(exc).startswith("Common Crawl index unavailable:")
                ):
                    consecutive_unavailable_failures += 1
                    if consecutive_unavailable_failures >= 2:
                        skipped_queries = queries[query_index + 1 :]
                        for skipped_query in skipped_queries:
                            query_reports.append(
                                {
                                    "query_id": skipped_query.query_id,
                                    "status": "skipped",
                                    "reason": "index_unavailable_circuit_breaker",
                                }
                            )
                        totals["queries_skipped"] += len(skipped_queries)
                        break
                else:
                    consecutive_unavailable_failures = 0
                continue

            consecutive_unavailable_failures = 0
            query_unique: set[str] = set()
            query_supported = 0
            query_base = 0
            pending_observations: list[dict[str, Any]] = []
            for record in records:
                if self.deadline is not None and monotonic() >= self.deadline:
                    break
                totals["index_records"] += 1
                candidate = candidate_from_url(record["url"])
                if candidate is None:
                    continue
                query_supported += 1
                identity = candidate["target_identity"]
                query_unique.add(identity)
                unique_run_targets.add(identity)
                source_counts[candidate["source"]] += 1
                if identity in base_target_identities:
                    query_base += 1
                    continue
                pending_observations.append(
                    {
                        **candidate,
                        "discovery_source": DISCOVERY_SOURCE,
                        "crawl_id": crawl_id,
                        "query_id": query.query_id,
                        "captured_at": str(record.get("timestamp") or ""),
                        "discovered_url": record["url"],
                        "observed_at": observed_at,
                    }
                )

            self._phase("cc_observe", totals["queries_succeeded"])
            try:
                self._check_runtime()
                query_new, evidence_rows = self.store.observe_candidates(
                    pending_observations,
                    **({"check_runtime": self._check_runtime} if self.deadline is not None else {}),
                )
            except CommonCrawlBudgetExhausted:
                # The current page transaction rolled back; its cursor stays due.
                defer_tail(query_index)
                break

            totals["new_targets"] += query_new
            totals["evidence_rows_inserted"] += evidence_rows
            try:
                self._check_runtime()
            except CommonCrawlBudgetExhausted:
                # A committed page is safe to replay if its cursor was not
                # advanced. Existing evidence identities deduplicate replay.
                defer_tail(query_index, page_committed=True)
                break

            next_page = (
                page
                + self._page_stride(query_id=query.query_id, pages=pages)
            ) % pages
            self._phase("cc_cursor_commit", totals["queries_succeeded"])
            self.store.set_cursor(
                discovery_source=DISCOVERY_SOURCE,
                query_id=query.query_id,
                crawl_id=crawl_id,
                page=next_page,
                pages=pages,
                updated_at=observed_at,
            )
            totals["queries_succeeded"] += 1
            totals["supported_urls"] += query_supported
            totals["already_in_frozen_registry"] += query_base
            query_reports.append(
                {
                    "query_id": query.query_id,
                    "page": page,
                    "pages": pages,
                    "next_page": next_page,
                    "status": "success",
                    "index_records": len(records),
                    "supported_urls": query_supported,
                    "unique_targets": len(query_unique),
                    "already_in_frozen_registry": query_base,
                    "new_targets": query_new,
                    "evidence_rows_inserted": evidence_rows,
                }
            )

        return {
            "source": DISCOVERY_SOURCE,
            "crawl_id": crawl_id,
            **dict(totals),
            "unique_supported_targets_seen": len(unique_run_targets),
            "supported_urls_by_source": dict(sorted(source_counts.items())),
            "queries": query_reports,
        }


class SourceAdmissionProbe:
    """Cheap provider-origin health check. Discovery evidence alone never admits."""

    def __init__(
        self,
        client: httpx.Client,
        *,
        delay_seconds: float = 0.1,
        retries: int = 2,
    ) -> None:
        self.client = client
        self.delay_seconds = delay_seconds
        self.retries = retries

    def _pause(self, multiplier: int = 1) -> None:
        if self.delay_seconds:
            time.sleep(self.delay_seconds * multiplier)

    def _request(
        self, method: str, url: str, *, request_guard: Callable[[], bool] | None = None,
        allow_retries: bool = True, **kwargs: Any,
    ):
        attempts = 0
        last_error: str | None = None
        response: httpx.Response | None = None
        retries = self.retries if allow_retries else 0
        for attempt in range(1, retries + 2):
            # Selection authority must still be current at each send, including
            # a retry after provider backoff. A prior attempt may have consumed
            # the capability; do not invent a new health observation.
            if request_guard is not None and not request_guard():
                raise GreenhouseAttemptDenied(
                    "first-probe authority is no longer current",
                    phase=(
                        LocalHoldPhase.CLAIM_BURNED_OR_UNKNOWN if attempts
                        else LocalHoldPhase.BEFORE_EGRESS
                    ),
                )
            attempts = attempt
            try:
                response = greenhouse_request(
                    method, url, kwargs, lambda: self.client.request(method, url, **kwargs),
                )
            except httpx.RequestError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt <= retries:
                    self._pause(attempt)
                    continue
                return None, attempts, last_error
            if (response.status_code == 429 or response.status_code >= 500) and attempt <= retries:
                self._pause(attempt)
                continue
            self._pause()
            return response, attempts, None
        return response, attempts, last_error

    @staticmethod
    def _base_result(
        response: httpx.Response | None,
        attempts: int,
        error: str | None,
    ) -> dict[str, Any]:
        return {
            "classification": "transient_failure",
            "request_count": attempts,
            "http_status": response.status_code if response is not None else None,
            "current_postings": None,
            "inventory_exact": None,
            "error": error,
        }

    @staticmethod
    def _http_stop(result: dict[str, Any], response: httpx.Response | None) -> bool:
        if response is None:
            return True
        status = response.status_code
        if status == 404:
            result.update(classification="invalid", error="HTTP 404")
            return True
        if status in {401, 403}:
            result.update(classification="restricted", error=f"HTTP {status}")
            return True
        if status == 422:
            result.update(classification="unprocessable", error="HTTP 422")
            return True
        if status == 429:
            result.update(classification="rate_limited", error="HTTP 429")
            return True
        if status >= 500:
            result.update(error=f"HTTP {status}")
            return True
        if status != 200:
            result.update(classification="malformed_response", error=f"HTTP {status}")
            return True
        return False

    def probe(
        self, target: dict[str, Any], *, request_guard: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        source = target["source"]
        coordinates = target["coordinates"]
        if source == "greenhouse":
            method = "GET"
            url = (
                "https://boards-api.greenhouse.io/v1/boards/"
                f"{quote(coordinates['board'], safe='')}/jobs"
            )
            kwargs = {"params": {"content": "false"}}
        elif source == "ashby":
            method = "GET"
            url = (
                "https://api.ashbyhq.com/posting-api/job-board/"
                f"{quote(coordinates['board'], safe='')}"
            )
            kwargs = {"params": {"includeCompensation": "false"}}
        elif source == "smartrecruiters":
            method = "GET"
            url = (
                "https://api.smartrecruiters.com/v1/companies/"
                f"{quote(coordinates['board'], safe='')}/postings"
            )
            kwargs = {"params": {"destination": "PUBLIC", "limit": 1, "offset": 0}}
        elif source == "lever":
            method = "GET"
            host = (
                "api.lever.co"
                if coordinates["instance"] == "global"
                else "api.eu.lever.co"
            )
            url = f"https://{host}/v0/postings/{quote(coordinates['site'], safe='')}"
            kwargs = {"params": {"mode": "json", "skip": 0, "limit": 1}}
        elif source == "workable":
            from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
            from job_scout.workable_canary_runner import _COMPANIES

            board = coordinates.get("board")
            if (
                board not in WORKABLE_ALLOWED_BOARDS
                or coordinates != {"board": board}
                or target["target_identity"] != f"workable:{board}"
                or target["company_hint"] != _COMPANIES[board]
            ):
                raise ValueError("Workable health requires an exact approved board")
            method = "GET"
            url = f"https://apply.workable.com/api/v1/widget/accounts/{board}"
            kwargs = {"follow_redirects": False}
        elif source == "workday":
            method = "POST"
            base = (
                f"https://{coordinates['host']}/wday/cxs/"
                f"{quote(coordinates['tenant'], safe='')}/"
                f"{quote(coordinates['site'], safe='')}"
            )
            url = f"{base}/jobs"
            kwargs = {
                "json": {
                    "appliedFacets": {},
                    "limit": 1,
                    "offset": 0,
                    "searchText": "",
                }
            }
        else:
            raise ValueError(f"unsupported live discovery source: {source}")

        response, attempts, error = self._request(
            method, url, request_guard=request_guard,
            allow_retries=source != "workable", **kwargs,
        )
        result = self._base_result(response, attempts, error)
        if self._http_stop(result, response):
            return result
        assert response is not None
        try:
            body = response.json()
            if source in {"greenhouse", "ashby"}:
                jobs = body.get("jobs") if isinstance(body, dict) else None
                if not isinstance(jobs, list):
                    raise ValueError("jobs list missing")
                current = len(jobs)
                exact = True
            elif source == "workable":
                from job_scout.collectors.workable import _unique_object
                from job_scout.workable_identity import exact_workable_coordinates

                if (
                    response.history or str(response.url) != url
                    or response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
                    or "content-range" in response.headers
                    or len(response.content) > 2 * 1024 * 1024
                    or json.loads(response.content, object_pairs_hook=_unique_object) != body
                ):
                    raise ValueError("invalid Workable health response")
                jobs = body.get("jobs") if isinstance(body, dict) else None
                if not isinstance(jobs, list) or len(jobs) > 1500:
                    raise ValueError("invalid Workable jobs list")
                codes = []
                for job in jobs:
                    if not isinstance(job, dict):
                        raise TypeError("invalid Workable job")
                    code = job.get("shortcode")
                    if (
                        not isinstance(code, str)
                        or exact_workable_coordinates(f"https://apply.workable.com/{board}/j/{code}") != (board, code)
                        or not isinstance(job.get("title"), str)
                        or not job["title"].strip()
                    ):
                        raise ValueError("invalid Workable job identity")
                    codes.append(code)
                if len(set(codes)) != len(codes):
                    raise ValueError("duplicate Workable shortcode")
                current = len(codes)
                exact = True
            elif source == "smartrecruiters":
                content = body.get("content") if isinstance(body, dict) else None
                current = body.get("totalFound") if isinstance(body, dict) else None
                offset = body.get("offset") if isinstance(body, dict) else None
                if (
                    not isinstance(content, list)
                    or not isinstance(current, int)
                    or current < 0
                    or offset != 0
                    or len(content) > 1
                    or bool(content) != bool(current)
                ):
                    raise ValueError("invalid SmartRecruiters health index")
                exact = True
            elif source == "lever":
                if not isinstance(body, list):
                    raise ValueError("Lever response is not a list")
                current = len(body)
                exact = current < 1
            else:
                current = body.get("total") if isinstance(body, dict) else None
                if not isinstance(current, int) or current < 0:
                    raise ValueError("Workday total missing")
                exact = current < 2000
        except (TypeError, ValueError):
            result.update(
                classification="malformed_response",
                error="provider health response is malformed",
            )
            return result

        result.update(
            classification="active" if current else "valid_empty",
            current_postings=current,
            inventory_exact=exact,
            error=None,
        )
        return result


def _queue_reviewed_greenhouse(
    store: SourceDiscoveryStore,
    *,
    base_target_identities: set[str],
    current: datetime,
) -> dict[str, Any]:
    """Queue reviewed coordinates without refreshing any known source evidence."""
    checked = REVIEWED_GREENHOUSE_CHECKED_AT
    summary: dict[str, Any] = {
        "batch_id": REVIEWED_GREENHOUSE_BATCH,
        "reviewed_at": checked.isoformat(),
        "reviewed_coordinates": len(REVIEWED_GREENHOUSE_SEEDS),
        "already_static": 0,
        "already_known": 0,
        "case_alias_held": 0,
        "queued_candidates": 0,
    }
    if not review_is_current(current):
        return {**summary, "status": "review_not_current"}

    values = []
    base_folded = {identity.casefold() for identity in base_target_identities}
    for seed in REVIEWED_GREENHOUSE_SEEDS:
        if seed.identity in base_target_identities:
            summary["already_static"] += 1
            continue
        if seed.identity.casefold() in base_folded:
            summary["case_alias_held"] += 1
            continue
        candidate = candidate_from_url(seed.posting_url)
        if candidate is None or candidate["target_identity"] != seed.identity:
            raise ValueError("reviewed Greenhouse evidence does not match canonical coordinates")
        values.append({
            **candidate,
            "discovery_source": REVIEWED_GREENHOUSE_DISCOVERY_SOURCE,
            "crawl_id": REVIEWED_GREENHOUSE_BATCH,
            "query_id": seed.employer_careers_url,
            "captured_at": checked.strftime("%Y%m%d%H%M%S"),
            "discovered_url": seed.posting_url,
            "observed_at": checked,
        })
    queued, dynamic_aliases = store.observe_reviewed_greenhouse_candidates(values)
    return {
        **summary,
        "status": "processed",
        "already_known": len(values) - queued - dynamic_aliases,
        "case_alias_held": summary["case_alias_held"] + dynamic_aliases,
        "queued_candidates": queued,
    }


def _queue_reviewed_workable(
    store: SourceDiscoveryStore,
    *,
    base_target_identities: set[str],
    current: datetime,
) -> dict[str, Any]:
    """Insert current public board evidence once, not a fresh provider observation."""
    summary: dict[str, Any] = {
        "batch_id": REVIEWED_WORKABLE_BATCH,
        "reviewed_at": REVIEWED_WORKABLE_CHECKED_AT.isoformat(),
        "reviewed_coordinates": len(REVIEWED_WORKABLE_BOARDS),
        "already_static": 0,
        "already_known": 0,
        "case_alias_held": 0,
        "queued_candidates": 0,
    }
    if not workable_review_is_current(current):
        return {**summary, "status": "review_not_current"}
    base_folded = {identity.casefold() for identity in base_target_identities}
    values = []
    for value in reviewed_candidate_values():
        identity = value["target_identity"]
        if identity in base_target_identities:
            summary["already_static"] += 1
        elif identity.casefold() in base_folded:
            summary["case_alias_held"] += 1
        else:
            values.append(value)
    queued, dynamic_aliases = store.observe_reviewed_workable_candidates(values)
    return {
        **summary,
        "status": "processed",
        "already_known": len(values) - queued - dynamic_aliases,
        "case_alias_held": summary["case_alias_held"] + dynamic_aliases,
        "queued_candidates": queued,
    }


def _reviewed_first_probe_is_current(raw_checked_at: object, now: datetime) -> bool:
    if not isinstance(raw_checked_at, str):
        return False
    try:
        checked_at = datetime.fromisoformat(raw_checked_at)
        if checked_at.utcoffset() is None:
            return False
        checked_at = checked_at.astimezone(UTC)
        return checked_at <= now < checked_at + REVIEWED_GREENHOUSE_MAX_AGE
    except (TypeError, ValueError, OverflowError):
        return False


def run_once(
    *,
    database: Path,
    base_registry_path: Path,
    output: Path,
    max_health_checks: int = 200,
    discovery_delay_seconds: float = 2.0,
    health_delay_seconds: float = 0.1,
    admission_max_age_hours: int = 48,
    skip_discovery: bool = False,
    include_reviewed_greenhouse_v1: bool = False,
    enable_headcountlabs: bool | None = None,
    now: datetime | None = None,
    renewal_budget: RenewalBudgetEvidence | None = None,
    discovery_factory: Callable[..., CommonCrawlDiscovery] | None = None,
    headcountlabs_factory: Callable[..., Any] | None = None,
    deferred_review_stores: Mapping[str, DeferredReviewStore] | None = None,
    deferred_review_binding: tuple[str, str, bytes] | None = None,
    enable_ashby_board_review: bool = False,
    teamtailor_publication_grant=None,
    pinpoint_publication_grant=None,
    publication_preparation_grant=None,
    ordinary_runtime_budget_seconds: int | None = None,
) -> dict[str, Any]:
    if (
        type(max_health_checks) is not int or not 1 <= max_health_checks <= MAX_HEALTH_CHECKS
        or type(admission_max_age_hours) is not int
        or not 1 <= admission_max_age_hours <= MAX_ADMISSION_HEALTH_AGE_HOURS
    ):
        raise ValueError("source discovery cannot increase health budget or evidence age, or use nonpositive limits")
    if ordinary_runtime_budget_seconds is not None and (
        type(ordinary_runtime_budget_seconds) is not int
        or not 1 <= ordinary_runtime_budget_seconds <= 1200
        or renewal_budget is not None or include_reviewed_greenhouse_v1
        or deferred_review_binding is not None or deferred_review_stores
        or enable_ashby_board_review or any(grant is not None for grant in (
            teamtailor_publication_grant, pinpoint_publication_grant, publication_preparation_grant,
        ))
    ):
        raise ValueError("runtime budget is only for ordinary discovery")
    started = monotonic()
    health_deadline = (started + ordinary_runtime_budget_seconds
                       if ordinary_runtime_budget_seconds is not None else None)
    progress_path = output.with_suffix(".progress.json")

    def progress(stage: str, **counts: int) -> None:
        if health_deadline is None:
            return
        # The upload step can still retain this aggregate artifact if the hard
        # GitHub timeout interrupts a provider or database operation. No URLs,
        # provider response bodies, credentials or exception strings are included.
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = progress_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "stage": stage, "elapsed_seconds": int(monotonic() - started), **counts,
        }) + "\n", encoding="utf-8")
        temporary.replace(progress_path)

    progress("initializing")
    # Explicit scoped publication must not claim a grant, connect, or fall
    # through to its independent board collector while shared authority is
    # held. Ordinary discovery retains its existing Common Crawl/health path.
    if any(grant is not None for grant in (
        teamtailor_publication_grant, pinpoint_publication_grant, publication_preparation_grant,
    )):
        from job_scout.headcountlabs import shared_index_guard_requested

        if shared_index_guard_requested():
            raise PrivateReviewUnavailable()
    current = (now or utc_now()).astimezone(UTC)
    try:
        database.parent.mkdir(parents=True, exist_ok=True)
        repository = create_repository(database)
        store = SourceDiscoveryStore(repository)
    except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
        if deferred_review_binding is not None:
            raise PrivateReviewUnavailable() from None
        raise
    if deferred_review_binding is not None:
        from job_scout.deferred_review_store import DeferredReviewStore
        from job_scout.headcount_europe import load_active_europe_brief
        from job_scout.headcountlabs import load_us_brief
        from job_scout.review_evidence import _stable_brief_fingerprint

        if deferred_review_stores or not enable_headcountlabs or skip_discovery or max_health_checks < 4:
            raise ValueError("private deferred Review requires explicit Headcount discovery")
        try:
            scoped_client, scoped_profile, scoped_key = deferred_review_binding
            private_review = DeferredReviewStore(repository, profile_id=scoped_profile, key=scoped_key)
            registered_fingerprint = private_review.validate_registration(scoped_client)
            briefs = (load_us_brief(), load_active_europe_brief(
                repository, plan_dir=Path(os.getenv("JOBSIFT_PLAN_DIR", "config/sourcing_plans")),
            ))
            if not any(
                brief is not None and brief.client_id == scoped_client
                and _stable_brief_fingerprint(brief) == registered_fingerprint for brief in briefs
            ):
                raise ValueError("private Review brief does not match the authorized discovery profile")
        except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
            raise PrivateReviewUnavailable() from None
        deferred_review_stores = {scoped_client: private_review}
    if enable_ashby_board_review and (
        not enable_headcountlabs or skip_discovery or not deferred_review_stores or max_health_checks < 4
    ):
        raise ValueError("Ashby board Review requires explicit Headcount and authorized private Review")
    teamtailor_preparation = None
    if sum(grant is not None for grant in (
        teamtailor_publication_grant, pinpoint_publication_grant, publication_preparation_grant,
    )) > 1:
        raise PrivateReviewUnavailable()
    if teamtailor_publication_grant is not None:
        from job_scout.teamtailor_discovery_preparation import TeamtailorPreparationGrant
        if type(teamtailor_publication_grant) is not TeamtailorPreparationGrant:
            raise PrivateReviewUnavailable()
    if publication_preparation_grant is not None:
        from job_scout.teamtailor_discovery_preparation import PublicationPreparationGrant
        if type(publication_preparation_grant) is not PublicationPreparationGrant:
            raise PrivateReviewUnavailable()
        teamtailor_publication_grant = publication_preparation_grant
    if pinpoint_publication_grant is not None:
        from job_scout.teamtailor_discovery_preparation import PinpointPreparationGrant
        if type(pinpoint_publication_grant) is not PinpointPreparationGrant:
            raise PrivateReviewUnavailable()
        teamtailor_publication_grant = pinpoint_publication_grant
    if teamtailor_publication_grant is not None:
        if deferred_review_binding is None or not enable_headcountlabs or skip_discovery:
            raise PrivateReviewUnavailable()
        from job_scout.teamtailor_discovery_preparation import TeamtailorDiscoveryPreparation

        try:
            if (scoped_client, scoped_profile) != (
                teamtailor_publication_grant.client_id, teamtailor_publication_grant.profile_id,
            ):
                raise ValueError("publication grant profile mismatch")
            teamtailor_preparation = TeamtailorDiscoveryPreparation(
                repository, teamtailor_publication_grant, private_review, database=database,
                clock=(lambda: current) if now is not None else utc_now,
                observation_clock=None if now is not None else utc_now,
            )
        except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
            raise PrivateReviewUnavailable() from None

    base = load_production_registry(base_registry_path)
    base_target_identities = {target.target_identity for target in base.targets}
    preadmitted = None
    if teamtailor_preparation is not None and "ashby" in teamtailor_preparation.providers:
        if not enable_ashby_board_review:
            raise PrivateReviewUnavailable()
        # A scoped grant never admits a new board from index evidence. Reject
        # invalid scope before any employer or index request.
        preadmitted = store.admitted_targets(now=current, max_health_age_hours=admission_max_age_hours)
        authorized_ashby = {
            target.target_identity for target in [*preadmitted, *base.targets]
        }
        if not all(f"ashby:{board}" in authorized_ashby
                   for board in teamtailor_preparation.providers["ashby"]):
            raise PrivateReviewUnavailable()

    if publication_preparation_grant is not None and (
        publication_preparation_grant.reservation_id is not None
        or publication_preparation_grant.reservation_sha256 is not None
    ):
        try:
            grant = publication_preparation_grant
            if not (
                grant.reservation_id and grant.reservation_sha256
                and teamtailor_preparation is not None
                and teamtailor_preparation.active(private_review.load_registered_brief(grant.client_id))
                and store.claim_publication_grant(
                    grant_id=grant.reservation_id, policy_sha256=grant.reservation_sha256,
                    expires_at=grant.expires_at, max_requests=grant.max_requests,
                    now=(current if now is not None else utc_now()),
                )
            ):
                raise ValueError("publication grant unavailable")
        except (*PRIVATE_REVIEW_ERRORS, RuntimeError):
            raise PrivateReviewUnavailable() from None

    from job_scout.headcountlabs import HeadcountLabsDiscovery
    from job_scout.headcountlabs import is_enabled as hcl_is_enabled

    headcountlabs_active = hcl_is_enabled(enable_headcountlabs) and not skip_discovery
    headcountlabs_report: dict[str, Any] | None = None
    direct_limit = 0
    direct_requests = 0
    pending_direct = []
    private_seen_postings: dict[str, set[tuple[str, str, str]]] = {}
    direct_verification_state = None
    private_review_throttled_sources: set[str] = set()

    discovery: dict[str, Any]
    progress("common_crawl")
    with httpx.Client(
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": DISCOVERY_USER_AGENT},
    ) as client:
        if skip_discovery:
            discovery = {"status": "skipped"}
        else:
            try:
                query_options = {}
                if (
                    discovery_factory is None
                    and include_reviewed_greenhouse_v1 is not True
                    and renewal_budget is None
                    and deferred_review_binding is None
                    and not deferred_review_stores
                    and not enable_ashby_board_review
                    and all(grant is None for grant in (
                        teamtailor_publication_grant, pinpoint_publication_grant,
                        publication_preparation_grant,
                    ))
                ):
                    query_options["rotate_query_order"] = True
                    if health_deadline is not None:
                        # Use at most a quarter of the ordinary time allocation
                        # for Common Crawl, preserving time for other sources.
                        query_options.update(
                            deadline=started + min(300, ordinary_runtime_budget_seconds / 4),
                            stage_progress=lambda stage, count: progress(
                                stage, completed_queries=count,
                            ),
                        )
                discovery = (discovery_factory or CommonCrawlDiscovery)(
                    client,
                    store,
                    delay_seconds=discovery_delay_seconds,
                    **query_options,
                ).discover(
                    base_target_identities=base_target_identities,
                    observed_at=current,
                )
                discovery["status"] = (
                    "partial" if discovery.get("queries_failed") or discovery.get("queries_skipped") else "success"
                )
            except (httpx.HTTPError, RuntimeError, TypeError, ValueError) as exc:
                # Common Crawl is discovery-only. Its outage must not discard the
                # already persisted admission queue or current health evidence.
                discovery = {"status": "failed", "error": str(exc)}

        if headcountlabs_active:
            progress("headcountlabs")
            try:
                from job_scout.headcount_europe import load_active_europe_brief
                from job_scout.headcountlabs_verify import (
                    DirectVerificationRunState,
                    persist_admitted_verified_leads,
                )

                direct_verification_state = DirectVerificationRunState()
                from job_scout.ashby_board_review import AshbyBoardReviewState

                ashby_review_state = AshbyBoardReviewState() if enable_ashby_board_review else None
                ashby_review_counts: Counter[str] = Counter()
                board_publication_counts: Counter[str] = Counter()

                # Count direct verification against the existing health-check budget.
                direct_limit = min(60, max_health_checks // 4)
                admitted = preadmitted if preadmitted is not None else store.admitted_targets(
                    now=current, max_health_age_hours=admission_max_age_hours,
                )
                approved = {
                    target.target_identity: target.company_hint
                    for target in [*admitted, *base.targets]
                }

                from job_scout.headcountlabs import _lead_resume_key
                resume_context = sha256_json({
                    "approved": approved,
                    "ashby_review_enabled": enable_ashby_board_review,
                    "review_profiles": {
                        key: value.profile_id for key, value in (deferred_review_stores or {}).items()
                    },
                    **({f"{provider}_publication": {
                        "profile": teamtailor_publication_grant.profile_id,
                        "brief": teamtailor_publication_grant.brief_sha256,
                        "destination": teamtailor_publication_grant.destination_sha256,
                        "boards": sorted(boards),
                    } for provider, boards in teamtailor_preparation.providers.items()} if teamtailor_preparation is not None else {}),
                })

                def handle_leads(leads, brief, observed_at, resume_pending=None):
                    nonlocal direct_requests
                    if brief is not None:
                        pending_direct.extend(
                            (lead, brief) for lead in leads
                            if (resume_pending is None or _lead_resume_key(lead) in resume_pending)
                            and not lead.rejection_reason and lead.ats_candidate
                            and lead.ats_candidate["target_identity"] not in approved
                            and lead.ats_candidate["source"] in {"greenhouse", "smartrecruiters", "workday", "lever"}
                        )
                    # The board slice is part of the shared direct employer
                    # allowance, not just the scoped adapter allowance. Core
                    # indexed ATS checks must not consume it before the board
                    # gets its one authorized turn.
                    remaining_direct = max(0, direct_limit - direct_requests)
                    board_reserve = (
                        min(remaining_direct, teamtailor_preparation.board_budget)
                        if teamtailor_preparation is not None and not teamtailor_preparation.board_attempted
                        and remaining_direct >= 3 else 0
                    )
                    result = persist_admitted_verified_leads(
                        leads, repository=repository, brief=brief,
                        now=observed_at if now is not None else utc_now(),
                        client=client, approved_companies=approved,
                        seen_postings=(
                            private_seen_postings.setdefault(brief.client_id, set()) if brief else None
                        ),
                        direct_verification_state=direct_verification_state,
                        private_review_throttled_sources=private_review_throttled_sources,
                        deferred_review_store=(deferred_review_stores or {}).get(brief.client_id) if brief else None,
                        ashby_review_state=ashby_review_state,
                        ashby_remaining_requests=remaining_direct - board_reserve,
                        core_remaining_requests=remaining_direct - board_reserve,
                        resume_pending=resume_pending, track_retry_leads=True,
                        teamtailor_preparation=teamtailor_preparation,
                    )
                    if teamtailor_preparation is not None and brief is not None:
                        from job_scout.breezy_identity import exact_breezy_coordinates
                        from job_scout.gem_identity import exact_gem_coordinates
                        from job_scout.personio_identity import exact_personio_coordinates
                        from job_scout.pinpoint_identity import exact_pinpoint_coordinates
                        from job_scout.recruitee_identity import exact_recruitee_coordinates
                        from job_scout.storage.daily_batches import BatchConflict
                        from job_scout.teamtailor_identity import exact_teamtailor_coordinates
                        from job_scout.workable_identity import exact_workable_coordinates

                        coordinate_parsers = {"teamtailor": exact_teamtailor_coordinates,
                                              "pinpoint": exact_pinpoint_coordinates,
                                              "gem": exact_gem_coordinates,
                                              "recruitee": exact_recruitee_coordinates,
                                              "personio": exact_personio_coordinates,
                                              "breezy": exact_breezy_coordinates,
                                              "workable": exact_workable_coordinates}
                        # Do not recheck an indexed candidate after an employer
                        # attempt or a definitive decision. A candidate held
                        # before any request, however, may use the separately
                        # reserved board budget. Bind the recovery to the same
                        # pending lead key so a prepared receipt clears its cursor.
                        def soft_index_prefilter(lead):
                            # A mirror's role/region/mode/staleness hint is not
                            # independent employer proof. Do not treat a known
                            # negative or contradictory observation that way.
                            evidence = lead.source_posting_evidence
                            check = evidence.get("latest_application_check")
                            return (
                                lead.rejection_reason in {"wrong_region", "role_miss", "wrong_work_mode", "stale_index_record"}
                                and bool(lead.job_id)
                                and evidence.get("posting_status") == "listed"
                                and evidence.get("known_index_contradiction") in (None, False)
                                and (check is None or isinstance(check, dict)
                                     and check.get("result") in ("available", "unknown", "unchecked"))
                            )

                        hard_index_identities = {
                            (lead.source_platform, lead.job_id) for lead in leads
                            if not soft_index_prefilter(lead)
                        }
                        indexed_keys = {}
                        soft_coordinates = set()
                        hard_coordinates = set()
                        for lead in leads:
                            parser = coordinate_parsers.get(lead.source_platform)
                            if parser is not None and (coordinates := parser(lead.private_review_url)):
                                coordinate = (lead.source_platform, *coordinates)
                                indexed_keys.setdefault(coordinate, set()).add(_lead_resume_key(lead))
                                if (soft_index_prefilter(lead)
                                        and (lead.source_platform, lead.job_id) not in hard_index_identities):
                                    soft_coordinates.add(coordinate)
                                else:
                                    hard_coordinates.add(coordinate)
                        retry_keys = set(result.get("_retry_lead_keys", ()))
                        resume_keys = {
                            coordinate: next(iter(keys)) for coordinate, keys in indexed_keys.items()
                            if len(keys) == 1 and keys <= retry_keys
                            and coordinate not in teamtailor_preparation.attempted_coordinates
                        }
                        # Only unattempted coordinates with exclusively soft
                        # mirror hints may fall through to the independently
                        # authorized board route. Keep all resume keys intact.
                        soft_board_fallback = (soft_coordinates - hard_coordinates
                                               - teamtailor_preparation.attempted_coordinates)
                        indexed_coordinates = set(indexed_keys) - set(resume_keys) - soft_board_fallback
                        if getattr(teamtailor_preparation, "board_budget", 0):
                            board_checks, board_verified = teamtailor_preparation.collect_board(
                                brief, client=client,
                                remaining_requests=direct_limit - direct_requests - result["employer_requests_sent"],
                                excluded=indexed_coordinates, resume_keys=resume_keys,
                                held_providers=private_review_throttled_sources,
                            )
                            private_review_throttled_sources.update(teamtailor_preparation.board_throttled_providers)
                            result["employer_requests_sent"] += board_checks
                            board_publication_counts["board_publication_requests"] += board_checks
                            board_publication_counts["board_publication_verified"] += board_verified
                        try:
                            completed, selected = teamtailor_preparation.prepare_page(brief)
                        except (*PRIVATE_REVIEW_ERRORS, BatchConflict, RuntimeError):
                            completed, selected = set(), 0
                        retry = set(result.get("_retry_lead_keys", ()))
                        removed = len(retry & completed)
                        result["_retry_lead_keys"] = sorted(retry - completed)
                        result["retry_required"] = max(0, result.get("retry_required", 0) - removed)
                        if selected:
                            for provider, count in teamtailor_preparation.prepared_counts.items():
                                result[f"{provider}_publication_prepared"] = count
                    sent = result["employer_requests_sent"]
                    if ordinary_runtime_budget_seconds is not None and (
                        type(sent) is not int or not 0 <= sent <= remaining_direct
                    ):
                        raise ValueError("ordinary direct request count unavailable")
                    direct_requests += sent
                    ashby_review_counts.update({
                        key: value for key, value in result.items() if key.startswith("ashby_review_")
                    })
                    return result

                rotation_options = {}
                if teamtailor_preparation is not None and getattr(teamtailor_preparation.grant, "expected_region", None):
                    granted = teamtailor_preparation.grant
                    rotation_options = {
                        "only_region": granted.expected_region,
                        "publication_cursor_scope": sha256_json({
                            "client": granted.client_id, "profile": granted.profile_id,
                            "brief": granted.brief_sha256, "destination": granted.destination_sha256,
                            "delivery_mode": "auto" if granted.config.prepare_for_auto_profile else "review",
                            "boards": {provider: sorted(boards) for provider, boards in teamtailor_preparation.providers.items()},
                        }),
                    }
                hcl_runner = (headcountlabs_factory or HeadcountLabsDiscovery)(
                    client,
                    store,
                    enabled=True,
                    max_records_per_run=max(1, direct_limit),
                    eu_brief=load_active_europe_brief(
                        repository, plan_dir=Path(os.getenv("JOBSIFT_PLAN_DIR", "config/sourcing_plans")),
                    ),
                    allow_unconfigured_europe=False,
                    lead_handler=handle_leads if direct_limit else None,
                    resume_context=resume_context if direct_limit else None,
                    prefer_admitted_sibling=bool(direct_limit),
                    **({"ordinary_workable_admission": True} if ordinary_runtime_budget_seconds is not None else {}),
                    **rotation_options,
                )
                headcountlabs_report = hcl_runner.discover(
                    base_target_identities=set(approved),
                    observed_at=current,
                )
                # A region may have routed leads before malformed cursor
                # metadata stops it. The handler's counted requests remain
                # authoritative even when its regional summary is discarded.
                headcountlabs_report["employer_requests_sent"] = direct_requests
                if (teamtailor_preparation is not None
                        and getattr(teamtailor_preparation, "board_budget", 0)
                        and not teamtailor_preparation.board_attempted):
                    # Index has no page for this authorized brief; the second
                    # discovery route can still prepare using its own exact RSS.
                    brief = teamtailor_preparation.registration.brief
                    board_checks, board_verified = teamtailor_preparation.collect_board(
                        brief, client=client, remaining_requests=direct_limit - direct_requests, excluded=set(),
                        held_providers=private_review_throttled_sources,
                    )
                    direct_requests += board_checks
                    headcountlabs_report["employer_requests_sent"] = direct_requests
                    board_publication_counts["board_publication_requests"] += board_checks
                    board_publication_counts["board_publication_verified"] += board_verified
                    teamtailor_preparation.prepare_page(brief)
                if enable_ashby_board_review:
                    headcountlabs_report["ashby_board_review_counts"] = dict(ashby_review_counts)
                if teamtailor_preparation is not None:
                    headcountlabs_report.update(board_publication_counts)
                    if getattr(teamtailor_preparation,"board_budget",0):
                        scope_count=teamtailor_preparation.board_scope_count
                        headcountlabs_report["board_scope_count"]=scope_count
                        revisit=teamtailor_preparation.ideal_board_revisit_hours
                        headcountlabs_report["ideal_board_revisit_hours"]=revisit
                        headcountlabs_report["ideal_board_revisit_exceeds_freshness"]=revisit>72
                    for provider in teamtailor_preparation.providers:
                        headcountlabs_report[f"{provider}_publication_prepared"] = teamtailor_preparation.prepared_counts[provider]
            except (httpx.HTTPError, RuntimeError, TypeError, ValueError) as exc:
                # Headcount Labs is discovery-only; its failure never blocks
                # Common Crawl results or health-gated admission.
                headcountlabs_report = {
                    "source": "headcountlabs",
                    "status": "failed",
                    "error": str(exc),
                }

    if headcountlabs_active and deferred_review_stores and headcountlabs_report is not None:
        for private_store in deferred_review_stores.values():
            try:
                private_store.prune(as_of=current)
            except PRIVATE_REVIEW_ERRORS:
                headcountlabs_report["private_review_maintenance_incomplete"] = (
                    headcountlabs_report.get("private_review_maintenance_incomplete", 0) + 1
                )

    if direct_limit:
        verified_requests = (headcountlabs_report or {}).get("employer_requests_sent")
        # No more employer checks than the configured shared budget. If an
        # exception obscures the count, reserve the full direct-search allocation.
        reserved = (
            verified_requests if not pending_direct and type(verified_requests) is int
            and 0 <= verified_requests <= direct_limit else direct_limit
        )
        # The ordinary core verifier sends at most one request per pending
        # lead. Count duplicates as separate reservations; keep the full
        # allocation if the index pass or request accounting was uncertain.
        # The validated ordinary runtime mode excludes scoped publication,
        # deferred review and separately authorized renewal work.
        if (
            ordinary_runtime_budget_seconds is not None and pending_direct
            and headcountlabs_report is not None
            and headcountlabs_report.get("status") == "success"
            and teamtailor_preparation is None
            and type(direct_requests) is int and type(verified_requests) is int
            and 0 <= direct_requests == verified_requests <= direct_limit
            and all(
                type(lead.ats_candidate) is dict
                and lead.ats_candidate.get("source") in {"greenhouse", "smartrecruiters", "workday", "lever"}
                and type(lead.ats_candidate.get("target_identity")) is str
                and not lead.rejection_reason
                for lead, _ in pending_direct
            )
        ):
            reserved = min(direct_limit, direct_requests + len(pending_direct))
            direct_limit = reserved
        max_health_checks -= reserved

    reviewed_seed = None
    reviewed_expected = {seed.identity for seed in REVIEWED_GREENHOUSE_SEEDS}
    reviewed_probe_results: dict[str, str] = {}
    reviewed_newly_admitted: set[str] = set()
    base_identities = base_target_identities
    reviewed_authority_as_of = current if now is not None else utc_now()
    renewal_options = {}
    budget = validated_evidence(
        renewal_budget,
        current=current,
        limit=max_health_checks,
        admission_max_age_hours=admission_max_age_hours,
        expiry_guard_hours=6,
    )
    if budget is not None:
        decision_at = utc_now().astimezone(UTC)
        if budget.current.starts_at <= decision_at < budget.current.complete_by:
            reviewed_authority_as_of = decision_at
            renewal_options["renewal_budget"] = budget
        else:
            budget = None
    if include_reviewed_greenhouse_v1 is True:
        reviewed_seed = _queue_reviewed_greenhouse(
            store,
            base_target_identities=base_identities,
            current=reviewed_authority_as_of,
        )

    reviewed_workable = None
    if ordinary_runtime_budget_seconds is not None and not skip_discovery:
        reviewed_workable = _queue_reviewed_workable(
            store, base_target_identities=base_identities, current=reviewed_authority_as_of,
        )

    progress("selecting_health")
    base_folded = {identity.casefold() for identity in base_identities}
    candidates = store.health_candidates(
        now=current,
        limit=max_health_checks,
        admission_max_age_hours=admission_max_age_hours,
        reviewed_authority_as_of=reviewed_authority_as_of,
        reviewed_baseline_matches={
            seed.identity for seed in REVIEWED_GREENHOUSE_SEEDS
            if seed.identity.casefold() in base_folded
        } | {
            f"workable:{board}" for board in REVIEWED_WORKABLE_BOARDS
            if f"workable:{board}".casefold() in base_folded
        },
        rotate_saturated_ordinary=(
            renewal_budget is None and include_reviewed_greenhouse_v1 is not True
        ),
        interleave_runtime_first_probes=ordinary_runtime_budget_seconds is not None,
        **renewal_options,
    )
    # Scoped publication already owns its Workable widget observation and
    # request allowance. An ordinary admission's due health row must wait for
    # the ordinary discovery invocation, never duplicate that protected read.
    if ordinary_runtime_budget_seconds is None:
        candidates = [candidate for candidate in candidates if candidate["source"] != "workable"]
    selection_reasons = Counter()
    classifications = Counter()
    local_holds = Counter()
    checked = 0
    expired_reviewed_before_probe = 0
    newly_admitted = 0
    reactivated = 0
    health_results: list[tuple[str, datetime, dict[str, Any]]] = []
    health_batch_size = 10
    deferred_due_to_runtime = 0
    progress("health", selected=len(candidates), committed=0)

    def flush_health_results() -> None:
        nonlocal newly_admitted, reactivated
        if not health_results:
            return
        transitions = store.record_health_batch(health_results.copy())
        health_results.clear()
        for identity, transition in transitions:
            if transition == "newly_admitted":
                newly_admitted += 1
                if reviewed_seed is not None and identity in reviewed_expected:
                    reviewed_newly_admitted.add(identity)
            elif transition == "reactivated":
                reactivated += 1
        progress("health", selected=len(candidates), committed=checked,
                 newly_admitted=newly_admitted, reactivated=reactivated)

    with httpx.Client(
        timeout=httpx.Timeout(20.0),
        headers={"User-Agent": HEALTH_USER_AGENT},
    ) as client:
        probe = SourceAdmissionProbe(
            client,
            delay_seconds=health_delay_seconds,
        )
        for index, candidate in enumerate(candidates):
            # Leave the unchecked tail due for the next ordinary pass. Do not
            # mark it failed or renew health without an actual provider result.
            if health_deadline is not None and monotonic() >= health_deadline:
                deferred_due_to_runtime = len(candidates) - index
                break
            promoted = candidate["health_selection_reason"] == "budget_first_probe"
            reviewed_only = "reviewed_first_discovered_at" in candidate
            attempt_time = (
                utc_now().astimezone(UTC)
                if budget is not None and (promoted or reviewed_only)
                else None
            )
            if promoted:
                assert budget is not None and attempt_time is not None
                if not budget.current.starts_at <= attempt_time < budget.current.complete_by:
                    continue
            if reviewed_only:
                if attempt_time is None:
                    attempt_time = current if now is not None else utc_now()
                if not _reviewed_first_probe_is_current(
                    candidate["reviewed_first_discovered_at"], attempt_time
                ):
                    expired_reviewed_before_probe += 1
                    continue

            reviewed_at = candidate.get("reviewed_first_discovered_at")

            def first_probe_is_authorized(
                promoted=promoted, reviewed_only=reviewed_only, reviewed_at=reviewed_at,
            ) -> bool:
                instant = (
                    utc_now().astimezone(UTC)
                    if budget is not None or now is None else current
                )
                if promoted and (
                    budget is None or not budget.current.starts_at <= instant < budget.current.complete_by
                ):
                    return False
                return not reviewed_only or _reviewed_first_probe_is_current(
                    reviewed_at, instant,
                )

            try:
                if promoted or reviewed_only:
                    result = probe.probe(candidate, request_guard=first_probe_is_authorized)
                else:
                    result = probe.probe(candidate)
            except GreenhouseAttemptDenied as hold:
                local_holds[hold.phase.value] += 1
                continue
            checked += 1
            selection_reasons[candidate["health_selection_reason"]] += 1
            health_results.append((candidate["target_identity"], current, result))
            classifications[result["classification"]] += 1
            identity = candidate["target_identity"]
            if reviewed_seed is not None and identity in reviewed_expected:
                reviewed_probe_results[identity] = result["classification"]
            if len(health_results) >= health_batch_size:
                flush_health_results()
    flush_health_results()
    progress("finalizing_health", selected=len(candidates), committed=checked,
             deferred_due_to_runtime=deferred_due_to_runtime)
    evidence_cleanup = store.prune_evidence(now=current, retention_days=30)

    admitted, admission_health_evidence = store.admitted_snapshot(
        now=current,
        max_health_age_hours=admission_max_age_hours,
    )
    # An unknown employer is not authorized by its index result. If ordinary
    # health admission succeeded in this same pass, verify the exact preserved
    # vacancy rather than waiting for another full board collection. Anything
    # still unadmitted remains in the existing board-evidence queue.
    if pending_direct and headcountlabs_report is not None and headcountlabs_report.get("status") != "failed":
        from job_scout.headcountlabs_verify import persist_admitted_verified_leads

        progress("post_admission_verification", selected=len(candidates), committed=checked,
                 deferred_due_to_runtime=deferred_due_to_runtime)
        now_approved = {target.target_identity: target.company_hint for target in admitted}
        with httpx.Client(timeout=httpx.Timeout(30.0), headers={"User-Agent": DISCOVERY_USER_AGENT}) as client:
            for brief_id in {brief.client_id for _, brief in pending_direct}:
                pending_candidates = [
                    (lead, brief) for lead, brief in pending_direct
                    if brief.client_id == brief_id
                    and lead.ats_candidate["target_identity"] in now_approved
                ]
                if not pending_candidates:
                    continue
                remaining_direct = max(0, direct_limit - direct_requests)
                report = persist_admitted_verified_leads(
                    [lead for lead, _ in pending_candidates], repository=repository,
                    brief=pending_candidates[0][1], now=current if now is not None else utc_now(),
                    client=client, approved_companies=now_approved,
                    direct_verification_state=direct_verification_state,
                    core_remaining_requests=remaining_direct,
                    **({
                        "teamtailor_preparation": teamtailor_preparation,
                        "ashby_remaining_requests": remaining_direct,
                    } if teamtailor_preparation is not None else {}),
                )
                if ordinary_runtime_budget_seconds is not None and (
                    type(report.get("employer_requests_sent")) is not int
                    or not 0 <= report["employer_requests_sent"] <= remaining_direct
                ):
                    # Health batches are already committed. Stop rather than
                    # reuse unaccounted verification capacity or claim success.
                    raise ValueError("post-admission request count unavailable")
                post_admission = headcountlabs_report.setdefault("post_admission_verification", {})
                for key, value in report.items():
                    post_admission[key] = post_admission.get(key, 0) + value
                direct_requests += report["employer_requests_sent"]
                headcountlabs_report["employer_requests_sent"] = direct_requests
                for key in ("verified_jobs", "persisted_jobs"):
                    headcountlabs_report[key] = headcountlabs_report.get(key, 0) + report.get(key, 0)
                if report.get("retry_required"):
                    headcountlabs_report["status"] = "partial"
                    headcountlabs_report["newly_admitted_verification_pending"] = report["retry_required"]
    runtime, overlay = overlay_admitted_targets(base, admitted)
    overlay["health_evidence"] = admission_health_evidence
    overlay["health_evidence_sha256"] = sha256_json(
        admission_health_evidence
    )
    payload = {
        "discovery_version": "live-source-discovery-v1",
        "generated_at": current.isoformat(),
        "discovery": discovery,
        "storage_maintenance": {
            "evidence_retention_days": 30,
            **evidence_cleanup,
        },
        "health": {
            "checked": checked,
            "selection_reasons": dict(sorted(selection_reasons.items())),
            "classifications": dict(sorted(classifications.items())),
            "newly_admitted": newly_admitted,
            "reactivated": reactivated,
        },
        "store": store._summary_for_admitted_snapshot(now=current, admitted=admitted),
        "runtime_overlay": overlay,
        "runtime_registry_sha256": sha256_json(runtime.model_dump(mode="json")),
    }
    if health_deadline is not None:
        payload["health"].update(selected=len(candidates), deferred_due_to_runtime=deferred_due_to_runtime)
    if reviewed_seed is not None:
        payload["reviewed_seed"] = {
            **reviewed_seed,
            "expected_identities": sorted(reviewed_expected),
            "probe_classifications": dict(sorted(reviewed_probe_results.items())),
            "not_probed_identities": sorted(reviewed_expected - reviewed_probe_results.keys()),
            "newly_admitted_identities": sorted(reviewed_newly_admitted),
            "active_in_final_overlay": sorted(
                reviewed_expected & {target.target_identity for target in admitted}
            ),
        }
    if reviewed_workable is not None:
        payload["reviewed_workable"] = reviewed_workable
    if headcountlabs_report is not None:
        payload["headcountlabs"] = headcountlabs_report
    if expired_reviewed_before_probe:
        payload["health"]["expired_reviewed_before_probe"] = expired_reviewed_before_probe
    if local_holds:
        payload["health"]["local_authorization_holds"] = dict(sorted(local_holds.items()))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    progress("complete", selected=len(candidates), committed=checked,
             deferred_due_to_runtime=deferred_due_to_runtime)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m job_scout.source_discovery")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run")
    run.add_argument("--database", type=Path, required=True)
    run.add_argument("--base-registry", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--max-health-checks", type=int, default=200)
    run.add_argument("--ordinary-runtime-budget-seconds", type=int)
    run.add_argument("--discovery-delay-seconds", type=float, default=2.0)
    run.add_argument("--health-delay-seconds", type=float, default=0.1)
    run.add_argument("--admission-max-age-hours", type=int, default=48)
    run.add_argument("--skip-discovery", action="store_true")
    run.add_argument(
        "--include-reviewed-greenhouse-v1",
        action="store_true",
        help="Queue the approved-coordinate review batch; normal health admission still applies",
    )
    run.add_argument(
        "--enable-headcountlabs",
        action="store_true",
        help="Opt in to Headcount Labs role-first discovery (requires HEADCOUNTLABS_API_KEY; default off)",
    )

    run.add_argument("--enable-ashby-board-review", action="store_true",
                     help="Optional bounded exact Ashby board observations for authorized private Review")
    run.add_argument("--private-deferred-review-client")
    run.add_argument("--private-deferred-review-profile")
    run.add_argument("--publication-preparation-policy", type=Path)
    run.add_argument("--publication-preparation-sha256")

    status = commands.add_parser("status")
    status.add_argument("--database", type=Path, required=True)
    status.add_argument("--base-registry", type=Path, required=True)
    status.add_argument("--admission-max-age-hours", type=int, default=48)

    args = parser.parse_args()
    if not 1 <= args.admission_max_age_hours <= MAX_ADMISSION_HEALTH_AGE_HOURS:
        parser.error(f"--admission-max-age-hours must be between 1 and {MAX_ADMISSION_HEALTH_AGE_HOURS}")
    if args.command == "run":
        if not 1 <= args.max_health_checks <= MAX_HEALTH_CHECKS:
            parser.error(f"--max-health-checks must be between 1 and {MAX_HEALTH_CHECKS}")
        if args.publication_preparation_policy is not None or args.publication_preparation_sha256 is not None:
            from job_scout.headcountlabs import shared_index_guard_requested

            # The direct CLI has no live trusted shared-authority issuer.
            # Hold before reading the private policy or constructing a store.
            if shared_index_guard_requested():
                parser.error("shared quota trusted publication authority unavailable")
        review_binding = None
        if args.private_deferred_review_client is not None or args.private_deferred_review_profile is not None:
            from job_scout.operator_transport import transport_key

            key = transport_key(os.getenv("JOBSIFT_PROVISIONING_KEY", "").strip())
            if (
                not args.private_deferred_review_client or not args.private_deferred_review_profile
                or not args.enable_headcountlabs or args.skip_discovery or args.max_health_checks < 4
                or key is None
            ):
                parser.error("private deferred Review requires explicit Headcount, registered client/profile, and protected key")
            review_binding = (args.private_deferred_review_client, args.private_deferred_review_profile, key)
        grant = None
        if args.publication_preparation_policy is not None or args.publication_preparation_sha256 is not None:
            from job_scout.publication_grant_policy import load_publication_grant
            from job_scout.strict_release_guard import active_binding

            try:
                if (
                    not args.publication_preparation_policy or not args.publication_preparation_sha256
                    or review_binding is None or args.include_reviewed_greenhouse_v1
                    or active_binding() is not None
                ):
                    raise ValueError("publication policy requires its own explicit review scope")
                grant = load_publication_grant(
                    args.publication_preparation_policy, args.publication_preparation_sha256,
                    database=args.database, output=args.output, client_id=review_binding[0],
                    profile_id=review_binding[1], now=utc_now(),
                )
            except (OSError, ValueError, TypeError, RuntimeError):
                parser.error("publication preparation policy rejected; inspect private inputs")
        try:
            payload = run_once(
                database=args.database,
                base_registry_path=args.base_registry,
                output=args.output,
                max_health_checks=args.max_health_checks,
                discovery_delay_seconds=args.discovery_delay_seconds,
                health_delay_seconds=args.health_delay_seconds,
                admission_max_age_hours=args.admission_max_age_hours,
                skip_discovery=args.skip_discovery,
                include_reviewed_greenhouse_v1=args.include_reviewed_greenhouse_v1,
                enable_headcountlabs=True if args.enable_headcountlabs else None,
                deferred_review_binding=review_binding,
                enable_ashby_board_review=args.enable_ashby_board_review,
                publication_preparation_grant=grant,
                ordinary_runtime_budget_seconds=args.ordinary_runtime_budget_seconds,
            )
        except PrivateReviewUnavailable as exc:
            parser.error(str(exc))
        print(json.dumps(payload, sort_keys=True))
        return

    repository = create_repository(args.database)
    store = SourceDiscoveryStore(repository)
    base = load_production_registry(args.base_registry)
    current = utc_now()
    admitted, admission_health_evidence = store.admitted_snapshot(
        now=current,
        max_health_age_hours=args.admission_max_age_hours,
    )
    runtime, overlay = overlay_admitted_targets(base, admitted)
    overlay["health_evidence"] = admission_health_evidence
    overlay["health_evidence_sha256"] = sha256_json(
        admission_health_evidence
    )
    payload = {
        "store": store._summary_for_admitted_snapshot(now=current, admitted=admitted),
        "runtime_overlay": overlay,
        "runtime_registry_sha256": sha256_json(runtime.model_dump(mode="json")),
    }
    print(json.dumps(payload, sort_keys=True))


if __name__ == "__main__":
    from job_scout.service.sentry_errors import run_cli

    run_cli("source_discovery", main)
