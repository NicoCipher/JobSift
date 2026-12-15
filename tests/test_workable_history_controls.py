import pytest
from test_workable import CODE, DETAIL, ROW, collect

from job_scout.storage.sqlite import SQLiteRepository

DESCRIPTION = "<p>" + (
    "Build durable routing systems and scale data queues. "
    "Investigate production issues with the platform team and own customer uptime. "
    "Write tests and collaborate with engineers across infrastructure deployments. "
) * 2 + "</p>"


def candidate(code, *, locations=None, text=DESCRIPTION, created="2026-12-12", published="2026-12-12"):
    row = {**ROW, "shortcode": code, "created_at": created, "published_on": published}
    if locations is not None:
        row["locations"] = locations
    result, _ = collect(rows=[row], detail={**DETAIL, "shortcode": code, "description": text, "published": published + "T00:00:00Z"})
    return result.jobs[0]


@pytest.mark.parametrize("mode", ["intact", "stripped", "same_batch"])
def test_workable_history_distinguishes_provider_post_from_delivery_group(tmp_path, mode):
    assert_workable_history_order(SQLiteRepository(tmp_path / "disposable.sqlite3"), mode)


def assert_workable_history_order(repo, mode):
    """Characterize exact current behavior, not approval to publish a later repost."""
    assert mode in {"intact", "stripped", "same_batch"}
    first = candidate(CODE, created="2026-12-10", published="2026-12-10")
    repo.upsert_jobs([first])
    repo.mark_exported(first.id, "fixture-client", "fixture-destination")
    republished = candidate(CODE, created="2026-12-10")
    assert republished.posted_at is None
    if mode == "stripped":
        repo.upsert_jobs([republished])

    clone = candidate("1122334455")
    separate = candidate("9988776655", locations=[
        {"country": "United States", "region": "California", "hidden": False},
    ])
    near_clone = candidate("AB12345678", text=DESCRIPTION.replace("durable", "reliable", 1))
    later = [clone, separate, near_clone]
    repo.upsert_jobs(([republished] if mode == "same_batch" else []) + later)
    assert repo.is_exported(first.id, "fixture-client", "fixture-destination")
    assert clone.id != first.id and clone.posted_at is not None
    expected_duplicate = mode == "intact"
    assert (repo.delivery_group_id(clone.id) == repo.delivery_group_id(first.id)) == expected_duplicate
    assert repo.is_exported(clone.id, "fixture-client", "fixture-destination") == expected_duplicate
    assert not repo.is_exported(clone.id, "fixture-client", "different-destination")
    for job in (separate, near_clone):
        assert repo.delivery_group_id(job.id) != repo.delivery_group_id(first.id)
        assert not repo.is_exported(job.id, "fixture-client", "fixture-destination")
    with repo.connect() as db:
        assert db.execute("select count(*) as n from jobs").fetchone()["n"] == 4
        assert db.execute("select count(*) as n from exports").fetchone()["n"] == 1
