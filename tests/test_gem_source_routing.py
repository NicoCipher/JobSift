from job_scout.headcountlabs import extract_headcountlabs_lead


def test_gem_labels_never_enter_general_extractor():
    def unexpected(url):
        raise AssertionError("private source reached general extractor")

    source = "gem"
    for url in ("https://jobs.gem.com/gem-fixture/post_001",
                "https://boards.greenhouse.io/example/jobs/123"):
        record = {
            "job_id": "fixture", "title": "Software Engineer",
            "employer_name": "Fixture", "work_arrangement": "remote",
            "locations": [{"country": "US"}],
            "postings": [{"source": source, "posting_status": "listed", "posting_url": url}],
        }
        lead = extract_headcountlabs_lead(
            record, region="us", allowed_countries={"US"}, candidate_extractor=unexpected,
        )
        assert lead.source_platform == source
        assert lead.ats_candidate is None
        assert lead.rejection_reason == "unsupported_source"
        if "jobs.gem.com" in url:
            assert lead.private_review_url == url
            assert lead.provider_posting_id == "post_001"
        else:
            assert lead.private_review_url is None
