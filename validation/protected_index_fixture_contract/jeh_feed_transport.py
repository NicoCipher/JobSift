"""Branch-only bounded JEH feed helpers.

These four response helpers and one transport wrapper have identical ASTs to
the reviewed local and hosted schema carriers. No Pegel/YubHub source plans,
production index adapter, database, additional source or retry is included.
"""
from __future__ import annotations

import json
import socket
import ssl

import httpx

MAX_RESPONSE_BYTES = 2_000_000
JEH_MIN_FEED_INTERVAL_SECONDS = 3_600
_STERILE_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}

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


class _SingleAttempt(httpx.BaseTransport):
    def __init__(self, inner, url):
        self.inner = inner
        self.url = url
        self.attempts = 0

    def handle_request(self, request):
        if (self.attempts or request.method != "GET" or request.url != self.url
                or set(request.headers) != {"host", "accept", "accept-encoding"}
                or request.headers["accept"] != "application/json"
                or request.headers["accept-encoding"] != "identity"):
            raise httpx.RequestError("local source shape held", request=request)
        # Count/consume before any driver call. There is no retry, even when
        # transmission or response receipt is uncertain.
        self.attempts = 1
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()
