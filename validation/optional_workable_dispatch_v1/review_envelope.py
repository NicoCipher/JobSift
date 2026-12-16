"""Dormant POSIX envelope for one signed Workable review; no live adapter or CLI.

Byte limits are caller-approved *program* limits, not TLS/DNS/wire quotas. The
trusted host must supply a bounded reader, authenticated claim adapter and worker.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from typing import Protocol

import httpx

from job_scout.collectors.workable import WorkableCollector
from job_scout.production_registry import WORKABLE_ALLOWED_BOARDS
from validation.optional_workable_dispatch_v1.dispatch import (
    CoreScope,
    ReservedRoute,
    dispatch_once,
)

_MAX_TRIAL_SECONDS = 50
_MAX_DETAILS = 8
_CODE = re.compile(r"[A-Z0-9]{8,24}", re.ASCII)


class EnvelopeHeld(RuntimeError):
    """Local scope/budget hold, not evidence of provider failure."""


@dataclass(frozen=True)
class ReviewLimits:
    request_bytes: int
    response_header_bytes: int
    response_bytes: int

    def __post_init__(self) -> None:
        if any(
            type(limit) is not int or limit < 1
            for limit in (self.request_bytes, self.response_header_bytes, self.response_bytes)
        ):
            raise ValueError("provide explicit positive review byte limits")


class ReviewResponse(Protocol):
    status: int
    headers: Iterable[tuple[bytes, bytes]]

    def read(self, limit: int) -> bytes: ...


class _ReadWithinLimit(httpx.SyncByteStream):
    def __init__(self, response: ReviewResponse, stack: ExitStack, owner: _OneBoardTransport):
        self.response, self.stack, self.owner = response, stack, owner

    def __iter__(self) -> Iterator[bytes]:
        try:
            while True:
                # Read at most one byte past the shared body budget to detect overflow.
                limit = min(8192, self.owner.limits.response_bytes - self.owner.response_bytes + 1)
                chunk = self.response.read(limit)
                if type(chunk) is not bytes or len(chunk) > limit:
                    raise EnvelopeHeld("reader is not bounded")
                if not chunk:
                    return
                self.owner.response_bytes += len(chunk)
                if self.owner.response_bytes > self.owner.limits.response_bytes:
                    raise EnvelopeHeld("body budget")
                yield chunk
        finally:
            self.close()

    def close(self) -> None:
        self.stack.close()


class _OneBoardTransport(httpx.BaseTransport):
    def __init__(
        self,
        board: str,
        limits: ReviewLimits,
        open_response: Callable[[httpx.Request], AbstractContextManager[ReviewResponse]],
    ) -> None:
        if board not in WORKABLE_ALLOWED_BOARDS:
            raise ValueError("unapproved board")
        self.board, self.limits, self.open_response = board, limits, open_response
        self.request_bytes = self.response_bytes = self.header_bytes = 0
        self.listed = False
        self.details: set[str] = set()

    @staticmethod
    def _headers_size(headers: Iterable[tuple[bytes, bytes]]) -> int:
        return sum(len(k) + len(v) + 4 for k, v in headers) + 2

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (
            request.method != "GET" or url.scheme != "https" or url.host != "apply.workable.com"
            or url.port is not None or url.userinfo or url.query or url.fragment or request.content
        ):
            raise EnvelopeHeld("request scope")
        board_path = f"/api/v1/widget/accounts/{self.board}"
        detail_prefix = f"/api/v2/accounts/{self.board}/jobs/"
        if url.path == board_path and not self.listed:
            self.listed = True
        elif self.listed and url.path.startswith(detail_prefix):
            code = url.path.removeprefix(detail_prefix)
            if not _CODE.fullmatch(code) or code in self.details or len(self.details) >= _MAX_DETAILS:
                raise EnvelopeHeld("detail scope")
            self.details.add(code)
        else:
            raise EnvelopeHeld("board scope")

        # Rebuild the exact safe logical request: no redirects, cookies, token,
        # compression, client-selected headers, or ambient proxy settings.
        safe = httpx.Request(
            "GET", f"https://apply.workable.com{url.path}",
            headers={"Accept": "application/json", "Accept-Encoding": "identity",
                     "User-Agent": "JobSift Workable review (public read only)"},
        )
        self.request_bytes += len(safe.url.raw_path) + len(b"GET  HTTP/1.1\r\n")
        self.request_bytes += self._headers_size(safe.headers.raw)
        if self.request_bytes > self.limits.request_bytes:
            raise EnvelopeHeld("request budget")

        with ExitStack() as stack:
            response = stack.enter_context(self.open_response(safe))
            self.header_bytes += 2  # empty line
            passed: dict[str, str] = {}
            for name, value in response.headers:
                if type(name) is not bytes or type(value) is not bytes:
                    raise EnvelopeHeld("invalid response headers")
                self.header_bytes += len(name) + len(value) + 4
                if self.header_bytes > self.limits.response_header_bytes:
                    raise EnvelopeHeld("header budget")
                lowered = name.lower()
                if lowered == b"content-encoding" and value.strip().lower() != b"identity":
                    raise EnvelopeHeld("encoded response")
                if lowered == b"retry-after":
                    passed["retry-after"] = value.decode("latin1")
            if self.header_bytes > self.limits.response_header_bytes:
                raise EnvelopeHeld("header budget")
            if type(response.status) is not int or not 100 <= response.status <= 599:
                raise EnvelopeHeld("invalid response status")
            return httpx.Response(
                response.status, headers=passed,
                stream=_ReadWithinLimit(response, stack.pop_all(), self),
            )


def collect_review(
    *,
    approved_board: str,
    limits: ReviewLimits,
    expected: CoreScope,
    route: ReservedRoute,
    signature: bytes,
    authenticate: Callable,
    open_claimant: Callable,
    open_response: Callable[[httpx.Request], AbstractContextManager[ReviewResponse]],
    now: Callable,
) -> dict:
    """Call the existing signed, exclusive path without a writer or fallback."""
    if (
        type(route) is not ReservedRoute or route.purpose != "review_only"
        or approved_board not in WORKABLE_ALLOWED_BOARDS or route.board != approved_board
    ):
        return {"status": "held_scope"}

    def no_legacy():
        raise AssertionError("review cannot call the legacy collector")

    def open_collector() -> WorkableCollector:
        # Client is created only after the exact attested claim has committed.
        client = resources.enter_context(httpx.Client(
            transport=_OneBoardTransport(approved_board, limits, open_response),
            follow_redirects=False, trust_env=False,
        ))
        return WorkableCollector(client, detail_budget=_MAX_DETAILS, clock=now)

    try:
        with ExitStack() as resources:
            result = dispatch_once(
                standalone=no_legacy, mode="reserved", expected=expected, route=route,
                signature=signature, authenticate=authenticate, open_claimant=open_claimant,
                collector_factory=open_collector, now=now,
            )
    except EnvelopeHeld:
        return {"status": "held_transfer"}
    if result.get("status") in {"reserved_route_held", "skipped_no_committed_claim"}:
        return {"status": "held_scope"}
    if (
        result.get("review_only") is not True or result.get("persisted") is not False
        or result.get("completed") is not False or result.get("board") != approved_board
    ):
        raise ValueError("invalid review result")
    return {
        "status": "reviewed" if result["status"] == "success" else "incomplete",
        "board": approved_board,
        "raw_postings": result["raw_postings"],
        "known_publication": result["known_publication"],
    }


def _checked_receipt(raw: bytes, board: str) -> dict:
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate receipt field")
        return fields

    result = json.loads(raw, object_pairs_hook=unique)
    if type(result) is not dict:
        raise ValueError("invalid receipt")
    status = result.get("status")
    if status in ("held_scope", "held_transfer") and set(result) == {"status"}:
        return result
    if (
        status not in ("reviewed", "incomplete")
        or set(result) != {"status", "board", "raw_postings", "known_publication"}
        or result["board"] != board
    ):
        raise ValueError("receipt outside scope")
    raw_postings, known = result["raw_postings"], result["known_publication"]
    # Some incomplete provider responses did not contain a listing count.
    counters_ok = type(known) is int and (
        (type(raw_postings) is int and 0 <= known <= raw_postings)
        or (status == "incomplete" and raw_postings is None and known == 0)
    )
    if not counters_ok:
        raise ValueError("invalid receipt counters")
    return result


def supervise_review_worker(
    trusted_argv: tuple[str, ...],
    *,
    approved_board: str,
    max_receipt_bytes: int,
    deadline_seconds: float = _MAX_TRIAL_SECONDS,
) -> dict:
    """Run exactly one pinned worker; caller never routes untrusted argv here.

    The isolated host chooses that worker, supplies only its claim capability,
    and drains legacy execution. No shell, inherited environment, credentials or
    retry are supplied here. This supervisor must be the only reaper of its
    child. Group cleanup does not stop a deliberately detached process; the
    isolated host owns that trust boundary.
    """
    if os.name != "posix" or not hasattr(os, "waitid") or not hasattr(os, "WNOWAIT"):
        raise RuntimeError("POSIX supervisor with non-reaping child status required")
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise RuntimeError("supervisor requires exclusive child ownership")
    if (
        approved_board not in WORKABLE_ALLOWED_BOARDS or not trusted_argv
        or not os.path.isabs(trusted_argv[0])
        or type(deadline_seconds) not in (float, int)
        or not 0 < deadline_seconds <= _MAX_TRIAL_SECONDS
        or type(max_receipt_bytes) is not int or max_receipt_bytes < 1
    ):
        raise ValueError("explicit board, pinned executable and bounded envelope required")

    deadline = time.monotonic() + deadline_seconds
    proc = subprocess.Popen(
        trusted_argv, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
        close_fds=True, env={}, start_new_session=True,
    )
    receipt = bytearray()

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                if not selector.select(remaining()):
                    raise TimeoutError
                chunk = os.read(proc.stdout.fileno(), min(8192, max_receipt_bytes - len(receipt) + 1))
                if not chunk:
                    break
                receipt.extend(chunk)
                if len(receipt) > max_receipt_bytes:
                    return {"status": "held_receipt"}
        # Read the exit status without giving up ownership of the PID/PGID.
        # EOF alone is not proof that the original child exited.
        while True:
            remaining()
            ended = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if ended is not None:
                if ended.si_code != os.CLD_EXITED or ended.si_status != 0:
                    return {"status": "held_worker"}
                break
            time.sleep(min(0.01, remaining()))
        result = _checked_receipt(receipt, approved_board)
        remaining()
        return result
    except (subprocess.TimeoutExpired, TimeoutError):
        return {"status": "held_deadline"}
    except (TypeError, ValueError):
        return {"status": "held_receipt"}
    finally:
        try:
            # start_new_session made the leader PID the session's group ID.
            # Confirm it remains our child (running or unreaped after exit)
            # before signaling that group. Do not poll/wait before SIGKILL.
            try:
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError as exc:
                raise RuntimeError("worker ownership lost; group not signaled") from exc
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        finally:
            proc.stdout.close()
