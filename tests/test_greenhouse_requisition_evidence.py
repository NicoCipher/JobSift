from validation.historical_suppression_v1.greenhouse_evidence import compare_greenhouse_requisitions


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
