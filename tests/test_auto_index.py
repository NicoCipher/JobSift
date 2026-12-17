import httpx

from job_scout.reverse_check import TrialBudget, automatic_leads


def test_index_retry_precharged_and_only_official_routes_used(tmp_path):
    budget = TrialBudget(tmp_path / "local.sqlite")
    budget.start()
    calls = []

    def handle(request):
        calls.append(budget.counts()[1])
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json=[
                {
                    "locations": ["Remote"],
                    "title": "Software Engineer",
                    "url": "https://boards.greenhouse.io/example/jobs/123?source=index",
                },
                {
                    "title": "Developer",
                    "applicationLink": "https://apply.workable.com/company/j/ABC/",
                },
                {"title": "Developer", "url": "https://example.org/fake"},
                {
                    "title": "Developer",
                    "url": "https://job-boards.greenhouse.io/other/jobs/12",
                    "active": False,
                },
            ],
        )

    leads = {}
    automatic_leads(budget, leads, httpx.MockTransport(handle))
    assert calls == [1, 2, 3, 4]
    assert leads == {"greenhouse:example": ["123"], "workable:company": ["ABC"]}
    assert budget.counts() == (0, 4, 0)
