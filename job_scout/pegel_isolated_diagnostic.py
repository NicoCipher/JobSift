"""One-shot Pegel diagnostic rehearsal; never a live issuer or delivery path."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock

import httpx

from job_scout.application_proof import probe_application
from job_scout.free_job_indexes import (
    MAX_RESPONSE_BYTES,
    _fixture_client,
    _software_title_hint,
    deduplicate_leads,
    normalize_pegel_row,
    verify_free_index_leads,
)
from job_scout.headcountlabs import load_us_brief
from job_scout.headcountlabs_verify import _europe_rehearsal_brief
from job_scout.pegel_fixture_session import PegelFixtureSession, _reject_json_constant
from job_scout.private_link_report import private_report_url_allowed

ENDPOINT = "https://pegel.berlin/api/v1/jobs"
PARAMS = {"market": "berlin", "role": "software-engineering", "postedWithin": "7d", "page": 1, "pageSize": 12}
RECORD_CAP = 12
EMPLOYER_CAP = 6


@dataclass(frozen=True)
class PegelSelectedFixture:
    provider: str
    url: str = field(repr=False)
    attribution_url: str = field(repr=False)
    form_visible: bool
    source: str = "pegel"
    attribution: str = "Source: Pegel"
    region: str = "DE"


@dataclass(frozen=True)
class Diagnostic:
    report: dict
    selected: tuple[PegelSelectedFixture, ...] = field(default=(), repr=False)


def _report(status: str, *, index=0, records=0, employer=0, selected=0, forms=0, counts=None, raw_confirmed=False):
    return {
        "source": "pegel", "mode": "fixture_only", "scope": "DE/Berlin",
        "status": status, "index_requests": index, "raw_records": records,
        "raw_count_confirmed": raw_confirmed or index == 0,
        "employer_requests": employer, "fixture_strong_matches": selected,
        "fixture_visible_forms": forms, "dispositions": dict(sorted((counts or {}).items())),
        "delivery_authorized": False, "shared_production_quota_proven": False,
    }


def _unique_pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate response member")
        result[k] = v
    return result


class _BudgetedFixtureTransport(httpx.MockTransport):
    """No external transport constructor; count each actual fixture attempt."""

    def __init__(self, inner: httpx.MockTransport, cap: int):
        if type(inner) is not httpx.MockTransport or type(cap) is not int or cap not in {1, EMPLOYER_CAP}:
            raise ValueError("synthetic transport authority unavailable")
        self.attempts = 0
        super().__init__(self._send)
        self.inner, self.cap = inner, cap

    def _send(self, request):
        if (self.attempts >= self.cap or request.method != "GET" or request.url.scheme != "https"
                or request.url.port not in {None, 443}
                or request.url.userinfo or request.url.fragment
                or "authorization" in request.headers or "cookie" in request.headers
                or "proxy-authorization" in request.headers
                or (self.cap == 1 and request.url != httpx.URL(ENDPOINT, params=PARAMS))):
            raise httpx.RequestError("fixture request held", request=request)
        self.attempts += 1
        # No compressed/inflated body, no ambient cookie/auth and no automatic
        # redirects. The inner transport is still strictly synthetic.
        request.headers["Accept-Encoding"] = "identity"
        response = self.inner.handle_request(request)
        try:
            if self.cap == 1 and response.status_code == 429:
                # Exact index throttling does not depend on a usable body.
                # Return only transient status/Retry-After to existing settlement;
                # cookies, compressed/oversize content and all other headers stay held.
                return httpx.Response(429, headers=[("Retry-After", value)
                    for value in response.headers.get_list("retry-after")], request=request)
            lengths = response.headers.get_list("content-length")
            encodings = response.headers.get_list("content-encoding")
            if ("set-cookie" in response.headers or "content-range" in response.headers
                    or (encodings and encodings != ["identity"])
                    or (lengths and (len(lengths) != 1 or not lengths[0].isascii()
                        or not lengths[0].isdecimal() or len(lengths[0]) > 8
                        or int(lengths[0]) > MAX_RESPONSE_BYTES
                        or "transfer-encoding" in response.headers))):
                raise httpx.RequestError("fixture response held", request=request)
            if response.is_stream_consumed:
                data = response.content
                if len(data) > MAX_RESPONSE_BYTES:
                    raise httpx.RequestError("fixture body held", request=request)
            else:
                raw = bytearray()
                # Raw bytes only, bounded before accumulation; no decompression
                # or .read() which could materialize an arbitrary stream.
                for chunk in response.iter_raw(chunk_size=8192):
                    if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise httpx.RequestError("fixture body held", request=request)
                    raw.extend(chunk)
                data = bytes(raw)
            if lengths and len(data) != int(lengths[0]):
                raise httpx.RequestError("fixture body held", request=request)
            return httpx.Response(response.status_code, headers=response.headers, content=data)
        finally:
            response.close()



class PegelDiagnosticFixture:
    """Single invocation using existing exact employer verification, in memory."""

    def __init__(self):
        self._lock = Lock()
        self._used = False

    def run(self, *, enabled: bool = False, index_client: httpx.Client, employer_client: httpx.Client,
            now: datetime, fixture_session: PegelFixtureSession | None = None) -> Diagnostic:
        if (enabled is not True or type(now) is not datetime or now.tzinfo is None
                or not _fixture_client(index_client) or not _fixture_client(employer_client)
                or index_client is employer_client or index_client.follow_redirects or employer_client.follow_redirects
                or index_client.is_closed or employer_client.is_closed
                or (fixture_session is not None and type(fixture_session) is not PegelFixtureSession)):
            return Diagnostic(_report("authority_held"))
        with self._lock:
            if self._used:
                return Diagnostic(_report("already_consumed"))
            self._used = True
        report_counts = Counter()
        index_transport = _BudgetedFixtureTransport(index_client._transport, 1)
        employer_transport = _BudgetedFixtureTransport(employer_client._transport, EMPLOYER_CAP)
        raw = 0
        raw_confirmed = False
        selected: list[PegelSelectedFixture] = []
        permit = None
        try:
            us = load_us_brief()
            if us is None:
                return Diagnostic(_report("brief_held"))
            brief = _europe_rehearsal_brief(us, ("DE",))
            now = now.astimezone(UTC)
            if fixture_session is not None:
                # Explicit disposable authority only; never infer authority from
                # the report or duplicate a completed diagnostic in one session.
                if (fixture_session.ordinal != fixture_session.evidence.next_ordinal
                        or fixture_session.guard.clock() != now):
                    return Diagnostic(_report("shared_authority_held"))
                permit = fixture_session.reserve(index_client, fixture_session.guard.store, ENDPOINT, PARAMS)
                if permit is None:
                    return Diagnostic(_report("shared_authority_held"))
            with httpx.Client(transport=index_transport, trust_env=False) as client:
                result = client.get(ENDPOINT, params=PARAMS, follow_redirects=False, timeout=15)
                settled = fixture_session.settle(permit, result) if permit is not None else True
                if result.status_code != 200:
                    return Diagnostic(_report("rate_limited" if result.status_code == 429 else
                                              "market_not_public" if result.status_code == 404 else "index_response_held",
                                              index=index_transport.attempts))
                body = json.loads(result.content, object_pairs_hook=_unique_pairs, parse_constant=_reject_json_constant)
                rows = body.get("data") if type(body) is dict else None
                if type(rows) is not list:
                    raise ValueError("unknown record count")
                raw = len(rows)
                raw_confirmed = True
                # Count every actual record, even before shape/overrun holds.
                if raw > RECORD_CAP:
                    return Diagnostic(_report("record_overrun", index=index_transport.attempts, records=raw, raw_confirmed=raw_confirmed))
                page = body.get("pagination")
                version = body.get("publicationEligibilityVersion")
                if (type(version) is not int or version != 1 or type(page) is not dict
                        or any(type(page.get(k)) is not int for k in ("page", "pageSize", "totalCount", "totalPages"))
                        or page["page"] != 1 or page["pageSize"] != RECORD_CAP
                        or page["totalCount"] < raw or page["totalPages"] < int(raw > 0)
                        or page["totalCount"] < 0 or page["totalPages"] < 0):
                    return Diagnostic(_report("index_contract_held", index=index_transport.attempts, records=raw, raw_confirmed=raw_confirmed))
                if not settled:
                    return Diagnostic(_report("shared_response_held", index=index_transport.attempts, records=raw,
                                              raw_confirmed=raw_confirmed))
            leads = []
            for row in rows:
                try:
                    if type(row) is not dict:
                        report_counts["malformed_row"] += 1
                        continue
                    if not _software_title_hint(str(row.get("title") or "")):
                        report_counts["filtered_non_software"] += 1
                        continue
                    leads.append(normalize_pegel_row(row, market="berlin", publication_eligibility_version=version))
                except (ValueError, TypeError, KeyError, OverflowError):
                    report_counts["malformed_row"] += 1
            leads, dupes, _ = deduplicate_leads(leads)
            report_counts["duplicate"] += dupes
            # Protect two of the six fixture attempts for exact form probes.
            # New source identity remains Pegel, not a constructed HCL lead.
            # The existing helper's trusted fixture-only client gate remains
            # unchanged: use a normal MockTransport with one budgeted handler.
            with httpx.Client(transport=httpx.MockTransport(employer_transport.handle_request), trust_env=False) as employer:
                outcomes = []
                for lead in leads:
                    observed = verify_free_index_leads([lead], client=employer, now=now,
                                                      europe_brief=brief,
                                                      max_employer_requests=max(0, 4 - employer_transport.attempts))[0]
                    status = observed.verification_status
                    report_counts[status] += 1
                    if status in {"network_error", "malformed_response", "provider_error"}:
                        return Diagnostic(_report("employer_response_held", index=1, records=raw, raw_confirmed=raw_confirmed,
                                                  employer=employer_transport.attempts, counts=report_counts))
                    if status == "rate_limited":
                        return Diagnostic(_report("employer_rate_limited", index=1, records=raw, raw_confirmed=raw_confirmed,
                                                  employer=employer_transport.attempts, counts=report_counts))
                    outcomes.append(observed)
                run_status = "fixture_complete"
                for observed in outcomes:
                    status = observed.verification_status
                    if status != "fixture_strong_match" or observed.job is None:
                        continue
                    job = observed.job
                    proof = probe_application(job, employer, remaining_requests=EMPLOYER_CAP-employer_transport.attempts,
                                              retain_observed_form_url=True)
                    report_counts[proof.status] += 1
                    if proof.status in {"form_closed_signal"}:
                        continue
                    if proof.status == "form_request_held" or proof.status.startswith("form_http_"):
                        selected.clear()
                        return Diagnostic(_report("form_response_held", index=1, records=raw, raw_confirmed=raw_confirmed,
                                                  employer=employer_transport.attempts, counts=report_counts))
                    visible = proof.status == "visible_application_controls"
                    url = proof.form_url if visible else str(job.canonical_url)
                    if url is not None and private_report_url_allowed(job.source, url):
                        selected.append(PegelSelectedFixture(job.source, url, observed.attribution_url, visible))
                    if proof.status == "form_rate_limited":
                        run_status = "form_rate_limited"
                        break
            # No generic private-report encoder/receiver is widened here.
            # Selected rows stay private in memory; only the aggregate is public.
            unique = {(row.provider, row.url): row for row in selected}
            selected = list(unique.values())
            return Diagnostic(_report(run_status, index=1, records=raw, raw_confirmed=raw_confirmed, employer=employer_transport.attempts,
                                      selected=len(selected), forms=sum(x.form_visible for x in selected),
                                      counts=report_counts), tuple(selected))
        except Exception:  # noqa: BLE001 - fail closed without raw provider response or credentials.
            return Diagnostic(_report("fixture_error_held", index=index_transport.attempts, records=raw, raw_confirmed=raw_confirmed,
                                      employer=employer_transport.attempts))
        finally:
            if permit is not None:
                # Transport loss or pre-parser failure consumes the observation,
                # retaining its reserved maximum and prohibiting replacement.
                fixture_session.hold_unknown(permit)


def main() -> int:
    parser = argparse.ArgumentParser(description="Prospective isolated Pegel diagnostic; live issuer unavailable")
    parser.add_argument("--pegel-isolated-check", action="store_true")
    parser.parse_args()
    # There is no authenticated one-shot hosted carrier or real transport
    # constructor. An explicit CLI flag alone is not authority.
    print(json.dumps(_report("authority_held"), sort_keys=True))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
