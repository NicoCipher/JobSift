"""One approved isolated check using the exact main regional rehearsal."""
import base64
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from job_scout.domain.models import Job
from job_scout.headcountlabs import HEADCOUNTLABS_USER_AGENT, load_us_brief, resolve_api_key
from job_scout.headcountlabs_verify import (
    _USER_AGENT,
    _europe_rehearsal_brief,
    _run_dual_region_rehearsal,
)
from job_scout.storage.sqlite import SQLiteRepository

MAX_RECORDS = 25
MAX_EMPLOYER = 15


class GuardedTransport(httpx.BaseTransport):
    def __init__(self, inner, *, hcl=False):
        self.inner = inner
        self.hcl = hcl
        self.calls = 0
        self.requested_records = 0
        self.stopped = False

    def handle_request(self, request):
        host = request.url.host
        if request.method != "GET" or request.url.scheme != "https" or self.stopped:
            raise httpx.RequestError("read-only bounded HTTPS required", request=request)
        if self.hcl:
            if self.calls >= 12 or host != "api.headcountlabs.com" or request.url.path not in (
                "/v1/usage/analytics", "/v1/jobs/count", "/v1/jobs"
            ):
                raise httpx.RequestError("unapproved API route", request=request)
            if request.url.path == "/v1/jobs":
                limit = int(request.url.params.get("limit", "0"))
                if limit < 1 or self.requested_records + limit > MAX_RECORDS:
                    raise httpx.RequestError("isolated record budget", request=request)
                self.requested_records += limit
        else:
            if self.calls >= MAX_EMPLOYER:
                raise httpx.RequestError("isolated employer budget", request=request)
            if "authorization" in request.headers or (host not in {
                "boards-api.greenhouse.io", "job-boards.greenhouse.io", "boards.greenhouse.io",
                "api.smartrecruiters.com", "jobs.smartrecruiters.com", "jobs.lever.co",
                "jobs.eu.lever.co", "api.lever.co", "api.eu.lever.co", "apply.workable.com",
            } and not host.endswith(".myworkdayjobs.com")):
                raise httpx.RequestError("unapproved employer host", request=request)
        self.calls += 1
        response = self.inner.handle_request(request)
        if response.status_code == 429 or (response.status_code == 403 and "retry-after" in response.headers):
            self.stopped = True
        return response

    def close(self):
        self.inner.close()


def run_check(key, hcl_inner, employer_inner):
    hcl = GuardedTransport(hcl_inner, hcl=True)
    employer = GuardedTransport(employer_inner)
    with tempfile.TemporaryDirectory(prefix="jobsift-form-followup-") as tmp:
        root = Path(tmp)
        repo = SQLiteRepository(root / "disposable.sqlite3")
        us = load_us_brief()
        assert us is not None
        eu = _europe_rehearsal_brief(us, ("DE", "PL", "GB"))
        with httpx.Client(transport=hcl, timeout=25, follow_redirects=False, trust_env=False,
                          headers={"User-Agent": HEADCOUNTLABS_USER_AGENT}) as hc, \
                httpx.Client(transport=employer, timeout=15, follow_redirects=False, trust_env=False,
                             headers={"User-Agent": _USER_AGENT}) as ec:
            report = _run_dual_region_rehearsal(
                repository=repo, directory=root, us_brief=us, eu_brief=eu,
                hcl_client=hc, ats_client=ec, api_key=key, now=datetime.now(UTC),
                max_records=MAX_RECORDS, max_employer_requests=MAX_EMPLOYER,
                check_application_forms=True,
            )
        report["actual_transport_employer_requests"] = employer.calls
        report["actual_transport_api_requests"] = hcl.calls
        report["requested_records_ceiling"] = hcl.requested_records
        report["links"] = []
        with repo.connect() as connection:
            for region, result in report["regions"].items():
                for item in result.get("application_proof_postings", []):
                    rows = connection.execute(
                        "SELECT payload_json FROM jobs WHERE source=? AND source_job_id=?",
                        (item["source"], item["posting_id"]),
                    ).fetchall()
                    if len(rows) != 1:
                        report["links"].append({"region": region, "source": item["source"], "application_form": "identity_ambiguous_or_missing"})
                        continue
                    job = Job.model_validate_json(rows[0]["payload_json"])
                    report["links"].append({
                        "region": region, "source": job.source, "company": job.company,
                        "title": job.title, "published_at": job.posted_at.isoformat() if job.posted_at else None,
                        "url": str(job.apply_url or job.canonical_url), "application_form": item["status"],
                    })
        return report


def emit(report):
    public = serialization.load_pem_public_key(Path(__file__).with_name("public.pem").read_bytes())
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
        emit({"status": "missing_api_key", "production_writes": False, "api_records": 0, "employer_requests": 0})
        raise SystemExit(1)
    try:
        report = run_check(key, httpx.HTTPTransport(retries=0), httpx.HTTPTransport(retries=0))
        emit(report)
        if report["status"] not in {"success", "bounded_complete"}:
            raise SystemExit(1)
    except Exception as exc:  # noqa: BLE001 - do not expose provider responses or credentials
        emit({"status": "failed", "error_type": type(exc).__name__,
              "usage_uncertain": True, "production_writes": False})
        raise SystemExit(1)
