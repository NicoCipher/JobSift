"""Explicit default-off Gem employer post proof; no collector or scheduled activation."""

from datetime import datetime, timedelta

from job_scout.application_proof import probe_application
from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.gem_identity import exact_gem_coordinates
from job_scout.gem_private_review import _observe_exact_gem_posting
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import GemPublicationProof, delivery_posting_freshness_disposition


def gem_history_hold(c, job, *, batch_id=None):
    """Bound known exact/post-parent history; never claim an unseen parent is new.

    Reuse existing retained observations and receipt JSON; no new storage.
    Prior aliases or changed parent associations are held rather than guessed reposts.
    A pruned, never-delivered observation whose parent was not retained remains a
    production evidence gap; this capability stays opt-in/disposable.
    """
    raw = job.raw_metadata
    internal, req = raw.get("internal_job_id"), raw.get("requisition_id")
    if not isinstance(internal, str) or not isinstance(req, str):
        return True
    pg = getattr(c, "is_postgres", False)

    def field(name):
        return (f"payload_json::jsonb->'raw_metadata'->>'{name}'" if pg else
                f"json_extract(payload_json,'$.raw_metadata.{name}')")

    rows = c.execute(
        "SELECT source_job_id,lifecycle,content_fingerprint,"
        + ",".join(f"{field(name)} AS {name}" for name in
                   ("internal_job_id", "requisition_id", "first_published_at"))
        + " FROM jobs WHERE source='gem' AND source_board_id=? AND "
        f"(source_job_id=? OR {field('internal_job_id')}=? OR {field('requisition_id')}=?)",
        (job.source_board_id, job.source_job_id, internal, req),
    ).fetchall()
    for row in rows:
        if (row["source_job_id"], row["internal_job_id"], row["requisition_id"]) != (
            job.source_job_id, internal, req
        ) or row["lifecycle"] in {"closed", "possibly_closed"} or row["content_fingerprint"] != job.content_fingerprint:
            return True
        try:
            stamp = datetime.fromisoformat(row["first_published_at"])
        except (TypeError, ValueError):
            return True
        if stamp.utcoffset() is None or stamp != job.posted_at:
            return True
    if c.execute(
        "SELECT 1 FROM job_identity_ledger WHERE source='gem' AND source_board_id=? "
        "AND source_job_id=? AND was_delivered=1",
        (job.source_board_id, job.source_job_id),
    ).fetchone():
        return True

    # Confirmed or unresolved prior receipts carry durable post+parent evidence
    # even when the underlying job payload is compacted. Compare only relevant
    # scoped fields on the database server, not full request descriptions.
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
    fields = ("provider_posting_id", "internal_job_id", "requisition_id", "published_at", "content_fingerprint")
    query = (
        "SELECT b.batch_id,b.status,b.export_after_sha256,"
        + ",".join(f"{field_expr(name)} AS {name}" for name in fields)
        + f" FROM {relation} WHERE b.selected_count>0 AND {field_expr('source')}='gem' AND {field_expr('board')}=? "
        + "AND EXISTS (SELECT 1 FROM daily_batch_items i WHERE i.batch_id=b.batch_id "
        + f"AND i.representative_job_id={field_expr('job_id')}) "
        + f"AND ({field_expr('provider_posting_id')}=? OR {field_expr('internal_job_id')}=? "
        + f"OR {field_expr('requisition_id')}=?)"
    )
    for row in c.execute(query, (job.source_board_id, job.source_job_id, internal, req)):
        if row["batch_id"] == batch_id:
            continue
        if (row["provider_posting_id"], row["internal_job_id"], row["requisition_id"]) != (
            job.source_job_id, internal, req
        ) or row["status"] == "delivered" or row["export_after_sha256"] is not None or row["content_fingerprint"] != job.content_fingerprint:
            return True
        try:
            stamp = datetime.fromisoformat(row["published_at"])
        except (TypeError, ValueError):
            return True
        if stamp.utcoffset() is None or stamp != job.posted_at:
            return True
    return False


def verify_gem_publication(lead, brief, *, now, client, repository, authorized_boards, remaining_requests, capture_review=None):
    """Index lead -> exact employer observation + same-post visible form; no save."""
    url = lead.private_review_url
    coordinates = exact_gem_coordinates(url)
    from job_scout.optional_board_publication import GemBoardLead

    board_lead = type(lead) is GemBoardLead
    if board_lead:
        if (coordinates is None or coordinates != (lead.board, lead.provider_posting_id)
                or coordinates[0] not in authorized_boards or remaining_requests < 1
                or lead.region != "us" or lead.source_platform != "gem"
                or lead.advertised_at.utcoffset() is None
                or not now - timedelta(hours=72) <= lead.advertised_at <= now):
            return "identity_unproven", 0, None, None
    else:
        index = lead.source_posting_evidence
        check = index.get("latest_application_check")
        outcome = check.get("result") if isinstance(check, dict) else None
        if (
            not coordinates or coordinates[0] not in authorized_boards
            or remaining_requests < 1 or lead.source_platform != "gem" or lead.region != "us"
            or lead.rejection_reason != "unsupported_source" or lead.ats_candidate is not None
            or coordinates[1] != lead.provider_posting_id
            or index.get("source_platform") != "gem" or index.get("source_posting_id") != coordinates[1]
            or index.get("posting_status") != "listed" or index.get("known_index_contradiction") is True
            or outcome not in (None, "available", "unknown", "unchecked")
            or index.get("observed_work_arrangement") != "remote"
            or not lead.employer_name.strip()
        ):
            return "identity_unproven", 0, None, None
    status, review, requests, job = _observe_exact_gem_posting(
        posting_url=url, brief=brief, now=now, client=client, authorized_boards=authorized_boards, for_publication=True,
    )
    if status != "review" or job is None:
        return status, requests, None, None
    if board_lead and (job.posted_at != lead.advertised_at
                       or job.raw_metadata["internal_job_id"] != lead.internal_job_id
                       or job.raw_metadata["requisition_id"] != lead.requisition_id
                       or job.title.strip().casefold() != lead.title.strip().casefold()):
        return "identity_unproven", requests, None, None
    if capture_review is not None and review is not None:
        capture_review(review)
    with repository.connect() as c:
        if gem_history_hold(c, job):
            return "known_edit_or_contradiction", requests, None, None
    form = probe_application(job, client, remaining_requests=remaining_requests-requests)
    requests += form.requests
    if form.status != "visible_application_controls" or not form.form_url or not form.body_sha256:
        return form.status, requests, None, None
    # Exact board identity is known; the index's display employer is not an
    # independently verified company alias. Preserve stable account label.
    job = job.model_copy(update={"raw_metadata": {
        **job.raw_metadata, "review_only": False,
    }})
    proof = GemPublicationProof(
        job_id=job.id, board=job.source_board_id, provider_posting_id=job.source_job_id,
        internal_job_id=job.raw_metadata["internal_job_id"], requisition_id=job.raw_metadata["requisition_id"],
        canonical_url=str(job.canonical_url), content_fingerprint=job.content_fingerprint,
        published_at=job.posted_at, verified_at=now, application_url=str(job.apply_url),
        observed_form_url=form.form_url, form_sha256=form.body_sha256,
    )
    return ("employer_publication_verified", requests, job, proof) if proof.matches(job) else (
        "identity_unproven", requests, None, None,
    )


def stage_gem_publication(repository, job, brief, proof, *, now):
    """Stage only a bound positive proof and a strong match under the writer lock."""
    match = match_job(job, brief)
    if match.decision is not MatchDecision.STRONG_MATCH or delivery_posting_freshness_disposition(
        job=job, proof=proof, require_original_proof=True, max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT, evaluated_at=now,
    ) is not None:
        return False
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if gem_history_hold(c, job):
            return False
        repository._upsert_jobs_in_connection(c, (job,), now.isoformat())
        c.execute("INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  repository._match_row(match))
    return True
