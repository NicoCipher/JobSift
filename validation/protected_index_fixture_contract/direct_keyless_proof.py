"""Isolated one-shot diagnostic. No delivery, database, source activation or shared quota claim."""
from __future__ import annotations

import argparse
import json
import re
import signal
import time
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
    deduplicate_leads, normalize_pegel_row, normalize_yubhub_row, _software_title_hint,
)
from job_scout.headcountlabs import load_us_brief
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.matching.matcher import match_job

YUB = httpx.URL("https://api.yubhub.co/search", params={
    "q": "software engineer", "arrangement": "remote", "country": "US", "page": 1, "perPage": 10})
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


def detail_route(lead):
    if lead.status != "ready_for_verification" or lead.remote_hint is not True:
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


def run(source, transport, *, clock=lambda: datetime.now(UTC)):
    """Only generated static numeric counts are returned. No raw child JSON."""
    is_yub = source == "yubhub"
    if not is_yub and source != "pegel":
        raise ValueError("invalid operation")
    cap = 10 if is_yub else 12
    index_url = YUB if is_yub else PEGEL
    rows = 0
    known = False
    reserved = 0
    eligible = []
    visible = 0

    def result(status):
        return {"source": source, "status": status, "raw_count_known": known, "raw_records": rows,
                "reserved_records": reserved, "index_requests": transport.counts["index"],
                "detail_requests": transport.counts["detail"], "form_requests": transport.counts["form"],
                "strong_detail_matches": len(eligible), "visible_exact_forms": visible,
                "accepted_body_bytes": transport.body_bytes, "delivery_authorized": False}

    try:
        brief = load_us_brief()
        if brief is None:
            return result("brief_held")
        if not is_yub:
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
            for row in raw:
                if type(row) is not dict or not _software_title_hint(str(row.get("title") or "")):
                    continue
                try:
                    lead = normalize_yubhub_row(row, region="us", feed_url=str(YUB.copy_with(query=None))) if is_yub else normalize_pegel_row(row, publication_eligibility_version=1)
                    leads.append(lead)
                except (ValueError, TypeError, KeyError, OverflowError):
                    continue
            for lead in deduplicate_leads(leads)[0]:
                route = detail_route(lead)
                if route is None:
                    continue
                if not transport.arm("detail", route[1]):
                    if transport.held or transport.throttled:
                        return result("employer_held")
                    break
                observation = observe_exact_core_posting(route[0], origin=DiscoveryOrigin(source, lead.record_id, lead.discovery_evidence), client=client, now=clock())
                if transport.held or transport.throttled or observation.status in {"network_error", "malformed_response", "provider_error", "rate_limited"}:
                    return result("employer_held")
                job = observation.job
                if job is not None and freshness_status(job, now=clock()) == "fresh_72h" and match_job(job, brief).decision == MatchDecision.STRONG_MATCH:
                    eligible.append(job)
            for job in tuple(eligible):
                url = str(job.apply_url or job.canonical_url)
                if job.source not in {"lever", "smartrecruiters"} or not _exact(job, url):
                    continue
                if freshness_status(job, now=clock()) != "fresh_72h":
                    eligible.remove(job)
                    continue
                if not transport.arm("form", url):
                    if transport.held or transport.throttled:
                        return result("form_held")
                    break
                proof = probe_application(job, client, remaining_requests=1)
                if proof.status == "form_closed_signal":
                    eligible.remove(job)
                if transport.held or transport.throttled or proof.status == "form_request_held" or proof.status.startswith("form_http_"):
                    return result("form_held")
                if proof.status == "visible_application_controls" and freshness_status(job, now=clock()) == "fresh_72h":
                    visible += 1
            return result("complete")
    except Exception:
        return result("execution_held")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", choices=("yubhub", "pegel"))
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
