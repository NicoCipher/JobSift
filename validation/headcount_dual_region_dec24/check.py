"""One-off, read-only dual-region check. Never import as a production runner."""
import base64
import json
import os
import tempfile
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.domain.models import Job, SearchBrief
from job_scout.europe_brief_policy import EUROPE_CLIENT_ID, approved_europe_brief
from job_scout.headcountlabs import (
    HEADCOUNTLABS_ATTRIBUTION,
    HeadcountLabsDiscovery,
    load_us_brief,
    resolve_api_key,
)
from job_scout.headcountlabs_verify import verify_and_route_leads
from job_scout.storage.source_discovery import SourceDiscoveryStore
from job_scout.storage.sqlite import SQLiteRepository

MAX_RECORDS = 25
MAX_EMPLOYER = 15
EU_COUNTRIES = ["Germany", "Poland", "United Kingdom"]


class GuardedTransport(httpx.BaseTransport):
    def __init__(self, inner, *, hcl=False):
        self.inner = inner
        self.hcl = hcl
        self.calls = 0
        self.requested_records = 0

    def handle_request(self, request):
        host = request.url.host
        if request.method != "GET" or request.url.scheme != "https":
            raise httpx.RequestError("read-only HTTPS required", request=request)
        if self.hcl:
            if host != "api.headcountlabs.com" or request.url.path not in (
                    "/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"):
                raise httpx.RequestError("unapproved API route", request=request)
            if request.url.path == "/v1/jobs":
                limit = int(request.url.params.get("limit", "0"))
                if limit < 1 or self.requested_records + limit > MAX_RECORDS:
                    raise httpx.RequestError("isolated record budget", request=request)
                self.requested_records += limit
        else:
            if self.calls >= MAX_EMPLOYER:
                raise httpx.RequestError("isolated employer budget", request=request)
            if (host not in {
                "boards-api.greenhouse.io", "job-boards.greenhouse.io", "boards.greenhouse.io",
                "api.smartrecruiters.com", "jobs.smartrecruiters.com", "jobs.lever.co",
                "jobs.eu.lever.co", "api.lever.co", "api.eu.lever.co", "apply.workable.com",
            } and not host.endswith(".myworkdayjobs.com")):
                raise httpx.RequestError("unapproved employer host", request=request)
        self.calls += 1
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()


class FormProbe(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_form = False
        self.email = self.first = self.last = self.resume = self.submit = False
        self.proven = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.in_form = True
            self.email = self.first = self.last = self.resume = self.submit = False
        elif self.in_form and tag in ("input", "button"):
            name = (a.get("name") or a.get("id") or "").lower().replace("-", "_")
            kind = (a.get("type") or "").lower()
            if "disabled" in a or kind == "hidden":
                return
            self.email |= kind == "email" or name in ("email", "email_address")
            self.first |= "first_name" in name or "firstname" in name or name == "given_name"
            self.last |= "last_name" in name or "lastname" in name or name == "family_name"
            self.resume |= kind == "file" and ("resume" in name or "cv" in name)
            self.submit |= kind == "submit"

    def handle_endtag(self, tag):
        if tag == "form" and self.in_form:
            self.proven |= self.email and self.submit and ((self.first and self.last) or self.resume)
            self.in_form = False


def form_check(client, job, link, transport):
    if transport.calls >= MAX_EMPLOYER:
        return "budget_held"
    parts = urlsplit(link)
    if parts.scheme != "https" or str(job.source_job_id).lower() not in parts.path.lower():
        return "exact_form_route_unproven"
    try:
        response = client.get(link, follow_redirects=False)
    except httpx.RequestError:
        return "form_request_held"
    if response.status_code != 200:
        return f"form_http_{response.status_code}"
    if "text/html" not in response.headers.get("content-type", "").lower():
        return "form_html_unproven"
    # Exact response, no redirect, no submission. JS-only forms remain held.
    parser = FormProbe()
    parser.feed(response.text[:2_000_000])
    return "visible_application_controls" if parser.proven else "form_controls_unproven"


def run_check(key, hcl_inner, employer_inner):
    report = {
        "attribution": HEADCOUNTLABS_ATTRIBUTION,
        "scope": {"us": ["United States"], "eu_rehearsal": EU_COUNTRIES},
        "production_writes": False, "regions": {}, "links": [],
    }
    hcl = GuardedTransport(hcl_inner, hcl=True)
    employer = GuardedTransport(employer_inner)
    with tempfile.TemporaryDirectory(prefix="jobsift-isolated-") as tmp:
        root = Path(tmp)
        repo = SQLiteRepository(root / "disposable.sqlite3")
        us = load_us_brief()
        assert us is not None
        data = us.model_dump(mode="json")
        data["client_id"] = EUROPE_CLIENT_ID
        data["target_market"]["countries"] = EU_COUNTRIES
        eu = SearchBrief.model_validate(data)
        assert approved_europe_brief(eu)
        leads = {"us": [], "eu": []}

        def collect(found, brief, observed_at):
            region = "us" if brief and brief.client_id == us.client_id else "eu"
            leads[region].extend(found)
            return {}

        with httpx.Client(transport=hcl, timeout=25, follow_redirects=False) as hc, \
                httpx.Client(transport=employer, timeout=15, follow_redirects=False) as ec:
            discovery = HeadcountLabsDiscovery(
                hc, SourceDiscoveryStore(repo), api_key=key, enabled=True,
                max_records_per_run=MAX_RECORDS, max_requests_per_run=12,
                us_brief=us, eu_brief=eu, allow_unconfigured_europe=False,
                lead_handler=collect,
            )
            now = datetime.now(UTC)
            raw = discovery.discover(base_target_identities=set(), observed_at=now)
            report["api_status"] = raw.get("status")
            report["api_reason"] = raw.get("reason")
            report["api_records"] = raw.get("records_consumed", 0)
            report["api_requests"] = hcl.calls
            report["requested_records_ceiling"] = hcl.requested_records
            if report["api_records"] > MAX_RECORDS:
                raise RuntimeError("provider exceeded approved record ceiling")

            selected = []
            for region, brief in (("us", us), ("eu", eu)):
                r = verify_and_route_leads(
                    leads[region], repository=repo, brief=brief, now=now,
                    client=ec, max_employer_requests=6,
                    destination=root / f"{region}.csv",
                    idempotency_key=f"dec24-isolated-{region}",
                )
                report["regions"][region] = {
                    "indexed_leads": len(leads[region]),
                    "official_verified": r["verified_at_employer"],
                    "eligible_review": r["selected_for_review"],
                    "dispositions": r["dispositions"],
                    "deferred_counts": r["deferred_counts"],
                }
                for job_id in r["selected_job_ids"]:
                    with repo.connect() as c:
                        row = c.execute("SELECT payload_json FROM jobs WHERE id=?", (job_id,)).fetchone()
                    if row:
                        selected.append((region, Job.model_validate_json(row["payload_json"])))
            checked = set()
            for region, job in selected:
                identity = (job.source, job.source_board_id, job.source_job_id)
                if identity in checked:
                    continue
                checked.add(identity)
                link = str(job.apply_url or job.canonical_url)
                result = form_check(ec, job, link, employer)
                report["links"].append({
                    "region": region, "source": job.source, "company": job.company,
                    "title": job.title, "published_at": job.posted_at.isoformat() if job.posted_at else None,
                    "url": link, "application_form": result,
                })
            report["employer_requests"] = employer.calls
    return report


def emit(report):
    public = serialization.load_pem_public_key(
        Path(__file__).with_name("public.pem").read_bytes())
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, json.dumps(report).encode(), None)
    wrapped = public.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                               algorithm=hashes.SHA256(), label=None))
    envelope = {name: base64.b64encode(value).decode() for name, value in
                (("key", wrapped), ("nonce", nonce), ("ciphertext", ciphertext))}
    print("JOBSIFT_ISOLATED_REPORT_V1=" + json.dumps(envelope, separators=(",", ":")))


if __name__ == "__main__":
    key = resolve_api_key(None)
    if not key:
        emit({"status": "missing_api_key", "production_writes": False,
              "api_records": 0, "employer_requests": 0})
        raise SystemExit(1)
    try:
        emit(run_check(key, httpx.HTTPTransport(retries=0), httpx.HTTPTransport(retries=0)))
    except Exception as exc:  # noqa: BLE001 - sealed failure, never log provider responses
        # No provider body or raw exception text in a public CI log.
        emit({"status": "failed", "error_type": type(exc).__name__,
              "usage_uncertain": True, "production_writes": False})
        raise SystemExit(1)
