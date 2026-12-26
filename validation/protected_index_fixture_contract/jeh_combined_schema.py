"""Prospective combined JEH feed and MCP tool-schema observation.

The actual host wrapper is separately guarded and defaults off. Reuses the
published one-GET feed carrier, retains one exact intermediary only in
memory, and proves the bounded MCP schema sequence. Optional get_job is an
independently approved observation, never guessed application proof.
"""
from __future__ import annotations

import json
import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from validation.protected_index_fixture_contract import jeh_feed_once as feed

ENDPOINT = "https://jobseveryhour.com/mcp"
PROTOCOL = "2025-06-18"
BODY_CAP = 256 * 1024
SESSION = re.compile(r"[!-~]{1,256}", re.ASCII)
NO_LIVE = "authority_held"


class Held(ValueError):
    pass


def require(condition):
    if not condition:
        raise Held("JEH schema held")


def unique(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj)
        obj[key] = value
    return obj


def invalid(_value):
    raise Held("JEH schema held")


def finite_number(value):
    number = float(value)
    require(math.isfinite(number))
    return number


def parse_json(text):
    return json.loads(text, object_pairs_hook=unique, parse_constant=invalid,
                      parse_float=finite_number)


def parse_payload(headers, body):
    types = headers.get_list("content-type")
    require(len(types) == 1)
    parts = [p.strip().lower() for p in types[0].split(";")]
    require(len(parts) == 1 or parts[1:] in (["charset=utf-8"], ['charset="utf-8"']))
    text = body.decode("utf-8", "strict")
    if parts[0] == "application/json":
        return parse_json(text)
    require(parts[0] == "text/event-stream")
    text = text.replace("\r\n", "\n")
    require("\r" not in text and text.endswith("\n\n"))
    data, messages, event = [], [], False
    for line in text.split("\n"):
        if line.startswith(":"):
            continue
        if not line:
            if data:
                messages.append("\n".join(data))
                require(len(messages) == 1)
                data, event = [], False
            else:
                require(not event)
            continue
        key, sep, value = line.partition(":")
        require(sep and not messages)
        value = value.removeprefix(" ")
        if key == "data":
            data.append(value)
        elif key == "event":
            require(not event and value == "message")
            event = True
        else:
            require(False)
    require(len(messages) == 1 and not data and not event)
    return parse_json(messages[0])


def rpc(value, expected):
    require(type(value) is dict and set(value) == {"jsonrpc", "id", "result"}
            and value["jsonrpc"] == "2.0" and type(value["id"]) is int
            and value["id"] == expected and type(value["result"]) is dict)
    return value["result"]


def init_schema(result):
    require(result.get("protocolVersion") == PROTOCOL
            and type(result.get("capabilities")) is dict
            and type(result["capabilities"].get("tools")) is dict
            and type(result.get("serverInfo")) is dict)
    for key in ("name", "version"):
        value = result["serverInfo"].get(key)
        require(type(value) is str and 0 < len(value) <= 200)


def get_job_schema(result):
    require(set(result) == {"tools"} and type(result["tools"]) is list
            and 1 <= len(result["tools"]) <= 64)
    names = []
    for tool in result["tools"]:
        require(type(tool) is dict and type(tool.get("name")) is str
                and 0 < len(tool["name"]) <= 200)
        names.append(tool["name"])
    require(len(set(names)) == len(names) and names.count("get_job") == 1)
    tool = result["tools"][names.index("get_job")]
    schema = tool.get("inputSchema")
    require(type(schema) is dict
            and set(schema) <= {"type", "properties", "required", "additionalProperties"}
            and schema.get("type") == "object" and schema.get("required") == ["job"]
            and type(schema.get("properties")) is dict and set(schema["properties"]) == {"job"}
            and ("additionalProperties" not in schema or type(schema["additionalProperties"]) is bool))
    prop = schema["properties"]["job"]
    require(type(prop) is dict and set(prop) <= {"type", "title", "description"}
            and prop.get("type") == "string")
    for key in ("title", "description"):
        require(key not in prop or (type(prop[key]) is str and len(prop[key]) <= 4096))
    if "annotations" in tool:
        annotation = tool["annotations"]
        require(type(annotation) is dict and annotation.get("readOnlyHint") is True
                and ("destructiveHint" not in annotation or annotation["destructiveHint"] is False)
                and ("idempotentHint" not in annotation or annotation["idempotentHint"] is True))


SEARCH_QUERY = "software engineer remote United States"
SEARCH_CAP = 3
SEARCH_ORIGIN = "jeh_mcp_search_jobs"
# SHA-256 of the authenticated, recipient-only public tool metadata from the
# completed schema-only observation (#34). No raw declaration is embedded.
OBSERVED_TOOL_SCHEMA_SHA256 = "cdddb57a8b80dab168fa39e02eadaba2149c06041a60b00e4b3e9709e66b26d6"


def search_arguments(result):
    """Use the exact previously observed public declaration, not a guessed schema.

    Both tool projections must match the authenticated observation. Only the
    three independently observed argument types/bounds are used; all other
    optional filters (including unretained enum labels) remain omitted.
    """
    from validation.protected_index_fixture_contract import jeh_private_tool_schema as evidence

    try:
        projected = evidence.project_tools(result)
        digest = hashlib.sha256(evidence._json(projected)).hexdigest()
        require(digest == OBSERVED_TOOL_SCHEMA_SHA256)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise Held("JEH schema held") from None
    tools = result["tools"]
    tool = next(t for t in tools if t["name"] == "search_jobs")
    for selected in (tool, next(t for t in tools if t["name"] == "get_job")):
        ann = selected.get("annotations")
        require(type(ann) is dict and ann.get("readOnlyHint") is True
                and ann.get("destructiveHint") is False
                and ann.get("idempotentHint", True) is True)
    contract = tool.get("inputSchema")
    require(type(contract) is dict and contract.get("type") == "object"
            and type(contract.get("properties")) is dict
            and contract.get("required", []) == [])
    props = contract["properties"]
    # With nothing required, omission never requires inventing an argument.
    # Only explicitly reviewed query, record cap and remote-only are sent.
    require({"query", "limit", "remote_only"} <= set(props))
    for name,kind in (("query","string"),("limit","integer"),("remote_only","boolean")):
        prop = props[name]
        require(type(prop) is dict and prop.get("type") == kind)
        metadata = {"type","title","description","examples","$comment"}
        if name=="limit": metadata |= {"minimum","maximum","default"}
        if name=="remote_only": metadata.add("default")
        require(set(prop) <= metadata)
    limit = props["limit"]
    require(type(limit.get("minimum")) is int and type(limit.get("maximum")) is int
            and limit["minimum"] <= SEARCH_CAP <= limit["maximum"]
            and type(props["remote_only"].get("default")) is bool)
    # Omitted filters may have only the authenticated scalar defaults; no
    # redacted string defaults or unseen constraints can alter our request.
    for key,value in projected["tools"]["search_jobs"]["inputSchema"]["properties"].items():
        if key not in {"query","limit","remote_only"}:
            require(value.get("default_type") != "string")
    return {"query": SEARCH_QUERY, "limit": SEARCH_CAP, "remote_only": True}


def validated_tool_result(result):
    require(set(result) <= {"content", "structuredContent", "isError", "_meta"}
            and ("isError" not in result or result["isError"] is False)
            and type(result.get("content")) is list and len(result["content"]) <= 1)
    if result["content"]:
        item = result["content"][0]
        require(type(item) is dict and set(item) == {"type", "text"}
                and item["type"] == "text" and type(item["text"]) is str)
    if "structuredContent" in result:
        require(type(result["structuredContent"]) is dict)
        return result["structuredContent"]
    require(bool(result["content"]))
    return None


_NO_DECLARED_OUTPUT = object()
_MISSING = object()


def declared_shape_matches(contract, value=_MISSING, depth=0):
    """A deliberately small, strict supported JSON-schema subset.

    Validate even absent optional field declarations, and refuse unsupported
    constraints rather than pretend to enforce them. No input name is inferred.
    """
    if depth > 4 or type(contract) is not dict:
        return False
    kind = contract.get("type")
    base = {"type", "title", "description"}
    if any(key in contract and (type(contract[key]) is not str or len(contract[key]) > 4096)
           for key in ("title", "description")):
        return False
    if kind == "object":
        if set(contract) - base - {"properties", "required", "additionalProperties"}:
            return False
        props = contract.get("properties", {})
        required = contract.get("required", [])
        additional = contract.get("additionalProperties", True)
        if (type(props) is not dict or len(props) > 64 or type(required) is not list
                or type(additional) is not bool
                or any(type(key) is not str or not 1 <= len(key) <= 200 for key in props)
                or any(type(key) is not str or key not in props for key in required)
                or len(set(required)) != len(required)):
            return False
        if value is not _MISSING and (type(value) is not dict or any(key not in value for key in required)
                or (not additional and set(value) - set(props))):
            return False
        return all(declared_shape_matches(child, value.get(key, _MISSING) if value is not _MISSING else _MISSING, depth+1)
                   for key, child in props.items())
    if kind == "array":
        if set(contract) - base - {"items"} or not declared_shape_matches(contract.get("items"), depth=depth+1):
            return False
        return value is _MISSING or (type(value) is list and all(
            declared_shape_matches(contract["items"], item, depth+1) for item in value))
    scalar_types = {"string":str,"boolean":bool,"integer":int,"null":type(None)}
    if set(contract) - base or type(kind) is not str:
        return False
    if kind == "number":
        return value is _MISSING or type(value) is int or type(value) is float and math.isfinite(value)
    return kind in scalar_types and (value is _MISSING or type(value) is scalar_types[kind])


def search_listing(structured, declared_output=_NO_DECLARED_OUTPUT):
    """Only one unambiguous bounded top-level list of exact same-row ID+URL
    pairs. No field names guessed, no text/HTML or URL normalization.
    """
    if type(structured) is not dict:
        return "search_shape_held", None, None
    arrays = [(key,value) for key,value in structured.items() if type(value) is list]
    if len(arrays) != 1 or any(type(value) is dict for value in structured.values()):
        return "search_shape_held", None, None
    name, rows = arrays[0]
    count = len(rows)
    if count > SEARCH_CAP:
        return "search_record_overrun", count, None
    if declared_output is not _NO_DECLARED_OUTPUT:
        # The physically observed denominator is already charged even if
        # this strict supported schema subset cannot validate the values.
        if (not declared_shape_matches(declared_output, structured)
                or declared_output.get("type") != "object"):
            return "search_shape_held", count, None
        props = declared_output.get("properties", {})
        if ([key for key, v in props.items() if v.get("type") == "array"] != [name]
                or props[name]["items"].get("type") != "object"):
            return "search_shape_held", count, None
    matches = []
    for row in rows:
        if type(row) is not dict or any(type(value) in {dict,list} for value in row.values()):
            return "search_shape_held", count, None
        pages = [v for v in row.values() if type(v) is str and v.startswith("https://jobseveryhour.com/job/")]
        if len(pages) != 1:
            return "search_identity_held", count, None
        page = pages[0]
        slug = page.removeprefix("https://jobseveryhour.com/job/").removesuffix("/")
        if (not 1 <= len(slug) <= 200 or not feed._SLUG.fullmatch(slug) or page != f"https://jobseveryhour.com/job/{slug}/"
                or sum(type(v) is str and v == slug for v in row.values()) != 1):
            return "search_identity_held", count, None
        if any(type(v) is str and v not in {page,slug} and _URL_LIKE.search(v) for v in row.values()):
            return "search_identity_held", count, None
        matches.append({"job_id":slug,"page_url":page,"origin":SEARCH_ORIGIN})
    if len({item["page_url"] for item in matches}) != len(matches):
        return "search_identity_held", count, None
    return ("search_listing_retained", count, matches[0]) if matches else ("search_empty",count,None)


# Diagnostic-only, narrow literal public ATS coordinates. This does not
# normalize arbitrary URLs, infer a provider field, or admit a resolver.
_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z", re.ASCII)
_GH = re.compile(r"[1-9][0-9]{0,19}\Z", re.ASCII)
_SR = re.compile(r"[1-9][0-9]{0,29}(?:-[A-Za-z0-9_-]+)?\Z", re.ASCII)


def _candidate_provider(value):
    if (type(value) is not str or not 1 <= len(value) <= 1024 or not value.isascii()
            or any(ord(c) < 33 or ord(c) == 127 for c in value)
            or any(c in value for c in "\\%?#")):
        return None
    try:
        p = urlsplit(value)
        if p.scheme != "https" or p.netloc != p.hostname or not p.hostname or p.path.endswith("/"):
            return None
        parts = p.path.removeprefix("/").split("/")
        if not parts or not _BOARD.fullmatch(parts[0]):
            return None
        host = p.hostname
        if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
            if len(parts) == 3 and parts[1] == "jobs" and _GH.fullmatch(parts[2]):
                return "greenhouse"
        elif host in {"jobs.lever.co", "jobs.eu.lever.co"}:
            if len(parts) in {2, 3} and (len(parts) == 2 or parts[2] == "apply") and str(UUID(parts[1])) == parts[1]:
                return "lever"
        elif host == "jobs.smartrecruiters.com":
            if len(parts) in {2, 3} and (len(parts) == 2 or parts[2] == "apply") and _SR.fullmatch(parts[1]):
                return "smartrecruiters"
    except (ValueError, TypeError, UnicodeError):
        pass
    return None


# Hold competing URL-shaped strings without normalizing or decoding any
# provider value. Percent/entity escapes and schemes other than HTTP are
# evidence of ambiguity, never a new candidate. Detect hostname-like text
# even when a scheme is missing; conservative false holds are intentional.
_URL_LIKE = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]{0,31}:(?://|[^\s])|//|%[0-9A-Fa-f]{2}"
    r"|&(?:#(?:x[0-9A-Fa-f]+|[0-9]+)|colon|sol|period);"
    r"|(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}(?=$|[^A-Za-z0-9-]))",
    re.ASCII | re.IGNORECASE,
)


def coordinate_shape(structured, retained):
    """Only observed top-level string roles, never raw keys, values, URLs or IDs.

    Literal equality to the retained JEH URL is an echo, not proof of a
    declared output identity field. No employer coordinate ever leaves memory.
    Nested/unknown values and multiple candidate fields are not resolved.
    """
    counts = Counter()
    candidates = set()
    for value in structured.values():
        if type(value) in {dict, list}:
            counts["unexamined_container_fields"] += 1
        if type(value) is not str:
            continue
        if value == retained["page_url"]:
            counts["listing_url_echo_fields"] += 1
            continue
        provider = _candidate_provider(value)
        if provider is not None:
            counts["supported_candidate_fields"] += 1
            counts[provider + "_candidate_fields"] += 1
            candidates.add(value)
        elif _URL_LIKE.search(value):
            counts["other_url_like_fields"] += 1
    counts["distinct_supported_candidate_urls"] = len(candidates)
    # An exact single echo and candidate without any other URL-like field are
    # necessary for a further private schema observation, never production.
    status = ("one_literal_candidate_and_listing_echo" if len(candidates) == 1
              and counts["supported_candidate_fields"] == 1
              and counts["listing_url_echo_fields"] == 1
              and counts["other_url_like_fields"] == 0
              and counts["unexamined_container_fields"] == 0 else "coordinate_evidence_held")
    return status, tuple(sorted(counts.items()))


@dataclass(frozen=True)
class Contract:
    status: str
    mcp_attempts: int
    accepted_bytes: int
    get_job_schema_observed: bool = False
    private_shape_counts: tuple[tuple[str, int], ...] = field(default=(), repr=False)
    coordinate_status: str | None = None
    coordinate_counts: tuple[tuple[str, int], ...] = field(default=(), repr=False)
    standalone: bool = False
    search_schema_observed: bool = False
    search_requests: int = 0
    search_raw_records: int | None = None
    search_status: str | None = None
    get_job_requests: int = 0
    # No raw result or coordinate is returned or persisted.

    def summary(self):
        return {"status": self.status, "mcp_requests": self.mcp_attempts,
                "accepted_mcp_body_bytes": self.accepted_bytes,
                "get_job_schema_observed": self.get_job_schema_observed,
                "field_type_counts": dict(self.private_shape_counts),
                "employer_requests": 0, "delivery_authorized": False,
                "retry_authorized": False,
                **({"coordinate_status": self.coordinate_status,
                    "coordinate_shape_counts": dict(self.coordinate_counts)}
                   if self.coordinate_status is not None else {}),
                **({"search_schema_observed":self.search_schema_observed,
                    "search_requests":self.search_requests,"search_raw_records":self.search_raw_records,
                    "search_status":self.search_status,"get_job_requests":self.get_job_requests}
                   if self.standalone else {})}


def probe_fixture(inner, *, retained, enabled=False, call_get_job=False):
    if enabled is not True or type(call_get_job) is not bool or type(inner) is not httpx.MockTransport:
        return Contract(NO_LIVE, 0, 0)
    return _probe(inner, retained=retained, call_get_job=call_get_job)


class _BoundedMcpTransport(httpx.BaseTransport):
    def __init__(self, inner, maximum):
        require(type(inner) in {httpx.HTTPTransport, httpx.MockTransport} and maximum in {4, 5, 6})
        self.inner, self.maximum, self.attempts = inner, maximum, 0

    def handle_request(self, request):
        require(self.attempts < self.maximum and request.method in {"POST", "DELETE"}
                and str(request.url) == ENDPOINT)
        self.attempts += 1
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()


def _probe(inner, *, retained, call_get_job, private_capture=None, standalone=False, tool_schema_capture=None):
    """Private fixed protocol; caller owns closed direct transport and authority."""
    tool_schema_only = tool_schema_capture is not None
    require(type(call_get_job) is bool and type(standalone) is bool
            and (not tool_schema_only or callable(tool_schema_capture) and not standalone and not call_get_job
                 and retained is None and private_capture is None)
            and (not standalone or call_get_job and retained is None)
            and type(inner) in {httpx.HTTPTransport, httpx.MockTransport})
    attempts, accepted, session, ready, proved = 0, 0, None, False, False
    status, counts = "held", ()
    coordinate_status, coordinate_counts = None, ()
    private_structure = None
    search_proved, search_attempts, search_raw, search_status, get_attempts = False, 0, None, None, 0
    maximum = 6 if standalone else 5 if call_get_job else 4
    bounded = _BoundedMcpTransport(inner, maximum)

    def send(body, *, init=False, notification=False, delete=False):
        nonlocal attempts, accepted, session
        require(attempts < maximum and (not delete or session is not None))
        headers = {"Accept": "application/json, text/event-stream", "Accept-Encoding": "identity"}
        if not delete:
            headers["Content-Type"] = "application/json"
        if not init:
            headers["MCP-Protocol-Version"] = PROTOCOL
            if session is not None:
                headers["Mcp-Session-Id"] = session
        method = "DELETE" if delete else "POST"
        request = httpx.Request(method, ENDPOINT, headers=headers, json=body,
                                extensions={"timeout": {"connect": 5., "read": 5., "write": 5., "pool": 5.}})
        require(str(request.url) == ENDPOINT and request.method == method)
        attempts += 1
        response = client.send(request, stream=True, follow_redirects=False, auth=None)
        try:
            require(not response.history and str(response.request.url) == ENDPOINT
                    and response.request.method == method
                    and response.status_code in ({200, 204} if delete else {202} if notification else {200})
                    and not response.headers.get_list("set-cookie") and not client.cookies
                    and not response.headers.get_list("content-range"))
            values = response.headers.get_list("mcp-session-id")
            require(len(values) <= 1)
            if values:
                require(SESSION.fullmatch(values[0]) and "," not in values[0])
                if init:
                    session = values[0]
                else:
                    require(session is not None and values[0] == session)
            protocol = response.headers.get_list("mcp-protocol-version")
            require(not protocol or protocol == [PROTOCOL])
            encoding = response.headers.get_list("content-encoding")
            require(not encoding or encoding == ["identity"])
            length = response.headers.get_list("content-length")
            require(not length or (len(length) == 1 and re.fullmatch(r"0|[1-9][0-9]{0,8}", length[0])
                      and int(length[0]) <= BODY_CAP and "transfer-encoding" not in response.headers))
            raw = bytearray()
            chunks = (response.content,) if response.is_stream_consumed else response.iter_raw(chunk_size=4096)
            for chunk in chunks:
                require(len(raw) + len(chunk) <= BODY_CAP and accepted + len(chunk) <= maximum * BODY_CAP)
                raw.extend(chunk)
                accepted += len(chunk)
            require(not length or len(raw) == int(length[0]))
            if notification or delete:
                require(not raw)
                return None
            return parse_payload(response.headers, raw)
        finally:
            response.close()

    try:
        require(tool_schema_only or standalone or (type(retained) is dict and set(retained) == {"job_id", "page_url", "feed"}
                and retained["feed"] == feed.FEED and type(retained["job_id"]) is str
                and 1 <= len(retained["job_id"]) <= 200 and feed._SLUG.fullmatch(retained["job_id"])
                and type(retained["page_url"]) is str
                and retained["page_url"] == f"https://jobseveryhour.com/job/{retained['job_id']}/"))
        with httpx.Client(transport=bounded, trust_env=False, follow_redirects=False,
                          auth=None, timeout=5.0) as client:
            init_schema(rpc(send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                                             "clientInfo": {"name": "jobsift-schema", "version": "1"}}},
                                 init=True), 1))
            ready = session is not None
            if (standalone or tool_schema_only) and not ready:
                maximum = bounded.maximum = 5 if standalone else 3
            send({"jsonrpc": "2.0", "method": "notifications/initialized"}, notification=True)
            tools = rpc(send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}), 2)
            if tool_schema_only:
                # No interpretation or tool invocation here. Only the bounded
                # declaration is handed to a private codec after cleanup.
                status = "tool_schema_observed"
            else:
                get_job_schema(tools)
                proved = True
                status = "schema_observed"
            if standalone:
                try:
                    args = search_arguments(tools)
                except Held:
                    search_status = status = "search_schema_held"
                else:
                    search_proved = True
                    search_attempts = 1
                    search_result = rpc(send({"jsonrpc":"2.0", "id":3, "method":"tools/call",
                        "params":{"name":"search_jobs", "arguments":args}}), 3)
                    search_tool = next(tool for tool in tools["tools"] if tool["name"] == "search_jobs")
                    search_status, search_raw, retained = search_listing(validated_tool_result(search_result), search_tool.get("outputSchema", _NO_DECLARED_OUTPUT))
                    status = search_status
            if call_get_job and retained is not None:
                get_attempts = 1
                get_id = 4 if standalone else 3
                result = rpc(send({"jsonrpc": "2.0", "id": get_id, "method": "tools/call",
                                   "params": {"name": "get_job", "arguments": {"job": retained["page_url"]}}}), get_id)
                structured = validated_tool_result(result)
                # Standalone negotiated output declarations must be consistent
                # for the GET too. Never seal or emit coordinate evidence from
                # a contradictory declared schema. Old feed path stays intact.
                getter = next(tool for tool in tools["tools"] if tool["name"] == "get_job")
                if standalone and "outputSchema" in getter and (structured is None
                        or not declared_shape_matches(getter["outputSchema"], structured)):
                    status = "get_job_shape_held"
                elif structured is not None:
                    kinds = {str: "string", int: "integer", bool: "boolean", float: "number",
                             type(None): "null", list: "array", dict: "object"}
                    counts = tuple(sorted(Counter(kinds[type(v)] for v in structured.values()).items()))
                    coordinate_status, coordinate_counts = coordinate_shape(structured, retained)
                    if private_capture is not None and coordinate_status == "one_literal_candidate_and_listing_echo":
                        private_structure = structured
                    status = "structured_observed"
                else:
                    status = "unstructured_observed"
            if ready:
                send(None, delete=True)
    except Exception:
        status, counts = "held", ()
        coordinate_status, coordinate_counts = None, ()
    if attempts != bounded.attempts:
        return Contract("held", bounded.attempts, accepted, proved, standalone=standalone,
                        search_schema_observed=search_proved, search_requests=search_attempts,
                        search_raw_records=search_raw, search_status=search_status, get_job_requests=get_attempts)
    # The optional private carrier sees raw values only in memory, after the
    # complete accepted protocol sequence and any required cleanup.
    if status == "structured_observed" and private_structure is not None:
        private_capture(private_structure, retained)
    if tool_schema_only and status == "tool_schema_observed":
        tool_schema_capture(tools)
    return Contract(status, attempts, accepted, proved, counts, coordinate_status, coordinate_counts,
                    standalone, search_proved, search_attempts, search_raw, search_status, get_attempts)


def _combined(*, feed_factory, mcp_factory, claim_dir, now, mode, call_get_job, private_capture=None):
    retained = []

    def keep_one(value):
        require(not retained)
        retained.append(value)

    report = feed._run(mode=mode, claim_dir=claim_dir, now=now,
                       inner_factory=feed_factory, retain=keep_one)
    prefix = {"index_requests": report["index_requests"], "raw_records": report["raw_records"],
              "record_cap": None, "response_byte_cap": feed.MAX_RESPONSE_BYTES}
    if report["status"] != "canonical_listing_retained" or len(retained) != 1:
        # Preserve only the previously reviewed feed carrier's fixed safe
        # categories. Never publish provider exception text or response data.
        status = report.get("status")
        if type(status) is str and status in {
            "canonical_listing_retained", "no_canonical_listing", "held", "rate_limited",
            "response_held", "contract_held", "retention_held",
        }:
            prefix["feed_status"] = status
        reason = report.get("held_reason")
        if type(reason) is str and reason in feed._SAFE_REASONS:
            prefix["held_reason"] = reason
        http_status = report.get("http_status")
        if type(http_status) is int and 100 <= http_status <= 599:
            prefix["http_status"] = http_status
        return {**prefix, "status": "feed_held", "mcp_requests": 0, "employer_requests": 0,
                "delivery_authorized": False, "retry_authorized": False}
    try:
        contract = _probe(mcp_factory(), retained=retained.pop(), call_get_job=call_get_job,
                          private_capture=private_capture)
        return {**prefix, **contract.summary()}
    except Exception:
        return {**prefix, "status": "mcp_setup_held", "mcp_requests": 0, "employer_requests": 0,
                "delivery_authorized": False, "retry_authorized": False}


def combined_fixture(feed_transport, mcp_transport, *, claim_dir: Path, now,
                     enabled=False, call_get_job=False):
    if (enabled is not True or type(call_get_job) is not bool
            or type(feed_transport) is not httpx.MockTransport or type(mcp_transport) is not httpx.MockTransport):
        return {"status": NO_LIVE, "index_requests": 0, "mcp_requests": 0, "employer_requests": 0}
    return _combined(feed_factory=lambda: feed_transport, mcp_factory=lambda: mcp_transport,
                     claim_dir=claim_dir, now=now, mode="fixture_only", call_get_job=call_get_job)
