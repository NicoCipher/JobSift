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

This module never performs live network calls, never accepts arbitrary resolver
callables, never guesses prose links, never accepts intermediary
``jobseveryhour.com`` URLs as official employer URLs, and **keeps unproved
output held by default**. Any structured ``get_job`` candidate must verify:
1. JSON-RPC 2.0 response envelope and exact integer ``id`` match,
2. negotiated MCP handshake contract (``protocolVersion``, ``serverInfo``,
   and ``get_job`` ``inputSchema``),
3. exact retained JEH listing echo matching the selected lead's canonical slug
   (plus ``company``/``title`` consistency when echoed), and
4. explicit ``allow_unproved_fixture=True`` only inside offline fixture tests
   while ``JEH_MCP_OUTPUT_SCHEMA_PROVED`` remains ``False``.

Note: No live reviewed MCP transport currently exists in this repository. Only
strict ``httpx.MockTransport`` fixture clients (``_fixture_client``) are
accepted by ``job_scout.jeh_admitted_fixture``.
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
_ECHO_SLUG_KEYS = ("id", "slug")
_ECHO_URL_KEYS = ("url", "job_url", "page_url")


@dataclass(frozen=True)
class JehMcpContract:
    """Negotiated JEH MCP session contract from ``initialize`` + ``tools/list``."""

    endpoint: str
    protocol_version: str
    server_name: str
    server_version: str
    tool_name: str
    input_key: str
    output_schema_proved: bool = False
    session_id: str | None = None


@dataclass(frozen=True)
class JehResolutionResult:
    """Strict result of attempting to extract one official employer URL from JEH MCP."""

    job_ref: str
    status: str  # resolved_candidate | resolver_error | listing_mismatch | unproved_output_schema | ambiguous_employer_url | intermediary_only | invalid_employer_url
    record_id: str | None = None
    employer_url: str | None = None
    source_key: str | None = None
    echoed_slug: str | None = None
    rpc_identity_verified: bool = False
    contract_verified: bool = False
    listing_echo_verified: bool = False
    output_schema_proved: bool = False
    error: str | None = None


def _is_positive_int(value: Any) -> bool:
    return type(value) is int and value >= 1


def _valid_contract(contract: Any) -> bool:
    return (
        type(contract) is JehMcpContract
        and contract.endpoint == JEH_MCP_ENDPOINT
        and contract.protocol_version == JEH_MCP_PROTOCOL_VERSION
        and contract.server_name == JEH_MCP_SERVER_NAME
        and contract.server_version == JEH_MCP_SERVER_VERSION
        and contract.tool_name == JEH_MCP_TOOL_NAME
        and contract.input_key == JEH_MCP_INPUT_KEY
        and contract.output_schema_proved is False
        and (
            contract.session_id is None
            or (type(contract.session_id) is str and bool(contract.session_id.strip()))
        )
    )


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
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) == 2 and segments[0] == "job" and _SLUG_RE.fullmatch(segments[1]):
        return f"{JEH_BASE}/job/{segments[1]}/"
    return None


def jeh_job_slug(job_ref: str | None) -> str | None:
    """Return the canonical JEH listing slug for a slug or canonical job URL."""
    if job_ref is None:
        return None
    validated = validate_jeh_job_ref(job_ref)
    if validated is None:
        return None
    if _SLUG_RE.fullmatch(validated):
        return validated
    segments = [seg for seg in urlsplit(validated).path.split("/") if seg]
    return segments[1] if len(segments) == 2 and segments[0] == "job" else None


def build_jeh_initialize_rpc(*, request_id: int = 1) -> dict[str, Any]:
    """Build the JSON-RPC 2.0 ``initialize`` payload for JEH MCP."""
    if not _is_positive_int(request_id):
        raise ValueError("invalid JSON-RPC request_id")
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {
            "protocolVersion": JEH_MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "JobSift", "version": "1.0"},
        },
    }


def build_jeh_initialized_notification() -> dict[str, Any]:
    """Build the JSON-RPC 2.0 ``notifications/initialized`` notification."""
    return {"jsonrpc": "2.0", "method": "notifications/initialized"}


def build_jeh_tools_list_rpc(*, request_id: int = 2) -> dict[str, Any]:
    """Build the JSON-RPC 2.0 ``tools/list`` payload for JEH MCP."""
    if not _is_positive_int(request_id):
        raise ValueError("invalid JSON-RPC request_id")
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/list", "params": {}}


def build_jeh_get_job_rpc(job_ref: str, *, request_id: int = 3) -> dict[str, Any]:
    """Build the exact proved JSON-RPC 2.0 ``tools/call`` payload for JEH ``get_job``."""
    validated = validate_jeh_job_ref(job_ref)
    if validated is None:
        raise ValueError("invalid JEH job slug or canonical job URL")
    if not _is_positive_int(request_id):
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


def _valid_rpc_envelope(rpc_response: Any, expected_request_id: int) -> tuple[Mapping[str, Any] | None, str | None]:
    if not _is_positive_int(expected_request_id):
        return None, "invalid_expected_request_id"
    if not isinstance(rpc_response, Mapping):
        return None, "non_object_response"
    if rpc_response.get("jsonrpc") != "2.0":
        return None, "invalid_jsonrpc_version"
    resp_id = rpc_response.get("id")
    if type(resp_id) is not int or resp_id != expected_request_id:
        return None, "jsonrpc_id_mismatch"
    if rpc_response.get("error") is not None:
        return None, "jsonrpc_error"
    result = rpc_response.get("result")
    if not isinstance(result, Mapping):
        return None, "missing_result"
    return result, None


def verify_jeh_mcp_handshake(
    initialize_response: Mapping[str, Any],
    tools_list_response: Mapping[str, Any],
    *,
    init_request_id: int,
    tools_request_id: int,
    session_id: str | None = None,
) -> JehMcpContract | None:
    """Verify exact JEH MCP ``initialize`` and ``tools/list`` responses before any ``get_job`` call."""
    if not _is_positive_int(init_request_id) or not _is_positive_int(tools_request_id):
        return None
    if init_request_id == tools_request_id:
        return None
    if session_id is not None and (type(session_id) is not str or not session_id.strip()):
        return None

    init_result, init_err = _valid_rpc_envelope(initialize_response, init_request_id)
    if init_err is not None or init_result is None:
        return None
    server_info = init_result.get("serverInfo")
    if (
        init_result.get("protocolVersion") != JEH_MCP_PROTOCOL_VERSION
        or not isinstance(server_info, Mapping)
        or server_info.get("name") != JEH_MCP_SERVER_NAME
        or server_info.get("version") != JEH_MCP_SERVER_VERSION
    ):
        return None

    tools_result, tools_err = _valid_rpc_envelope(tools_list_response, tools_request_id)
    if tools_err is not None or tools_result is None:
        return None
    tools = tools_result.get("tools")
    if not isinstance(tools, list):
        return None
    matches = [
        tool for tool in tools if isinstance(tool, Mapping) and tool.get("name") == JEH_MCP_TOOL_NAME
    ]
    if len(matches) != 1:
        return None
    input_schema = matches[0].get("inputSchema")
    if not isinstance(input_schema, Mapping) or input_schema.get("type") != "object":
        return None
    properties = input_schema.get("properties")
    required = input_schema.get("required")
    if (
        not isinstance(properties, Mapping)
        or not isinstance(properties.get(JEH_MCP_INPUT_KEY), Mapping)
        or properties[JEH_MCP_INPUT_KEY].get("type") != "string"
        or required != [JEH_MCP_INPUT_KEY]
    ):
        return None

    # Even if a response includes an unexpected outputSchema, keep this False
    # until a reviewed authorized capture proves the live contract.
    return JehMcpContract(
        endpoint=JEH_MCP_ENDPOINT,
        protocol_version=JEH_MCP_PROTOCOL_VERSION,
        server_name=JEH_MCP_SERVER_NAME,
        server_version=JEH_MCP_SERVER_VERSION,
        tool_name=JEH_MCP_TOOL_NAME,
        input_key=JEH_MCP_INPUT_KEY,
        output_schema_proved=False,
        session_id=session_id.strip() if session_id is not None else None,
    )


def _norm_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _verify_listing_echo(
    structured: Mapping[str, Any],
    *,
    expected_slug: str,
    expected_lead: FreeIndexLead | None,
) -> tuple[bool, str | None, str | None]:
    """Verify at least one exact canonical listing echo and reject any conflicting identity."""
    matched_slugs: list[str] = []

    for key in _ECHO_SLUG_KEYS:
        if key not in structured or structured[key] is None or structured[key] == "":
            continue
        raw = structured[key]
        if type(raw) is not str:
            return False, None, f"echo_invalid:{key}"
        slug = jeh_job_slug(raw)
        if slug is None or not _SLUG_RE.fullmatch(raw.strip()):
            return False, None, f"echo_invalid:{key}"
        if slug != expected_slug:
            return False, slug, f"echo_mismatch:{key}"
        matched_slugs.append(slug)

    for key in _ECHO_URL_KEYS:
        if key not in structured or structured[key] is None or structured[key] == "":
            continue
        raw = structured[key]
        if type(raw) is not str:
            return False, None, f"echo_invalid:{key}"
        validated_url = validate_jeh_job_ref(raw)
        if validated_url is None or not validated_url.startswith(f"{JEH_BASE}/job/"):
            return False, None, f"echo_invalid:{key}"
        slug = jeh_job_slug(validated_url)
        if slug != expected_slug:
            return False, slug, f"echo_mismatch:{key}"
        matched_slugs.append(slug)

    if not matched_slugs:
        return False, None, "missing_listing_echo"

    if expected_lead is not None:
        for key in ("company", "employer"):
            raw = structured.get(key)
            if raw is None or raw == "":
                continue
            if type(raw) is not str or _norm_text(raw) != _norm_text(expected_lead.employer):
                return False, expected_slug, f"echo_mismatch:{key}"
        raw_title = structured.get("title")
        if (
            raw_title is not None
            and raw_title != ""
            and (type(raw_title) is not str or _norm_text(raw_title) != _norm_text(expected_lead.title))
        ):
            return False, expected_slug, "echo_mismatch:title"

    return True, expected_slug, None


def extract_jeh_apply_url_from_mcp_result(
    job_ref: str,
    rpc_response: Mapping[str, Any],
    *,
    expected_request_id: int,
    contract: JehMcpContract,
    expected_lead: FreeIndexLead | None = None,
    allow_unproved_fixture: bool = False,
) -> JehResolutionResult:
    """Extract a single unambiguous official employer URL from a verified JEH MCP response.

    Enforces JSON-RPC 2.0 envelope + exact integer ``id`` match, negotiated MCP
    contract match, exact retained listing echo bound to the requested lead, and
    holds unproved output unless ``allow_unproved_fixture=True`` is explicitly
    supplied in offline fixture tests.
    """
    validated = validate_jeh_job_ref(job_ref)
    expected_slug = jeh_job_slug(validated)
    record_id = expected_lead.record_id if isinstance(expected_lead, FreeIndexLead) else None
    if validated is None or expected_slug is None:
        return JehResolutionResult(
            job_ref=str(job_ref),
            record_id=record_id,
            status="invalid_employer_url",
            error="invalid_job_ref",
        )

    if expected_lead is not None:
        if type(expected_lead) is not FreeIndexLead or expected_lead.origin_source != "jobseveryhour":
            return JehResolutionResult(
                job_ref=validated,
                record_id=record_id,
                status="listing_mismatch",
                error="invalid_expected_lead",
            )
        lead_slug = jeh_job_slug(expected_lead.record_id)
        if lead_slug is None or lead_slug != expected_slug:
            return JehResolutionResult(
                job_ref=validated,
                record_id=expected_lead.record_id,
                status="listing_mismatch",
                error="lead_record_id_mismatch",
            )
        if expected_lead.intermediary_url is not None:
            intermediary_slug = jeh_job_slug(expected_lead.intermediary_url)
            if intermediary_slug is None or intermediary_slug != expected_slug:
                return JehResolutionResult(
                    job_ref=validated,
                    record_id=expected_lead.record_id,
                    status="listing_mismatch",
                    error="lead_intermediary_url_mismatch",
                )

    if not _valid_contract(contract):
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="resolver_error",
            error="contract_mismatch",
        )

    result, env_err = _valid_rpc_envelope(rpc_response, expected_request_id)
    if env_err is not None or result is None:
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="resolver_error",
            contract_verified=True,
            error=env_err,
        )
    if result.get("isError") is True:
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="resolver_error",
            rpc_identity_verified=True,
            contract_verified=True,
            error="mcp_tool_error",
        )

    structured = result.get("structuredContent")
    if not isinstance(structured, Mapping):
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="unproved_output_schema",
            rpc_identity_verified=True,
            contract_verified=True,
            error="missing_structured_content",
        )

    echo_ok, echoed_slug, echo_err = _verify_listing_echo(
        structured, expected_slug=expected_slug, expected_lead=expected_lead
    )
    if not echo_ok:
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="listing_mismatch",
            echoed_slug=echoed_slug,
            rpc_identity_verified=True,
            contract_verified=True,
            listing_echo_verified=False,
            error=echo_err,
        )

    # Keep unproved MCP output held unless an offline fixture test explicitly opts in.
    if not contract.output_schema_proved and allow_unproved_fixture is not True:
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="unproved_output_schema",
            echoed_slug=echoed_slug,
            rpc_identity_verified=True,
            contract_verified=True,
            listing_echo_verified=True,
            output_schema_proved=False,
            error="output_schema_unproved",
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
                record_id=record_id,
                status="invalid_employer_url",
                echoed_slug=echoed_slug,
                rpc_identity_verified=True,
                contract_verified=True,
                listing_echo_verified=True,
                error=f"non_https_or_invalid:{key}",
            )
        found.append((key, url))

    if not found:
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="unproved_output_schema",
            echoed_slug=echoed_slug,
            rpc_identity_verified=True,
            contract_verified=True,
            listing_echo_verified=True,
            error="no_explicit_apply_url_field",
        )

    distinct_urls = {url for _, url in found}
    if len(distinct_urls) > 1:
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="ambiguous_employer_url",
            echoed_slug=echoed_slug,
            rpc_identity_verified=True,
            contract_verified=True,
            listing_echo_verified=True,
            error="conflicting_apply_urls",
        )

    source_key, candidate_url = found[0]
    if _is_intermediary_url(candidate_url):
        return JehResolutionResult(
            job_ref=validated,
            record_id=record_id,
            status="intermediary_only",
            source_key=source_key,
            echoed_slug=echoed_slug,
            rpc_identity_verified=True,
            contract_verified=True,
            listing_echo_verified=True,
            error="intermediary_url_rejected",
        )

    return JehResolutionResult(
        job_ref=validated,
        record_id=record_id,
        status="resolved_candidate",
        employer_url=candidate_url,
        source_key=source_key,
        echoed_slug=echoed_slug,
        rpc_identity_verified=True,
        contract_verified=True,
        listing_echo_verified=True,
        output_schema_proved=False,
    )


def build_resolved_jeh_lead(
    lead: FreeIndexLead,
    resolution: JehResolutionResult,
    *,
    allow_unproved_fixture: bool = False,
) -> FreeIndexLead:
    """Apply a verified ``JehResolutionResult`` bound to the exact selected JEH lead.

    Preserves JEH linkback attribution and keeps ``authoritative_publication_date=False``.
    Never promotes a lead when ``job_ref``/``record_id``/``echoed_slug`` disagree, when
    JSON-RPC identity or negotiated contract checks failed, or when output schema is
    unproved without explicit offline fixture opt-in.
    """
    spec = FREE_INDEX_SPECS["jobseveryhour"]
    if type(lead) is not FreeIndexLead or lead.origin_source != "jobseveryhour":
        raise ValueError("build_resolved_jeh_lead requires a jobseveryhour lead")
    if type(resolution) is not JehResolutionResult:
        raise ValueError("build_resolved_jeh_lead requires a JehResolutionResult")
    if lead.status == "non_remote":
        return lead

    lead_slug = jeh_job_slug(lead.record_id)
    res_slug = jeh_job_slug(resolution.job_ref)
    intermediary_slug = (
        jeh_job_slug(lead.intermediary_url) if lead.intermediary_url is not None else lead_slug
    )
    binding_ok = (
        lead_slug is not None
        and res_slug == lead_slug
        and intermediary_slug == lead_slug
        and resolution.record_id == lead.record_id
        and resolution.echoed_slug == lead_slug
    )

    effective_status = resolution.status
    effective_error = resolution.error
    if (
        resolution.status == "resolved_candidate"
        and not binding_ok
    ):
        effective_status = "listing_mismatch"
        effective_error = "resolution_lead_binding_mismatch"
    elif (
        resolution.status == "resolved_candidate"
        and (
            not resolution.rpc_identity_verified
            or not resolution.contract_verified
            or not resolution.listing_echo_verified
        )
    ):
        effective_status = "resolver_error"
        effective_error = "resolution_verification_incomplete"
    elif (
        resolution.status == "resolved_candidate"
        and not resolution.output_schema_proved
        and allow_unproved_fixture is not True
    ):
        effective_status = "unproved_output_schema"
        effective_error = "output_schema_unproved"

    evidence = {
        **lead.discovery_evidence,
        "index_source": "jobseveryhour",
        "attribution": spec.attribution_text,
        "attribution_url": lead.intermediary_url or spec.attribution_url,
        "authoritative_publication_date": False,
        "resolver_tool": JEH_MCP_TOOL_NAME,
        "resolver_endpoint": JEH_MCP_ENDPOINT,
        "resolver_status": effective_status,
        "resolver_rpc_identity_verified": resolution.rpc_identity_verified,
        "resolver_contract_verified": resolution.contract_verified,
        "resolver_listing_echo_verified": resolution.listing_echo_verified,
        "resolver_output_schema_proved": resolution.output_schema_proved,
    }
    if resolution.echoed_slug:
        evidence["resolver_echoed_slug"] = resolution.echoed_slug
    if resolution.source_key:
        evidence["resolver_source_key"] = resolution.source_key
    if effective_error:
        evidence["resolver_error"] = effective_error

    if effective_status != "resolved_candidate" or not resolution.employer_url:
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
