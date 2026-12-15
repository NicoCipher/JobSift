"""Private, opt-in operator entry for checking an approved Instacart link."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path

from validation.reviewed_greenhouse_manifest_v1 import application, automatic, manifest

_INSTACART = {
    "schema": "greenhouse-employer-automatic-review-v1",
    "employer_host": "www.instacart.careers",
    "employer_path": "/job",
    "board": "instacart",
    "application_host": "job-boards.greenhouse.io",
}
_MAX_APPROVAL = timedelta(minutes=30)


def review_link(job_id: str, policy: Path, approved_sha256: str) -> dict:
    """Check the exact Instacart pair without reading or writing job records."""
    if not re.fullmatch(r"[1-9][0-9]{0,11}", job_id):
        raise ValueError("enter only the numeric Instacart job ID")
    if not manifest._sha(approved_sha256):
        raise ValueError("a pin from the independent approval is required")
    try:
        raw = application._read_private_file(policy)
    except OSError as error:
        raise ValueError("could not read the private approval file") from error
    if not compare_digest(sha256(raw).hexdigest(), approved_sha256):
        raise ValueError("the private approval file does not match its independent pin")
    data = manifest._fields(
        manifest._json(raw),
        "schema approved_at expires_at employer_host employer_path owner_ip "
        "board application_host application_ip",
        "private approval",
    )
    if any(data[key] != value for key, value in _INSTACART.items()):
        raise ValueError("only the reviewed Instacart careers route is supported")
    approved_at = manifest._utc(data["approved_at"], "approval")
    expiry = manifest._utc(data["expires_at"], "expiry")
    now = datetime.now(UTC)
    if not approved_at <= now < expiry <= approved_at + _MAX_APPROVAL:
        raise ValueError("Instacart approval is expired or exceeds 30 minutes")
    try:
        result = asyncio.run(automatic.check_employer_job_for_review(raw, approved_sha256, job_id))
    except ValueError as error:
        raise ValueError("the official pages could not be verified for this job") from error
    return {
        "status": "review_candidate",
        "source": result["source"],
        "review_key": result["review_key"],
        "apply_url": result["apply_url"],
        "duplicate_check": "not_checked",
    }
