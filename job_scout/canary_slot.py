"""Choose at most one provider per native cohort, with fair rotation."""

from dataclasses import dataclass
from typing import Literal

CanaryProvider = Literal["workable", "breezy"]


@dataclass(frozen=True)
class CanarySlot:
    provider: CanaryProvider
    board_rotation: int


def choose_canary_slot(
    cohort: int, *, workable_enabled: bool, breezy_enabled: bool
) -> CanarySlot | None:
    if type(cohort) is not int or cohort < 0:
        raise ValueError("Invalid native cohort")
    if workable_enabled and breezy_enabled:
        # Passing the unmodified cohort into each board selector here would
        # permanently starve half of each provider's four-board allowlist.
        return CanarySlot("workable" if cohort % 2 == 0 else "breezy", cohort // 2)
    if workable_enabled:
        return CanarySlot("workable", cohort)
    if breezy_enabled:
        return CanarySlot("breezy", cohort)
    return None
