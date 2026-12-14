import pytest

from job_scout.canary_slot import CanaryAttempt, CanarySlot, choose_canary_slot
from job_scout.production_registry import BREEZY_ALLOWED_BOARDS, WORKABLE_ALLOWED_BOARDS


@pytest.mark.parametrize(
    "cohorts",
    [
        range(499200, 499208),
        range(499200, 499216, 2),
        range(499200, 499264, 8),
        [499200, 499214, 499222, 499228, 499300, 499301, 499399, 499400],
    ],
)
def test_every_board_gets_an_attempt_despite_gaps_and_provider_failures(cohorts):
    history = []
    for n in cohorts:
        slot = choose_canary_slot(
            n, workable_enabled=True, breezy_enabled=True, history=tuple(history)
        )
        assert slot is not None
        # A Breezy outage does not keep it first in line nor certify completion.
        history.append(CanaryAttempt(n, slot, completed=slot.provider == "workable"))
    assert [a.slot.provider for a in history] == ["workable", "breezy"] * 4
    assert {
        a.slot.board for a in history if a.slot.provider == "workable"
    } == WORKABLE_ALLOWED_BOARDS
    assert {a.slot.board for a in history if a.slot.provider == "breezy"} == BREEZY_ALLOWED_BOARDS


def test_same_cohort_reserved_is_never_reassigned_and_disabled_provider_is_not_selected():
    attempt = CanaryAttempt(12, CanarySlot("workable", "flosum"))
    flags = {"workable_enabled": True, "breezy_enabled": True, "history": (attempt,)}
    assert choose_canary_slot(12, **flags) is None
    assert choose_canary_slot(80, **flags) == CanarySlot("breezy", "bitdeer")
    assert choose_canary_slot(80, **{**flags, "breezy_enabled": False}) == CanarySlot(
        "workable", "lawnstarter"
    )
    assert (
        choose_canary_slot(80, **{**flags, "workable_enabled": False, "breezy_enabled": False})
        is None
    )


@pytest.mark.parametrize(
    "history",
    [
        (CanaryAttempt(11, CanarySlot("workable", "unapproved")),),
        (CanaryAttempt(21, CanarySlot("workable", "flosum")),),
        (
            CanaryAttempt(11, CanarySlot("workable", "flosum")),
            CanaryAttempt(11, CanarySlot("breezy", "bitdeer")),
        ),
    ],
)
def test_untrusted_or_ambiguous_history_cannot_choose_a_source(history):
    with pytest.raises(ValueError, match="Invalid optional attempt history"):
        choose_canary_slot(20, workable_enabled=True, breezy_enabled=True, history=history)
