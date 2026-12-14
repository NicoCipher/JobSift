"""A dormant shared optional-ATS coordinator; no runtime or workflow entry point."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from job_scout.workable_canary_runner import core_cohort_completed

Provider = Literal["workable", "breezy"]
_PROVIDERS = frozenset({"workable", "breezy"})


@dataclass(frozen=True)
class ReservedBoard:
    provider: Provider
    board: str


class AttemptLedger(Protocol):
    """The future caller supplies the existing one-slot reservation store.

    Reserve must atomically select a board and commit the sole cohort
    reservation before returning it. Completion must independently read
    durable, successful inventory for that exact cohort, provider, board, and
    run; a provider callback's success is not sufficient.
    """

    def reserve(
        self, cohort: int, core_receipt: dict[str, object], *, enabled: frozenset[Provider],
    ) -> ReservedBoard | None: ...

    def complete(self, cohort: int, board: ReservedBoard, inventory_run_id: str) -> bool: ...


def run_optional_attempt(
    *,
    cohort: int,
    core_receipt: object,
    standalone_workable: Callable[[], dict[str, object]] | None,
    shared: bool = False,
    ledger: AttemptLedger | None = None,
    approved: Mapping[Provider, frozenset[str]] | None = None,
    collectors: Mapping[Provider, Callable[[int, ReservedBoard], dict[str, object]]] | None = None,
) -> dict[str, object]:
    """Exercise mutually exclusive paths without owning a flag, client or database.

    A failed, partial, or lost observation consumes its reservation; nothing
    falls back to another provider or to standalone Workable in shared mode.
    """
    if (
        type(cohort) is not int
        or cohort < 0
        or not isinstance(core_receipt, dict)
        or not core_cohort_completed(core_receipt, cohort)
    ):
        return {"status": "skipped_primary_not_completed"}
    if shared is False:
        if standalone_workable is None:
            return {"status": "skipped_standalone_disabled"}
        return standalone_workable()
    if (
        shared is not True
        or ledger is None
        or not approved
        or not collectors
        or not set(collectors) <= _PROVIDERS
        or not set(collectors) <= set(approved)
        or any(not approved[provider] for provider in collectors)
    ):
        return {"status": "skipped_shared_unconfigured", "completed": False}

    slot = ledger.reserve(cohort, core_receipt, enabled=frozenset(collectors))
    if slot is None:
        return {"status": "skipped_no_shared_slot", "completed": False}
    if (
        not isinstance(slot, ReservedBoard)
        or slot.provider not in collectors
        or slot.board not in approved[slot.provider]
    ):
        raise ValueError("The reserved optional ATS board is not approved for this rehearsal")

    outcome = collectors[slot.provider](cohort, slot)
    if (
        not isinstance(outcome, dict)
        or type(outcome.get("cohort")) is not int
        or outcome["cohort"] != cohort
        or outcome.get("source") != slot.provider
        or outcome.get("board") != slot.board
    ):
        raise ValueError("Optional ATS result does not match the reserved cohort and board")
    run_id = outcome.get("inventory_run_id")
    done = (
        outcome.get("status") == "success"
        and outcome.get("persisted") is True
        and isinstance(run_id, str)
        and bool(run_id.strip())
        and len(run_id) <= 100
        and ledger.complete(cohort, slot, run_id) is True
    )
    return {**outcome, "completed": done}
