"""Jobs Every Hour (JEH) MCP ``get_job`` resolver contract and strict validator.

Verified live metadata from ``https://jobseveryhour.com/mcp`` (2026-12-26,
metadata-only ``initialize`` + ``tools/list``; zero job calls consumed):
- Server: ``jobs`` ("Jobs Every Hour" v1.1.0), stateless Streamable HTTP,
  protocol ``2025-03-26``, no auth key, ``Mcp-Session-Id: None``.
- Tool: ``get_job`` (``readOnlyHint: true``, ``destructiveHint: false``,
  ``openWorldHint: true``).
- Exact ``inputSchema``:
  ``{"type": "object", "properties": {"job": {"type": "string"}}, "required": ["job"]}``
  where ``job`` is the job's slug or ``https://jobseveryhour.com/job/{slug}/`` URL.
- ``outputSchema``: **NOT declared** by the server. Therefore, the exact JSON
  field name inside ``tools/call`` responses and any MCP-specific rate limit
  remain unproved until one bounded authorized ``get_job`` capture is approved.

This module never performs live network calls and never guesses prose links or
accepts intermediary ``jobseveryhour.com`` URLs as official employer URLs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from job_scout.exact_core_posting import CORE_DETAIL_PROVIDERS
from job_scout.free_job_indexes import (
    FREE_INDEX_SPECS,
    JEH_BASE,
    FreeIndexLead,
    _classify_official_url,
    _is_intermediary_url,
    _looks_europe_location,
    _safe_http_url,
)

JEH_MCP_ENDPOINT = "https://jobseveryhour.com/mcp"
JEH_MCP_SERVER_NAME = "jobs"
JEH_MCP_SERVER_VERSION = "1.1.0"
JEH_MCP_PROTOCOL_VERSION = "2025-03-26"
JEH_MCP_TOOL_NAME = "get_job"
JEH_MCP_INPUT_KEY = "job"
JEH_MCP_OUTPUT_SCHEMA_PROVED = False
JEH_MCP_RATE_LIMIT_PROVED = False

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,199}$")
_EXPLICIT_APPLY_KEYS = ("apply_url", "employer_url", "applyUrl", "source_url")


@dataclass(frozen=True)
class JehResolutionResult:
    """Strict result of attempting to extract one official employer URL from JEH MCP."""

    job_ref: str
    status: str  # resolved_candidate | resolver_error | unproved_output_schema | ambiguous_employer_url | intermediary_only | invalid_employer_url
    employer_url: str | None = None
    source_key: str | None = None
    output_schema_proved: bool = JEH_MCP_OUTPUT_SCHEMA_PROVED
    error: str | None = None


def validate_jeh_job_ref(job_ref: str) -> str | None:
    """Accept only a clean JEH job slug or canonical ``https://jobseveryhour.com/job/{slug}/`` URL."""
    if type(job_ref) is not str:
        return None
    cleaned = job_ref.strip()
    if not cleaned:
        return None
    if _SLUG_RE.fullmatch(cleaned):
        return cleaned
    parts = urlsplit(cleaned)
    if (
        parts.scheme != "https"
        or parts.netloc != "jobseveryhour.com"
        or parts.query
        or parts.fragment
    ):
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) == 2 and segments[0] == "job" and _SLUG_RE.fullmatch(segments[1]):
        return f"{JEH_BASE}/job/{segments[1]}/"
    return None


def build_jeh_get_job_rpc(job_ref: str, *, request_id: int = 1) -> dict[str, Any]:
    """Build the exact proved JSON-RPC 2.0 ``tools/call`` payload for JEH ``get_job``."""
    validated = validate_jeh_job_ref(job_ref)
    if validated is None:
        raise ValueError("invalid JEH job slug or canonical job URL")
    if type(request_id) is not int or request_id < 1:
        raise ValueError("invalid JSON-RPC request_id")
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {
            "name": JEH_MCP_TOOL_NAME,
            "arguments": {JEH_MCP_INPUT_KEY: validated},
        },
    }


def extract_jeh_apply_url_from_mcp_result(
    job_ref: str,
    rpc_response: Mapping[str, Any],
) -> JehResolutionResult:
    """Extract a single unambiguous official employer URL from a structured MCP ``get_job`` response.

    Refuses to guess URLs from unstructured text because JEH's ``tools/list`` does not
    declare an ``outputSchema``.
    """
    validated = validate_jeh_job_ref(job_ref)
    if validated is None:
        return JehResolutionResult(job_ref=str(job_ref), status="invalid_employer_url", error="invalid_job_ref")
    if not isinstance(rpc_response, Mapping):
        return JehResolutionResult(job_ref=validated, status="resolver_error", error="non_object_response")
    if rpc_response.get("error") is not None:
        return JehResolutionResult(job_ref=validated, status="resolver_error", error="jsonrpc_error")
    result = rpc_response.get("result")
    if not isinstance(result, Mapping):
        return JehResolutionResult(job_ref=validated, status="unproved_output_schema", error="missing_result")
    if result.get("isError") is True:
        return JehResolutionResult(job_ref=validated, status="resolver_error", error="mcp_tool_error")

    structured = result.get("structuredContent")
    if not isinstance(structured, Mapping):
        return JehResolutionResult(
            job_ref=validated,
            status="unproved_output_schema",
            error="missing_structured_content",
        )

    found: list[tuple[str, str]] = []
    for key in _EXPLICIT_APPLY_KEYS:
        raw = structured.get(key)
        if raw is None or raw == "":
            continue
        url = _safe_http_url(raw)
        if url is None or not url.startswith("https://"):
            return JehResolutionResult(
                job_ref=validated,
                status="invalid_employer_url",
                error=f"non_https_or_invalid:{key}",
            )
        found.append((key, url))

    if not found:
        return JehResolutionResult(
            job_ref=validated,
            status="unproved_output_schema",
            error="no_explicit_apply_url_field",
        )

    distinct_urls = {url for _, url in found}
    if len(distinct_urls) > 1:
        return JehResolutionResult(
            job_ref=validated,
            status="ambiguous_employer_url",
            error="conflicting_apply_urls",
        )

    source_key, candidate_url = found[0]
    if _is_intermediary_url(candidate_url):
        return JehResolutionResult(
            job_ref=validated,
            status="intermediary_only",
            source_key=source_key,
            error="intermediary_url_rejected",
        )

    return JehResolutionResult(
        job_ref=validated,
        status="resolved_candidate",
        employer_url=candidate_url,
        source_key=source_key,
    )


def build_resolved_jeh_lead(
    lead: FreeIndexLead,
    resolution: JehResolutionResult,
) -> FreeIndexLead:
    """Apply a strict ``JehResolutionResult`` to an unresolved JEH ``FreeIndexLead``.

    Preserves JEH linkback attribution and keeps ``authoritative_publication_date=False``.
    Only exact canonical coordinates in ``CORE_DETAIL_PROVIDERS`` advance to
    ``ready_for_verification``.
    """
    spec = FREE_INDEX_SPECS["jobseveryhour"]
    if lead.origin_source != "jobseveryhour":
        raise ValueError("build_resolved_jeh_lead requires a jobseveryhour lead")
    if lead.status == "non_remote":
        return lead

    evidence = {
        **lead.discovery_evidence,
        "index_source": "jobseveryhour",
        "attribution": spec.attribution_text,
        "attribution_url": lead.intermediary_url or spec.attribution_url,
        "authoritative_publication_date": False,
        "resolver_tool": JEH_MCP_TOOL_NAME,
        "resolver_endpoint": JEH_MCP_ENDPOINT,
        "resolver_status": resolution.status,
        "resolver_output_schema_proved": resolution.output_schema_proved,
    }
    if resolution.source_key:
        evidence["resolver_source_key"] = resolution.source_key

    if resolution.status != "resolved_candidate" or not resolution.employer_url:
        return replace(
            lead,
            official_url=None,
            ats_candidate=None,
            provider_posting_id=None,
            external_path=None,
            status="needs_employer_url_resolution",
            discovery_evidence=evidence,
        )

    official_url, ats_candidate, posting_id, external_path, status = _classify_official_url(
        resolution.employer_url
    )
    if status == "ready_for_verification":
        assert ats_candidate is not None
        if ats_candidate["source"] not in CORE_DETAIL_PROVIDERS:
            status = "deferred_unsupported_provider"
        elif lead.region == "europe" and lead.location and not _looks_europe_location(lead.location):
            status = "wrong_region"
        elif lead.remote_hint is False:
            status = "non_remote"

    return replace(
        lead,
        official_url=official_url,
        ats_candidate=ats_candidate,
        provider_posting_id=posting_id,
        external_path=external_path,
        attribution_text=spec.attribution_text,
        attribution_url=lead.intermediary_url or spec.attribution_url,
        status=status,
        discovery_evidence=evidence,
    )
