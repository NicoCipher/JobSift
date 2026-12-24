"""Default-off Pinpoint exact per-advert publication proof, existing shared delivery."""


from job_scout.application_proof import probe_application
from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.matching.matcher import match_job
from job_scout.pinpoint_identity import exact_pinpoint_coordinates
from job_scout.pinpoint_private_review import observe_exact_pinpoint_review
from job_scout.posting_freshness import (
    PinpointPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.teamtailor_publication import exact_ad_history_hold
from job_scout.workable_private_review import _region_scope


def verify_pinpoint_publication(
    lead, brief, *, now, client, repository, authorized_boards, remaining_requests,
    capture_review=None,
):
    """One exact page + shared bounded same-vacancy form probe; no persistent side effects."""
    url = lead.private_review_url
    coordinates = exact_pinpoint_coordinates(url)
    from job_scout.optional_board_publication import PinpointBoardLead

    scope = _region_scope(brief)
    board_lead = type(lead) is PinpointBoardLead
    if board_lead:
        if (coordinates is None or coordinates != (lead.board, lead.provider_posting_id)
                or coordinates[0] not in authorized_boards or remaining_requests < 1
                or scope is None or scope[0] != lead.region or lead.source_platform != "pinpoint"):
            return "identity_unproven", 0, None, None
    else:
        index = lead.source_posting_evidence
        check = index.get("latest_application_check")
        outcome = check.get("result") if isinstance(check, dict) else None
        if (
            coordinates is None or coordinates[0] not in authorized_boards or remaining_requests < 1
            or scope is None or scope[0] != lead.region or lead.source_platform != "pinpoint"
            or lead.rejection_reason != "unsupported_source" or lead.ats_candidate is not None
            or index.get("source_platform") != "pinpoint" or index.get("source_posting_id") != coordinates[1]
            or coordinates[1] != lead.provider_posting_id
            or index.get("posting_status") != "listed" or index.get("known_index_contradiction") is True
            or outcome not in (None, "available", "unknown", "unchecked")
            or index.get("observed_work_arrangement") != "remote"
        ):
            return "identity_unproven", 0, None, None
    captures = []
    status, review, requests = observe_exact_pinpoint_review(
        posting_url=url, brief=brief, now=now, client=client,
        capture_publication=captures.append, publication_boards=authorized_boards,
    )
    if status != "review":
        return status, requests, None, None
    if capture_review is not None and review is not None:
        capture_review(review)
    if len(captures) != 1:
        return "exact_form_route_unproven", requests, None, None
    job = captures[0]
    if board_lead and job.title.strip().casefold() != lead.title.strip().casefold():
        return "identity_unproven", requests, None, None
    if match_job(job, brief).decision is not MatchDecision.STRONG_MATCH:
        return "rejected_brief", requests, None, None
    with repository.connect() as c:
        if exact_ad_history_hold(c, job):
            return "known_edit_or_contradiction", requests, None, None
    form = probe_application(job, client, remaining_requests=remaining_requests-requests)
    requests += form.requests
    if form.status != "visible_application_controls" or not form.form_url or not form.body_sha256:
        return form.status, requests, None, None
    job = job.model_copy(update={"raw_metadata": {
        **job.raw_metadata, "review_only": False, "form_sha256": form.body_sha256,
    }})
    proof = PinpointPublicationProof(
        job_id=job.id, board=job.source_board_id, provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url), content_fingerprint=job.content_fingerprint,
        content_identity=job.raw_metadata["content_identity"],
        published_at=job.posted_at, modified_at=job.raw_metadata["modified_at"],
        valid_through=job.raw_metadata["valid_through"], verified_at=now, application_url=str(job.apply_url), observed_form_url=form.form_url,
        page_sha256=job.raw_metadata["page_sha256"], form_sha256=form.body_sha256,
    )
    if not proof.matches(job):
        return "identity_unproven", requests, None, None
    return "employer_publication_verified", requests, job, proof


def stage_pinpoint_publication(repository, job, brief, proof, *, now):
    match = match_job(job, brief)
    if match.decision is not MatchDecision.STRONG_MATCH or delivery_posting_freshness_disposition(
        job=job, proof=proof, require_original_proof=True, max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
    ) is not None:
        return False
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if exact_ad_history_hold(c, job):
            return False
        repository._upsert_jobs_in_connection(c, (job,), now.isoformat())
        c.execute("INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  repository._match_row(match))
    return True
