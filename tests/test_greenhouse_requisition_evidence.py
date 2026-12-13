from datetime import UTC, datetime, timedelta

from validation.historical_suppression_v1.greenhouse_evidence import (
    classify_greenhouse_history_peers,
    compare_greenhouse_requisitions,
)


def detail(post, job, requisition):
    return {
        "id": post,
        "internal_job_id": job,
        "requisition_id": requisition,
        "absolute_url": f"https://job-boards.greenhouse.io/demo/jobs/{post}?gh_src=example",
    }


def test_public_posts_can_share_one_requisition():
    a = detail(101, 900, "JR-1")
    b = detail(102, 900, "JR-1")
    assert compare_greenhouse_requisitions("demo", (101, 102), (a, b)) == "same"


def test_both_official_ids_can_prove_distinct_requisitions():
    a = detail(101, 900, "JR-1")
    b = detail(102, 901, "JR-2")
    assert compare_greenhouse_requisitions("demo", (101, 102), (a, b)) == "distinct"
    assert compare_greenhouse_requisitions("demo", (101, 103), (a, b)) == "unresolved"
    assert compare_greenhouse_requisitions("demo", (101, 102), (a, {**b, "requisition_id": "JR-1"})) == "unresolved"
    assert compare_greenhouse_requisitions("demo", (101, 102), (a, {**b, "internal_job_id": None})) == "unresolved"
    assert compare_greenhouse_requisitions("wrong-board", (101, 102), (a, b)) == "unresolved"

def test_shadow_requires_every_blocking_peer_and_never_overrides_history():
    assembled = datetime(2026, 12, 13, tzinfo=UTC)
    a, b, c = detail(101, 900, "JR-1"), detail(102, 901, "JR-2"), detail(103, 902, "JR-3")
    args = {
        "board": "demo",
        "candidate_id": 101,
        "peer_ids": (102, 103),
        "assembled_at": assembled,
        "official_details": {101: a, 102: b, 103: c},
        "original_publications": {
            101: assembled - timedelta(hours=4),
            102: assembled - timedelta(days=2),
            103: assembled - timedelta(days=3),
        },
        "direct_history": False,
        "delivered_group": False,
        "history_complete": True,
    }

    def classify(**changes):
        return classify_greenhouse_history_peers(**{**args, **changes})

    assert classify() == "possible_template_collision"
    assert classify(direct_history=True) == "protected"
    assert classify(delivered_group=True) == "protected"
    assert classify(history_complete=False) == "unresolved"
    assert classify(official_details={101: a, 102: b}) == "unresolved"
    assert classify(official_details={101: a, 103: detail(103, 900, "JR-1")}) == "protected"
    assert classify(original_publications={101: assembled, 102: assembled}) == "unresolved"
    assert classify(original_publications={101: assembled, 102: assembled, 103: assembled+timedelta(seconds=1)}) == "unresolved"
    assert classify(peer_ids=(102, 102)) == "unresolved"
    assert classify(peer_ids=()) == "unresolved"
