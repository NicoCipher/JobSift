from datetime import UTC, datetime

import httpx

from job_scout import cypher_matches as manual_yield
from job_scout.collectors.greenhouse import GreenhouseCollector, _GreenhouseJob
from job_scout.domain.models import SourceTarget


def posting(n, now):
    return {
        "id": n,
        "title": "Backend Software Engineer",
        "location": {"name": "Remote US"},
        "first_published": now.isoformat(),
        "absolute_url": f"https://job-boards.greenhouse.io/yield-9/jobs/{n}",
        "content": "Build customer web applications and backend APIs for our clients.",
    }


def test_postscript_growth_ai_market_and_fleetio_parts_application_duties():
    from job_scout.search_brief import load_search_brief

    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    row = posting(47, datetime.now(UTC))
    row.update(
        title="Senior Fullstack Engineer, Growth / AI",
        location={"name": "Remote"},
        content="This position is fully remote and can be based in the US or Canada.",
    )
    job = GreenhouseCollector()._normalize(
        _GreenhouseJob.model_validate(row), SourceTarget(board_id="yield-9", company="Example")
    )
    job = job.model_copy(update={"country": None, "eligible_countries": set()})
    recovered = manual_yield.explicit_remote_market(job)
    assert recovered.eligible_countries == {"United States", "Canada"}
    assert manual_yield.assess_manual_role(recovered, brief).decision.value == "strong_match"
    for text in ("Our customers are in the US.", row["content"] + " Canada only."):
        unknown = job.model_copy(update={"description_text": text})
        assert not manual_yield.explicit_remote_market(unknown).eligible_countries
    spain = job.model_copy(update={"location_text": "Remote Spain"})
    assert manual_yield.explicit_remote_market(spain).eligible_countries == {"Spain"}
    product = recovered.model_copy(
        update={
            "title": "Senior Product Engineer, Parts",
            "description_text": "Build software for customers to manage orders. Writing code in Ruby on Rails, ship new features.",
        }
    )
    assert manual_yield.assess_manual_role(product, brief).decision.value == "strong_match"
    for change in ({"title": "Product Manager"}, {"description_text": "Support Rails users."}):
        rejected = product.model_copy(update=change)
        assert manual_yield.assess_manual_role(rejected, brief).decision.value == "reject"


def test_reddit_specialized_staff_role_needs_explicit_role_and_application_work():
    from job_scout.search_brief import load_search_brief

    brief = load_search_brief("config/search_briefs/taiwo_software_remote_us_v2.json")
    row = posting(48, datetime.now(UTC))
    row.update(
        title="Staff Engineer, Ads Recommendations and Forecasting",
        location={"name": "Remote - United States"},
        content=(
            "We’re looking for a Staff Backend Engineer to build services that deliver "
            "alerts to advertisers. Build alert features in Ads Manager. "
            "Experience shipping, and operating backend services and APIs."
        ),
    )
    job = GreenhouseCollector()._normalize(
        _GreenhouseJob.model_validate(row), SourceTarget(board_id="yield-9", company="Example")
    )
    assert manual_yield.assess_manual_role(job, brief).decision.value == "strong_match"
    for evidence in ("Staff Backend Engineer", "alerts to advertisers", "features in"):
        changed = job.model_copy(update={"description_text": row["content"].replace(evidence, "")})
        assert manual_yield.assess_manual_role(changed, brief).decision.value == "reject"


def test_manual_check_requires_both_live_records():
    first = datetime.fromisoformat(manual_yield.CASES["postscript"][2])
    row = posting(8986897002, first)
    row.update(
        title="Senior Fullstack Engineer, Growth / AI",
        location={"name": "Remote"},
        absolute_url="https://job-boards.greenhouse.io/postscript/jobs/8986897002",
        content="This position is fully remote and can be based in the US or Canada.",
    )

    def handle(req):
        if "postscript" not in req.url.path:
            return httpx.Response(429)
        return httpx.Response(200, json={"jobs": [row]} if req.url.path.endswith("/jobs") else row)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = manual_yield.check(client, first)
        assert result["requests"] == 4 and len(result["review"]) == 1
        assert not manual_yield.check(client, datetime(2026, 12, 19, tzinfo=UTC))["review"]
        row["first_published"] = None
        assert not manual_yield.check(client, first)["review"]


def test_private_check_blocks_europe_copy_and_repeats():
    first = manual_yield.CASES["postscript"][2]
    url = "https://job-boards.greenhouse.io/postscript/jobs/8986897002"
    row = ["Senior Fullstack Engineer", "Postscript", url]
    report = {"checked": first, "review": [row + [first]] * 2}
    tables = {tab: [["Job Title", "Company Name", "Job Link"]] for tab in ("Jobs", "Sheet2")}
    assert manual_yield.private_rows(report, tables, datetime.fromisoformat(first), {url}) == [row]
    tables["Sheet2"].append([row[0], row[1], url + "?source=test"])
    assert not manual_yield.private_rows(report, tables, datetime.fromisoformat(first), {url})
