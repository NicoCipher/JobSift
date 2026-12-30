"""Dormant bounded process seam for the independently admitted scheduler.

The protected launcher must supply an independently verified fixed worker,
sterile environment, kernel-enforced egress boundary, and exact private
credential loader. No worker/issuer/credential source is installed here.
A process group is a cleanup mechanism, not a network sandbox. A durable
reservation is never refunded after a child or transport becomes uncertain.
"""

import hashlib
import json
import os
import selectors
import signal
import subprocess
import time
from dataclasses import asdict, fields
from datetime import UTC, datetime

from job_scout.neon_guarded_schedule import (
    ConsumedScheduleReservation,
    ScheduleAdmissionHeld,
    ScheduleOperationEnvelope,
    consume_schedule_reservation,
)
from job_scout.neon_transfer_budget import TransferEvidence

_MAX_FRAME = 16 * 1024
_MAX_OUTPUT = 4096


def _hold():
    raise ScheduleAdmissionHeld("supervised scheduler operation held") from None


def _canonical(value):
    def encode(item):
        if type(item) is datetime and item.tzinfo is UTC:
            return item.isoformat()
        raise TypeError("invalid frame")
    return json.dumps(value, default=encode, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _hold()
            result[key] = value
        return result
    return json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=pairs)


def _record(model, values, timestamps):
    if type(values) is not dict or set(values) != {field.name for field in fields(model)}:
        _hold()
    values = values.copy()
    for key in timestamps:
        raw = values[key]
        value = datetime.fromisoformat(raw)
        if value.tzinfo is not UTC or value.isoformat() != raw:
            _hold()
        values[key] = value
    return model(**values)


def _private_frame(reservation, before, database_url):
    if (type(database_url) is not str or not database_url.startswith(("postgresql://", "postgres://"))
            or database_url != database_url.strip() or any(ord(char) < 32 for char in database_url)):
        _hold()
    frame = _canonical({"receipt": asdict(reservation), "before": before, "database_url": database_url})
    if len(frame) > _MAX_FRAME:
        _hold()
    return frame


def receive_private_handoff(raw, *, clock):
    """One trusted child pipe read; reuse the real guard without a second debit.

    The child must be the independently pinned worker, not a generic script
    or input-selected executable. The first guard clock sample is the exact
    parent pre-consumption time; all later samples are the live trusted clock.
    Existing validation rechecks the original claim, current time and meter.
    """
    try:
        if type(raw) is not bytes or not 0 < len(raw) <= _MAX_FRAME:
            _hold()
        frame = _strict_json(raw)
        if type(frame) is not dict or set(frame) != {"receipt", "before", "database_url"}:
            _hold()
        receipt = frame["receipt"]
        receipt["envelope"] = _record(ScheduleOperationEnvelope, receipt["envelope"],
                                      ("period_start", "period_end", "operation_deadline"))
        receipt["evidence"] = _record(TransferEvidence, receipt["evidence"],
                                      ("period_start", "period_end", "captured_at", "metadata_updated_at"))
        reservation = _record(ConsumedScheduleReservation, receipt, ("claimed_at",))
        before = datetime.fromisoformat(frame["before"])
        if before.tzinfo is not UTC or _private_frame(reservation, before, frame["database_url"]) != raw:
            _hold()
        if not before <= reservation.claimed_at <= clock() < reservation.envelope.operation_deadline:
            _hold()
    except Exception:  # noqa: BLE001 -- private malformed frame must not leak.
        _hold()
    first = True
    used = False

    def guarded_clock():
        nonlocal first
        if first:
            first = False
            return before
        return clock()

    def consume_once(expected, at):
        nonlocal used
        if used or expected != reservation.envelope or at != before:
            return None
        used = True
        return reservation

    return reservation.envelope, frame["database_url"], guarded_clock, consume_once, hashlib.sha256(raw).hexdigest()


def _decision(value, expected, before, after):
    keys = {"should_run", "cohort", "current_cohort", "last_completed_cohort", "recovery"}
    if expected.check_auto_proof_receipts:
        keys.add("proof_receipt_due")
    if type(value) is not dict or set(value) != keys or type(value["should_run"]) is not bool:
        _hold()
    if "proof_receipt_due" in value and type(value["proof_receipt_due"]) is not bool:
        _hold()
    if (type(value["current_cohort"]) is not int
            or not int(before.timestamp() // 3600) <= value["current_cohort"] <= int(after.timestamp() // 3600)):
        _hold()
    for key in ("cohort", "last_completed_cohort"):
        if value[key] is not None and (type(value[key]) is not int or value[key] < -1):
            _hold()
    last, cohort, current = value["last_completed_cohort"], value["cohort"], value["current_cohort"]
    if type(last) is not int or value["should_run"] is not (last < current):
        _hold()
    if cohort != (last + 1 if last < current else None):
        _hold()
    recovery = value["recovery"]
    if (type(recovery) is not dict or set(recovery) != {"recovered", "reason", "previous_completed_cohort",
                                                     "resumed_before_cohort", "skipped_cohorts"}
            or type(recovery["recovered"]) is not bool or recovery["reason"] not in {
                "initialized", "within_lag_limit", "no_obsolete_cohorts", "stale_backlog"}
            or type(recovery["skipped_cohorts"]) is not int or recovery["skipped_cohorts"] < 0):
        _hold()
    for key in ("previous_completed_cohort", "resumed_before_cohort"):
        if recovery[key] is not None and (type(recovery[key]) is not int or recovery[key] < -1):
            _hold()
    return value


def _remaining(deadline):
    result = deadline - time.monotonic()
    if result <= 0:
        _hold()
    return result


def _kill_reap(child, group):
    # Never signal the supervisor group on broken launcher metadata.
    try:
        if group:
            os.killpg(child.pid, signal.SIGKILL)
        elif child.poll() is None:
            child.kill()
    except ProcessLookupError:
        pass
    except OSError:
        _hold()
    try:
        child.wait(timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        _hold()


def _exchange(child, frame, deadline):
    if child.stdin is None or child.stdout is None or child.stderr is not None:
        _hold()
    source, sink = child.stdout.fileno(), child.stdin.fileno()
    os.set_blocking(source, False)
    os.set_blocking(sink, False)
    sent, output = 0, bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(source, selectors.EVENT_READ)
        selector.register(sink, selectors.EVENT_WRITE)
        while selector.get_map():
            for key, event in selector.select(_remaining(deadline)):
                if event == selectors.EVENT_WRITE:
                    sent += os.write(sink, frame[sent:sent + 4096])
                    if sent == len(frame):
                        selector.unregister(sink)
                        child.stdin.close()
                elif event == selectors.EVENT_READ:
                    part = os.read(source, min(4096, _MAX_OUTPUT + 1 - len(output)))
                    if not part:
                        selector.unregister(source)
                    else:
                        output.extend(part)
                        if len(output) > _MAX_OUTPUT:
                            _hold()
    if sent != len(frame) or child.wait(timeout=_remaining(deadline)) != 0:
        _hold()
    return bytes(output)


def supervise_schedule(*, expected, clock, consume_once, load_private_database_url, spawn_fixed_worker):
    """Reserve once BEFORE private credential load or fixed-worker spawn.

    `spawn_fixed_worker()` is a trusted, independently attested no-argument
    launcher, not user-provided argv/env. It must create a new process group,
    PIPE stdin/stdout, DEVNULL stderr, close inherited handles, and enforce
    its own spawn bound and kernel egress restrictions. No hosted implementation
    exists. The frame is delivered once over the private pipe, never args/env.
    """
    if not callable(load_private_database_url) or not callable(spawn_fixed_worker):
        _hold()
    reservation, before, after = consume_schedule_reservation(expected=expected, clock=clock, consume_once=consume_once)
    deadline = time.monotonic() + (expected.operation_deadline - after).total_seconds()
    child, group = None, False
    try:
        frame = _private_frame(reservation, before, load_private_database_url())
        _remaining(deadline)
        child = spawn_fixed_worker()
        if type(child) is not subprocess.Popen:
            _hold()
        group = os.getpgid(child.pid) == child.pid
        if not group:
            _hold()
        output = _exchange(child, frame, deadline)
        # Child exited; any remaining group member makes completion uncertain.
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            pass
        else:
            _hold()
        response = _strict_json(output)
        if (type(response) is not dict or set(response) != {"handoff_sha256", "decision"}
                or response["handoff_sha256"] != hashlib.sha256(frame).hexdigest()):
            _hold()
        finished = clock()
        if not after <= finished < expected.operation_deadline:
            _hold()
        return _decision(response["decision"], expected, before, finished)
    except BaseException:  # noqa: BLE001 -- cancellation also kills/reaps; never expose child output.
        if child is not None and type(child) is subprocess.Popen:
            _kill_reap(child, group)
        _hold()
    finally:
        if child is not None and type(child) is subprocess.Popen:
            for pipe in (child.stdin, child.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        _hold()
