"""Isolated one-shot diagnostic. No delivery, database, source activation or shared quota claim."""
from __future__ import annotations

import argparse
import json
import re
import signal
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from job_scout.application_proof import _exact, probe_application
from job_scout.collectors.lever import LeverCollector
from job_scout.domain.models import MatchDecision
from job_scout.exact_core_posting import (
    DiscoveryOrigin, ExactPostingRequest, freshness_status,
    observe_exact_core_posting, source_target,
)
from job_scout.free_job_indexes import (
    deduplicate_leads, normalize_pegel_row, normalize_yubhub_row, _software_title_hint, _fixture_request_key,
)
from job_scout.headcountlabs import load_us_brief
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.matching.matcher import match_job

YUB = httpx.URL("https://api.yubhub.co/search", params={
    "q": "software engineer", "arrangement": "remote", "country": "US", "page": 1, "perPage": 10})
# Official country filter example: https://yubhub.co/api/
# Country is a discovery hint; employer-native GB proof is mandatory.
YUB_GB = httpx.URL("https://api.yubhub.co/search", params={
    "q": "software engineer", "arrangement": "remote", "country": "GB", "page": 1, "perPage": 10})
PEGEL = httpx.URL("https://pegel.berlin/api/v1/jobs", params={
    "market": "berlin", "role": "software-engineering", "postedWithin": "7d", "page": 1, "pageSize": 12})
COORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
MAX_BODY = 2_000_000
MAX_TOTAL = 8_000_000


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate")
        result[key] = value
    return result


def invalid_constant(_value):
    raise ValueError("constant")


def load_json(response):
    return json.loads(response.content, object_pairs_hook=unique_pairs, parse_constant=invalid_constant)


def strict_url(url):
    if not isinstance(url, str) or not url.isascii() or any(c.isspace() for c in url) or "%" in url or "\\" in url:
        return False
    p = urlsplit(url)
    return p.scheme == "https" and p.netloc == p.hostname and not p.fragment and not p.query


class OnceTransport(httpx.BaseTransport):
    """One armed exact URL, no redirects, no retry, strict response caps."""
    def __init__(self, inner):
        self.inner = inner
        self.armed = None
        self.counts = {"index": 0, "detail": 0, "form": 0}
        self.deadline = time.monotonic() + 43
        self.body_bytes = 0
        self.held = False
        self.throttled = False

    def arm(self, stage, url):
        cap = {"index": 1, "detail": 4, "form": 2}[stage]
        if self.armed is not None or time.monotonic() >= self.deadline:
            self.held = True
        if self.held or self.throttled:
            return False
        if self.counts[stage] >= cap:
            return False
        self.armed = (stage, httpx.URL(url))
        return True

    def handle_request(self, request):
        expected = self.armed
        self.armed = None
        if (expected is None or request.method != "GET" or request.url != expected[1]
                or time.monotonic() >= self.deadline or self.held or self.throttled
                or any(k in request.headers for k in ("authorization", "proxy-authorization", "cookie"))):
            self.held = True
            raise httpx.RequestError("request held", request=request)
        stage = expected[0]
        self.counts[stage] += 1
        request.headers["Accept-Encoding"] = "identity"
        response = None
        try:
            response = self.inner.handle_request(request)
            status = response.status_code
            self.throttled = status == 429 or (status == 403 and "retry-after" in response.headers)
            if self.throttled:
                return httpx.Response(status, headers={"Retry-After": "1"})
            if ("set-cookie" in response.headers or "content-range" in response.headers
                    or response.headers.get("content-encoding", "identity").casefold() != "identity"):
                raise ValueError("response held")
            if status != 200:
                return httpx.Response(status)
            lengths = response.headers.get_list("content-length")
            if lengths and (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                            or len(lengths[0]) > 8 or int(lengths[0]) > MAX_BODY
                            or "transfer-encoding" in response.headers):
                raise ValueError("length held")
            expected_type = "text/html" if stage == "form" else "application/json"
            if response.headers.get("content-type", "").split(";")[0].strip().casefold() != expected_type:
                raise ValueError("type held")
            raw = bytearray()
            chunks = (response.content,) if response.is_stream_consumed else response.iter_raw(chunk_size=8192)
            for chunk in chunks:
                if (time.monotonic() >= self.deadline or len(raw) + len(chunk) > MAX_BODY
                        or self.body_bytes + len(chunk) > MAX_TOTAL):
                    raise ValueError("body held")
                self.body_bytes += len(chunk)
                raw.extend(chunk)
            if lengths and len(raw) != int(lengths[0]):
                raise ValueError("length held")
            result = httpx.Response(200, headers={"Content-Type": expected_type}, content=bytes(raw))
            if stage != "form":
                load_json(result)
            return result
        except Exception:
            self.held = True
            raise httpx.RequestError("response held", request=request) from None
        finally:
            if response is not None:
                response.close()

    def close(self):
        self.inner.close()


def ambiguous_pegel(lead, allowed):
    # The normalizer sets this exact status ONLY after proving the active
    # versioned record, credit, mapped ATS identity and non-explicit-negative hint.
    return (id(lead) in allowed and lead.origin_source == "pegel" and lead.remote_hint is None
            and lead.status == "deferred_remote_hint_unproven")


def detail_route(lead, *, allow_ambiguous=False):
    if not (lead.status == "ready_for_verification" and lead.remote_hint is True
            or allow_ambiguous and lead.origin_source == "pegel" and lead.remote_hint is None
            and lead.status == "deferred_remote_hint_unproven"):
        return None
    if not strict_url(lead.official_url) or not lead.ats_candidate:
        return None
    source = lead.ats_candidate["source"]
    p = urlsplit(lead.official_url)
    posting = lead.provider_posting_id
    if not posting or not COORD.fullmatch(posting):
        return None
    request = ExactPostingRequest(lead.ats_candidate, lead.employer, posting, lead.external_path)
    target = source_target(request) if source in {"greenhouse", "lever", "smartrecruiters"} else None
    if target is None:
        return None
    if source == "greenhouse" and p.hostname in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        if not posting.isdecimal() or not COORD.fullmatch(target.board_id):
            return None
        return request, httpx.URL(f"https://boards-api.greenhouse.io/v1/boards/{target.board_id}/jobs/{int(posting)}")
    if source == "smartrecruiters" and p.hostname == "jobs.smartrecruiters.com":
        if not posting.isdecimal() or not COORD.fullmatch(target.board_id):
            return None
        return request, httpx.URL(f"https://api.smartrecruiters.com/v1/companies/{target.board_id}/postings/{posting}")
    if source == "lever" and target.lever is not None and p.hostname in {"jobs.lever.co", "jobs.eu.lever.co"}:
        if not COORD.fullmatch(target.lever.site):
            return None
        return request, httpx.URL(f"{LeverCollector._base(target.lever)}/{posting}", params={"mode": "json"})
    return None


# Fixed reason enums only; no source-supplied text can be emitted.
INDEX_REASONS = {
    "non_object", "nonsoftware_title", "malformed_row", "duplicate",
    "unmapped_url", "needs_employer_url_resolution", "excluded_provider",
    "deferred_missing_posting_id", "deferred_unproven_source_surface",
    "deferred_unproven_source_identity", "non_remote", "wrong_region",
    "deferred_unproven_publication_contract", "deferred_missing_exact_source_attribution",
    "expired", "deferred_unknown_index_status", "deferred_remote_hint_unproven",
    "deferred_conflicting_employer_hint", "deferred_conflicting_remote_hint", "unsupported_provider", "strict_route_unproven",
    "detail_not_sent", "other_index_hold", "detail_cap_unattempted", "unexamined",
}
DETAIL_REASONS = {
    "closed_at_employer", "rate_limited", "network_error", "malformed_response",
    "provider_error", "other_detail_hold", "unknown_posting_age", "future_timestamp",
    "stale_over_72h", "strong", "brief_possible_match", "brief_needs_review",
    "brief_role", "brief_region", "brief_remote", "brief_eligibility",
    "brief_employment_type", "brief_experience", "brief_keywords", "brief_other",
    "unclassified",
}
FORM_REASONS = {
    "visible", "closed", "rate_limited", "response_held", "no_controls",
    "route_unproven", "unsupported_provider", "stale_before", "stale_after",
    "form_not_sent", "form_cap_unattempted", "unexamined",
}


def brief_disposition(match):
    if match.decision == MatchDecision.POSSIBLE_MATCH:
        return "brief_possible_match"
    if match.decision == MatchDecision.NEEDS_REVIEW:
        return "brief_needs_review"
    # Map only the first authoritative rejection to a fixed category, not its data.
    first = next(iter(match.rejection_reasons), "")
    for prefixes, category in (
        (("title does not match", "management/executive", "excluded role:", "seniority "), "brief_role"),
        (("target market",), "brief_region"),
        (("work mode", "remote status", "recurring in-person"), "brief_remote"),
        (("work eligibility", "explicit citizenship"), "brief_eligibility"),
        (("employment type",), "brief_employment_type"),
        (("minimum required experience",), "brief_experience"),
        (("excluded keyword", "must-have term"), "brief_keywords"),
    ):
        if first.startswith(prefixes):
            return category
    return "brief_other"


def run(source, transport, *, clock=lambda: datetime.now(UTC), allow_ambiguous_pegel=False):
    """Only generated static numeric counts are returned. No raw child JSON."""
    is_gb = source == "yubhub_gb"
    is_yub = source in {"yubhub", "yubhub_gb"}
    hosted_ambiguous = source == "pegel_ambiguous_proof"
    if not is_yub and source not in {"pegel", "pegel_ambiguous_proof"}:
        raise ValueError("invalid operation")
    if (type(allow_ambiguous_pegel) is not bool
            or allow_ambiguous_pegel and (source != "pegel" or type(transport.inner) is not httpx.MockTransport)):
        raise ValueError("disposable scope only")
    if hosted_ambiguous and type(transport.inner) not in {httpx.HTTPTransport, httpx.MockTransport}:
        raise ValueError("isolated scope only")
    # The new fixed operation is externally approved and branch-gated. The
    # legacy optional argument above remains strictly mock-only.
    mode = "pegel_ambiguous_proof" if hosted_ambiguous else "pegel_ambiguous_fixture" if allow_ambiguous_pegel else "standard"
    allow_ambiguous_pegel = allow_ambiguous_pegel or hosted_ambiguous
    cap = 10 if is_yub else 12
    index_url = YUB_GB if is_gb else YUB if is_yub else PEGEL
    rows = 0
    known = False
    reserved = 0
    eligible = []
    visible = 0
    ambiguous_attempts = ambiguous_visible = 0
    ambiguous_jobs = set()
    index_reasons, detail_reasons, form_reasons = Counter(), Counter(), Counter()

    def result(status):
        # Account for every known raw row, every actual detail GET, and every
        # initial strong match. Unexamined and unclassified are explicit holds.
        before = dict(index_reasons)
        detail_counts = dict(detail_reasons)
        forms = dict(form_reasons)
        def fill(counts, key, total):
            rest = total - sum(counts.values())
            if rest:
                counts[key] = rest
        fill(before, "detail_cap_unattempted" if status == "complete" and transport.counts["detail"] == 4 else "unexamined", rows - transport.counts["detail"])
        fill(detail_counts, "unclassified", transport.counts["detail"])
        fill(forms, "form_cap_unattempted" if status == "complete" and transport.counts["form"] == 2 else "unexamined", detail_reasons["strong"])
        return {"source": source, "mode": mode,
                "status": status, "raw_count_known": known, "raw_records": rows,
                "reserved_records": reserved, "index_requests": transport.counts["index"],
                "detail_requests": transport.counts["detail"], "form_requests": transport.counts["form"],
                "strong_detail_matches": len(eligible), "visible_exact_forms": visible,
                "accepted_body_bytes": transport.body_bytes, "delivery_authorized": False,
                "index_dispositions": before, "detail_dispositions": detail_counts, "form_dispositions": forms,
                "ambiguous_detail_attempts": ambiguous_attempts, "ambiguous_visible_forms": ambiguous_visible}

    try:
        brief = load_us_brief()
        if brief is None:
            return result("brief_held")
        if is_gb:
            brief = _europe_rehearsal_brief(brief, ("GB",))
        elif not is_yub:
            brief = _europe_rehearsal_brief(brief, ("DE",))
        with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, auth=None, timeout=8) as client:
            if not transport.arm("index", index_url):
                return result("index_held")
            reserved = cap
            response = client.get(index_url)
            if transport.throttled or response.status_code != 200:
                return result("index_held")
            data = load_json(response)
            if not isinstance(data, dict):
                return result("index_held")
            wrapper = data.get("data")
            raw = wrapper.get("jobs") if is_yub and isinstance(wrapper, dict) else wrapper if not is_yub else None
            if not isinstance(raw, list):
                return result("index_held")
            rows, known = len(raw), True
            if rows > cap:
                return result("record_overrun")
            if not is_yub:
                page = data.get("pagination")
                if (type(data.get("publicationEligibilityVersion")) is not int or data["publicationEligibilityVersion"] != 1
                        or type(page) is not dict or any(type(page.get(k)) is not int for k in ("page", "pageSize", "totalCount", "totalPages"))
                        or page["page"] != 1 or page["pageSize"] != cap
                        or page["totalCount"] < rows or page["totalPages"] < int(rows > 0)):
                    return result("index_held")
            leads = []
            allowed_ambiguous = set()
            unsupported_remote = set()
            for row in raw:
                if type(row) is not dict:
                    index_reasons["non_object"] += 1
                    continue
                if not _software_title_hint(str(row.get("title") or "")):
                    index_reasons["nonsoftware_title"] += 1
                    continue
                try:
                    lead = normalize_yubhub_row(row, region="europe" if is_gb else "us", feed_url=str(index_url.copy_with(query=None))) if is_yub else normalize_pegel_row(row, publication_eligibility_version=1)
                    leads.append(lead)
                    if allow_ambiguous_pegel:
                        # Only the saved vendor enum's explicit ambiguity or null/missing.
                        # Unknown strings, aliases, case variants, nested values and
                        # every explicit negative are left in the existing hold path.
                        hint = row.get("remoteModeTier")
                        if hint is None or (type(hint) is str and hint == "berlin-or-remote"):
                            allowed_ambiguous.add(id(lead))
                        elif type(hint) is not str or hint != "remote-only":
                            unsupported_remote.add(id(lead))
                except (ValueError, TypeError, KeyError, OverflowError):
                    index_reasons["malformed_row"] += 1
                    continue
            if allow_ambiguous_pegel:
                # Hold conflicting index employer labels for the expanded
                # candidate set, without altering the normal deduplication path.
                # An exact vacancy with a contradictory remote mode is not
                # eligible merely because the permissive copy occurred first.
                good_keys = {_fixture_request_key(lead) for lead in leads
                             if lead.status == "ready_for_verification" or ambiguous_pegel(lead, allowed_ambiguous)}
                bad_keys = {_fixture_request_key(lead) for lead in leads if id(lead) in unsupported_remote}
                remote_conflicts = (good_keys & bad_keys) - {None}
                leads = [replace(lead, status="deferred_conflicting_remote_hint")
                         if _fixture_request_key(lead) in remote_conflicts else lead for lead in leads]
                labels = {}
                for lead in leads:
                    if lead.status == "ready_for_verification" or ambiguous_pegel(lead, allowed_ambiguous):
                        labels.setdefault(_fixture_request_key(lead), set()).add(lead.employer)
                conflicts = {key for key, values in labels.items() if len(values) > 1}
                leads = [replace(lead, status="deferred_conflicting_employer_hint")
                         if _fixture_request_key(lead) in conflicts and
                         (lead.status == "ready_for_verification" or ambiguous_pegel(lead, allowed_ambiguous))
                         else lead for lead in leads]
            unique, duplicates, _ = deduplicate_leads(leads)
            if duplicates:
                index_reasons["duplicate"] += duplicates
            for lead in unique:
                route = detail_route(lead, allow_ambiguous=ambiguous_pegel(lead, allowed_ambiguous))
                if route is None:
                    if lead.status != "ready_for_verification":
                        reason = lead.status if lead.status in INDEX_REASONS - {"unexamined"} else "other_index_hold"
                    elif lead.remote_hint is not True:
                        reason = "deferred_remote_hint_unproven"
                    elif lead.ats_candidate and lead.ats_candidate.get("source") not in {"greenhouse", "lever", "smartrecruiters"}:
                        reason = "unsupported_provider"
                    else:
                        reason = "strict_route_unproven"
                    index_reasons[reason] += 1
                    continue
                if not transport.arm("detail", route[1]):
                    if transport.held or transport.throttled:
                        return result("employer_held")
                    break
                before_detail = transport.counts["detail"]
                try:
                    observation = observe_exact_core_posting(route[0], origin=DiscoveryOrigin("yubhub" if is_yub else "pegel", lead.record_id, lead.discovery_evidence), client=client, now=clock())
                finally:
                    if ambiguous_pegel(lead, allowed_ambiguous):
                        ambiguous_attempts += transport.counts["detail"] - before_detail
                if transport.held or transport.throttled or observation.status in {"network_error", "malformed_response", "provider_error", "rate_limited"}:
                    if transport.counts["detail"] > before_detail:
                        reason = observation.status if observation.status in DETAIL_REASONS else "other_detail_hold"
                        detail_reasons[reason] += 1
                    return result("employer_held")
                job = observation.job
                if transport.counts["detail"] == before_detail:
                    index_reasons["detail_not_sent"] += 1
                    continue
                if job is None:
                    reason = observation.status if observation.status in DETAIL_REASONS else "other_detail_hold"
                    detail_reasons[reason] += 1
                    continue
                freshness = freshness_status(job, now=clock())
                if freshness != "fresh_72h":
                    detail_reasons[freshness if freshness in DETAIL_REASONS else "other_detail_hold"] += 1
                    continue
                match = match_job(job, brief)
                if match.decision == MatchDecision.STRONG_MATCH:
                    eligible.append(job)
                    if ambiguous_pegel(lead, allowed_ambiguous):
                        ambiguous_jobs.add(id(job))
                    detail_reasons["strong"] += 1
                else:
                    detail_reasons[brief_disposition(match)] += 1
            for job in tuple(eligible):
                url = str(job.apply_url or job.canonical_url)
                if job.source not in {"lever", "smartrecruiters"}:
                    form_reasons["unsupported_provider"] += 1
                    continue
                if not _exact(job, url):
                    form_reasons["route_unproven"] += 1
                    continue
                if freshness_status(job, now=clock()) != "fresh_72h":
                    eligible.remove(job)
                    form_reasons["stale_before"] += 1
                    continue
                if not transport.arm("form", url):
                    if transport.held or transport.throttled:
                        return result("form_held")
                    break
                before_form = transport.counts["form"]
                proof = probe_application(job, client, remaining_requests=1)
                if transport.held or transport.throttled or proof.status == "form_request_held" or proof.status.startswith("form_http_"):
                    form_reasons["form_not_sent" if transport.counts["form"] == before_form else
                                 "rate_limited" if transport.throttled else "response_held"] += 1
                    return result("form_held")
                if transport.counts["form"] == before_form:
                    form_reasons["form_not_sent"] += 1
                elif proof.status == "form_closed_signal":
                    eligible.remove(job)
                    form_reasons["closed"] += 1
                elif proof.status == "visible_application_controls" and freshness_status(job, now=clock()) == "fresh_72h":
                    visible += 1
                    if id(job) in ambiguous_jobs:
                        ambiguous_visible += 1
                    form_reasons["visible"] += 1
                elif proof.status == "visible_application_controls":
                    form_reasons["stale_after"] += 1
                else:
                    form_reasons["no_controls"] += 1
            return result("complete")
    except Exception:
        return result("execution_held")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", choices=("yubhub", "yubhub_gb", "pegel", "pegel_ambiguous_proof"))
    parser.add_argument("--approved-exact-one-shot", action="store_true")
    args = parser.parse_args()
    if not args.approved_exact_one_shot:
        return 2
    # The external approval applies to one manually dispatched exact branch run.
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError()))
    signal.alarm(45)
    try:
        inner = httpx.HTTPTransport(verify=True, trust_env=False, retries=0,
            http1=True, http2=False, limits=httpx.Limits(max_connections=1, max_keepalive_connections=0))
        report = run(args.source, OnceTransport(inner))
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] == "complete" else 3
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    raise SystemExit(main())
