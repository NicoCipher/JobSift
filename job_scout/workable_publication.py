"""Bounded proof handoff for an already collected, explicitly authorized Workable row."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx

from job_scout.application_proof import probe_application
from job_scout.collectors.workable import WorkableCollectedObservation
from job_scout.domain.models import Job, MatchDecision, UnknownEligibilityPolicy
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import (
    WorkablePublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
from job_scout.workable_identity import exact_workable_coordinates
from job_scout.workable_publication_observation import prepare_workable_publication

_MAX_BYTES = 2 * 1024 * 1024


def _vacancy_response(client, url):
    """One bounded employer GET; never follow redirects or use alternate hosts."""
    request = httpx.Request("GET", url, headers={"Accept": "text/html", "Accept-Encoding": "identity"})
    try:
        response = client.send(request, stream=True, follow_redirects=False, auth=None)
        try:
            if (
                response.status_code != 200 or response.history or str(response.url) != url
                or response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/html"
                or response.headers.get("content-encoding", "identity").lower() != "identity"
                or "content-range" in response.headers
            ):
                return None
            lengths = response.headers.get_list("content-length")
            if lengths and (len(lengths) != 1 or not lengths[0].isascii()
                            or not lengths[0].isdecimal() or len(lengths[0]) > 8
                            or not 0 < int(lengths[0]) <= _MAX_BYTES
                            or "transfer-encoding" in response.headers):
                return None
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > _MAX_BYTES:
                    return None
                body.extend(chunk)
            if not body or lengths and len(body) != int(lengths[0]):
                return None
            return httpx.Response(200, headers={"content-type": "text/html"},
                                  content=bytes(body), request=request)
        finally:
            response.close()
    except (OSError, httpx.HTTPError):
        return None


def workable_history_hold(c, job, *, batch_id=None):
    """Conservative exact already-known posting history; no guessed parent aliases."""
    # A cutoff-day native observation may have been pruned before its precise
    # publication is refined. A durable prior delivery remains terminal even
    # without a full payload or exports row available for this exact identity.
    if c.execute(
        "SELECT 1 FROM job_identity_ledger WHERE source='workable' AND source_board_id=? "
        "AND source_job_id=? AND was_delivered=1 LIMIT 1",
        (job.source_board_id, job.source_job_id),
    ).fetchone():
        return True
    row = c.execute(
        "SELECT id,lifecycle,payload_json FROM jobs WHERE source='workable' AND source_board_id=? AND source_job_id=?",
        (job.source_board_id, job.source_job_id),
    ).fetchone()
    if row:
        if row["lifecycle"] in {"closed", "possibly_closed"}:
            return True
        try:
            old = Job.model_validate_json(row["payload_json"])
        except ValueError:
            return True
        if old.posted_at is None or job.posted_at is None or old.posted_at.utcoffset() is None:
            return True
        # A native row records a corroborated conservative UTC day; allow
        # refining that same date to the precise exact employer time.
        if (
            old.posted_at.astimezone(UTC).date() != job.posted_at.astimezone(UTC).date()
            or old.raw_metadata.get("date_precision") == "instant" and old.posted_at != job.posted_at
            or old.raw_metadata.get("date_evidence") != "corroborated_created_and_publication_day"
            or (old.title, old.description_text, old.location_text, old.employment_type,
                old.remote_status, old.eligible_countries)
            != (job.title, job.description_text, job.location_text, job.employment_type,
                job.remote_status, job.eligible_countries)
        ):
            return True
        # Existing durable exact/group history; do not fetch a form again for
        # an already delivered or journaled uncertain identical vacancy.
        if c.execute("SELECT 1 FROM exports WHERE job_id=? LIMIT 1", (row["id"],)).fetchone():
            return True
        if c.execute(
            "SELECT 1 FROM daily_batch_items i JOIN daily_batches b ON b.batch_id=i.batch_id "
            "WHERE i.representative_job_id=? AND (b.status='delivered' OR b.export_after_sha256 IS NOT NULL)"
            + (" AND b.batch_id<>?" if batch_id is not None else "") + " LIMIT 1",
            (row["id"],) + ((batch_id,) if batch_id is not None else ()),
        ).fetchone():
            return True
    return False


def verify_workable_publication(
    observation: WorkableCollectedObservation, *, posting_url, brief, now, client, repository,
    authorized_boards: frozenset[str], remaining_requests: int,
):
    """Use captured board/detail evidence; at most 1 vacancy GET + shared form budget."""
    coordinates = exact_workable_coordinates(posting_url)
    if (
        not isinstance(observation, WorkableCollectedObservation) or coordinates is None
        or coordinates[0] not in WORKABLE_ALLOWED_BOARDS or coordinates[0] not in authorized_boards
        or observation.target.board_id != coordinates[0]
        or observation.widget_row.get("shortcode") != coordinates[1]
        or now.utcoffset() is None or remaining_requests < 2
        or any(at.utcoffset() is None or not timedelta(0) <= now-at <= timedelta(hours=6)
               for at in (observation.widget_observed_at, observation.detail_observed_at))
    ):
        return "unavailable", 0, None, None
    url = f"https://apply.workable.com/{coordinates[0]}/j/{coordinates[1]}"
    # Do not spend a page request for a contradictory/stale/missing publication
    # already visible in trusted detail. The pure reader repeats all checks
    # against the actual page before producing a candidate.
    from job_scout.collectors.workable import _original_day
    from job_scout.workable_private_review import _aware_utc

    try:
        stamp = _aware_utc(observation.detail_response.json().get("published"))
    except (ValueError, AttributeError):
        return "publication_unproven", 0, None, None
    if stamp is None or stamp.date() != _original_day(observation.widget_row) or not (
        timedelta(0) <= now-stamp <= timedelta(hours=min(brief.posting_freshness.max_age_hours or 72, 72))
    ):
        return "publication_unproven", 0, None, None
    page = _vacancy_response(client, url)
    if page is None:
        return "exact_form_route_unproven", 1, None, None
    candidate = prepare_workable_publication(
        target=observation.target, posting_url=posting_url,
        widget_response_url=observation.widget_response_url, widget_row=observation.widget_row,
        detail_response=observation.detail_response, vacancy_response=page, brief=brief, now=now,
        widget_observed_at=observation.widget_observed_at,
        detail_observed_at=observation.detail_observed_at, vacancy_observed_at=now,
    )
    job = candidate.candidate
    if job is None:
        return candidate.status, 1, None, None
    with repository.connect() as c:
        if workable_history_hold(c, job):
            return "known_edit_or_contradiction", 1, None, None
    form = probe_application(job, client, remaining_requests=remaining_requests-1)
    if form.status != "visible_application_controls" or not form.form_url or not form.body_sha256:
        return form.status, 1+form.requests, None, None
    widget_sha = hashlib.sha256(json.dumps(observation.widget_row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    detail_sha = hashlib.sha256(observation.detail_response.content).hexdigest()
    vacancy_sha = hashlib.sha256(page.content).hexdigest()
    job = job.model_copy(update={"raw_metadata": {
        **job.raw_metadata, "review_only": False, "publication_observation_only": False,
        "accepting_application_verified": True, "employer_publication_required": True,
        "widget_sha256": widget_sha, "detail_sha256": detail_sha, "vacancy_sha256": vacancy_sha,
        "form_sha256": form.body_sha256,
    }})
    proof = WorkablePublicationProof(
        job_id=job.id, board=job.source_board_id, provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url), content_fingerprint=job.content_fingerprint,
        published_at=job.posted_at, verified_at=now, application_url=str(job.apply_url),
        observed_form_url=form.form_url, form_sha256=form.body_sha256,
        widget_sha256=widget_sha, detail_sha256=detail_sha, vacancy_sha256=vacancy_sha,
    )
    if not proof.matches(job):
        return "identity_unproven", 1+form.requests, None, None
    return "employer_publication_verified", 1+form.requests, job, proof


def stage_workable_publication(repository, job, brief, proof, *, now: datetime) -> bool:
    """Only bound positive evidence and a strong match can write shared inventory."""
    match = match_job(job, brief)
    if match.decision is not MatchDecision.STRONG_MATCH or delivery_posting_freshness_disposition(
        job=job, proof=proof, require_original_proof=True, max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
    ) is not None:
        return False
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if workable_history_hold(c, job):
            return False
        repository._upsert_jobs_in_connection(c, (job,), now.isoformat())
        c.execute("INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  repository._match_row(match))
    return True
