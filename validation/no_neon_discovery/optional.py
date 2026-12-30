"""Bounded optional ATS review. No production registry, storage or delivery."""
from __future__ import annotations

import re
import ssl
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from urllib.request import getproxies, proxy_bypass

import httpx

from job_scout.collectors.breezy import BreezyCollector
from job_scout.collectors.pinpoint import PinpointCollector
from job_scout.domain.models import RemoteStatus, SourceTarget
from job_scout.incremental_funnel import validate_adapter_contracts
from job_scout.matching.matcher import match_job
from validation.gem_job_board_v1.review import GemReviewCollector, _identity

OPTIONAL_PROVIDERS = ("pinpoint", "breezy", "gem")
# Vendor-hosted public controls confirmed by the project; Fetch was verified
# in retained Gem fixtures. These are not production-approved sources.
CONTROL_BOARDS = {
    "pinpoint": SourceTarget(board_id="workwithus", company="Pinpoint"),
    "breezy": SourceTarget(board_id="jobs", company="Breezy HR"),
    "gem": SourceTarget(board_id="fetch", company="Fetch"),
}
_DETAIL_BUDGET = 3
_MAX_RESPONSE = 2_000_000
_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SIGNALS = {
    "pinpoint": "latest_opening_date",
    "breezy": "observed_job_page_posting_date",
    "gem": "first_post_published_at",
}


def _routes(source, board):
    if source == "pinpoint":
        return f"{board}.pinpointhq.com", "/postings.json", r"/en/postings/[a-f0-9-]{36}"
    if source == "breezy":
        return f"{board}.breezy.hr", "/json", r"/p/[a-f0-9]{10,32}(?:-[a-z0-9][a-z0-9-]{0,159})?"
    base = f"/job_board/v0/{board}/job_posts/"
    return "api.gem.com", base, re.escape(base) + r"[A-Za-z0-9_-]{1,200}"


class _Meter(httpx.BaseTransport):
    def __init__(self, source, target, inner):
        self.host, self.list_path, self.detail = _routes(source, target.board_id)
        self.inner = inner
        self.sent = 0
        self.response_bytes = 0
        self.blocked = False
        self.throttle = None
        self.last_http_status = None

    def handle_request(self, request):
        self.last_http_status = None
        url = request.url
        valid_path = (
            url.path == self.list_path if self.sent == 0
            else re.fullmatch(self.detail, url.path) is not None
        )
        if (
            request.method != "GET" or url.scheme != "https" or url.host != self.host
            or url.port not in {None, 443} or url.query or url.fragment or url.userinfo
            or not valid_path or self.sent >= 1 + _DETAIL_BUDGET
            or "authorization" in request.headers or "cookie" in request.headers
        ):
            self.blocked = True
            raise httpx.ConnectError("blocked optional ATS request", request=request)
        self.sent += 1
        original = self.inner.handle_request(request)
        self.last_http_status = original.status_code
        try:
            if original.status_code in {401, 403, 429} or "retry-after" in original.headers:
                self.throttle = original.status_code
            if original.headers.get("Content-Encoding", "identity").lower() != "identity":
                self.blocked = True
                raise httpx.ConnectError("non-identity ATS body encoding", request=request)
            chunks = (original.content,) if original.is_stream_consumed else original.iter_raw()
            payload = bytearray()
            for chunk in chunks:
                self.response_bytes += len(chunk)
                if len(payload) + len(chunk) > _MAX_RESPONSE:
                    self.blocked = True
                    raise httpx.ConnectError("optional ATS body cap reached", request=request)
                payload.extend(chunk)
            headers = httpx.Headers(original.headers)
            headers.pop("Set-Cookie", None)
            return httpx.Response(original.status_code, headers=headers, content=bytes(payload))
        finally:
            original.close()

    def close(self):
        self.inner.close()


class _MeasuredGem(GemReviewCollector):
    """Attribute review gaps using aggregate observations of this collector."""

    def __init__(self, client, meter, board, *, clock):
        super().__init__(client, clock=clock, details=_DETAIL_BUDGET, skip_stale_details=True)
        self.meter = meter
        self.board = board
        self.raw_rows = None
        self.eligible_list_rows = 0
        self.detail_attempts = 0
        self.detail_payloads = 0
        self.reasons = Counter()

    def _get(self, url):
        is_list = url.endswith("/job_posts/")
        phase = "list" if is_list else "detail"
        if not is_list:
            self.detail_attempts += 1
        try:
            payload = super()._get(url)
        except (httpx.HTTPError, ValueError) as exc:
            status = self.meter.last_http_status
            if self.meter.blocked:
                category = "transport_policy"
            elif isinstance(exc, httpx.RequestError):
                category = "network"
            elif status is not None and status != 200:
                category = "http"
            else:
                category = "unreadable_response"
            self.reasons[f"{phase}_{category}"] += 1
            raise
        if not is_list:
            self.detail_payloads += 1
        elif not isinstance(payload, list):
            self.reasons["invalid_list_shape"] += 1
        else:
            self.raw_rows = len(payload)
            # Match the collector's existing list identity and collision gates
            # without logging URLs, IDs, titles, or any raw provider data.
            identities = [
                identity for row in payload if isinstance(row, dict)
                and (identity := _identity(row, self.board)) is not None
            ]
            posts = Counter()
            internals = defaultdict(set)
            requisitions = defaultdict(set)
            for post, internal, req in identities:
                posts[post] += 1
                internals[internal].add(req)
                requisitions[req].add(internal)
            self.eligible_list_rows = sum(
                posts[post] == len(internals[internal]) == len(requisitions[req]) == 1
                for post, internal, req in identities
            )
            self.reasons["invalid_or_conflicting_list_identity"] = (
                self.raw_rows - self.eligible_list_rows
            )
        return payload

    def summary(self, normalized):
        self.reasons["detail_identity_or_proof_mismatch"] = self.detail_payloads - normalized
        eligible = self.eligible_list_rows - self.stale_detail_skips
        self.reasons["outside_detail_budget"] = max(0, eligible - self.details)
        self.reasons["within_budget_not_attempted_after_stop"] = (
            min(eligible, self.details) - self.detail_attempts
        )
        return {reason: count for reason, count in sorted(self.reasons.items()) if count > 0}


def collect_optional(source, brief, now, *, make_transport=None, approved_boards=None):
    if source not in OPTIONAL_PROVIDERS:
        raise ValueError("unsupported optional provider")
    validate_adapter_contracts((source,))
    boards = CONTROL_BOARDS if approved_boards is None else approved_boards
    target = boards.get(source)
    empty = {"requests": 0, "raw_rows": None, "normalized": 0, "review_only": []}
    if target is None:
        return {"status": "no_approved_board", **empty}
    if not isinstance(target, SourceTarget) or not _SLUG.fullmatch(target.board_id):
        return {"status": "invalid_approved_board", **empty}

    if make_transport is None:
        host, _, _ = _routes(source, target.board_id)
        proxies = getproxies()
        proxy = None if proxy_bypass(host) else (proxies.get("https") or proxies.get("all"))
        inner = httpx.HTTPTransport(retries=0, verify=ssl.create_default_context(), proxy=proxy)
    else:
        inner = make_transport()
    meter = _Meter(source, target, inner)
    with httpx.Client(
        transport=meter, trust_env=False, follow_redirects=False, timeout=10,
        headers={
            "User-Agent": "JobSift/0.1 (+https://github.com/NicoCipher/JobSift)",
            "Accept-Encoding": "identity",
        },
    ) as client:
        def clock():
            return now

        if source == "pinpoint":
            collector = PinpointCollector(client, budget=_DETAIL_BUDGET, clock=clock)
        elif source == "breezy":
            collector = BreezyCollector(client, budget=_DETAIL_BUDGET, clock=clock)
        else:
            collector = _MeasuredGem(client, meter, target.board_id, clock=clock)
        result = collector.collect(target)

    candidates = []
    signal_name = _SIGNALS[source]
    for job in result.jobs:
        if not job.apply_url or job.remote_status is not RemoteStatus.REMOTE or not job.eligible_countries:
            continue
        signal = job.raw_metadata.get(signal_name)
        try:
            stamp = datetime.fromisoformat(signal)
        except (TypeError, ValueError, OverflowError):
            continue
        if stamp.utcoffset() is None or not now - timedelta(hours=72) <= stamp <= now:
            continue
        match = match_job(job, brief)
        if match.decision.value not in {"strong_match", "possible_match", "needs_review"}:
            continue
        candidates.append({
            "title": job.title, "url": str(job.canonical_url),
            "posting_signal": stamp.isoformat(), "posting_signal_source": signal_name,
            "original_vacancy_date_verified": False,
            "match_signal": match.decision.value, "delivery_disposition": "unverified_review_only",
        })
    status = result.status.value
    if meter.blocked:
        status = "partial_transport_policy"
    elif meter.throttle is not None and status != "success":
        if meter.throttle == 401:
            status = "authentication_failure"
        elif meter.throttle == 403:
            status = "forbidden"
        else:
            status = "rate_limited"
    summary = {}
    if isinstance(collector, _MeasuredGem):
        reasons = collector.summary(len(result.jobs))
        summary = {"review_gap_counts": reasons, "raw_rows": collector.raw_rows,
                   "stale_detail_skips": collector.stale_detail_skips}
        if status == "partial" and set(reasons) == {"outside_detail_budget"}:
            status = "partial_budget"
        elif status == "partial" and reasons.get("detail_network"):
            status = "partial_network"
        elif status == "partial" and (
            reasons.get("invalid_or_conflicting_list_identity")
            or reasons.get("detail_identity_or_proof_mismatch")
        ):
            status = "partial_evidence"
        elif status == "provider_error" and reasons.get("list_network"):
            status = "network_failure"
    return {
        "status": status, "board": f"{source}:{target.board_id}",
        "requests": meter.sent, "response_bytes": meter.response_bytes,
        "raw_rows": result.raw_postings_received,
        "normalized": len(result.jobs),
        "review_only": sorted(candidates, key=lambda row: row["url"])[:25],
        **summary,
    }
