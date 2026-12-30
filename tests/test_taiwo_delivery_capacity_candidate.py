from pathlib import Path

from job_scout.search_brief import load_search_brief
from job_scout.sourcing_plan import load_sourcing_plan


def test_two_per_employer_candidate_preserves_all_other_policy_and_sources():
    root = Path(__file__).resolve().parents[1] / "config"
    old_plan, new_plan = [
        load_sourcing_plan(root / "sourcing_plans" / f"taiwo_software_remote_us_v{n}.json")
        for n in (2, 3)
    ]
    assert old_plan.plan_id == "taiwo-software-remote-us-v2"
    assert new_plan.plan_id == "taiwo-software-remote-us-v3"
    assert old_plan.model_dump(exclude={"plan_id", "search_brief"}) == new_plan.model_dump(
        exclude={"plan_id", "search_brief"}
    )
    old_brief, new_brief = [
        load_search_brief(root / "sourcing_plans" / plan.search_brief)
        for plan in (old_plan, new_plan)
    ]
    assert old_brief.delivery_policy.max_jobs_per_employer_per_batch == 1
    assert new_brief.delivery_policy.max_jobs_per_employer_per_batch == 2
    assert new_brief.delivery_policy.model_copy(
        update={"max_jobs_per_employer_per_batch": 1}
    ) == old_brief.delivery_policy
    assert old_brief.model_dump(exclude={"delivery_policy"}) == new_brief.model_dump(
        exclude={"delivery_policy"}
    )


def test_three_per_employer_candidate_preserves_all_other_policy_and_sources():
    root = Path(__file__).resolve().parents[1] / "config"
    old_plan, new_plan = [
        load_sourcing_plan(root / "sourcing_plans" / f"taiwo_software_remote_us_v{n}.json")
        for n in (2, 4)
    ]
    assert new_plan.plan_id == "taiwo-software-remote-us-v4"
    assert old_plan.model_dump(exclude={"plan_id", "search_brief"}) == new_plan.model_dump(
        exclude={"plan_id", "search_brief"}
    )
    old, new = [
        load_search_brief(root / "sourcing_plans" / plan.search_brief)
        for plan in (old_plan, new_plan)
    ]
    assert new.delivery_policy.max_jobs_per_employer_per_batch == 3
    assert new.delivery_policy.model_copy(update={"max_jobs_per_employer_per_batch": 1}) == old.delivery_policy
    assert old.model_dump(exclude={"delivery_policy", "notes"}) == new.model_dump(
        exclude={"delivery_policy", "notes"}
    )
    assert new.notes == old.notes.replace(
        "Delivery allows at most one job per employer per batch.",
        "Delivery allows at most three distinct verified jobs per employer per batch.",
    )
