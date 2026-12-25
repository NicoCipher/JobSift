"""One-shot isolated YubHub contract and employer-proof fixture; no live issuer."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import Literal

import httpx

from job_scout.application_proof import probe_application
from job_scout.free_job_indexes import (
    MAX_RESPONSE_BYTES,
    _fixture_client,
    _software_title_hint,
    deduplicate_leads,
    normalize_yubhub_row,
    verify_free_index_leads,
)
from job_scout.headcountlabs import load_us_brief
from job_scout.private_link_report import private_report_url_allowed
from job_scout.yubhub_fixture_session import YubHubFixtureSession

ENDPOINT = "https://api.yubhub.co/search"
QUERY = {"q": "software engineer", "arrangement": "remote", "country": "US", "page": 1}
SCHEMA_CAP = 1
PROOF_CAP = 12
EMPLOYER_CAP = 6
_FIELDS = ("id", "title", "company", "location", "work_arrangement", "source_url", "enriched_at")


@dataclass(frozen=True)
class YubSelectedFixture:
    provider: str
    region: str
    url: str = field(repr=False)
    attribution_url: str = field(repr=False)
    attribution: str
    source: str = "yubhub"
    form_visible: bool = True


@dataclass(frozen=True)
class Diagnostic:
    report: dict
    selected: tuple[YubSelectedFixture, ...] = field(default=(), repr=False)


def _report(mode, status, *, index=0, records=0, employer=0, strong=0, forms=0, shape=None, counts=None, raw_known=False):
    return {
        "source": "yubhub", "mode": mode, "scope": "US", "status": status,
        "index_requests": index, "raw_records": records, "raw_record_count_known": raw_known,
        "employer_requests": employer,
        "fixture_strong_matches": strong, "fixture_visible_forms": forms,
        "schema_version": "not_documented",
        "partial_shape_counts": shape or {}, "dispositions": dict(sorted((counts or {}).items())),
        "delivery_authorized": False, "shared_production_quota_proven": False,
    }


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response member")
        result[key] = value
    return result


def _shape(rows):
    # Only fixed field/type counters; never arbitrary keys, URLs, values or payloads.
    result = Counter()
    for row in rows:
        if type(row) is not dict:
            result["non_object"] += 1
            continue
        result["object"] += 1
        for key in _FIELDS:
            value = row.get(key)
            if key not in row:
                kind = "missing"
            elif value is None:
                kind = "null"
            elif type(value) is str:
                kind = "string"
            elif type(value) is int:
                kind = "integer"
            else:
                kind = "other"
            result[f"{key}_{kind}"] += 1
    return dict(sorted(result.items()))


class _BudgetedFixture:
    """Trusted synthetic handler only, no external transport or live credentials."""

    def __init__(self, inner, cap, *, expected_url=None):
        if (type(inner) is not httpx.MockTransport or type(cap) is not int or cap not in {0, 1, EMPLOYER_CAP}
                or (cap == 1 and (type(expected_url) is not httpx.URL
                    or expected_url not in tuple(httpx.URL(ENDPOINT, params={**QUERY, "perPage": n})
                                                for n in (SCHEMA_CAP, PROOF_CAP))))
                or (cap != 1 and expected_url is not None)):
            raise ValueError("synthetic transport authority unavailable")
        self.inner, self.cap, self.attempts = inner, cap, 0
        self.expected_url = expected_url
        self.rate_limited = False
        self.rate_response = None

    def send(self, request):
        if (self.attempts >= self.cap or self.rate_limited or request.method != "GET"
                or request.url.scheme != "https" or request.url.port not in {None, 443}
                or request.url.userinfo or request.url.fragment
                or (self.expected_url is not None and request.url != self.expected_url)
                or any(k in request.headers for k in ("authorization", "cookie", "proxy-authorization"))):
            raise httpx.RequestError("fixture request held", request=request)
        self.attempts += 1
        request.headers["Accept-Encoding"] = "identity"
        response = self.inner.handle_request(request)
        try:
            if response.status_code == 429 or (response.status_code == 403 and "retry-after" in response.headers):
                self.rate_limited = True
                # Exact response status/Retry-After is independent of body
                # validity. Retain only this transient synthetic rate signal.
                self.rate_response = httpx.Response(response.status_code,
                    headers=[("Retry-After", value) for value in response.headers.get_list("retry-after")],
                    request=request)
            lengths = response.headers.get_list("content-length")
            encodings = response.headers.get_list("content-encoding")
            if ("set-cookie" in response.headers or "content-range" in response.headers
                    or (encodings and encodings != ["identity"])
                    or (lengths and (len(lengths) != 1 or not lengths[0].isascii()
                        or not lengths[0].isdecimal() or len(lengths[0]) > 8
                        or int(lengths[0]) > MAX_RESPONSE_BYTES or "transfer-encoding" in response.headers))):
                raise httpx.RequestError("fixture response held", request=request)
            if response.is_stream_consumed:
                data = response.content
                if len(data) > MAX_RESPONSE_BYTES:
                    raise httpx.RequestError("fixture body held", request=request)
            else:
                raw = bytearray()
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


class YubHubDiagnosticFixture:
    """Exactly one fixture invocation; independently authorized hosted carrier absent."""

    def __init__(self):
        self._lock = Lock()
        self._used = False

    def run(self, *, mode: Literal["schema", "proof"], enabled: bool = False,
            index_client: httpx.Client, employer_client: httpx.Client, now: datetime,
            fixture_session: YubHubFixtureSession | None = None) -> Diagnostic:
        if (type(mode) is not str or mode not in ("schema", "proof") or enabled is not True
                or type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None
                or not _fixture_client(index_client) or not _fixture_client(employer_client)
                or index_client is employer_client or index_client.follow_redirects or employer_client.follow_redirects
                or index_client.is_closed or employer_client.is_closed
                or (fixture_session is not None and type(fixture_session) is not YubHubFixtureSession)):
            return Diagnostic(_report("fixture_only", "authority_held"))
        with self._lock:
            if self._used:
                return Diagnostic(_report(mode, "already_consumed"))
            self._used = True

        cap = SCHEMA_CAP if mode == "schema" else PROOF_CAP
        index = _BudgetedFixture(index_client._transport, 1,
            expected_url=httpx.URL(ENDPOINT, params={**QUERY, "perPage": cap}))
        employer = _BudgetedFixture(employer_client._transport, EMPLOYER_CAP if mode == "proof" else 0)
        raw = 0
        raw_known = False
        shape = {}
        counts = Counter()
        permit = None

        def result(status, *, strong=0, selected=()):
            return Diagnostic(_report(mode, status, index=index.attempts, records=raw,
                employer=employer.attempts, strong=strong, forms=len(selected),
                shape=shape, counts=counts, raw_known=raw_known), tuple(selected))

        try:
            # No employer work, matcher load or private links in schema-only mode.
            brief = load_us_brief() if mode == "proof" else None
            if mode == "proof" and brief is None:
                return result("brief_held")
            params = {**QUERY, "perPage": cap}
            if fixture_session is not None:
                if (fixture_session.ordinal != fixture_session.evidence.next_ordinal
                        or fixture_session.guard.clock() != now):
                    return result("shared_authority_held")
                permit = fixture_session.reserve(index_client, fixture_session.guard.store, ENDPOINT, params, region="us")
                if permit is None:
                    return result("shared_authority_held")
            with httpx.Client(transport=httpx.MockTransport(index.send), trust_env=False) as client:
                response = client.get(ENDPOINT, params=params, follow_redirects=False, timeout=15)
            settled = fixture_session.settle(permit, response) if permit is not None else True
            if response.status_code != 200:
                return result("rate_limited" if index.rate_limited else "index_response_held")
            def invalid_constant(_value):
                raise ValueError("ambiguous fixture response")

            body = json.loads(response.content, object_pairs_hook=_unique_pairs, parse_constant=invalid_constant)
            wrapper = body.get("data") if type(body) is dict else None
            rows = wrapper.get("jobs") if type(wrapper) is dict else None
            if type(rows) is not list:
                return result("index_contract_held")
            raw = len(rows)
            raw_known = True
            if raw > cap:
                return result("record_overrun")
            if not settled:
                return result("shared_response_held")
            shape = _shape(rows)
            if mode == "schema":
                return result("partial_schema_observed" if raw else "empty_schema_observation")

            leads = []
            for row in rows:
                if type(row) is not dict:
                    counts["malformed_row"] += 1
                    continue
                if not _software_title_hint(str(row.get("title") or "")):
                    counts["filtered_non_software"] += 1
                    continue
                try:
                    leads.append(normalize_yubhub_row(row, region="us", feed_url=ENDPOINT))
                except (TypeError, ValueError, KeyError, OverflowError):
                    counts["malformed_row"] += 1
            leads, duplicates, _ = deduplicate_leads(leads)
            counts["duplicate"] += duplicates
            selected = []
            strong = []
            closed = 0
            # Existing verifier/matcher and independent form probe, with one
            # physical attempt counter. Reserve two attempts for visible forms.
            with httpx.Client(transport=httpx.MockTransport(employer.send), trust_env=False) as client:
                for lead in leads:
                    observed = verify_free_index_leads([lead], client=client, us_brief=brief,
                        now=now.astimezone(UTC), max_employer_requests=max(0, 4-employer.attempts))[0]
                    counts[observed.verification_status] += 1
                    if employer.rate_limited or observed.verification_status == "rate_limited":
                        return result("employer_rate_limited")
                    if observed.verification_status in {"network_error", "malformed_response", "provider_error"}:
                        return result("employer_response_held")
                    if observed.verification_status == "fixture_strong_match" and observed.job is not None:
                        strong.append(observed)
                for observed in strong:
                    job = observed.job
                    proof = probe_application(job, client, remaining_requests=EMPLOYER_CAP-employer.attempts,
                        retain_observed_form_url=True)
                    counts[proof.status] += 1
                    if proof.status == "form_closed_signal":
                        closed += 1
                        continue
                    if employer.rate_limited or proof.status == "form_rate_limited":
                        return result("form_rate_limited", strong=len(strong)-closed)
                    if proof.status == "form_request_held" or proof.status.startswith("form_http_"):
                        return result("form_response_held", strong=len(strong)-closed)
                    if (proof.status == "visible_application_controls" and proof.form_url is not None
                            and observed.attribution_text == "Data by YubHub"
                            and private_report_url_allowed(job.source, proof.form_url)):
                        selected.append(YubSelectedFixture(job.source, "us", proof.form_url,
                            observed.attribution_url, observed.attribution_text))
            unique = {(row.provider, row.url): row for row in selected}
            return result("fixture_complete", strong=len(strong)-closed, selected=tuple(unique.values()))
        except Exception:  # noqa: BLE001 - no raw errors, payload, URL or credential output
            if permit is not None:
                if index.rate_response is not None:
                    fixture_session.settle(permit, index.rate_response)
                fixture_session.hold_unknown(permit)
            return result("rate_limited" if index.rate_limited else "fixture_error_held")


def main() -> int:
    parser = argparse.ArgumentParser(description="YubHub isolated diagnostic; authenticated live carrier unavailable")
    parser.add_argument("--yubhub-isolated-check", choices=("schema", "proof"))
    parser.parse_args()
    print(json.dumps(_report("fixture_only", "authority_held"), sort_keys=True))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
