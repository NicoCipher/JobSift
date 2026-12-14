"""Disposable shared-budget orchestration for Workable/Breezy shadows."""

from collections.abc import Callable, Mapping

from job_scout.canary_slot import CanaryProvider, CanarySlot
from job_scout.storage.disposable_canary_attempts import DisposableCanaryAttempts


def run_optional_shadow(
    ledger: DisposableCanaryAttempts,
    *,
    cohort: int,
    core_receipt: object,
    collectors: Mapping[CanaryProvider, Callable[[int, CanarySlot], dict]],
    verified_inventory: Callable[[int, CanarySlot, str], bool],
) -> dict:
    """Reserve before constructing a collector; never activate a live provider.

    Each callback is lazy and may open a per-board collector only when
    dispatched. An attempted slot stays consumed after a failure or partial
    observation. Durable inventory proof, not the collector's assertion,
    must be accepted before marking the rehearsal reservation completed.
    """
    if type(ledger) is not DisposableCanaryAttempts:
        raise ValueError("The shadow harness requires the disposable attempt ledger")
    if not set(collectors) <= {"workable", "breezy"}:
        raise ValueError("Unapproved shadow collector")
    slot = ledger.reserve(
        cohort,
        core_receipt,
        workable_enabled="workable" in collectors,
        breezy_enabled="breezy" in collectors,
    )
    if slot is None:
        return {"status": "skipped", "completed": False}
    outcome = collectors[slot.provider](cohort, slot)
    if (
        not isinstance(outcome, dict)
        or type(outcome.get("cohort")) is not int
        or outcome["cohort"] != cohort
        or outcome.get("source") != slot.provider
        or outcome.get("board") != slot.board
    ):
        raise ValueError("Optional observation does not match the reserved slot")
    run_id = outcome.get("inventory_run_id")
    complete = (
        outcome.get("status") == "success"
        and outcome.get("persisted") is True
        and isinstance(run_id, str)
        and 0 < len(run_id) <= 100
        and verified_inventory(cohort, slot, run_id) is True
        and ledger.complete(cohort, slot)
    )
    return {**outcome, "completed": complete}
