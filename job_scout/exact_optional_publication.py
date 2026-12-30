"""Scoped precise Personio/Breezy employer publication and same-post form."""
from datetime import datetime

from job_scout.application_proof import probe_application
from job_scout.breezy_identity import exact_breezy_coordinates
from job_scout.breezy_private_review import observe_exact_breezy_review
from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.matching.matcher import match_job
from job_scout.personio_identity import exact_personio_coordinates
from job_scout.personio_private_review import observe_exact_personio_review
from job_scout.posting_freshness import (
    BreezyPublicationProof,
    PersonioPublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.teamtailor_publication import exact_ad_history_hold
from job_scout.workable_private_review import _region_scope


def optional_page_history_hold(c, job, *, batch_id=None):
    if job.source not in {"personio", "breezy"}:
        return True
    if exact_ad_history_hold(c, job, batch_id=batch_id):
        return True
    if job.source != "personio":
        return False
    # The exact employer company ID corroborates possible aliases across the
    # DE and COM board origins. Never assume such a prior post is new.
    raw = job.raw_metadata
    company, content = raw.get("company_id"), raw.get("content_identity")
    if not isinstance(company,str) or not isinstance(content,str):
        return True
    pg = getattr(c,"is_postgres",False)
    field = lambda name: (f"payload_json::jsonb->'raw_metadata'->>'{name}'" if pg else f"json_extract(payload_json,'$.raw_metadata.{name}')")
    if c.execute("SELECT 1 FROM jobs WHERE source='personio' AND source_board_id!=? "
                 f"AND {field('company_id')}=? AND (source_job_id=? OR {field('content_identity')}=?) LIMIT 1",
                 (job.source_board_id,company,job.source_job_id,content)).fetchone():
        return True
    if pg:
        relation = ("daily_batches b CROSS JOIN LATERAL jsonb_array_elements(COALESCE("
                    "NULLIF(b.request_json::jsonb->'employer_publication_proofs','null'::jsonb),'[]'::jsonb)) AS proof(value)")
        expr = lambda k:f"proof.value->>'{k}'"
    else:
        relation = "daily_batches b JOIN json_each(b.request_json,'$.employer_publication_proofs') proof"
        expr = lambda k:f"json_extract(proof.value,'$.{k}')"
    q=(f"SELECT b.batch_id FROM {relation} WHERE b.selected_count>0 AND {expr('source')}='personio' "
       f"AND {expr('board')}!=? AND {expr('company_id')}=? "
       f"AND ({expr('provider_posting_id')}=? OR {expr('content_identity')}=?) "
       f"AND EXISTS(SELECT 1 FROM daily_batch_items i WHERE i.batch_id=b.batch_id AND i.representative_job_id={expr('job_id')})")
    return any(row["batch_id"]!=batch_id for row in c.execute(q,(job.source_board_id,company,job.source_job_id,content)))


def _verify(lead, brief, *, now, client, repository, authorized_boards, remaining_requests, provider, capture_review=None, capture_diagnostic=None, allow_undated_review_hint=False):
    parser, observe, proof_type = {
        "personio":(exact_personio_coordinates,observe_exact_personio_review,PersonioPublicationProof),
        "breezy":(exact_breezy_coordinates,observe_exact_breezy_review,BreezyPublicationProof),
    }[provider]
    url=lead.private_review_url
    coordinates=parser(url)
    scope=_region_scope(brief)
    from job_scout.personio_breezy_board_publication import OptionalPageBoardLead

    board_lead=type(lead) is OptionalPageBoardLead
    if board_lead:
        if (coordinates is None or coordinates!=(lead.board,lead.provider_posting_id)
                or coordinates[0] not in authorized_boards or remaining_requests<2
                or scope is None or scope[0]!=lead.region or lead.source_platform!=provider):
            return "identity_unproven",0,None,None
    else:
        index=lead.source_posting_evidence
        check=index.get("latest_application_check")
        outcome=check.get("result") if isinstance(check,dict) else None
        if (coordinates is None or coordinates[0] not in authorized_boards or remaining_requests<2
            or scope is None or scope[0]!=lead.region or lead.source_platform!=provider
            or lead.rejection_reason!="unsupported_source" or lead.ats_candidate is not None
            or index.get("source_platform")!=provider or index.get("source_posting_id")!=coordinates[1]
            or coordinates[1]!=lead.provider_posting_id or index.get("posting_status")!="listed"
            or index.get("known_index_contradiction") is True or outcome not in (None,"available","unknown","unchecked")
            or index.get("observed_work_arrangement")!="remote"):
            return "identity_unproven",0,None,None
    captures=[]
    extra = {"allow_undated_review_hint": True, "undated_review_title": lead.title} if (provider == "breezy" and board_lead
        and allow_undated_review_hint is True and capture_diagnostic is not None) else {}
    status,evidence,requests=observe(posting_url=url,brief=brief,now=now,client=client,
                                    capture_publication=captures.append,publication_boards=authorized_boards,
                                    diagnostic=capture_diagnostic, **extra)
    if status!="review":
        return status,requests,None,None
    if capture_review is not None and evidence is not None:
        capture_review(evidence)
    if len(captures)!=1:
        if capture_diagnostic is not None:
            capture_diagnostic("publication_capture_unproven")
        return "exact_form_route_unproven",requests,None,None
    job=captures[0]
    if board_lead and job.title.strip().casefold()!=lead.title.strip().casefold():
        return "identity_unproven",requests,None,None
    if match_job(job,brief).decision is not MatchDecision.STRONG_MATCH:
        return "rejected_brief",requests,None,None
    with repository.connect() as c:
        if optional_page_history_hold(c,job):
            return "known_edit_or_contradiction",requests,None,None
    form=probe_application(job,client,remaining_requests=remaining_requests-requests)
    requests+=form.requests
    if form.status!="visible_application_controls" or not form.form_url or not form.body_sha256:
        return form.status,requests,None,None
    job=job.model_copy(update={"raw_metadata":{**job.raw_metadata,"review_only":False,"form_sha256":form.body_sha256}})
    raw=job.raw_metadata
    extra={"company_id":raw["company_id"],"created_at":raw["created_at"]} if provider=="personio" else {}
    # Personio's exact structured day can be source-local; preserve the
    # corroborated offset in the existing typed proof, not in Job.posted_at.
    proof_published=datetime.fromisoformat(raw["published_at"]) if provider=="personio" else job.posted_at
    proof=proof_type(job_id=job.id,board=job.source_board_id,provider_posting_id=job.source_job_id,
                     canonical_url=str(job.canonical_url),content_fingerprint=job.content_fingerprint,
                     content_identity=raw["content_identity"],published_at=proof_published,
                     modified_at=raw["modified_at"],valid_through=raw["valid_through"],verified_at=now,
                     application_url=str(job.apply_url),observed_form_url=form.form_url,
                     page_sha256=raw["page_sha256"],form_sha256=form.body_sha256,**extra)
    if not proof.matches(job):
        return "identity_unproven",requests,None,None
    return "employer_publication_verified",requests,job,proof


def verify_personio_publication(lead,brief,**kwargs):
    return _verify(lead,brief,provider="personio",**kwargs)


def verify_breezy_publication(lead,brief,**kwargs):
    return _verify(lead,brief,provider="breezy",**kwargs)


def stage_optional_page_publication(repository,job,brief,proof,*,now:datetime):
    match=match_job(job,brief)
    if match.decision is not MatchDecision.STRONG_MATCH or delivery_posting_freshness_disposition(
        job=job,proof=proof,require_original_proof=True,max_age_hours=72,
        unknown_policy=UnknownEligibilityPolicy.REJECT,evaluated_at=now,
    ) is not None:
        return False
    with repository.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if optional_page_history_hold(c,job):
            return False
        repository._upsert_jobs_in_connection(c,(job,),now.isoformat())
        c.execute("INSERT OR REPLACE INTO job_matches VALUES (?, ?, ?, ?, ?, ?, ?, ?)",repository._match_row(match))
    return True
