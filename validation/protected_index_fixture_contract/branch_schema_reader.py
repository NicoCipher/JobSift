"""Temporary branch-only keyless schema reader; no production imports or issuer.

The static query, count and bounded-response routines are copied from the
reviewed local schema diagnostic; no provider adapter or DB dependency.
"""
from __future__ import annotations

import hashlib
import json
import socket
import ssl
from collections import Counter
from dataclasses import dataclass

import httpx

MAX_RESPONSE_BYTES = 2_000_000
PEGEL_ENDPOINT = "https://pegel.berlin/api/v1/jobs"
PEGEL_PARAMS = {"market":"berlin","role":"software-engineering","postedWithin":"7d","page":1,"pageSize":12}
YUB_ENDPOINT = "https://api.yubhub.co/search"
YUB_QUERY = {"q":"software engineer","arrangement":"remote","country":"US","page":1}
_OPERATIONS = ("pegel_schema", "yubhub_schema")
_HEADERS = {"Accept":"application/json","Accept-Encoding":"identity"}
_PEGEL_FIELDS = ("id", "title", "company", "location", "status", "remoteModeTier", "atsUrl", "pegelUrl")
_FIELDS = ("id", "title", "company", "location", "work_arrangement", "source_url", "enriched_at")

@dataclass(frozen=True)
class SchemaPlan:
    operation: str
    endpoint: str
    params: tuple[tuple[str, str], ...]
    records: int

    @property
    def url(self):
        return httpx.URL(self.endpoint, params=self.params)

    @property
    def digest(self):
        return hashlib.sha256(_canonical({
            "operation": self.operation, "endpoint": self.endpoint,
            "params": self.params, "index_requests": 1,
            "record_cap": self.records, "employer_requests": 0,
        })).hexdigest()


def schema_plan(operation: str) -> SchemaPlan:
    if type(operation) is not str or operation not in _OPERATIONS:
        raise ValueError("source shape authority held")
    if operation == "pegel_schema":
        return SchemaPlan(operation, PEGEL_ENDPOINT, tuple((k, str(v)) for k, v in PEGEL_PARAMS.items()), 12)
    return SchemaPlan(operation, YUB_ENDPOINT, tuple((k, str(v)) for k,v in {**YUB_QUERY,"perPage":10}.items()), 10)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


class _ResponseHeld(ValueError):
    """A fixed internal reason, never a provider-supplied string."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__("source shape held")


def _unique(pairs):
    value = {}
    for key,item in pairs:
        if key in value:
            raise _ResponseHeld("duplicate_json")
        value[key] = item
    return value


def yub_shape(rows):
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


_SAFE_REASONS = frozenset({
    "response_identity", "http_status", "dns_failure", "tls_failure", "connect_failure",
    "transport_timeout", "transport_protocol", "transport_io", "proxy_failure",
    "response_cookie", "response_range", "response_encoding", "response_media",
    "response_length", "response_limit", "duplicate_json", "invalid_json",
    "invalid_shape", "unexpected_failure",
})


def _report(plan, mode, status, *, attempts=0, raw=0, known=False, shape=None, reason=None, http_status=None):
    result = {"source": plan.operation.removesuffix("_schema"), "mode": mode,
            "status": status, "index_requests": attempts, "record_cap": plan.records,
            "raw_records": raw, "raw_count_confirmed": known or attempts == 0,
            "employer_requests": 0, "partial_shape_counts": shape or {},
            "delivery_authorized": False, "shared_production_quota_proven": False}
    if reason in _SAFE_REASONS:
        result["held_reason"] = reason
    if type(http_status) is int and 100 <= http_status <= 599:
        result["http_status"] = http_status
    return result


def _transport_reason(error):
    # Inspect bounded typed exception chain. Never parse or emit messages,
    # exception args, filenames, resolver addresses, hosts or certificates.
    current = error
    kinds = set()
    seen = set()
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        if isinstance(current,socket.gaierror):
            kinds.add("dns_failure")
        if isinstance(current,ssl.SSLError):
            kinds.add("tls_failure")
        if isinstance(current,(httpx.TimeoutException,TimeoutError)):
            kinds.add("transport_timeout")
        current = current.__cause__ or current.__context__
    for kind in ("dns_failure","tls_failure","transport_timeout"):
        if kind in kinds:
            return kind
    if isinstance(error,httpx.ProxyError):
        return "proxy_failure"
    if isinstance(error,httpx.ConnectError):
        return "connect_failure"
    if isinstance(error,httpx.ProtocolError):
        return "transport_protocol"
    if isinstance(error,httpx.RequestError):
        return "transport_io"
    return "unexpected_failure"



def _pegel_shape(rows):
    result = {"object": 0, "non_object": 0}
    for row in rows:
        if type(row) is not dict:
            result["non_object"] += 1
            continue
        result["object"] += 1
        for key in _PEGEL_FIELDS:
            value = row.get(key)
            kind = ("missing" if key not in row else "null" if value is None else
                    "string" if type(value) is str else "integer" if type(value) is int else "other")
            name = key+"_"+kind
            result[name] = result.get(name,0)+1
    return dict(sorted(result.items()))


def _read_bounded(response):
    lengths = response.headers.get_list("content-length")
    encodings = response.headers.get_list("content-encoding")
    content_types = response.headers.get_list("content-type")
    if "set-cookie" in response.headers:
        raise _ResponseHeld("response_cookie")
    if "content-range" in response.headers:
        raise _ResponseHeld("response_range")
    if encodings and encodings != ["identity"]:
        raise _ResponseHeld("response_encoding")
    if len(content_types) != 1 or content_types[0].split(";",1)[0].strip().lower() != "application/json":
        raise _ResponseHeld("response_media")
    if lengths and (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                    or len(lengths[0]) > 8 or "transfer-encoding" in response.headers):
        raise _ResponseHeld("response_length")
    if lengths and int(lengths[0]) > MAX_RESPONSE_BYTES:
        raise _ResponseHeld("response_limit")
    if response.is_stream_consumed:
        data = response.content
    else:
        raw = bytearray()
        for chunk in response.iter_raw(chunk_size=8192):
            if len(raw)+len(chunk)>MAX_RESPONSE_BYTES:
                raise _ResponseHeld("response_limit")
            raw.extend(chunk)
        data = bytes(raw)
    if len(data)>MAX_RESPONSE_BYTES:
        raise _ResponseHeld("response_limit")
    if lengths and len(data)!=int(lengths[0]):
        raise _ResponseHeld("response_length")
    def invalid_constant(_value):
        raise _ResponseHeld("invalid_json")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=invalid_constant)
    except (UnicodeError,json.JSONDecodeError):
        raise _ResponseHeld("invalid_json") from None


def _observe_once(plan: SchemaPlan, client, *, mode: str):
    # No loops/retry, no arbitrary URL, and never an employer request.
    raw = 0
    known = False
    response = None
    try:
        request = httpx.Request("GET",plan.url,headers=_HEADERS)
        response = client.send(request,stream=True,follow_redirects=False,auth=None)
        if response.history or response.request.method != "GET" or response.request.url != plan.url:
            return _report(plan,mode,"response_identity_held",attempts=1,reason="response_identity")
        if response.status_code==429 or (response.status_code==403 and "Retry-After" in response.headers):
            return _report(plan,mode,"rate_limited",attempts=1,reason="http_status",http_status=response.status_code)
        if response.status_code!=200:
            return _report(plan,mode,"index_response_held",attempts=1,reason="http_status",http_status=response.status_code)
        body = _read_bounded(response)
        obj = body.get("data") if type(body) is dict else None
        rows = (obj.get("jobs") if type(obj) is dict else None) if plan.operation=="yubhub_schema" else obj
        if type(rows) is not list:
            return _report(plan,mode,"index_contract_held",attempts=1,reason="invalid_shape",http_status=response.status_code)
        raw,known = len(rows),True
        if raw>plan.records:
            return _report(plan,mode,"record_overrun",attempts=1,raw=raw,known=True)
        if plan.operation=="pegel_schema":
            version,page=body.get("publicationEligibilityVersion"),body.get("pagination")
            if (type(version) is not int or version!=1 or type(page) is not dict
                    or any(type(page.get(k)) is not int for k in ("page","pageSize","totalCount","totalPages"))
                    or page["page"]!=1 or page["pageSize"]!=plan.records
                    or page["totalCount"]<raw or page["totalPages"]<int(raw>0)):
                return _report(plan,mode,"index_contract_held",attempts=1,raw=raw,known=True,reason="invalid_shape",http_status=response.status_code)
            shape=_pegel_shape(rows)
        else:
            shape=yub_shape(rows)
        return _report(plan,mode,"partial_schema_observed" if raw else "empty_schema_observation",
                       attempts=1,raw=raw,known=True,shape=shape)
    except Exception as error:  # noqa: BLE001 - static public status only.
        reason=error.reason if type(error) is _ResponseHeld else _transport_reason(error)
        return _report(plan,mode,"index_response_held",attempts=1,raw=raw,known=known,reason=reason,
                       http_status=response.status_code if response is not None else None)
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:  # noqa: BLE001,S110 - one-shot client will close without reuse.
                pass


