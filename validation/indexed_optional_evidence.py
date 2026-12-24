"""Disposable indexed exact-job proof for optional ATSs, not production enrollment."""
from __future__ import annotations

import json
import os
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from job_scout.domain.models import MatchDecision, UnknownEligibilityPolicy
from job_scout.headcountlabs import (
    HEADCOUNTLABS_ATTRIBUTION,
    HEADCOUNTLABS_USER_AGENT,
    MONTHLY_RECORD_CAP,
    HeadcountLabsDiscovery,
    load_us_brief,
    resolve_api_key,
)
from job_scout.headcountlabs_verify import _dual_discovery_status, _europe_rehearsal_brief
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import delivery_posting_freshness_disposition
from job_scout.scoped_provider_requests import public_cookie_jar, scoped_job_get_urls
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from validation.optional_publication_evidence import _ADAPTERS, _REMOTE_ENV

EU_COUNTRIES = ("DE", "PL", "GB")
RECORD_CAP = 100
EMPLOYER_CAP = 30  # One exact attempt/provider/region, Workable uses up to four GETs.
_KNOWN_PROVIDERS = set(_ADAPTERS) | {"greenhouse", "ashby", "lever", "workday", "smartrecruiters"}


def _hint_timestamp(lead, now):
    value = lead.source_posting_evidence.get("source_posted_at")
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    # Index dates prioritize diagnostic samples only; never supply proof.
    if parsed is not None and parsed.utcoffset() is not None and now - timedelta(hours=72) <= parsed <= now:
        return parsed.timestamp()
    return float("-inf")


def _choose(leads, provider, region, now):
    allowed, parser, *_ = _ADAPTERS[provider]
    relevant = [lead for lead in leads if lead.region == region and lead.source_platform == provider]
    negative = set()
    negative_ids = set()
    candidates = {}
    duplicates = set()
    for lead in relevant:
        coord = parser(lead.private_review_url)
        index = lead.source_posting_evidence
        if (lead.rejection_reason not in (None,"unsupported_source") or index.get("known_index_contradiction") is True):
            negative_ids.add(lead.job_id)
            if coord is not None:negative.add(coord)
            continue
        if coord is None or not allowed(coord[0]):continue
        if coord in candidates and candidates[coord] != lead:
            duplicates.add(coord)
        candidates[coord] = lead
    eligible = [(coord, lead) for coord,lead in candidates.items() if coord not in negative|duplicates and lead.job_id not in negative_ids]
    eligible.sort(key=lambda item:(-_hint_timestamp(item[1],now),item[0]))
    return len(relevant),len(eligible),eligible[0] if eligible else None


def run_indexed_evidence(*,api_key=None,now=None,hcl_client=None,ats_factory=None):
    if any(os.getenv(name) for name in _REMOTE_ENV) or os.getenv("JOBSIFT_PERSISTENCE_BACKEND", "sqlite") not in ("", "sqlite"):
        raise ValueError("disposable indexed evidence refuses remote database configuration")
    current=now or datetime.now(UTC)
    if current.utcoffset() is None:
        raise ValueError("disposable evidence requires an aware clock")
    us=load_us_brief()
    if us is None:raise ValueError("strict US brief unavailable")
    eu=_europe_rehearsal_brief(us,EU_COUNTRIES)
    key=resolve_api_key(api_key)
    if key is None:raise ValueError("missing Headcount Labs key")
    leads={"us":[],"eu":[]}
    def collect(found,brief,_at):
        if brief is None or brief.client_id not in {us.client_id,eu.client_id}:
            raise ValueError("unexpected disposable brief")
        leads["us" if brief.client_id==us.client_id else "eu"].extend(found)
        return {}
    rows=[]
    total=0
    seen=set()
    throttled=set()
    with tempfile.TemporaryDirectory(prefix="jobsift-indexed-optional-evidence-") as temp:
        repo=SQLiteRepository(Path(temp)/"evidence.sqlite3")
        DailyBatchStore(repo)
        own=hcl_client is None
        client=hcl_client or httpx.Client(timeout=30,headers={"User-Agent":HEADCOUNTLABS_USER_AGENT},trust_env=False,follow_redirects=False)
        try:
            raw=HeadcountLabsDiscovery(client,SourceDiscoveryStore(repo),api_key=key,enabled=True,
                monthly_record_cap=MONTHLY_RECORD_CAP,max_records_per_run=RECORD_CAP,max_requests_per_run=12,
                us_brief=us,eu_brief=eu,allow_unconfigured_europe=False,lead_handler=collect).discover(base_target_identities=set(),observed_at=current)
        finally:
            if own:client.close()
        if raw["records_consumed"]>RECORD_CAP:raise RuntimeError("disposable index record cap exceeded")
        status=_dual_discovery_status(raw,RECORD_CAP)
        for region,brief in (("us",us),("eu",eu)):
            for provider in _ADAPTERS:
                if provider=="gem" and region=="eu":continue
                indexed,hints,selected=_choose(leads[region],provider,region,current)
                row={"region":region,"provider":provider,"indexed":indexed,"exact_hints":hints,
                     "status":"no_exact_hint","verified":False,"requests":0,"http_statuses":[],"request_holds":[]}
                rows.append(row)
                if not selected:continue
                if status not in {"success","bounded_complete"}:
                    row["status"]="index_incomplete";continue
                coord,lead=selected
                identity=(provider,*coord)
                if provider in throttled or identity in seen:
                    row["status"]="provider_throttled" if provider in throttled else "duplicate_candidate";continue
                _,_,_,verify,_=_ADAPTERS[provider]
                allowed=set(scoped_job_get_urls(provider,coord,lead.private_review_url))
                cap=4 if provider=="workable" else 2
                if total+cap>EMPLOYER_CAP:row["status"]="budget_held";continue
                def fence(req, *, provider=provider,row=row,cap=cap,allowed=allowed):
                    nonlocal total
                    reason=("provider_throttle" if provider in throttled else
                            "request_cap" if row["requests"]>=cap or total>=EMPLOYER_CAP else
                            "method" if req.method!="GET" else
                            "unapproved_endpoint" if str(req.url) not in allowed else
                            "credential_header" if "authorization" in req.headers or "cookie" in req.headers else None)
                    if reason is not None:
                        if reason not in row["request_holds"]:row["request_holds"].append(reason)
                        raise httpx.RequestError("disposable indexed employer request held",request=req)
                    row["requests"]+=1;total+=1
                def throttle(resp, *, provider=provider,row=row):
                    row["http_statuses"].append(resp.status_code)
                    if resp.status_code in (403,429) or "Retry-After" in resp.headers:throttled.add(provider)
                seen.add(identity)
                observed=lambda:current if now is not None else datetime.now(UTC)
                with (ats_factory or httpx.Client)(timeout=20,follow_redirects=False,trust_env=False,cookies=public_cookie_jar(),
                        event_hooks={"request":[fence],"response":[throttle]}) as employer:
                    try:
                        extra={"observation_clock":observed} if provider=="recruitee" else ({"cache":{},"observation_clock":observed} if provider=="workable" else {})
                        outcome,_,job,proof=verify(lead,brief,now=observed(),client=employer,repository=repo,
                            authorized_boards=frozenset({coord[0]}),remaining_requests=cap,**extra)
                        row["status"]=outcome
                        if (job is not None and proof is not None and proof.matches(job)
                                and match_job(job,brief).decision is MatchDecision.STRONG_MATCH
                                and delivery_posting_freshness_disposition(job=job,proof=proof,require_original_proof=True,
                                    max_age_hours=72,unknown_policy=UnknownEligibilityPolicy.REJECT,evaluated_at=observed()) is None):
                            row.update(verified=True,title=job.title,employer=job.company,link=str(job.apply_url),
                                proof_type=type(proof).__name__)
                    except (httpx.HTTPError,ValueError,TypeError):row["status"]="evidence_held"
                    if row["status"] in {"retry","form_rate_limited","form_request_held"}:throttled.add(provider)
        with repo.connect() as connection:
            for table in ("jobs","daily_batches","exports"):
                if connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]!=0:
                    raise RuntimeError("indexed disposable evidence unexpectedly staged records")
    return {"mode":"optional_indexed_publication_evidence","status":status,"production_writes":False,"confirmed_deliveries":0,
            "attribution":HEADCOUNTLABS_ATTRIBUTION,"record_cap":RECORD_CAP,"api_records_consumed":raw["records_consumed"],
            "api_requests_sent":raw["requests_sent"],"request_cap":EMPLOYER_CAP,"external_requests":total,
            "indexed_counts":{region:dict(sorted(Counter(lead.source_platform if lead.source_platform in _KNOWN_PROVIDERS else "other" for lead in group).items())) for region,group in leads.items()},
            "verified_candidates":sum(row["verified"] for row in rows),"providers":rows}


def main():
    try:print(json.dumps(run_indexed_evidence(),sort_keys=True))
    except (ValueError,RuntimeError):raise SystemExit("disposable indexed evidence rejected or failed") from None


if __name__=="__main__":main()
