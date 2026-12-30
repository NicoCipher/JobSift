"""One protected original-hour Headcount-only source proof, not automatic sourcing.

No Neon, Google or scheduler mutation. One durable journal reservation, one
fixed list GET, bounded official employer verification, one recipient-only
candidate receipt after durable actual settlement. Current managed client and
publication authority must still be independently rechecked before delivery.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit

import httpx

from job_scout.domain.models import SearchBrief
from job_scout.headcount_daily_bootstrap import DailyHeadcountBootstrapSession
from job_scout.headcount_hourly_list_receipt import HeadcountHourlyListEvidence
from job_scout.headcount_hourly_runtime_scope import (
    VerifiedManagedSourceScope,
    verify_first_headcount_continuity,
    verify_first_headcount_run,
)
from job_scout.headcount_hourly_session import JournalBoundHeadcountListSession
from job_scout.headcount_manual_continuation_scope import (
    verify_manual_continuation_run,
    verify_manual_continuity,
    verify_manual_owner_run,
)
from job_scout.headcount_self_service_scope import (
    check_workflow_attestation,
    verify_self_service_policy,
    verify_self_service_run,
)
from job_scout.headcount_source_checkout import verify_source_checkout
from job_scout.headcountlabs import (
    LEAD_LIST_FIELDS,
    LEAD_LIST_PROJECTION,
    MAX_TITLE_ADVANCED_LENGTH,
    HeadcountLabsDiscovery,
    _default_candidate_extractor,
    build_title_advanced,
    extract_headcountlabs_lead,
    extract_posting_coordinates,
    resolve_api_key,
    unwrap_field,
)
from job_scout.headcountlabs_verify import (
    _headcount_freshness_hint_key,
    _private_form_capable_leads,
    _PrivateEmployerRequestCounter,
    _PrivateNegativeScope,
    verify_and_route_leads,
)
from job_scout.index_journal_genesis import _api, _install_token, _require, _sha, _verify_rules
from job_scout.index_recurring_checkpoint import resolve_recurring_predecessor
from job_scout.mandatory_only_match import blank_optional_preferences
from job_scout.operator_clients import provisioning_payload_sha256
from job_scout.private_delivery_evidence import seal_private_delivery_evidence
from job_scout.private_link_report import (
    private_report_url_allowed,
    private_report_workflow_context,
    validate_private_report_recipient,
)
from job_scout.review_evidence import _stable_brief_fingerprint
from job_scout.storage.shared_index_github_hosted import (
    IndexGitHubHostedTransport,
    VerifiedIndexHostedWriter,
)
from job_scout.storage.shared_index_journal import IndexQuotaJournal
from job_scout.storage.shared_index_quota import QuotaDenial
from job_scout.storage.shared_index_slot_checkpoint import PlannedQuotaAttempt, SlotQuotaPlan
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

MAX_RECORDS = 50


def _private_brief(env, *, prefix="JOBSIFT_INDEX_HCL_FIRST"):
    _require(prefix in {"JOBSIFT_INDEX_HCL_FIRST", "JOBSIFT_INDEX_HCL_CONTINUATION"})
    from job_scout.publication_grant_policy import _unique

    raw=base64.b64decode(env.get(prefix+"_MANAGED_BRIEF", ""),validate=True)
    _require(0<len(raw)<=8192)
    payload=json.loads(raw,object_pairs_hook=_unique)
    _require(type(payload) is dict)
    brief=SearchBrief.model_validate(payload)
    stored=env.get(prefix+"_BRIEF_SHA", "")
    stable=env.get(prefix+"_STABLE_SHA", "")
    profile=env.get(prefix+"_PROFILE_SHA", "")
    _require(_sha(stored,64) and _sha(stable,64) and _sha(profile,64)
             and provisioning_payload_sha256(payload)==stored
             and provisioning_payload_sha256(brief.model_dump(mode="json"))==stored
             and _stable_brief_fingerprint(brief)==stable and blank_optional_preferences(brief))
    return brief,stored,stable,profile


def _writer(client,token,run,pin,operation,now,deadline=None,*,reset_witness=None):
    expiry=min(now+timedelta(minutes=5),run.original_hour+timedelta(hours=1),
               deadline if deadline is not None else run.original_hour+timedelta(hours=1))
    _require(now<expiry)
    arguments=(pin,operation,run.run_id,run.head,hashlib.sha256(token.encode()).hexdigest(),
        client._transport,now,expiry,True,True,True)
    if reset_witness is not None:
        from job_scout.storage.shared_index_github_hosted import VerifiedIndexResetMigrationWriter
        _require(operation=="migrate_v2_after_reset")
        proof=VerifiedIndexResetMigrationWriter(*arguments,reset_witness=reset_witness)
    else:
        proof=VerifiedIndexHostedWriter(*arguments)
    return IndexGitHubHostedTransport(proof=proof,token=token,client=client,clock=lambda:datetime.now(UTC))


def _continuation_title_query(brief):
    """Find word-order variants of the same configured software-role phrases.

    Headcount's documented quoted phrases require adjacent words in order;
    Boolean AND terms need not be adjacent. Broaden only the index lead query,
    not the exact managed brief, native eligibility, freshness or request cap.
    Unfamiliar role syntax falls back to the existing validated query.
    """
    fallback = build_title_advanced(brief)
    roles = tuple(dict.fromkeys(tuple(role.casefold().split()) for role in brief.target_roles))
    if not roles or not all(len(role) >= 2 and role[-1] in {"engineer", "developer"}
                            and all(re.fullmatch(r"[a-z]+", word) and word not in {"and", "or", "not"}
                                    for word in role) for role in roles):
        return fallback
    endings = {role[-1] for role in roles}
    if len(endings) != 1:
        return fallback
    stems = tuple(dict.fromkeys(" AND ".join(role[:-1]) for role in roles))
    grouped = " OR ".join(f"({stem})" if " AND " in stem else stem for stem in stems)
    query = f"({grouped}) AND {roles[0][-1]}"
    if len(query) > MAX_TITLE_ADVANCED_LENGTH or len(re.findall(r"[a-z]+|[()]", query.casefold())) > 64:
        return fallback
    return query


def _request_parameters(brief, now, *, continuation=False):
    return {"country":"US","work_arrangement":"remote","currentness":"current","stale":"false",
            "fields":LEAD_LIST_PROJECTION,"title_advanced":(_continuation_title_query(brief) if continuation
                                                           else build_title_advanced(brief)),
            "posted_since":(now-timedelta(hours=84)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sort":"updated","limit":MAX_RECORDS}


def _private_continuation_lead(record, brief):
    """Select one exact pilot sibling without hiding duplicate/negative observations.

    The record remains one charged result. The existing private prefilter and
    employer verification still decide every request and final candidate.
    """
    common = {"region": "us", "allowed_countries": {"US"}, "brief": brief}
    legacy = extract_headcountlabs_lead(record, **common)
    if legacy.rejection_reason not in (None, "unsupported_source"):
        return legacy
    postings = record.get("postings")
    if not isinstance(postings, list) or len(postings) < 2:
        return legacy
    private_legacy = bool(_private_form_capable_leads([legacy]))
    held = replace(legacy, ats_candidate=None, rejection_reason="ambiguous_private_posting") if private_legacy else legacy
    if len(postings) > 64 or any(not isinstance(item, dict) for item in postings):
        return held

    def identity(url):
        try:
            if not isinstance(url, str) or not url or len(url) > 2048:
                return None
            candidate = _default_candidate_extractor(url)
            if candidate is None or not private_report_url_allowed(candidate.get("source"), url):
                return None
            posting_id, _external = extract_posting_coordinates(url, candidate)
            source = candidate.get("source")
            if source not in {"lever", "smartrecruiters"} or not posting_id:
                return None
            return source, candidate["target_identity"], posting_id
        except (KeyError, TypeError, ValueError):
            return None

    def contradiction_identity(url):
        # A disallowed tracking/fragment/whitespace alias may still identify
        # a conflicting observation. Normalize only to deny, never to fetch.
        if not isinstance(url, str) or len(url) > 2048:
            return None
        try:
            parsed = urlsplit(url.strip())
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                return None
            clean = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            return identity(clean)
        except ValueError:
            return None

    observations = []
    for posting in postings:
        urls = tuple(unwrap_field(posting.get(field)) for field in ("application_url", "posting_url"))
        coordinates = {key for url in urls if (key := contradiction_identity(url)) is not None}
        observations.append((posting, urls, coordinates))
    possible = []
    for index, (posting, urls, coordinates) in enumerate(observations):
        source = posting.get("source")
        if source not in {"lever", "smartrecruiters"} or posting.get("posting_status") != "listed" or len(coordinates) != 1:
            continue
        key, = coordinates
        if key[0] != source or any(url is not None and identity(url) != key for url in urls):
            continue
        check = posting.get("latest_application_check")
        if check is not None and (not isinstance(check, dict) or check.get("result") not in {"available", "unknown", "unchecked"}):
            continue
        raw_id = posting.get("source_posting_id")
        if raw_id is not None and (not isinstance(raw_id, str) or raw_id.strip() != key[2]):
            continue
        if any(other_index != index and (key in other_coordinates or (
                other.get("source") == source and isinstance(other.get("source_posting_id"), str)
                and other["source_posting_id"].strip() == key[2]))
                for other_index, (other, _urls, other_coordinates) in enumerate(observations)):
            continue
        lead = extract_headcountlabs_lead({**record, "postings": [posting]}, **common)
        if _private_form_capable_leads([lead]) and identity(lead.discovered_url) == key:
            possible.append(lead)
    return possible[0] if len(possible) == 1 else held


def _rank_continuation_leads(leads, now):
    """Use existing discovery hints only for unique, already-admitted slots.

    Do not discard rows, reorder duplicate observations or infer freshness from
    index dates. The same protected verifier still authorizes every request.
    """
    selected = {id(lead) for lead in _private_form_capable_leads(leads)}
    slots = [i for i, lead in enumerate(leads) if id(lead) in selected]
    ranked = sorted((leads[i] for i in slots), key=lambda lead: _headcount_freshness_hint_key(lead, now))
    result = list(leads)
    for i, lead in zip(slots, ranked, strict=True):
        result[i] = lead
    return result, len(slots)


def _continuation_counts(raw, eligible, steps, physical, routing, selected):
    """Return only static aggregate counts; never publish report rows or IDs."""
    if any(type(value) is not dict for value in (steps, physical, routing)):
        return {}
    detail, form = steps.get("detail"), steps.get("form")
    actual = physical.get("employer")
    jobs = routing.get("jobs")
    if not (all(type(value) is int and value >= 0 for value in (raw, eligible, detail, form, actual))
            and type(selected) is bool and eligible <= raw <= MAX_RECORDS and detail <= 3 and form <= 2
            and actual == detail + form and type(jobs) is list and len(jobs) <= eligible):
        return {}
    if any(type(job) is not dict or type(job.get("employer_requests")) is not int
           or not 0 <= job["employer_requests"] <= 3 or "freshness_status" not in job
           or (job["freshness_status"] is not None and type(job["freshness_status"]) is not str) for job in jobs):
        return {}
    stale = sum(job["employer_requests"] == 1 and job["freshness_status"] == "stale_over_72h" for job in jobs)
    if stale > detail:
        return {}  # A diagnostic disagreement must not block a valid receipt.
    return {"records": raw, "form_capable": eligible, "detail_checks": detail,
            "native_stale": stale, "form_checks": form, "verified_candidate": int(selected)}


def _select_private_receipt(routing, candidates, negatives):
    unknown=any(job["verification_status"] in {"network_error","provider_error","malformed_response","rate_limited"}
                or job["verification_status"].startswith("form_http_") for job in routing["jobs"])
    unknown=unknown or any(label in {"form_request_held","form_rate_limited"} or label.startswith("form_http_")
                           for label in routing["application_proofs"].values())
    negatives.extend(_PrivateNegativeScope(candidate.provider,candidate.board,candidate.posting)
                     for candidate in candidates.values() if candidate.form_status=="form_closed_signal")
    if unknown:
        return None
    for candidate in candidates.values():
        if any(negative.matches(candidate) for negative in negatives):
            continue
        row=candidate.row("us")
        if candidate.delivery_evidence is not None and row is not None and row.application_form_visible and row.disposition=="employer_verified":
            return candidate.delivery_evidence
    return None


def _source(env, *, summary_out=None, clock=None):
    if clock is None:
        clock=lambda:datetime.now(UTC)
    self_service=env.get("JOBSIFT_INDEX_HCL_SELF_SERVICE_MODE")=="true"
    migration_flag=env.get("JOBSIFT_INDEX_HCL_JANUARY_MIGRATION")
    _require(migration_flag in (None,"false","true"))
    migration_only=migration_flag=="true"
    _require(not migration_only or self_service and clock().date().isoformat()=="2027-01-01")
    continuation=env.get("JOBSIFT_INDEX_HCL_CONTINUATION_MODE")=="true" or self_service
    _require(not continuation or env.get("JOBSIFT_INDEX_HCL_FIRST_MODE")!="true")
    _require(not self_service or env.get("JOBSIFT_INDEX_HCL_CONTINUATION_MODE")!="true")
    source_head=verify_source_checkout(env,at_approved_checkout=True,before_install=False) if self_service else None
    prefix="JOBSIFT_INDEX_HCL_CONTINUATION" if continuation else "JOBSIFT_INDEX_HCL_FIRST"
    run_id,attempt=private_report_workflow_context(env)
    recipient=env.get("JOBSIFT_INDEX_HCL_SELF_SERVICE_RECIPIENT", "") if self_service else env.get(prefix+"_RECIPIENT", "")
    validate_private_report_recipient(recipient,run_id=run_id,attempt=attempt)
    brief,stored,stable,profile=_private_brief(env,prefix=prefix)
    now=clock()
    key=base64.b64decode(env.get("JOBSIFT_INDEX_JOURNAL_AEAD_KEY", ""),validate=True)
    _require(len(key)==32)
    api_key=resolve_api_key(env.get("HEADCOUNTLABS_API_KEY"))
    _require(bool(api_key))
    output=Path(env["RUNNER_TEMP"])/("jobsift-continuation-managed-delivery.enc" if continuation
                                    else "jobsift-first-managed-delivery.enc")
    _require(output.is_absolute() and not output.exists())
    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,follow_redirects=False) as github:
        if self_service:
            check_workflow_attestation(env)
            _require(env.get("JOBSIFT_INDEX_HCL_SELF_SERVICE_OWNER_ATTESTS")=="true")
            observed_id,_,_,_=verify_manual_owner_run(github,env,now=now)
            _require(observed_id==run_id)
        else:
            run=(verify_manual_continuation_run(github,env,now=now) if continuation
                 else verify_first_headcount_run(github,env,now=now))
            _require(run.run_id==run_id)
        token=_install_token(github,env,now)
        try:
            _verify_rules(github,token)
            managed=None
            if self_service:
                predecessor=resolve_recurring_predecessor(github,token,key,standing_writer_scope_verified=True,
                    protected_history_continuity_verified=True,clock=lambda:clock())
                run,created=verify_self_service_run(github,env,now=clock(),predecessor=predecessor)
                _require(run.run_id==run_id)
                managed=verify_self_service_policy(env,run,created=created,stored=stored,stable=stable,profile=profile,
                    recipient=recipient,account_key=api_key,checkpoint_key=key,source_head=source_head,now=clock())
                deadline=managed.deadline
            elif continuation:
                managed=verify_manual_continuity(env,run,stored=stored,stable=stable,profile=profile,now=clock())
                deadline=managed.deadline
            else:
                deadline=verify_first_headcount_continuity(env,run,now=clock())
            def current_continuity():
                if self_service:
                    _require(verify_self_service_policy(env,run,created=created,stored=stored,stable=stable,profile=profile,
                        recipient=recipient,account_key=api_key,checkpoint_key=key,source_head=source_head,now=clock())==managed)
                elif continuation:
                    _require(verify_manual_continuity(env,run,stored=stored,stable=stable,profile=profile,
                                                      now=clock())==managed)
                else:
                    _require(verify_first_headcount_continuity(env,run,now=clock())==deadline)
            def staged_writer(pin,operation):
                current_continuity()
                _verify_rules(github,token)
                return _writer(github,token,run,pin,operation,clock(),deadline if continuation else None)
            params=None if migration_only else _request_parameters(brief,now,continuation=continuation)
            plan=SlotQuotaPlan(run.original_hour,(PlannedQuotaAttempt("headcountlabs",MAX_RECORDS),))
            v3_admission = None
            if continuation:
                from job_scout.storage.shared_index_v3_slot_checkpoint import (
                    V3SlotAdmission,
                    v3_plan_digest,
                )
                from job_scout.storage.shared_quota_v2_preview import ProposedSource
                v3_admission = V3SlotAdmission(run.original_hour,v3_plan_digest(plan),
                    ((ProposedSource.HEADCOUNT,managed.attestation_sha256),),run.verified_at,deadline)
            if continuation:
                current_continuity()
                # Exact independently pinned descendant; never reuse the first
                # genesis or infer owner approval from the mutable journal ref.
                pin=resolve_recurring_predecessor(github,token,key,standing_writer_scope_verified=True,
                    protected_history_continuity_verified=True,clock=lambda:clock())
                _require(pin==run.predecessor)
                bootstrap_writer=staged_writer(pin,'bootstrap_charge')
                bootstrap=IndexQuotaJournal(bootstrap_writer).continuity_bootstrap_charge(pin,key=key,
                    now=clock(),standing_account_scope_verified=True,v3_admission=v3_admission,
                    migration_only=migration_only)
                if bootstrap.reservations:
                    bootstrap_pin=bootstrap_writer.confirmed_successor_pin()
                    settled=[]
                    def bootstrap_settle(*,permit,actual_records,floor):
                        transport=staged_writer(bootstrap_pin,'bootstrap_settle')
                        result=IndexQuotaJournal(transport).bootstrap_settle(bootstrap_pin,permit,key=key,
                            actual_records=actual_records,now=clock(),floor=floor,v3_admission=v3_admission)
                        if result.settled_count==1 and result.held_count==0:
                            settled.append(transport.confirmed_successor_pin())
                        return result
                    current_continuity()
                    with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,
                                      follow_redirects=False) as usage_client:
                        bootstrap_session=DailyHeadcountBootstrapSession(charge=bootstrap,
                            account_key_sha256=hashlib.sha256(api_key.encode()).hexdigest(),
                            original_hour=run.original_hour,verified_at=run.verified_at,deadline=deadline,
                            standing_account_scope_verified=True,client=usage_client,clock=lambda:clock(),
                            settle_confirmed=bootstrap_settle)
                        bootstrap_session.observe_and_settle(api_key)
                    _require(len(settled)==1)
                    pin=settled[0]
                    if migration_only:
                        from job_scout.storage.shared_index_reset_migration import (
                            VerifiedResetMigrationWitness,
                        )
                        current_continuity()
                        _verify_rules(github,token)
                        observed=bootstrap_session.confirmed_reset
                        reset_now=clock()
                        _require(observed is not None and reset_now.date().isoformat()=="2027-01-01")
                        reset_deadline=min(deadline,reset_now+timedelta(minutes=5))
                        _require(reset_now<reset_deadline)
                        witness=VerifiedResetMigrationWitness(pin,observed,reset_now,reset_deadline,
                            managed.attestation_sha256,hashlib.sha256(api_key.encode()).hexdigest(),True,True,True)
                        transport=_writer(github,token,run,pin,"migrate_v2_after_reset",reset_now,reset_deadline,
                            reset_witness=witness)
                        result=IndexQuotaJournal(transport).migrate_after_reset(pin,key=key,now=reset_now,witness=witness)
                        _require(result.admission_authority is False and
                            transport.confirmed_successor_pin().head==result.checkpoint_head)
                        if summary_out is not None:
                            summary_out["january_migration_confirmed"]=1
                        # Never continue into a job list or employer/Sheet work.
                        return False
                else:
                    _require(not migration_only and bootstrap.denial is QuotaDenial.REPLAY_OR_ORDER
                             and bootstrap.checkpoint_head==pin.head)
                writer=staged_writer(pin,'charge')
                charge,floor=IndexQuotaJournal(writer).charge_recurring_headcount(pin,plan,key=key,
                    now=clock(),standing_account_scope_verified=True,v3_admission=v3_admission)
            else:
                writer=_writer(github,token,run,run.predecessor,"charge",clock())
                charge,floor=IndexQuotaJournal(writer).charge_first_headcount(run.predecessor,plan,key=key,now=clock())
            _require(charge.denial is None and len(charge.reservations)==1 and charge.admission_authority is False)
            charged_pin=writer.confirmed_successor_pin()
            _require(charged_pin.head==charge.checkpoint_head)
            def settle_confirmed(*,permit,actual_records,floor):
                _verify_rules(github,token)
                settle_writer=(staged_writer(charged_pin,"settle") if continuation
                               else _writer(github,token,run,charged_pin,"settle",clock()))
                return IndexQuotaJournal(settle_writer).settle(charged_pin,((permit,actual_records),),
                    key=key,now=clock(),floor=floor,v3_admission=v3_admission)
            _require(params is not None)
            ev=HeadcountHourlyListEvidence(plan,charge,httpx.URL("https://api.headcountlabs.com/v1/jobs",params=params),
                hashlib.sha256(api_key.encode()).hexdigest(),floor,run.verified_at,True,True,True)
            with TemporaryDirectory(prefix="jobsift-first-hcl-") as tmp, httpx.Client(
                    transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,follow_redirects=False) as provider:
                repo=SQLiteRepository(Path(tmp)/"local.sqlite3")
                store=SourceDiscoveryStore(repo)
                session=JournalBoundHeadcountListSession(evidence=ev,store=store,client=provider,
                    clock=lambda:clock(),settle_confirmed=settle_confirmed,send_deadline=deadline)
                discovery=HeadcountLabsDiscovery(provider,store,api_key=api_key,enabled=True,us_brief=brief,
                    max_records_per_run=MAX_RECORDS,max_requests_per_run=1,delay_seconds=0,shared_index_session=session)
                _require(clock()<deadline)
                current_continuity()
                body,_=discovery._request_json("/v1/jobs",params=params,now=clock(),expect_records=True,known_used=floor.records)
                page=body["data"]
                _require(session._phase=="complete" and len(page)<=MAX_RECORDS and all(
                    type(record) is dict and set(LEAD_LIST_FIELDS)<=record.keys()
                    and isinstance(record["currentness"],str) and type(record["stale"]) is bool
                    and isinstance(record["job_id"],str) and bool(record["job_id"])
                    and isinstance(unwrap_field(record["locations"]),list) and isinstance(record["postings"],list)
                    and all(isinstance(posting,dict) for posting in record["postings"]) for record in page))
                leads=[_private_continuation_lead(record,brief) if continuation else
                       extract_headcountlabs_lead(record,region="us",allowed_countries={"US"},brief=brief)
                       for record in body["data"]]
                if continuation:
                    leads, eligible = _rank_continuation_leads(leads, clock())
                physical={"index":1,"employer":0}
                steps={"detail":0,"form":0}
                counter=_PrivateEmployerRequestCounter(physical,steps,deadline if continuation else run.original_hour+timedelta(hours=1))
                selected={}
                negatives=[]
                if not continuation:
                    managed=VerifiedManagedSourceScope(run,stored,stable,profile,1)
                else:
                    current_continuity()
                with httpx.Client(transport=httpx.HTTPTransport(retries=0,verify=True),trust_env=False,follow_redirects=False,
                                  event_hooks={"request":[counter]}) as employer:
                    routing=verify_and_route_leads(leads,repository=repo,brief=brief,now=clock(),client=employer,
                        max_employer_requests=5,destination=Path(tmp)/"review.csv",idempotency_key="continuation-hcl-journal" if continuation else "first-hcl-journal",
                        check_application_forms=True,_capture_private_selected=lambda candidate:selected.__setitem__(candidate.job_id,candidate),
                        _capture_private_negative=negatives.append,_capture_private_stale=negatives.append,_hourly_managed_scope=managed)
                evidence=_select_private_receipt(routing,selected,negatives)
                if evidence is not None:
                    if continuation:
                        current_continuity()
                    ciphertext=seal_private_delivery_evidence(recipient,evidence,run_id=run_id,attempt=attempt,head_sha=run.head)
                    fd=os.open(output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                    with os.fdopen(fd,"wb") as stream:
                        stream.write(ciphertext)
                if continuation and summary_out is not None:
                    summary_out.update(_continuation_counts(len(page), eligible, steps, physical, routing,
                                                            evidence is not None))
                return evidence is not None
        finally:
            _api(github,token,"DELETE","/installation/token",expected=204)


def main():
    summary = {}
    try:
        selected=_source(os.environ, summary_out=summary)
    except Exception:  # noqa: BLE001 -- unknown charge or publication never retries; no private logs.
        raise SystemExit("protected Headcount source held; reconcile journal before retry") from None
    if summary.get("january_migration_confirmed")==1:
        print("protected January quota migration confirmed; no job list requested")
        return
    if summary:
        print("protected Headcount source counts: " + json.dumps(summary, sort_keys=True, separators=(",", ":")))
    print("protected Headcount source settled; encrypted verified candidate " + ("present" if selected else "absent"))


if __name__=="__main__":
    main()
