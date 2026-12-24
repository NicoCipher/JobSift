"""Default-off Teamtailor exact per-advert publication proof, existing shared delivery."""

from datetime import datetime, timedelta

from job_scout.application_proof import probe_application
from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import (
    TeamtailorPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.teamtailor_identity import exact_teamtailor_coordinates
from job_scout.teamtailor_private_review import observe_exact_teamtailor_review
from job_scout.workable_private_review import _region_scope


def exact_ad_history_hold(c, job, *, batch_id=None):
    """Refuse known exact posting conflicts and same-board exact-content copies.

    Public ads do not expose parent requisition identity. Never claim an
    unobserved parent is new, or infer title-based aliases. Existing selected
    proof receipts preserve known copies after compacted observations.
    """
    if job.source not in {"teamtailor", "pinpoint", "personio", "breezy"}:
        return True
    identity = job.raw_metadata.get("content_identity")
    if not isinstance(identity, str):
        return True
    pg = getattr(c, "is_postgres", False)

    def field(name):
        return (f"payload_json::jsonb->'raw_metadata'->>'{name}'" if pg else
                f"json_extract(payload_json,'$.raw_metadata.{name}')")

    rows = c.execute(
        "SELECT source_job_id,lifecycle,content_fingerprint,"
        + ",".join(f"{field(name)} AS {name}" for name in ("content_identity", "published_at"))
        + " FROM jobs WHERE source=? AND source_board_id=? AND "
        f"(source_job_id=? OR content_fingerprint=? OR {field('content_identity')}=?)",
        (job.source, job.source_board_id, job.source_job_id, job.content_fingerprint, identity),
    ).fetchall()
    for row in rows:
        if (row["source_job_id"], row["content_identity"], row["content_fingerprint"]) != (
            job.source_job_id, identity, job.content_fingerprint,
        ) or row["lifecycle"] in {"closed", "possibly_closed"}:
            return True
        try:
            previous = datetime.fromisoformat(row["published_at"])
        except (TypeError, ValueError):
            return True
        if previous.utcoffset() is None or previous != job.posted_at:
            return True
    if c.execute(
        "SELECT 1 FROM job_identity_ledger WHERE source=? AND source_board_id=? "
        "AND source_job_id=? AND was_delivered=1",
        (job.source, job.source_board_id, job.source_job_id),
    ).fetchone():
        return True

    if pg:
        relation = (
            "daily_batches b CROSS JOIN LATERAL "
            "jsonb_array_elements(COALESCE(b.request_json::jsonb->'employer_publication_proofs',"
            "'[]'::jsonb)) AS proof(value)"
        )
        field_expr = lambda k: f"proof.value->>'{k}'"
    else:
        relation = "daily_batches b JOIN json_each(b.request_json,'$.employer_publication_proofs') proof"
        field_expr = lambda k: f"json_extract(proof.value,'$.{k}')"
    fields = ("provider_posting_id", "content_identity", "content_fingerprint", "published_at")
    query = (
        "SELECT b.batch_id,b.status,b.export_after_sha256,"
        + ",".join(f"{field_expr(name)} AS {name}" for name in fields)
        + f" FROM {relation} WHERE b.selected_count>0 AND {field_expr('source')}=? "
        + f"AND {field_expr('board')}=? AND EXISTS (SELECT 1 FROM daily_batch_items i "
        + f"WHERE i.batch_id=b.batch_id AND i.representative_job_id={field_expr('job_id')}) "
        + f"AND ({field_expr('provider_posting_id')}=? OR {field_expr('content_identity')}=?)"
    )
    for row in c.execute(query, (job.source, job.source_board_id, job.source_job_id, identity)):
        if row["batch_id"] == batch_id:
            continue
        if (row["provider_posting_id"], row["content_identity"], row["content_fingerprint"]) != (
            job.source_job_id, identity, job.content_fingerprint,
        ) or row["status"] == "delivered" or row["export_after_sha256"] is not None:
            return True
        try:
            previous = datetime.fromisoformat(row["published_at"])
        except (TypeError, ValueError):
            return True
        if previous.utcoffset() is None or previous != job.posted_at:
            return True
    return False


def teamtailor_history_hold(c, job, *, batch_id=None):
    return job.source != "teamtailor" or exact_ad_history_hold(c, job, batch_id=batch_id)


def verify_teamtailor_publication(
    lead, brief, *, now, client, repository, authorized_boards, remaining_requests,
    capture_review=None,
):
    """One exact page + shared bounded same-vacancy form probe; no persistent side effects."""
    url = lead.private_review_url
    coordinates = exact_teamtailor_coordinates(url)
    from job_scout.teamtailor_board_publication import TeamtailorBoardLead

    scope = _region_scope(brief)
    if type(lead) is TeamtailorBoardLead:
        # A public feed provides an exact coordinate and a remote/date hint,
        # never a verified timestamp, regional proof, or accepting form.
        if (coordinates is None or coordinates != (lead.board, lead.provider_posting_id)
                or coordinates[0] not in authorized_boards or remaining_requests < 1
                or scope is None or scope[0] != lead.region
                or lead.source_platform != "teamtailor" or lead.advertised_at.utcoffset() is None
                or not now - timedelta(hours=72) <= lead.advertised_at <= now):
            return "identity_unproven", 0, None, None
    else:
        index = lead.source_posting_evidence
        check = index.get("latest_application_check")
        outcome = check.get("result") if isinstance(check, dict) else None
        if (
            coordinates is None or coordinates[0] not in authorized_boards or remaining_requests < 1
            or scope is None or scope[0] != lead.region or lead.source_platform != "teamtailor"
            or lead.rejection_reason != "unsupported_source" or lead.ats_candidate is not None
            or index.get("source_platform") != "teamtailor" or index.get("source_posting_id") != coordinates[1]
            or coordinates[1] != lead.provider_posting_id
            or index.get("posting_status") != "listed" or index.get("known_index_contradiction") is True
            or outcome not in (None, "available", "unknown", "unchecked")
            or index.get("observed_work_arrangement") != "remote"
        ):
            return "identity_unproven", 0, None, None
    captures = []
    status, review, requests = observe_exact_teamtailor_review(
        posting_url=url, brief=brief, now=now, client=client,
        capture_publication=captures.append, publication_boards=authorized_boards,
    )
    if status != "review":
        return status, requests, None, None
    if capture_review is not None and review is not None:
        capture_review(review)
    if len(captures) != 1:
        return "exact_form_route_unproven", requests, None, None
    observation = captures[0]
    job = observation.job
    if match_job(job, brief).decision is not MatchDecision.STRONG_MATCH:
        return "rejected_brief", requests, None, None
    with repository.connect() as c:
        if teamtailor_history_hold(c, job):
            return "known_edit_or_contradiction", requests, None, None
    form = probe_application(job, client, remaining_requests=remaining_requests-requests)
    requests += form.requests
    if form.status != "visible_application_controls" or not form.form_url or not form.body_sha256:
        return form.status, requests, None, None
    job = job.model_copy(update={"raw_metadata": {
        **job.raw_metadata, "review_only": False, "form_sha256": form.body_sha256,
    }})
    proof = TeamtailorPublicationProof(
        job_id=job.id, board=job.source_board_id, provider_posting_id=job.source_job_id,
        canonical_url=str(job.canonical_url), content_fingerprint=job.content_fingerprint,
        content_identity=job.raw_metadata["content_identity"],
        published_at=observation.published_at, modified_at=observation.modified_at,
        verified_at=now, application_url=str(job.apply_url), observed_form_url=form.form_url,
        page_sha256=observation.page_sha256, form_sha256=form.body_sha256,
    )
    if not proof.matches(job):
        return "identity_unproven", requests, None, None
    return "employer_publication_verified", requests, job, proof


def stage_teamtailor_publication(repository, job, brief, proof, *, now):
    match = match_job(job, brief)
    if match.decision is not MatchDecision.STRONG_MATCH or delivery_posting_freshness_disposition(
        job=job, proof=proof, require_original_proof=True, max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
    ) is not None:
        return False
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if teamtailor_history_hold(c, job):
            return False
        repository._upsert_jobs_in_connection(c, (job,), now.isoformat())
        c.execute("INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  repository._match_row(match))
    return True
