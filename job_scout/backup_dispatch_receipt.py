"""Pure readback proof for a JobSift backup timer reservation.

No API client, credential, scheduler, or write operation belongs here.
"""
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

WORKFLOW_ID = 372329489
REPOSITORY = "NicoCipher/JobSift"


@dataclass(frozen=True)
class BackupIntent:
    slot: str
    request_id: str
    head_sha: str
    actor_id: int
    reserved_at: datetime


@dataclass(frozen=True)
class DispatchReceipt:
    state: Literal["matched", "incomplete", "invalid", "missing", "ambiguous", "head_changed"]
    run_id: int | None = None


def _id(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _name(value: object) -> object:
    return value.get("full_name") if isinstance(value, Mapping) else None


def _actor(value: object) -> int | None:
    return _id(value.get("id")) if isinstance(value, Mapping) else None


def _created(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.utcoffset() == timedelta(0) else None


def reconcile_backup_dispatch(
    intent: BackupIntent,
    runs: Sequence[Mapping[str, object]],
    *,
    complete_scan: bool,
    returned_run_id: int | None = None,
) -> DispatchReceipt:
    """Match exact accepted dispatch, never completion or Sheet delivery.

    A missing or ambiguous row never authorizes another dispatch. The caller
    must use an authenticated, complete scan of the reservation's time range.
    """
    if complete_scan is not True:
        return DispatchReceipt("incomplete")
    if (
        not re.fullmatch(r"[0-9a-f]{32}", intent.request_id)
        or not re.fullmatch(r"[0-9a-f]{40}", intent.head_sha)
        or _id(intent.actor_id) is None
        or (returned_run_id is not None and _id(returned_run_id) is None)
        or intent.reserved_at.utcoffset() is None
        or not re.fullmatch(r"timer-[0-9]{8}T[0-9]{2}(?:25|55)Z", intent.slot)
    ):
        return DispatchReceipt("invalid")
    try:
        slot = datetime.strptime(intent.slot, "timer-%Y%m%dT%H%MZ").replace(tzinfo=UTC)
    except ValueError:
        return DispatchReceipt("invalid")
    limit = slot + timedelta(minutes=20)
    if not slot <= intent.reserved_at < limit:
        return DispatchReceipt("invalid")
    title = f"JobSift backup timer {intent.slot} [{intent.request_id}]"
    if any(not isinstance(row, Mapping) for row in runs):
        return DispatchReceipt("invalid")
    # A fully paginated snapshot can repeat a run ID across inconsistent
    # rows. Reject the whole snapshot before binding or closing any slot.
    ids = [_id(row.get("id")) for row in runs]
    if None in ids:
        return DispatchReceipt("invalid")
    if len(ids) != len(set(ids)):
        return DispatchReceipt("ambiguous")
    candidates = [row for row in runs if row.get("display_title") == title]
    if len(candidates) != 1:
        return DispatchReceipt("missing" if not candidates else "ambiguous")
    row = candidates[0]
    created = _created(row.get("created_at"))
    run_id = _id(row.get("id"))
    if (
        run_id is None
        or _id(row.get("workflow_id")) != WORKFLOW_ID
        or _name(row.get("repository")) != REPOSITORY
        or _name(row.get("head_repository")) != REPOSITORY
        or row.get("head_branch") != "main"
        or (returned_run_id is not None and run_id != returned_run_id)
        or _actor(row.get("actor")) != intent.actor_id
        or _actor(row.get("triggering_actor")) != intent.actor_id
        or row.get("event") != "workflow_dispatch"
        or _id(row.get("run_attempt")) != 1
        or created is None
        # GitHub emits created_at to the second, truncate the local stamp.
        or not intent.reserved_at.replace(microsecond=0) <= created < limit
    ):
        return DispatchReceipt("invalid")
    actual_sha = row.get("head_sha")
    if not isinstance(actual_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", actual_sha):
        return DispatchReceipt("invalid")
    if actual_sha != intent.head_sha:
        # The exact token was observed, but this workflow is not the
        # reserved build. Hold the slot for review; never retry it.
        return DispatchReceipt("head_changed", run_id)
    return DispatchReceipt("matched", run_id)
