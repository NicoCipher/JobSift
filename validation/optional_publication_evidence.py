"""Disposable, explicitly scoped official employer proof. Never admit or deliver jobs."""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.breezy_identity import exact_breezy_coordinates, valid_breezy_identity
from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.exact_optional_publication import (
    verify_breezy_publication,
    verify_personio_publication,
)
from job_scout.gem_identity import _GEM_BOARD, exact_gem_coordinates
from job_scout.gem_publication import verify_gem_publication
from job_scout.headcountlabs import EUROPE_REGION_COUNTRIES, load_us_brief
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.matching.matcher import match_job
from job_scout.optional_board_publication import collect_gem_board, collect_pinpoint_board
from job_scout.personio_breezy_board_publication import collect_breezy_board, collect_personio_board
from job_scout.personio_identity import exact_personio_coordinates, valid_personio_identity
from job_scout.pinpoint_identity import _PINPOINT_BOARD, exact_pinpoint_coordinates
from job_scout.pinpoint_publication import verify_pinpoint_publication
from job_scout.posting_freshness import (
    BreezyPublicationProof,
    GemPublicationProof,
    PersonioPublicationProof,
    PinpointPublicationProof,
    RecruiteePublicationProof,
    TeamtailorPublicationProof,
    WorkablePublicationProof,
    delivery_posting_freshness_disposition,
)
from job_scout.private_link_report import (
    PrivateLinkRow,
    private_report_url_allowed,
    private_report_workflow_context,
    seal_private_link_report,
    validate_private_report_recipient,
)
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
from job_scout.recruitee_board_publication import collect_recruitee_board
from job_scout.recruitee_identity import _BOARD as RECRUITEE_BOARD
from job_scout.recruitee_identity import exact_recruitee_coordinates
from job_scout.recruitee_publication import verify_recruitee_publication
from job_scout.review_evidence import (
    BreezyReviewEvidence,
    GemReviewEvidence,
    PersonioReviewEvidence,
    PinpointReviewEvidence,
    TeamtailorReviewEvidence,
    WorkableReviewEvidence,
    _stable_brief_fingerprint,
)
from job_scout.scoped_provider_requests import public_cookie_jar, scoped_job_get_urls
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.teamtailor_board_publication import collect_teamtailor_board
from job_scout.teamtailor_identity import exact_teamtailor_coordinates, valid_teamtailor_identity
from job_scout.teamtailor_publication import verify_teamtailor_publication
from job_scout.workable_identity import exact_workable_coordinates
from job_scout.workable_scoped_publication import collect_workable_board, verify_workable_scoped

MAX_SCOPES = 7
MAX_EMPLOYER_REQUESTS = 22  # Six list/page/form triples, one Workable list/detail/page/form.
KREATIVE_SCOPE = "breezy|kreative-technologies-llc|US"
KREATIVE_SAMPLE_CAP = 9  # One exact list plus at most four detail/form pairs.
_REMOTE_ENV = ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "NEON_DATABASE_URL", "DATABASE_URL")

# The same verified runtime adapters; no production allowlists are mutated.
_ADAPTERS = {
    "gem": (_GEM_BOARD.fullmatch, exact_gem_coordinates, collect_gem_board, verify_gem_publication,
            "https://api.gem.com/job_board/v0/{board}/job_posts/"),
    "pinpoint": (_PINPOINT_BOARD.fullmatch, exact_pinpoint_coordinates, collect_pinpoint_board, verify_pinpoint_publication,
                 "https://{board}.pinpointhq.com/postings.json"),
    "teamtailor": (lambda b: valid_teamtailor_identity(b,"1"), exact_teamtailor_coordinates, collect_teamtailor_board,
                   verify_teamtailor_publication, "https://{board}.teamtailor.com/jobs.rss"),
    "recruitee": (RECRUITEE_BOARD.fullmatch, exact_recruitee_coordinates, collect_recruitee_board, verify_recruitee_publication,
                  "https://{board}.recruitee.com/api/feeds/offers.xml"),
    "personio": (lambda b: valid_personio_identity(b,"1"), exact_personio_coordinates, collect_personio_board,
                 verify_personio_publication, "https://{board}/xml?language=en"),
    "breezy": (lambda b: valid_breezy_identity(b,"0000000000"), exact_breezy_coordinates, collect_breezy_board,
               verify_breezy_publication, "https://{board}.breezy.hr/json"),
    "workable": (lambda b: b in WORKABLE_ALLOWED_BOARDS, exact_workable_coordinates, collect_workable_board,
                 verify_workable_scoped, "https://apply.workable.com/api/v1/widget/accounts/{board}"),
}


@dataclass(frozen=True)
class Scope:
    provider: str
    board: str
    country: str

    @property
    def cap(self):
        return 4 if self.provider == "workable" else 3


def parse_scopes(raw):
    """Validate the entire explicit evidence plan before creating any HTTP client."""
    if not 1 <= len(raw) <= MAX_SCOPES:
        raise ValueError("invalid number of evidence scopes")
    scopes=[]
    for entry in raw:
        if not isinstance(entry,str) or len(entry)>250:
            raise ValueError("invalid evidence scope")
        parts=entry.split("|")
        if len(parts)!=3:
            raise ValueError("scope must be provider|board|country")
        provider,board,country=parts
        if (provider not in _ADAPTERS or not _ADAPTERS[provider][0](board)
                or country not in {"US",*EUROPE_REGION_COUNTRIES}
                or provider=="gem" and country!="US"
                or any(s.provider==provider for s in scopes)):
            raise ValueError("unsupported or duplicate evidence scope")
        scopes.append(Scope(provider,board,country))
    if sum(scope.cap for scope in scopes)>MAX_EMPLOYER_REQUESTS:
        raise ValueError("evidence cap exceeded")
    return scopes

# Bounded diagnostic vocabulary. Never interpret broad held/unavailable,
# wrong brief, missing proof or transport failures as confirmed ineligibility.
_OBSERVER_REASONS = frozenset({
    "scope_unproven", "structured_posting_unproven", "posting_identity_unproven",
    "ssr_identity_unproven", "exact_application_route_unproven", "role_content_unproven",
    "publication_time_unproven", "reviewable_publication_time_unproven", "stale_publication", "deadline_time_unproven",
    "expired_deadline", "explicit_nonremote", "remote_authority_unproven",
    "country_scope_unproven", "explicit_wrong_country", "explicit_match_rejected",
    "match_unproven", "edit_time_unproven", "remote_country_unproven", "remote_office_unproven",
    "publication_capture_unproven",
    "response_identity_unproven", "exact_posting_gone", "exact_posting_not_found", "provider_retry",
    "response_contract_unproven", "response_body_unproven", "transport_retry", "response_parse_unproven",
})
_DEFINITE_INELIGIBLE = frozenset({
    "stale_publication", "stale_posting", "expired_deadline", "explicit_nonremote",
    "explicit_wrong_country", "exact_posting_gone", "exact_endpoint_gone", "form_closed_signal",
})
_VERIFIER_REASONS = frozenset({
    "held", "unavailable", "identity_unproven", "exact_form_route_unproven", "known_edit_or_contradiction",
    "rejected_brief", "retry", "closed", "stale_posting", "publication_unproven", "publication_unknown",
    "publication_cutoff_uncertain", "publication_future_uncertain", "publication_clock_unproven",
    "budget_held", "observation_expired", "form_closed_signal", "form_controls_unproven",
    "form_rate_limited", "form_request_held", "form_identity_unproven",
})


def _first_failure(status, diagnostics, http_statuses):
    if diagnostics and diagnostics[0] in _OBSERVER_REASONS:
        return diagnostics[0]
    # The exact verifier may return closed for HTTP404 or HTTP410. Only the
    # explicit gone response is definite; a not-found can be transient.
    if status == "closed":
        return "exact_endpoint_gone" if http_statuses and http_statuses[-1] == 410 else "exact_endpoint_not_found"
    if status == "form_closed_signal" and http_statuses and http_statuses[-1] == 404:
        return "exact_form_not_found"
    return status if status in _VERIFIER_REASONS else "evidence_held"


def _order(lead):
    stamp=getattr(lead,"advertised_at",None) or getattr(lead,"feed_added_at",None)
    return (-stamp.timestamp() if isinstance(stamp,datetime) and stamp.utcoffset() is not None else float("inf"),
            lead.provider_posting_id,lead.private_review_url)


def _private_report_context(recipient, output, env):
    if not recipient or not output or env.get("GITHUB_ACTOR_ID") != "155632225" or env.get("GITHUB_ACTOR") != "NicoCipher" or env.get("GITHUB_TRIGGERING_ACTOR") != "NicoCipher":
        raise ValueError("private optional source report held")
    run, attempt = private_report_workflow_context(env)
    validate_private_report_recipient(recipient, run_id=run, attempt=attempt)
    root = Path(env.get("RUNNER_TEMP", ""))
    path = Path(output)
    if (not root.is_absolute() or not root.is_dir() or path != root / "jobsift-optional-private-link-report.enc"
            or path.exists() or path.is_symlink()):
        raise ValueError("private optional source report held")
    return run, attempt, path


def _private_verified_row(scope, status, job, proof):
    expected = {"gem":GemPublicationProof, "workable":WorkablePublicationProof,
        "teamtailor":TeamtailorPublicationProof, "pinpoint":PinpointPublicationProof,
        "recruitee":RecruiteePublicationProof, "personio":PersonioPublicationProof,
        "breezy":BreezyPublicationProof}.get(scope.provider)
    url = str(job.apply_url)
    if (expected is None or type(proof) is not expected or proof.source != scope.provider
            or job.source != scope.provider or not proof.matches(job)
            or status not in {"employer_publication_verified", "employer_calendar_publication_verified"}
            or getattr(proof, "application_evidence", None) != "visible_application_controls"
            or getattr(proof, "application_url", None) != url
            or not private_report_url_allowed(scope.provider, url)):
        return None
    return PrivateLinkRow(scope.provider, "us" if scope.country == "US" else "eu", url,
                          "employer_verified", True)


# These are missing-proof outcomes, not permission to deliver. A row is
# only an official board coordinate for a human to inspect; known negative,
# throttled, contradictory, or failed observations never become Review rows.
_REVIEW_MISSING_PROOF = frozenset({"exact_form_route_unproven", "form_controls_unproven"})
_NATIVE_REVIEW_TYPES = {"breezy": BreezyReviewEvidence, "gem": GemReviewEvidence,
    "personio": PersonioReviewEvidence, "pinpoint": PinpointReviewEvidence,
    "teamtailor": TeamtailorReviewEvidence, "workable": WorkableReviewEvidence}


def _review_provenance(scope, lead, parser, brief, current, status, reason, diagnostics, captures):
    if (scope.provider == "breezy" and status == "unavailable"
            and reason == "reviewable_publication_time_unproven" and diagnostics == [reason]):
        return True  # Native observer reached all remaining negative and match checks.
    expected = _NATIVE_REVIEW_TYPES.get(scope.provider)
    if (expected is None or status != reason or reason not in _REVIEW_MISSING_PROOF
            or diagnostics or len(captures) != 1 or type(captures[0]) is not expected):
        return False
    item = captures[0]
    return (item.provider == scope.provider and item.board == scope.board
            and item.region == lead.region and str(item.provider_posting_id) == lead.provider_posting_id
            and parser(item.canonical_url) == (scope.board, lead.provider_posting_id)
            and item.client_id == brief.client_id and item.brief_sha256 == _stable_brief_fingerprint(brief)
            and scope.country in item.countries_matching_scope and item.observed_at <= current < item.expires_at)



def _private_review_row(scope, lead, parser, now):
    url = lead.private_review_url
    region = "us" if scope.country == "US" else "eu"
    if (lead.source_platform != scope.provider or lead.board != scope.board
            or lead.region != region or not private_report_url_allowed(scope.provider, url)
            or parser(url) != (scope.board, lead.provider_posting_id)):
        return None
    # A list timestamp is not positive original-publication proof. An old
    # or future known timestamp is still a reason not to surface this hint.
    for stamp in (getattr(lead, "advertised_at", None), getattr(lead, "feed_added_at", None)):
        if stamp is not None and (not isinstance(stamp, datetime) or stamp.utcoffset() is None
                or not now - timedelta(hours=72) <= stamp <= now):
            return None
    return PrivateLinkRow(scope.provider, region, url, "review", False)


def run_evidence(raw_scopes,*,now=None,client_factory=None,kreative_four=False,
                 private_recipient=None, private_output=None, private_env=None):
    if type(kreative_four) is not bool or kreative_four and list(raw_scopes)!=[KREATIVE_SCOPE]:
        raise ValueError("four-candidate evidence requires only the exact Kreative US Breezy scope")
    scopes=parse_scopes(raw_scopes)
    private = None
    private_rows = []
    private_held = False
    if private_recipient is not None or private_output is not None:
        if kreative_four:
            raise ValueError("private optional source report held")
        private = _private_report_context(private_recipient, private_output,
                                          os.environ if private_env is None else private_env)
    request_cap=KREATIVE_SAMPLE_CAP if kreative_four else sum(scope.cap for scope in scopes)
    sample_limit=4 if kreative_four else 1
    if any(os.getenv(name) for name in _REMOTE_ENV) or os.getenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite") not in ("", "sqlite"):
        raise ValueError("disposable evidence refuses any remote database configuration")
    current=now or datetime.now(UTC)
    if current.utcoffset() is None:
        raise ValueError("evidence requires an aware clock")
    us=load_us_brief()
    if us is None:
        raise ValueError("strict US brief unavailable")
    results=[]
    total=0
    with tempfile.TemporaryDirectory(prefix="jobsift-optional-evidence-") as temp:
        repo=SQLiteRepository(Path(temp)/"evidence.sqlite3")
        DailyBatchStore(repo)
        for scope in scopes:
            brief=us if scope.country=="US" else _europe_rehearsal_brief(us,[scope.country])
            _,parser,collect,verify,template=_ADAPTERS[scope.provider]
            board_url=template.format(board=scope.board)
            allowed={board_url}
            scope_cap=KREATIVE_SAMPLE_CAP if kreative_four else scope.cap
            state={"used":0,"blocked":False,"request_holds":[],"http_statuses":[],"attempt_limit":None}
            sent=set()
            def fence(request, *, state=state, allowed=allowed, scope_cap=scope_cap, sent=sent):
                nonlocal total
                url=str(request.url)
                reason = ("provider_throttle" if state["blocked"] else
                          "request_cap" if state["used"]>=scope_cap or total>=request_cap or (
                              state["attempt_limit"] is not None and state["used"]>=state["attempt_limit"]
                          ) else
                          "method" if request.method!="GET" else
                          "unapproved_endpoint" if url not in allowed else
                          "credential_header" if "authorization" in request.headers or "cookie" in request.headers else
                          "duplicate_request" if kreative_four and url in sent else None)
                if reason is not None:
                    if reason not in state["request_holds"]: state["request_holds"].append(reason)
                    raise httpx.RequestError("disposable evidence request held",request=request)
                sent.add(url)
                state["used"]+=1
                total+=1
            def throttle(response, *, state=state):
                state["http_statuses"].append(response.status_code)
                if response.status_code in (403,429) or "Retry-After" in response.headers:
                    state["blocked"]=True
            result={"provider":scope.provider,"board":scope.board,"country":scope.country,"board_status":"unobserved",
                    "status":"held","matching_hints":0,"verified":False,
                    "attempted_candidates":0,"unattempted_hints":0,
                    "definitely_ineligible":0,"evidence_held":0,"first_failure":None}
            verified_links=[]
            reason_counts={}
            with (client_factory or httpx.Client)(timeout=20.0,follow_redirects=False,trust_env=False,
                    cookies=public_cookie_jar(),
                    event_hooks={"request":[fence],"response":[throttle]}) as client:
                cache={}
                try:
                    status,leads=collect(scope.board,brief=brief,now=current,client=client,
                                         **({"cache":cache} if scope.provider=="workable" else {}))
                    result.update(board_status=status,matching_hints=len(leads),status=status)
                except (httpx.HTTPError,ValueError,TypeError):
                    status,leads="evidence_held",()
                    result["status"]="evidence_held"
                    result["first_failure"]="evidence_held"
                stopped=state["blocked"]
                if status=="observed" and not state["blocked"]:
                    result["status"]="no_matching_board_hint"
                    # The default still samples only the original first hint.
                    # The explicit Kreative mode samples up to four distinct
                    # exact coordinates, never allocating a partial pair.
                    ordered=sorted(leads,key=_order)
                    seen=set()
                    samples=0
                    for lead in ordered if kreative_four else ordered[:1]:
                        if samples>=sample_limit or state["blocked"] or (
                            kreative_four and scope_cap-state["used"]<2
                        ):
                            break
                        coord=parser(lead.private_review_url)
                        if coord is None or coord[0]!=scope.board or lead.source_platform!=scope.provider:
                            result["status"]="identity_unproven"
                            result["first_failure"]="posting_identity_unproven"
                            continue
                        if coord in seen:
                            continue
                        seen.add(coord)
                        samples+=1
                        allowed.clear()
                        allowed.update(scoped_job_get_urls(scope.provider,coord,lead.private_review_url))
                        observed=lambda: current if now is not None else datetime.now(UTC)
                        extra={"observation_clock":observed} if scope.provider=="recruitee" else (
                            {"cache":cache,"observation_clock":observed} if scope.provider=="workable" else {})
                        diagnostics=[]
                        captures=[]
                        if private is not None and scope.provider in _NATIVE_REVIEW_TYPES:
                            extra["capture_review"]=captures.append
                        if scope.provider in {"personio","breezy"}:
                            extra["capture_diagnostic"]=diagnostics.append
                        if private is not None and scope.provider == "breezy":
                            extra["allow_undated_review_hint"]=True
                        before_attempt=state["used"]
                        if kreative_four:
                            state["attempt_limit"]=before_attempt+2
                        first_http_status=len(state["http_statuses"])
                        threw=False
                        try:
                            status,_,job,proof=verify(lead,brief,now=observed(),client=client,repository=repo,
                                authorized_boards=frozenset({scope.board}),remaining_requests=(
                                    min(2,scope_cap-state["used"]) if kreative_four else scope_cap-state["used"]
                                ),**extra)
                            confirmed=(job is not None and proof is not None and proof.matches(job)
                                and match_job(job,brief).decision is MatchDecision.STRONG_MATCH
                                and delivery_posting_freshness_disposition(job=job,proof=proof,require_original_proof=True,
                                    max_age_hours=72,unknown_policy=UnknownEligibilityPolicy.REJECT,evaluated_at=observed()) is None)
                        except (httpx.HTTPError,ValueError,TypeError):
                            status,confirmed,threw="evidence_held",False,True
                        if kreative_four and state["blocked"]:
                            # Retry-After on an otherwise parseable response is
                            # still a provider hold, not a new accepted proof.
                            confirmed=False
                            status="retry"
                            if not diagnostics:
                                diagnostics.append("provider_retry")
                        # A held provider contributes no private row. Other
                        # independently completed providers remain useful.
                        if private is not None and (state["blocked"] or state["request_holds"]):
                            confirmed=False
                            status="retry" if state["blocked"] else "evidence_held"
                        attempted=state["used"]>before_attempt
                        result["attempted_candidates"]+=int(attempted)
                        result["status"]=status
                        if confirmed and attempted:
                            item={"title":job.title,"employer":job.company,"link":str(job.apply_url),
                                  "proof_type":type(proof).__name__,"published_at":job.posted_at.isoformat() if job.posted_at else None}
                            verified_links.append(item)
                            result["verified"]=True
                            if private is not None:
                                row = _private_verified_row(scope,status,job,proof)
                                if row is None or any(old.url == row.url for old in private_rows):
                                    private_held = True
                                else:
                                    private_rows.append(row)
                            elif not kreative_four:
                                result.update(item)
                        else:
                            reason=_first_failure(status,diagnostics,state["http_statuses"][first_http_status:])
                            if result["first_failure"] is None:
                                result["first_failure"]=reason
                            if attempted:
                                reason_counts[reason]=reason_counts.get(reason,0)+1
                                if reason in _DEFINITE_INELIGIBLE:
                                    result["definitely_ineligible"]+=1
                                else:
                                    result["evidence_held"]+=1
                            if (private is not None and attempted and not threw
                                    and not state["blocked"] and not state["request_holds"]
                                    and job is None and proof is None
                                    and _review_provenance(scope, lead, parser, brief, observed(), status, reason, diagnostics, captures)
                                    and state["http_statuses"][first_http_status:]
                                    and all(code == 200 for code in state["http_statuses"][first_http_status:])):
                                review = _private_review_row(scope, lead, parser, observed())
                                if review is not None and not any(old.url == review.url for old in private_rows):
                                    private_rows.append(review)
                        stopped=state["blocked"] or threw or status in {"retry","form_rate_limited","form_request_held"}
                        if stopped or not kreative_four:
                            break
                    # Only Gem's native board collector independently checks
                    # the exact US remote label and bounded publication time
                    # for every list hint. Other leads carry the requested
                    # region rather than observed geography; do not promote
                    # their unattempted hints to the private report.
                    if (private is not None and scope.provider == "gem" and not stopped
                            and not state["blocked"] and not state["request_holds"]):
                        for lead in ordered[1:2]:
                            review = _private_review_row(scope, lead, parser, current)
                            if (review is not None and parser(review.url) not in seen
                                    and not any(old.url == review.url for old in private_rows)):
                                private_rows.append(review)
            result["unattempted_hints"]=result["matching_hints"]-result["attempted_candidates"]
            if kreative_four:
                if result["board_status"]=="observed":
                    result["status"]="bounded_sample_stopped" if stopped else "bounded_sample_complete"
                result.update(
                    verified_links=verified_links,first_failure_counts=reason_counts,sample_limit=sample_limit,
                    verified_candidates=len(verified_links),
                    # This is a lower bound on attempts new to run #13: no
                    # prior exact posting ID was retained, and it attempted one.
                    minimum_new_attempts_vs_run_13=max(0,result["attempted_candidates"]-1),
                )
            result.update(requests=state["used"], request_holds=state["request_holds"], http_statuses=state["http_statuses"])
            results.append(result)
        # A disposable diagnostic cannot be an alternate inventory or publisher.
        with repo.connect() as connection:
            for table in ("jobs","daily_batches","exports"):
                if connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]!=0:
                    raise RuntimeError("disposable evidence unexpectedly staged records")
    private_summary = {}
    if private is not None:
        run, attempt, path = private
        verified_rows = sum(row.disposition == "employer_verified" for row in private_rows)
        review_rows = sum(row.disposition == "review" for row in private_rows)
        if private_held or verified_rows != sum(int(row["verified"]) for row in results):
            private_summary = {"private_report_status":"held", "private_report_rows":0,
                               "private_report_verified_rows":0,"private_report_review_rows":0}
        elif not private_rows:
            private_summary = {"private_report_status":"no_verified_rows", "private_report_rows":0,
                               "private_report_verified_rows":0,"private_report_review_rows":0}
        else:
            envelope = seal_private_link_report(private_recipient, tuple(private_rows), run_id=run, attempt=attempt)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(envelope)
            private_summary = {"private_report_status":"sealed", "private_report_rows":len(private_rows),
                               "private_report_verified_rows":verified_rows,"private_report_review_rows":review_rows}
    return {"mode":"optional_board_publication_evidence","production_writes":False,
            **private_summary,
            "confirmed_deliveries":0,"external_requests":total,"request_cap":request_cap,
            "verified_candidates":sum(row.get("verified_candidates",int(row["verified"])) for row in results),
            **{key:sum(row[key] for row in results) for key in (
                "matching_hints","attempted_candidates","unattempted_hints","definitely_ineligible","evidence_held")},
            "boards":results}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope",action="append",required=True,help="Explicit provider|board|country; one per provider")
    parser.add_argument("--kreative-four",action="store_true",help="Explicit exact Kreative US Breezy sample, max four distinct candidates and nine GETs")
    parser.add_argument("--private-report-recipient", help="Recipient public key only")
    parser.add_argument("--private-report-output", help="Fixed protected runner ciphertext output")
    args=parser.parse_args()
    try:
        print(json.dumps(run_evidence(args.scope,kreative_four=args.kreative_four,
            private_recipient=args.private_report_recipient,private_output=args.private_report_output),sort_keys=True))
    except (ValueError,RuntimeError):
        parser.error("disposable evidence scope rejected or failed")


if __name__=="__main__":
    main()
