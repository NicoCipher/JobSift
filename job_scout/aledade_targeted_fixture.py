"""Fixed, offline-only one-board proof. This is not admission or a live runner."""
from __future__ import annotations

import json
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from job_scout.collectors.lever import LeverCollector, _LeverJob
from job_scout.exact_core_posting import DiscoveryOrigin, ExactPostingRequest, observe_exact_core_posting, source_target, freshness_status
from job_scout.application_proof import probe_application
from job_scout.headcountlabs import load_us_brief
from job_scout.matching.matcher import match_job
from job_scout.matching.attendance import LEVER_PUBLIC_ATTENDANCE_KEY
from job_scout.private_delivery_evidence import (
    _context, PrivateJobProjection, PrivateTargetedBoardEvidence, seal_private_targeted_board_evidence, utc_text,
)
from job_scout.private_link_report import _unique, validate_private_report_recipient
from job_scout.review_evidence import _stable_brief_fingerprint

_BOARD = "https://api.lever.co/v0/postings/aledade"
_PAGE = httpx.URL(_BOARD, params={"mode": "json", "skip": 0, "limit": 50})
_HOSTED = "https://jobs.lever.co/aledade/"
_MAX_BODY = 4 * 1024 * 1024


@dataclass(frozen=True)
class Result:
    list_gets: int
    raw_rows: int | None
    detail_gets: int
    form_gets: int
    held: bool
    reasons: dict[str, int]
    ciphertext: bytes | None = field(repr=False)


class _BoardBudget(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport):
        self.inner = inner
        self.counts = Counter()
        self.allowed = set()
        self.stage = "list"
        self.held = False
        self.deadline = time.monotonic() + 45

    def handle_request(self, request):
        limits = {"list": 1, "detail": 2, "form": 2}
        if (self.held or time.monotonic() >= self.deadline or request.method != "GET" or str(request.url) not in self.allowed
                or request.url.scheme != "https" or self.counts[self.stage] >= limits[self.stage]
                or any(key in request.headers for key in ("authorization", "cookie", "proxy-authorization"))):
            self.held = True
            raise httpx.RequestError("fixture request held", request=request)
        self.allowed.remove(str(request.url))
        self.counts[self.stage] += 1
        try:
            response = self.inner.handle_request(request)
            if 300 <= response.status_code < 400:
                response.close()
                self.held = True
                raise httpx.RequestError("redirect held", request=request)
            if ("set-cookie" in response.headers or "content-range" in response.headers
                    or response.headers.get("content-encoding", "identity") != "identity"):
                self.held = True
                response.close()
                raise httpx.RequestError("fixture response held", request=request)
            raw = bytearray()
            try:
                for chunk in response.iter_raw():
                    if time.monotonic() >= self.deadline or len(raw) + len(chunk) > _MAX_BODY:
                        self.held = True
                        raise httpx.RequestError("fixture body held", request=request)
                    raw.extend(chunk)
            except httpx.StreamConsumed:
                if type(self.inner) is not httpx.MockTransport:
                    raise
                # MockTransport can return an already buffered synthetic response.
                raw = bytearray(response.content)
                if len(raw) > _MAX_BODY:
                    self.held = True
                    raise httpx.RequestError("fixture body held", request=request)
            finally:
                response.close()
            if self.stage in {"list", "detail"} and response.status_code == 200:
                if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                    raise ValueError("JSON unproven")
                json.loads(bytes(raw), object_pairs_hook=_unique, parse_constant=_bad_constant)
            return httpx.Response(response.status_code, headers=response.headers, content=bytes(raw))
        except (httpx.HTTPError, ValueError, RecursionError):
            self.held = True
            raise httpx.RequestError("fixture response held", request=request) from None


def _bad_constant(_):
    raise ValueError("nonfinite JSON")


def _posting(value):
    if type(value) is not str:
        return None
    try:
        parsed = uuid.UUID(value)
        return value if parsed.int and str(parsed) == value else None
    except ValueError:
        return None


def _request(posting):
    return ExactPostingRequest(
        {"source": "lever", "coordinates": {"instance": "global", "site": "aledade"}},
        "aledade", posting, None,
    )


def run_fixture(inner: httpx.MockTransport, *, recipient: str, run_id: int, attempt: int, head_sha: str) -> Result:
    """Only an injected MockTransport can be used; no live constructor or CLI."""
    if type(inner) is not httpx.MockTransport:
        raise ValueError("fixture only")
    return _run_bounded(inner, recipient=recipient, run_id=run_id, attempt=attempt, head_sha=head_sha)


def _run_bounded(inner, *, recipient, run_id, attempt, head_sha):
    """Internal: hosted caller must validate the protected one-shot scope first."""
    validate_private_report_recipient(recipient, run_id=run_id, attempt=attempt)
    _context(run_id, attempt, head_sha)
    brief = load_us_brief()
    if brief is None:
        raise ValueError("strict US brief unavailable")
    budget = _BoardBudget(inner)
    reasons = Counter()
    raw_count = None
    ciphertext = None
    def result():
        return Result(budget.counts["list"], raw_count, budget.counts["detail"],
                      budget.counts["form"], budget.held, dict(reasons), ciphertext)
    with httpx.Client(transport=budget, trust_env=False, follow_redirects=False, timeout=8.0,
                      headers={"Accept": "application/json", "Accept-Encoding": "identity"}) as client:
        budget.allowed = {str(_PAGE)}
        try:
            response = client.get(_PAGE, follow_redirects=False)
            if response.status_code != 200:
                budget.held = True
                return result()
            rows = response.json()
        except (ValueError, httpx.HTTPError):
            budget.held = True
            return result()
        if type(rows) is not list:
            budget.held = True
            return result()
        raw_count = len(rows)
        if raw_count > 50:
            budget.held = True
            return result()
        counts = Counter(_posting(row.get("id")) for row in rows if type(row) is dict)
        for row in rows:
            posting = _posting(row.get("id")) if type(row) is dict else None
            if posting is None or counts[posting] != 1:
                reasons["ambiguous_identity"] += 1
                continue
            request = _request(posting)
            target = source_target(request)
            hosted = _HOSTED + posting
            try:
                item = _LeverJob.model_validate(row)
                if str(item.hostedUrl) != hosted or str(item.applyUrl) != hosted + "/apply":
                    reasons["unproven_route"] += 1
                    continue
                job = LeverCollector(client)._normalize(item, target, target.lever)
            except (ValueError, TypeError):
                reasons["invalid_row"] += 1
                continue
            if (freshness_status(job, now=datetime.now(UTC)) != "fresh_72h"
                    or match_job(job, brief).decision != "strong_match"):
                reasons["list_not_eligible"] += 1
                continue
            if budget.counts["detail"] >= 2 or budget.counts["form"] >= 2:
                reasons["budget_held"] += 1
                continue
            budget.stage = "detail"
            budget.allowed = {str(httpx.URL(_BOARD + "/" + posting, params={"mode": "json"}))}
            origin_id = f"lever:global:aledade:{posting}"
            observed = observe_exact_core_posting(request, origin=DiscoveryOrigin("targeted_lever_board", origin_id, {}),
                                                  client=client, now=datetime.now(UTC))
            detail_at = datetime.now(UTC)
            if observed.status in {"network_error", "provider_error", "rate_limited", "malformed_response"}:
                budget.held = True
                return result()
            job = observed.job
            if (observed.status != "verified" or job is None or observed.freshness_status != "fresh_72h"
                    or str(job.canonical_url) != hosted or str(job.apply_url) != hosted + "/apply"):
                reasons["detail_not_eligible"] += 1
                continue
            match = match_job(job, brief)
            if match.decision != "strong_match":
                reasons["detail_not_eligible"] += 1
                continue
            budget.stage = "form"
            budget.allowed = {hosted, hosted + "/apply"}
            proof = probe_application(job, client, remaining_requests=2-budget.counts["form"], retain_observed_form_url=True)
            form_at = datetime.now(UTC)
            if (proof.status in {"form_rate_limited", "form_request_held", "form_body_held"}
                    or proof.status.startswith("form_http_") or budget.held):
                budget.held = True
                return result()
            if proof.status != "visible_application_controls" or not proof.form_url or not proof.body_sha256:
                reasons["form_unproven"] += 1
                continue
            fields = {"id", "source", "source_job_id", "source_board_id", "title", "company", "employer_id",
                      "job_url", "canonical_url", "apply_url", "location_text", "country", "region",
                      "remote_status", "employment_type", "seniority", "content_fingerprint", "discovered_via"}
            try:
                projection = PrivateJobProjection(
                    **job.model_dump(mode="json", include=fields), eligible_countries=tuple(sorted(job.eligible_countries)),
                    posted_at=utc_text(job.posted_at), discovered_at=utc_text(job.discovered_at),
                    last_seen_at=utc_text(job.last_seen_at), lever_recurring_attendance=job.raw_metadata.get(LEVER_PUBLIC_ATTENDANCE_KEY) is True,
                )
                evidence = PrivateTargetedBoardEvidence(
                    job=projection, source="targeted_lever_board", source_record_id=origin_id,
                    region="us", client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
                    matcher_version=match.matcher_version, decision="strong_match",
                    match_evaluated_at=utc_text(match.evaluated_at), detail_observed_at=utc_text(detail_at),
                    form_observed_at=utc_text(form_at), form_url=proof.form_url, form_requests=proof.requests,
                    form_body_sha256=proof.body_sha256, requires_employer_recheck=True,
                )
                ciphertext = seal_private_targeted_board_evidence(recipient, evidence, run_id=run_id,
                                                                    attempt=attempt, head_sha=head_sha)
            except (ValueError, TypeError):
                budget.held = True
            return result()
    return result()
