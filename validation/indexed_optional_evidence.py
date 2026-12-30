"""Disposable indexed exact-job proof for optional ATSs, not production enrollment."""
from __future__ import annotations

import argparse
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
    LEAD_LIST_FIELDS,
    LEAD_LIST_PROJECTION,
    MONTHLY_RECORD_CAP,
    HeadcountLabsDiscovery,
    HeadcountLabsStopError,
    load_us_brief,
    resolve_api_key,
    unwrap_field,
)
from job_scout.headcountlabs_verify import _dual_discovery_status, _europe_rehearsal_brief
from job_scout.matching.matcher import match_job
from job_scout.posting_freshness import delivery_posting_freshness_disposition
from job_scout.scoped_provider_requests import public_cookie_jar, scoped_job_get_urls
from job_scout.storage.daily_batches import DailyBatchStore
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository
from job_scout.teamtailor_identity import exact_teamtailor_coordinates, teamtailor_canonical_url
from job_scout.workable_identity import (
    exact_workable_coordinates,
    exact_workable_shortlink_code,
    workable_canonical_url,
)
from validation.optional_publication_evidence import _ADAPTERS, _REMOTE_ENV

EU_COUNTRIES = ("DE", "PL", "GB")
RECORD_CAP = 100
EMPLOYER_CAP = 30  # One exact attempt/provider/region, Workable uses up to four GETs.
TARGETED_API_CAP = 14  # One usage preflight and one list per provider/region (Gem US only).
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


def _coordinate_rejection(provider, lead, record):
    """Explain an already rejected coordinate; never supply or change a hint.

    Use only a uniquely matched projected record and the exact same URL
    canonicalizers as the shared parser. A reason is one fixed enum, never
    input text. This is not a classification of employer availability.
    """
    if record is None:
        return "unclassified"
    if lead.source_posting_evidence.get("known_index_contradiction") is True:
        return "index_contradiction"
    if lead.rejection_reason not in (None, "unsupported_source", "missing_url"):
        return "index_prefilter_held"
    postings = [posting for posting in record["postings"] if posting.get("source") == provider]
    if len(postings) != 1:
        return "ambiguous_postings" if postings else "missing_provider_posting"
    posting = postings[0]
    urls = [value for field in ("application_url", "posting_url")
            if (value := unwrap_field(posting.get(field))) is not None]
    if not urls:
        return "missing_url"
    declared_id = posting.get("source_posting_id")
    if provider == "workable":
        qualified = [workable_canonical_url(url) for url in urls]
        codes = [exact_workable_shortlink_code(url) for url in urls]
        if any(canonical is None and code is None for canonical, code in zip(qualified, codes)):
            return "unsupported_host_or_path"
        exact_urls = {url for url in qualified if url is not None}
        exact_codes = {exact_workable_coordinates(url)[1] for url in exact_urls}
        exact_codes.update(code for code in codes if code is not None)
        if len(exact_urls) > 1 or len(exact_codes) > 1:
            return "conflicting_coordinates"
        identity = next(iter(exact_codes))
        if declared_id is None or declared_id == "":
            return "missing_source_posting_id"
        if declared_id != identity:
            return "source_posting_id_mismatch"
        if not exact_urls:
            return "boardless_only"
    elif provider == "teamtailor":
        canonical = [teamtailor_canonical_url(url) for url in urls]
        if any(url is None for url in canonical):
            return "unsupported_host_or_path"
        if len(set(canonical)) != 1:
            return "conflicting_coordinates"
        if declared_id is None or declared_id == "":
            return "missing_source_posting_id"
        if declared_id != exact_teamtailor_coordinates(canonical[0])[1]:
            return "source_posting_id_mismatch"
    # A valid-looking shape without a parser coordinate is not evidence of a
    # particular cause. Do not invent one or try a request to resolve it.
    return "unclassified"


def _coordinate_rejection_counts(provider, selected, page):
    """Partition only selected records without an admissible coordinate.

    Deduplication of otherwise admissible coordinates is intentionally not a
    coordinate rejection; the existing chooser owns that decision.
    """
    allowed, parser, *_ = _ADAPTERS[provider]
    unique = {}
    for record in page:
        job_id = record["job_id"].strip()
        unique[job_id] = None if job_id in unique else record
    counts = Counter()
    for lead in selected:
        coord = parser(lead.private_review_url)
        if coord is not None:
            if (lead.source_posting_evidence.get("known_index_contradiction") is not True
                    and lead.rejection_reason in (None, "unsupported_source") and allowed(coord[0])):
                continue
            if unique.get(lead.job_id) is None:
                counts["unclassified"] += 1
            elif lead.source_posting_evidence.get("known_index_contradiction") is True:
                counts["index_contradiction"] += 1
            elif lead.rejection_reason not in (None, "unsupported_source"):
                counts["index_prefilter_held"] += 1
            elif not allowed(coord[0]):
                counts["board_not_in_scope"] += 1
            continue
        counts[_coordinate_rejection(provider, lead, unique.get(lead.job_id))] += 1
    return dict(sorted(counts.items()))


def _targeted_index(discovery, *, us, eu, now, leads):
    """One documented simple-title/source page per scope; no counts or retries.

    Keep the diagnostic off production cursors, and count charged records even
    when internal routing selects a different sibling ATS. The shared extractor
    still receives the complete record, never a hand-selected posting.
    """
    scopes = [(region, brief, countries, provider)
              for provider in _ADAPTERS
              for region, brief, countries in (("us", us, ("US",)), ("eu", eu, EU_COUNTRIES))
              if not (provider == "gem" and region == "eu")]
    diagnostics = []
    spent = 0
    try:
        month_used = discovery._preflight_usage(now)
        for i, (region, brief, countries, provider) in enumerate(scopes):
            budget = min(RECORD_CAP - spent, discovery.monthly_record_cap - month_used)
            if budget < 1:
                return {"status": "bounded_complete" if spent >= RECORD_CAP else "quota_exhausted",
                        "records_consumed": discovery._records_consumed, "requests_sent": discovery._requests_sent,
                        "targeted_queries": diagnostics}
            # Reserve a fair share for every remaining scope; unspent earlier
            # allocations carry forward, rather than being spent on one ATS.
            page_limit = min(budget, 15, max(1, budget // (len(scopes) - i)))
            params = {"country": ",".join(sorted(countries)), "work_arrangement": "remote", "currentness": "current",
                      "stale": "false", "has_application_url": "true", "source": provider,
                      "title": "software engineer", "posted_since": (now - timedelta(hours=84)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "sort": "updated", "limit": page_limit, "fields": LEAD_LIST_PROJECTION}
            before = discovery._records_consumed
            body, month_used = discovery._request_json("/v1/jobs", params=params, now=now,
                                                       expect_records=True, known_used=month_used)
            page = body.get("data")
            if not isinstance(page, list) or len(page) > page_limit or any(
                    not isinstance(record, dict) or not set(LEAD_LIST_FIELDS) <= record.keys()
                    or not isinstance(record["currentness"], str) or type(record["stale"]) is not bool
                    or not isinstance(record["job_id"], str) or not record["job_id"]
                    or not isinstance(unwrap_field(record["locations"]), list)
                    or not isinstance(record["postings"], list)
                    or any(not isinstance(posting, dict) for posting in record["postings"]) for record in page):
                raise HeadcountLabsStopError("malformed_response", "targeted projected list page incomplete")
            spent += max(len(page), discovery._records_consumed - before)
            if spent > RECORD_CAP:
                raise RuntimeError("targeted index record cap exceeded")
            ingested = discovery.ingest_records(page, region=region, allowed_countries=set(countries), brief=brief,
                base_target_identities=set(), observed_at=now, query_id=f"disposable:{region}:{provider}",
                snapshot_id="disposable-targeted", queue_board_fallback=False)
            selected = [lead for lead in ingested["_leads"] if lead.source_platform == provider]
            leads[region].extend(selected)
            query_diagnostics = {"region": region, "provider": provider, "returned": len(page), "mapped": len(selected),
                                 "continuation": bool(body.get("next_cursor"))}
            if provider in {"workable", "teamtailor"}:
                query_diagnostics["coordinate_rejections"] = _coordinate_rejection_counts(provider, selected, page)
            diagnostics.append(query_diagnostics)
        status = "bounded_complete"
    except HeadcountLabsStopError as exc:
        status = exc.reason
    return {"status": status, "records_consumed": discovery._records_consumed,
            "requests_sent": discovery._requests_sent, "targeted_queries": diagnostics}


def run_indexed_evidence(*,api_key=None,now=None,hcl_client=None,ats_factory=None,targeted=False):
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
            discovery=HeadcountLabsDiscovery(client,SourceDiscoveryStore(repo),api_key=key,enabled=True,
                monthly_record_cap=MONTHLY_RECORD_CAP,max_records_per_run=RECORD_CAP,max_requests_per_run=TARGETED_API_CAP if targeted else 12,
                us_brief=us,eu_brief=eu,allow_unconfigured_europe=False,lead_handler=collect)
            raw=(_targeted_index(discovery,us=us,eu=eu,now=current,leads=leads) if targeted else
                 discovery.discover(base_target_identities=set(),observed_at=current))
        finally:
            if own:client.close()
        if raw["records_consumed"]>RECORD_CAP:raise RuntimeError("disposable index record cap exceeded")
        status=raw["status"] if targeted else _dual_discovery_status(raw,RECORD_CAP)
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
            "verified_candidates":sum(row["verified"] for row in rows),"providers":rows,
            "targeted_queries":raw.get("targeted_queries",[])}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targeted",action="store_true")
    options=parser.parse_args()
    try:print(json.dumps(run_indexed_evidence(targeted=options.targeted),sort_keys=True))
    except (ValueError,RuntimeError):raise SystemExit("disposable indexed evidence rejected or failed") from None


if __name__=="__main__":main()
