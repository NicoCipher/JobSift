"""One fixed, unverified public Breezy lead: diagnostic only, never publication proof."""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from job_scout.breezy_identity import (
    breezy_structured_identity_matches,
    exact_breezy_coordinates,
    is_documented_breezy_tracking_url,
)
from job_scout.breezy_private_review import observe_exact_breezy_review
from job_scout.headcountlabs import load_us_brief
from job_scout.scoped_provider_requests import public_cookie_jar

_POSTING_URL = "https://kreative-technologies-llc.breezy.hr/p/47b87be84870-senior-software-engineer"
_REMOTE_ENV = ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "NEON_DATABASE_URL", "DATABASE_URL")


def _url_structure(value, url):
    if value is None:
        return "absent"
    if not isinstance(value, str):
        return "non_string"
    if value == url:
        return "exact"
    if is_documented_breezy_tracking_url(value, url):
        return "documented_tracking_url"
    identity = exact_breezy_coordinates(value)
    if identity is None:
        # Diagnostic categorization only: no acceptance or URL reconstruction.
        if not value or len(value) > 512 or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in value):
            return "unrecognized"
        try:
            parsed = urlsplit(value)
            if not parsed.scheme and not parsed.netloc:
                return "relative_url"
            expected = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != expected.netloc:
                return "foreign_origin"
            return "same_host_unsupported_url"
        except ValueError:
            return "unrecognized"
    if identity == exact_breezy_coordinates(url):
        return "same_coordinate_different_url"
    return "different_coordinate"


def describe_structure(page, url):
    """Fixed enum vocabulary only; never emit a document field or coordinate."""
    count = "none" if not page.jobs else "one" if len(page.jobs) == 1 else "multiple"
    canonical = (
        "absent" if not page.canonical else
        "multiple" if len(page.canonical) != 1 else
        "missing_href" if page.canonical[0] is None else
        _url_structure(page.canonical[0], url)
    )
    result = {
        "structured_job_count": count,
        "structured_job_complete": page.chunk is None,
        "document_has_base": page.has_base,
        "canonical": canonical,
        "identifier": "not_evaluated",
        "structured_url": "not_evaluated",
        "identity_gate_passes": False,
    }
    if count != "one" or page.chunk is not None:
        return result
    detail = page.jobs[0]
    raw = detail.get("identifier")
    if raw is None:
        identifier = "absent"
    elif not isinstance(raw, dict):
        identifier = "non_object"
    elif not isinstance(raw.get("value"), str):
        identifier = "value_missing_or_non_string"
    elif raw["value"] == exact_breezy_coordinates(url)[1]:
        identifier = "exact"
    else:
        identifier = "different_value"
    structured_url = _url_structure(detail.get("url"), url)
    result.update(
        identifier=identifier, structured_url=structured_url,
        identity_gate_passes=breezy_structured_identity_matches(
            raw, detail.get("url"), page.canonical, url=url, has_base=page.has_base,
        ),
    )
    return result


def run_identity_structure(*, client_factory=None):
    if any(os.environ.get(name) for name in _REMOTE_ENV):
        raise ValueError("remote database environment not permitted")
    brief = load_us_brief()
    if brief is None:
        raise ValueError("disposable evidence scope unavailable")
    result = {"mode": "breezy_identity_structure", "request_cap": 1, "production_writes": False,
              "external_requests": 0}
    factory = client_factory or httpx.Client
    # New stateless client: no env credentials, proxy, redirects or transport retries.
    with factory(trust_env=False, follow_redirects=False, auth=None,
                 timeout=httpx.Timeout(12.0), cookies=public_cookie_jar()) as client:
        def capture(page):
            result["structure"] = describe_structure(page, _POSTING_URL)

        def reason(code):
            result["first_failure"] = code

        status, _, requests = observe_exact_breezy_review(
            posting_url=_POSTING_URL, brief=brief, now=datetime.now(UTC), client=client,
            publication_boards=frozenset({"kreative-technologies-llc"}),
            capture_structure=capture, diagnostic=reason,
        )
        result.update(status=status, external_requests=requests)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixed-kreative-identity", action="store_true", required=True)
    parser.parse_args()
    try:
        print(json.dumps(run_identity_structure(), sort_keys=True))
    except (ValueError, RuntimeError):
        parser.error("disposable identity structure rejected or failed")


if __name__ == "__main__":
    main()
