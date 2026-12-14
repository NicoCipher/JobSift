"""Plan one optional source from trusted, reserved attempt history.

The eventual caller must read and reserve inside the same durable transaction,
before requesting any provider. A skipped core cohort never reserves a slot.
An attempted but failed observation still rotates out like a successful one.
"""

from dataclasses import dataclass
from typing import Literal

from job_scout.production_registry import BREEZY_ALLOWED_BOARDS, WORKABLE_ALLOWED_BOARDS

CanaryProvider = Literal["workable", "breezy"]
_BOARDS = {"workable": WORKABLE_ALLOWED_BOARDS, "breezy": BREEZY_ALLOWED_BOARDS}
_PRIORITY = ("workable", "breezy")


@dataclass(frozen=True)
class CanarySlot:
    provider: CanaryProvider
    board: str


@dataclass(frozen=True)
class CanaryAttempt:
    cohort: int
    slot: CanarySlot
    completed: bool = False


def choose_canary_slot(
    cohort: int,
    *,
    workable_enabled: bool,
    breezy_enabled: bool,
    history: tuple[CanaryAttempt, ...],
) -> CanarySlot | None:
    if type(cohort) is not int or cohort < 0:
        raise ValueError("Invalid native cohort")
    enabled = tuple(
        provider
        for provider, on in zip(_PRIORITY, (workable_enabled, breezy_enabled), strict=True)
        if on
    )
    seen: set[int] = set()
    last_provider: dict[CanaryProvider, int] = {}
    last_board: dict[CanarySlot, int] = {}
    for attempt in history:
        if (
            type(attempt.cohort) is not int
            or not 0 <= attempt.cohort <= cohort
            or attempt.cohort in seen
            or attempt.slot.board not in _BOARDS.get(attempt.slot.provider, ())
            or type(attempt.completed) is not bool
        ):
            raise ValueError("Invalid optional attempt history")
        seen.add(attempt.cohort)
        provider = attempt.slot.provider
        last_provider[provider] = max(last_provider.get(provider, -1), attempt.cohort)
        last_board[attempt.slot] = max(last_board.get(attempt.slot, -1), attempt.cohort)
    if not enabled or cohort in seen:
        return None
    provider = min(enabled, key=lambda p: (last_provider.get(p, -1), _PRIORITY.index(p)))
    return min(
        (CanarySlot(provider, board) for board in _BOARDS[provider]),
        key=lambda slot: (last_board.get(slot, -1), slot.board),
    )
