"""Opt-in exact Ashby Review evidence from the public employer board.

The public board describes most recent publication, not original vacancy age
or acceptance. Never ingest the board, infer closure from omission or promote
a row to verified inventory. One bounded read per approved board per run.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx

from job_scout.application_proof import ApplicationProof, probe_application
from job_scout.collectors.ashby import AshbyCollector, _AshbyJob, _hosted_posting_route
from job_scout.domain.models import (
    Job,
    JobMatch,
    MatchDecision,
    RemoteStatus,
    SourceTarget,
    UnknownEligibilityPolicy,
)
from job_scout.matching.matcher import match_job
from job_scout.normalization.country_codes import country_name
from job_scout.posting_freshness import (
    AshbyPublicationProof,
    delivery_posting_freshness_disposition,
)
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
    form_observations: dict[tuple[str, str, str], tuple[ApplicationProof, datetime]] = field(default_factory=dict)
    staged_observations: set[tuple[str, str]] = field(default_factory=set)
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


def _posting_mentions(row: dict) -> set[str]:
    # Include contradictory ID/link rows in the ambiguity test, not just the
    # first seemingly valid record. No ID/title guessing on unrelated rows.
    mentions = set()

    def include(value):
        if not isinstance(value, str):
            return
        try:
            mentions.add(str(UUID(value.strip())))
        except ValueError:
            pass

    include(row.get("id"))
    for field_name in ("jobUrl", "applyUrl"):
        link = row.get(field_name)
        if not isinstance(link, str):
            continue
        try:
            for part in urlsplit(link).path.split("/"):
                if len(part) >= 32:
                    include(part)
        except ValueError:
            pass
    return mentions


def _observe_ashby_posting(
    lead, brief, *, employer: str, now: datetime, client: httpx.Client,
    state: AshbyBoardReviewState, remaining_requests: int, allow_boundary: bool = False,
) -> tuple[str, ReviewEvidence | None, int, Job | None]:
    """Inspect only the requested official posting; no inventory mutation."""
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
        return "identity_unproven", None, 0, None
    board, token = identity
    posting = str(token)
    capture, requests = state.capture(board, client, now, remaining_requests)
    if capture.status != "observed":
        return capture.status, None, requests, None
    rows = [row for row in capture.jobs if posting in _posting_mentions(row)]
    if len(rows) != 1:
        return ("ambiguous_identity" if rows else "posting_not_observed"), None, requests, None
    status, job, matched, expiry = _captured_job(
        rows[0], board, posting, capture, employer, brief, scope, now, client, allow_boundary,
    )
    if job is None or expiry is None:
        return status, None, requests, job
    evidence = ReviewEvidence(
        board=board, provider_posting_id=token,
        canonical_url=f"https://jobs.ashbyhq.com/{board}/{posting}",
        title=_compact(job.title, 160), employer=_compact(employer, 160),
        client_id=brief.client_id, brief_sha256=_stable_brief_fingerprint(brief),
        region=lead.region, countries_matching_scope=matched, observed_at=now,
        advertised_at=job.posted_at, expires_at=expiry,
        advertised_source="ashby_public_board_latest_publication",
    )
    return "employer_review", evidence, requests, job


def _captured_job(raw, board, posting, capture, employer, brief, scope, now, client, allow_boundary):
    """Apply one employer publication, identity and brief policy to either discovery route."""
    if raw.get("id") not in (None, posting):
        return "ambiguous_identity", None, (), None
    try:
        item = _AshbyJob.model_validate(raw)
        if _hosted_posting_route(item.jobUrl, application=False) != (board, posting):
            return "ambiguous_identity", None, (), None
        if item.applyUrl is not None and _hosted_posting_route(item.applyUrl, application=True) != (board, posting):
            return "ambiguous_identity", None, (), None
        if item.isListed is False:
            return "rejected_unlisted", None, (), None
        if item.isListed is not True:
            return "listing_unproven", None, (), None
        job = AshbyCollector(client)._normalize(
            item, SourceTarget(board_id=board, company=employer), capture.api_version,
        )
        if job.source_job_id != posting:
            return "ambiguous_identity", None, (), None
    except ValueError:
        return "malformed_response", None, (), None
    advertised = job.posted_at
    max_age = timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    if advertised is None or not timedelta(0) <= now - advertised <= max_age or (
        not allow_boundary and now - advertised == max_age
    ):
        return "rejected_freshness", None, (), None
    # Require positive explicit employer work-mode evidence, not text inference.
    if (item.workplaceType != "Remote" and not (item.workplaceType is None and item.isRemote is True)
            or item.isRemote is False
            or job.remote_status is not RemoteStatus.REMOTE
            or match_job(job, brief).decision is not MatchDecision.STRONG_MATCH):
        return "rejected_brief", None, (), None
    matched = tuple(sorted(code for code in scope[1] if country_name(code) in job.eligible_countries))
    if not matched:
        return "rejected_brief", None, (), None
    expiry = min(capture.observed_at + timedelta(hours=6), advertised + max_age)
    if expiry <= now:
        if allow_boundary and now - advertised == max_age and capture.observed_at + timedelta(hours=6) > now:
            return "employer_review", job, matched, None
        return "rejected_freshness", None, (), None
    return "employer_review", job, matched, expiry


@dataclass(frozen=True, repr=False)
class _BoardCandidate:
    # Do not manufacture an index lead or index-attributed Review evidence.
    capture: _BoardCapture
    job: Job
    checked_at: datetime
    deadline: datetime


def select_board_candidate(*, state, board, employer, brief, now, client, repository, destination):
    """Choose at most one posting from this run's authorized board read. No HTTP or writes."""
    from job_scout.workable_private_review import _region_scope

    capture = state.captures.get(board)
    scope = _region_scope(brief)
    if (
        capture is None or state.throttled or capture.status != "observed"
        or not capture.observed_at <= now < capture.observed_at + timedelta(hours=6)
        or scope is None or scope[0] != "us" or brief.target_market.countries != {"United States"}
        or brief.target_market.unknown_policy is UnknownEligibilityPolicy.ALLOW
        or brief.work_mode.unknown_policy is UnknownEligibilityPolicy.ALLOW
        or brief.posting_freshness.unknown_policy is not UnknownEligibilityPolicy.REJECT
        or brief.posting_freshness.max_age_hours != 72
        or not employer.strip() or not destination
    ):
        return None
    # A contradictory sibling anywhere in the response invalidates the identity.
    mentions = Counter(token for row in capture.jobs for token in _posting_mentions(row))
    checked = 0
    # Vary the starting point without persisting a cursor, so a stable
    # leading pair of previously delivered jobs cannot starve later rows.
    start = int(capture.observed_at.timestamp()) // 3600 % max(1, len(capture.jobs))
    for row in capture.jobs[start:] + capture.jobs[:start]:
        url = row.get("jobUrl")
        if not isinstance(url, str) or len(url) > 220:
            continue
        posting = url.rsplit("/", 1)[-1]
        try:
            if (str(UUID(posting)) != posting or mentions[posting] != 1
                    or url != f"https://jobs.ashbyhq.com/{board}/{posting}"
                    or row.get("applyUrl") != url + "/application"):
                continue
        except ValueError:
            continue
        _, job, _, _ = _captured_job(
            row, board, posting, capture, employer, brief, scope, now, client, True,
        )
        if (job is None or not (job.description_text or "").strip() or str(job.canonical_url) != url
                or str(job.apply_url) != row["applyUrl"] or job.posted_at > capture.observed_at
                or (board, posting, job.content_fingerprint) in state.form_observations
                or (job.id, job.content_fingerprint) in state.staged_observations):
            continue
        with repository.connect() as connection:
            held = _known_edit_or_contradiction_locked(connection, job, capture.observed_at) or (
                repository._is_historically_surfaced(connection, job, brief.client_id, destination)
            )
        if not held:
            return job, _BoardCandidate(
                capture, job.model_copy(deep=True), now, job.posted_at + timedelta(hours=72),
            )
        checked += 1
        if checked == 2:
            break
    return None


def verify_board_candidate(job, evidence, *, state, now, client, repository, remaining_requests):
    """Probe only the supplied application URL of the selected capture, without rereading the board."""
    if (type(evidence) is not _BoardCandidate or job != evidence.job
            or state.captures.get(job.source_board_id) is not evidence.capture
            or not evidence.checked_at <= now <= evidence.deadline
            or now >= evidence.capture.observed_at + timedelta(hours=6)
            or state.throttled or (job.source_board_id, job.source_job_id, job.content_fingerprint)
            in state.form_observations):
        return "identity_unproven", None, 0, None, None
    return _verify_captured_application(
        job, None, state=state, now=now, client=client, repository=repository,
        remaining_requests=remaining_requests, requests=0,
    )


def observe_ashby_board_review(
    lead, brief, *, employer: str, now: datetime, client: httpx.Client,
    state: AshbyBoardReviewState, remaining_requests: int,
) -> tuple[str, ReviewEvidence | None, int]:
    """Existing uncertain Review path. Never expose or persist a Job."""
    status, evidence, requests, _ = _observe_ashby_posting(
        lead, brief, employer=employer, now=now, client=client, state=state,
        remaining_requests=remaining_requests,
    )
    return status, evidence, requests


def _known_edit_or_contradiction_locked(connection, job: Job, now: datetime, *, staged: bool = False) -> bool:
    # Read only exact identity, fingerprint and retained timestamp. The same
    # predicate runs before the form GET and under the shared writer lock.
    publication_scalar = ("j.payload_json::jsonb->>'posted_at'" if getattr(connection, "is_postgres", False)
                          else "json_extract(j.payload_json,'$.posted_at')")
    previous = connection.execute(
        "SELECT j.id, j.content_fingerprint, j.lifecycle, j.last_seen_at, j.last_verified_at, "
        f"COALESCE(e.posted_at, {publication_scalar}) AS posted_at "
        "FROM jobs j LEFT JOIN job_retention_evidence e ON e.job_id=j.id "
        "WHERE j.source=? AND j.source_board_id=? AND j.source_job_id=?",
        (job.source, job.source_board_id, job.source_job_id),
    ).fetchone()
    if previous is None:
        # A staged observation must still exist; never recreate a concurrently
        # removed row. A surviving delivered ledger is also a permanent hold.
        return staged or connection.execute(
            "SELECT 1 FROM job_identity_ledger WHERE source=? AND source_board_id=? "
            "AND source_job_id=? AND was_delivered=1",
            (job.source, job.source_board_id, job.source_job_id),
        ).fetchone() is not None
    try:
        prior_at = datetime.fromisoformat(previous["posted_at"])
        observed_at = max(datetime.fromisoformat(previous["last_seen_at"]),
                          datetime.fromisoformat(previous["last_verified_at"]))
        if (
            previous["id"] != job.id or prior_at.utcoffset() is None or observed_at.utcoffset() is None
            or job.posted_at is None or prior_at > job.posted_at
        ):
            return True
        unchanged = prior_at == job.posted_at and previous["content_fingerprint"] == job.content_fingerprint
        if staged and not unchanged:
            return True
        if observed_at > now and not (staged and unchanged):
            return True
        if previous["lifecycle"] in {"closed", "possibly_closed"}:
            # Only a positive later employer publication event can outrank
            # an earlier closure. A later scrape of an old dated vacancy
            # cannot reopen it, even if the page still shows form controls.
            if staged or not prior_at < job.posted_at or not observed_at < job.posted_at <= now:
                return True
            # Do not reactivate known delivered exact/equivalent identities.
            previously_delivered = connection.execute(
                "SELECT 1 FROM group_deliveries gd WHERE gd.job_id=? OR gd.group_id IN "
                "(SELECT group_id FROM posting_delivery_groups WHERE job_id=?) LIMIT 1",
                (job.id, job.id),
            ).fetchone()
            prior_export = connection.execute(
                "SELECT 1 FROM exports WHERE job_id=? LIMIT 1", (job.id,),
            ).fetchone()
            prior_ledger = connection.execute(
                "SELECT 1 FROM job_identity_ledger WHERE source=? AND source_board_id=? "
                "AND source_job_id=? AND was_delivered=1",
                (job.source, job.source_board_id, job.source_job_id),
            ).fetchone()
            return any(value is not None for value in (previously_delivered, prior_export, prior_ledger))
        return prior_at == job.posted_at and not unchanged
    except (TypeError, ValueError):
        return True


def _known_edit_or_contradiction(repository, job: Job, now: datetime, *, staged: bool = False) -> bool:
    with repository.connect() as connection:
        return _known_edit_or_contradiction_locked(connection, job, now, staged=staged)


def stage_verified_ashby_publication(
    repository, job: Job, match: JobMatch, proof: AshbyPublicationProof,
    state: AshbyBoardReviewState, now: datetime,
) -> bool:
    """Atomically recheck exact catalog state before staging a verified observation.

    No HTTP request occurs under the writer lock. The later shared batch
    admission and append gates still check history, lifecycle and evidence.
    """
    if (
        match.job_id != job.id or match.decision is not MatchDecision.STRONG_MATCH
        or delivery_posting_freshness_disposition(
            job=job, proof=proof, require_original_proof=True,
            max_age_hours=72, unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
        ) is not None
    ):
        return False
    key = (job.id, job.content_fingerprint)
    staged = key in state.staged_observations
    with repository.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _known_edit_or_contradiction_locked(connection, job, job.last_seen_at, staged=staged):
            return False
        # This identity entered the stricter employer-form lane. Persist the
        # requirement before it can be selected by an ordinary caller without
        # the typed proof. Native unmarked Ashby jobs retain their old policy.
        job.raw_metadata = {**job.raw_metadata, "employer_publication_required": True}
        if not staged:
            repository._upsert_jobs_in_connection(connection, (job,), proof.verified_at.isoformat())
        connection.execute(
            "INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            repository._match_row(match),
        )
    state.staged_observations.add(key)
    return True


def verify_ashby_publication(
    lead, brief, *, employer: str, now: datetime, client: httpx.Client, repository,
    state: AshbyBoardReviewState, remaining_requests: int,
) -> tuple[str, ReviewEvidence | None, int, Job | None, AshbyPublicationProof | None]:
    """Only for explicitly authorized, opt-in callers. Uses existing proof and Review gates."""
    status, evidence, requests, job = _observe_ashby_posting(
        lead, brief, employer=employer, now=now, client=client, state=state,
        remaining_requests=remaining_requests, allow_boundary=True,
    )
    if status != "employer_review" or job is None:
        return status, evidence, requests, None, None
    return _verify_captured_application(
        job, evidence, state=state, now=now, client=client, repository=repository,
        remaining_requests=remaining_requests, requests=requests,
    )


def _verify_captured_application(job, evidence, *, state, now, client, repository, remaining_requests, requests):
    observed_at = state.captures[job.source_board_id].observed_at
    if _known_edit_or_contradiction(
        repository, job, observed_at, staged=(job.id, job.content_fingerprint) in state.staged_observations,
    ):
        return "known_edit_or_contradiction", None, requests, None, None
    if job.apply_url is None:
        return "exact_form_route_unproven", evidence, requests, None, None
    key = (job.source_board_id, job.source_job_id, job.content_fingerprint)
    cached = state.form_observations.get(key)
    form_at = now
    if cached is None:
        if state.throttled:
            return "rate_limited", evidence, requests, None, None
        form = probe_application(job, client, remaining_requests=remaining_requests - requests)
        requests += form.requests
        if form.requests:
            state.form_observations[key] = (form, form_at)
        if form.status == "form_rate_limited":
            state.throttled = True
    else:
        form, form_at = cached
    if now >= form_at + timedelta(hours=6):
        return "form_controls_unproven", evidence, requests, None, None
    if form.status != "visible_application_controls" or not form.form_url or not form.body_sha256:
        status = {
            "form_rate_limited": "rate_limited",
            "form_request_held": "network_error",
        }.get(form.status, form.status)
        # An explicit closed form is not promising uncertain evidence.
        return status, None if status == "form_closed_signal" else evidence, requests, None, None
    job = job.model_copy(update={"discovered_at": observed_at, "last_seen_at": observed_at})
    proof = AshbyPublicationProof(
        job_id=job.id, board=job.source_board_id, provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url), content_fingerprint=job.content_fingerprint,
        published_at=job.posted_at, verified_at=form_at, application_url=str(job.apply_url),
        observed_form_url=form.form_url, form_sha256=form.body_sha256,
    )
    if not proof.matches(job):
        return "exact_form_route_unproven", evidence, requests, None, None
    return "employer_publication_verified", None, requests, job, proof
