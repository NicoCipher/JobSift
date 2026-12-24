"""Disposable, explicitly scoped official employer proof. Never admit or deliver jobs."""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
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
from job_scout.posting_freshness import delivery_posting_freshness_disposition
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
from job_scout.recruitee_board_publication import collect_recruitee_board
from job_scout.recruitee_identity import _BOARD as RECRUITEE_BOARD
from job_scout.recruitee_identity import exact_recruitee_coordinates
from job_scout.recruitee_publication import verify_recruitee_publication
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


def _order(lead):
    stamp=getattr(lead,"advertised_at",None) or getattr(lead,"feed_added_at",None)
    return (-stamp.timestamp() if isinstance(stamp,datetime) and stamp.utcoffset() is not None else float("inf"),
            lead.provider_posting_id,lead.private_review_url)


def run_evidence(raw_scopes,*,now=None,client_factory=None):
    scopes=parse_scopes(raw_scopes)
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
            state={"used":0,"blocked":False,"request_holds":[],"http_statuses":[]}
            def fence(request, *, state=state, scope=scope, allowed=allowed):
                nonlocal total
                reason = ("provider_throttle" if state["blocked"] else
                          "request_cap" if state["used"]>=scope.cap or total>=MAX_EMPLOYER_REQUESTS else
                          "method" if request.method!="GET" else
                          "unapproved_endpoint" if str(request.url) not in allowed else
                          "credential_header" if "authorization" in request.headers or "cookie" in request.headers else None)
                if reason is not None:
                    if reason not in state["request_holds"]: state["request_holds"].append(reason)
                    raise httpx.RequestError("disposable evidence request held",request=request)
                state["used"]+=1
                total+=1
            def throttle(response, *, state=state):
                state["http_statuses"].append(response.status_code)
                if response.status_code in (403,429) or "Retry-After" in response.headers:
                    state["blocked"]=True
            result={"provider":scope.provider,"board":scope.board,"country":scope.country,"board_status":"unobserved",
                    "status":"held","matching_hints":0,"verified":False}
            with (client_factory or httpx.Client)(timeout=20.0,follow_redirects=False,trust_env=False,
                    cookies=public_cookie_jar(),
                    event_hooks={"request":[fence],"response":[throttle]}) as client:
                cache={}
                try:
                    status,leads=collect(scope.board,brief=brief,now=current,client=client,
                                         **({"cache":cache} if scope.provider=="workable" else {}))
                    result.update(board_status=status,matching_hints=len(leads),status=status)
                    if status=="observed" and not state["blocked"]:
                        result["status"]="no_matching_board_hint"
                        for lead in sorted(leads,key=_order)[:1]:
                            coord=parser(lead.private_review_url)
                            if coord is None or coord[0]!=scope.board or lead.source_platform!=scope.provider:
                                result["status"]="identity_unproven"
                                continue
                            allowed.clear()
                            allowed.update(scoped_job_get_urls(scope.provider,coord,lead.private_review_url))
                            observed=lambda: current if now is not None else datetime.now(UTC)
                            extra={"observation_clock":observed} if scope.provider=="recruitee" else (
                                {"cache":cache,"observation_clock":observed} if scope.provider=="workable" else {})
                            status,_,job,proof=verify(lead,brief,now=observed(),client=client,repository=repo,
                                authorized_boards=frozenset({scope.board}),remaining_requests=scope.cap-state["used"],**extra)
                            result["status"]=status
                            if (job is not None and proof is not None and proof.matches(job)
                                    and match_job(job,brief).decision is MatchDecision.STRONG_MATCH
                                    and delivery_posting_freshness_disposition(job=job,proof=proof,require_original_proof=True,
                                        max_age_hours=72,unknown_policy=UnknownEligibilityPolicy.REJECT,evaluated_at=observed()) is None):
                                result.update(verified=True,title=job.title,employer=job.company,link=str(job.apply_url),
                                              proof_type=type(proof).__name__,published_at=job.posted_at.isoformat() if job.posted_at else None)
                except (httpx.HTTPError,ValueError,TypeError):
                    result["status"]="evidence_held"
            result.update(requests=state["used"], request_holds=state["request_holds"], http_statuses=state["http_statuses"])
            results.append(result)
        # A disposable diagnostic cannot be an alternate inventory or publisher.
        with repo.connect() as connection:
            for table in ("jobs","daily_batches","exports"):
                if connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]!=0:
                    raise RuntimeError("disposable evidence unexpectedly staged records")
    return {"mode":"optional_board_publication_evidence","production_writes":False,
            "confirmed_deliveries":0,"external_requests":total,"request_cap":sum(scope.cap for scope in scopes),
            "verified_candidates":sum(row["verified"] for row in results),"boards":results}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope",action="append",required=True,help="Explicit provider|board|country; one per provider")
    args=parser.parse_args()
    try:
        print(json.dumps(run_evidence(args.scope),sort_keys=True))
    except (ValueError,RuntimeError):
        parser.error("disposable evidence scope rejected or failed")


if __name__=="__main__":
    main()
