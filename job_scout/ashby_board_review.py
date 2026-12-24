"""Opt-in exact Ashby Review evidence from the public employer board.

The public board describes most recent publication, not original vacancy age
or acceptance. Never ingest the board, infer closure from omission or promote
a row to verified inventory. One bounded read per approved board per run.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from job_scout.collectors.ashby import AshbyCollector, _AshbyJob, _hosted_posting_route
from job_scout.domain.models import MatchDecision, RemoteStatus, SourceTarget
from job_scout.matching.matcher import match_job
from job_scout.normalization.country_codes import country_name
from job_scout.review_evidence import (
    ReviewEvidence,
    _compact,
    _exact_ashby_identity,
    _stable_brief_fingerprint,
)

MAX_ASHBY_REVIEW_BOARDS = 3
_MAX_BYTES = 4 * 1024 * 1024
_MAX_ROWS = 1000


def _unique_json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("ambiguous provider JSON")
        value[key] = item
    return value


@dataclass(frozen=True)
class _BoardCapture:
    status: str
    observed_at: datetime
    jobs: tuple[dict[str, Any], ...] = ()
    api_version: str | None = None


@dataclass
class AshbyBoardReviewState:
    captures: dict[str, _BoardCapture] = field(default_factory=dict)
    reviewed_scopes: set[tuple[str, str, str]] = field(default_factory=set)
    throttled: bool = False

    def capture(self, board: str, client: httpx.Client, now: datetime, remaining_requests: int) -> tuple[_BoardCapture, int]:
        if board in self.captures:
            return self.captures[board], 0
        if self.throttled:
            return _BoardCapture("deferred_provider_throttled", now), 0
        if remaining_requests < 1 or len(self.captures) >= MAX_ASHBY_REVIEW_BOARDS:
            return _BoardCapture("deferred_request_budget", now), 0
        result = self._fetch(board, client, now)
        self.captures[board] = result
        self.throttled |= result.status == "rate_limited"
        return result, 1

    @staticmethod
    def _fetch(board: str, client: httpx.Client, now: datetime) -> _BoardCapture:
        endpoint = f"{AshbyCollector.base_url}/{quote(board, safe='')}?includeCompensation=false"
        try:
            request = httpx.Request("GET", endpoint, headers={"Accept": "application/json", "Accept-Encoding": "identity"})
            response = client.send(request, stream=True, follow_redirects=False, auth=None)
            try:
                if response.status_code == 429 or (response.status_code == 403 and "retry-after" in response.headers):
                    return _BoardCapture("rate_limited", now)
                if response.status_code != 200:
                    return _BoardCapture("provider_error", now)
                if (
                    response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                    or "content-range" in response.headers
                ):
                    return _BoardCapture("malformed_response", now)
                lengths = response.headers.get_list("content-length")
                if lengths and (
                    len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                    or len(lengths[0]) > 8 or not 0 < int(lengths[0]) <= _MAX_BYTES
                    or "transfer-encoding" in response.headers
                ):
                    return _BoardCapture("deferred_body_cap", now)
                body = bytearray()
                for block in response.iter_bytes():
                    if len(body) + len(block) > _MAX_BYTES:
                        return _BoardCapture("deferred_body_cap", now)
                    body.extend(block)
                if lengths and len(body) != int(lengths[0]):
                    return _BoardCapture("malformed_response", now)
                data = json.loads(body, object_pairs_hook=_unique_json_object)
                if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
                    return _BoardCapture("malformed_response", now)
                rows = data["jobs"]
                if len(rows) > _MAX_ROWS or not all(isinstance(row, dict) for row in rows):
                    return _BoardCapture("deferred_body_cap", now)
                version = data.get("apiVersion")
                return _BoardCapture("observed", now, tuple(rows), version if isinstance(version, str) else None)
            finally:
                response.close()
        except httpx.HTTPError:
            return _BoardCapture("network_error", now)
        except (ValueError, TypeError, RecursionError):
            return _BoardCapture("malformed_response", now)


def _mentions_posting(row: dict, posting: str) -> bool:
    # Include contradictory ID/link rows in the ambiguity test, not just the
    # first seemingly valid record. No ID/title guessing on unrelated rows.
    if isinstance(row.get("id"), str) and row["id"].lower() == posting:
        return True
    for field_name in ("jobUrl", "applyUrl"):
        link = row.get(field_name)
        if not isinstance(link, str):
            continue
        try:
            if posting in urlsplit(link).path.lower().strip("/").split("/"):
                return True
        except ValueError:
            pass
    return False


def observe_ashby_board_review(
    lead, brief, *, employer: str, now: datetime, client: httpx.Client,
    state: AshbyBoardReviewState, remaining_requests: int,
) -> tuple[str, ReviewEvidence | None, int]:
    """Return only exact, strictly matched uncertain evidence, never a Job."""
    from job_scout.workable_private_review import _region_scope

    identity = _exact_ashby_identity(lead)
    scope = _region_scope(brief)
    index = lead.source_posting_evidence
    check = index.get("latest_application_check")
    outcome = check.get("result") if isinstance(check, dict) else None
    if (
        identity is None or scope is None or scope[0] != lead.region or lead.rejection_reason
        or lead.source_platform != "ashby" or index.get("source_platform") != "ashby"
        or index.get("posting_status") != "listed" or outcome not in (None, "available", "unknown", "unchecked")
        or index.get("known_index_contradiction") is True or not employer.strip()
        or index.get("observed_work_arrangement") != "remote"
    ):
        return "identity_unproven", None, 0
    board, token = identity
    posting = str(token)
    capture, requests = state.capture(board, client, now, remaining_requests)
    if capture.status != "observed":
        return capture.status, None, requests
    rows = [row for row in capture.jobs if _mentions_posting(row, posting)]
    if len(rows) != 1:
        return ("ambiguous_identity" if rows else "posting_not_observed"), None, requests
    raw = rows[0]
    if raw.get("id") not in (None, posting):
        return "ambiguous_identity", None, requests
    try:
        item = _AshbyJob.model_validate(raw)
        if _hosted_posting_route(item.jobUrl, application=False) != (board, posting):
            return "ambiguous_identity", None, requests
        if item.applyUrl is not None and _hosted_posting_route(item.applyUrl, application=True) != (board, posting):
            return "ambiguous_identity", None, requests
        if item.isListed is False:
            return "rejected_unlisted", None, requests
        if item.isListed is not True:
            return "listing_unproven", None, requests
        job = AshbyCollector(client)._normalize(
            item, SourceTarget(board_id=board, company=employer), capture.api_version,
        )
        if job.source_job_id != posting:
            return "ambiguous_identity", None, requests
    except ValueError:
        return "malformed_response", None, requests
    advertised = job.posted_at
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    if advertised is None or not timedelta(0) <= now - advertised < max_age:
        return "rejected_freshness", None, requests
    # Require positive explicit employer work-mode evidence, not text inference.
    if (item.workplaceType != "Remote" and not (item.workplaceType is None and item.isRemote is True)
            or item.isRemote is False
            or job.remote_status is not RemoteStatus.REMOTE
            or match_job(job, brief).decision is not MatchDecision.STRONG_MATCH):
        return "rejected_brief", None, requests
    matched = tuple(sorted(code for code in scope[1] if country_name(code) in job.eligible_countries))
    if not matched:
        return "rejected_brief", None, requests
    expiry = min(capture.observed_at + timedelta(hours=6), advertised + max_age)
    if expiry <= now:
        return "rejected_freshness", None, requests
    evidence = ReviewEvidence(
        board=board, provider_posting_id=token,
        canonical_url=f"https://jobs.ashbyhq.com/{board}/{posting}",
        title=_compact(job.title, 160), employer=_compact(employer, 160),
        client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
        region=lead.region, countries_matching_scope=matched, observed_at=now,
        advertised_at=advertised, expires_at=expiry,
        advertised_source="ashby_public_board_latest_publication",
    )
    return "employer_review", evidence, requests
