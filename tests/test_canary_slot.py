import pytest

from job_scout.canary_slot import CanarySlot, choose_canary_slot


def test_each_provider_rotates_all_four_boards_with_one_slot_per_cohort():
    slots = [
        choose_canary_slot(n, workable_enabled=True, breezy_enabled=True)
        for n in range(200001, 200009)
    ]
    assert all(slot is not None for slot in slots)
    for provider in ("workable", "breezy"):
        assert {s.board_rotation % 4 for s in slots if s.provider == provider} == set(range(4))


def test_only_workable_preserves_existing_cohort_order_and_off_is_off():
    assert choose_canary_slot(123, workable_enabled=True, breezy_enabled=False) == CanarySlot(
        "workable", 123
    )
    assert choose_canary_slot(123, workable_enabled=False, breezy_enabled=True) == CanarySlot(
        "breezy", 123
    )
    assert choose_canary_slot(123, workable_enabled=False, breezy_enabled=False) is None


@pytest.mark.parametrize("invalid", [True, -1, 0.5, "2"])
def test_invalid_cohort_never_yields_a_slot(invalid):
    with pytest.raises(ValueError, match="Invalid native cohort"):
        choose_canary_slot(invalid, workable_enabled=True, breezy_enabled=True)
