from datetime import UTC, datetime

import pytest

from job_scout.domain import models
from job_scout.domain.models import (
    CandidateProfile,
    EmploymentType,
    Job,
    MatchDecision,
    RemoteStatus,
    RoleTargets,
    SearchBrief,
    Seniority,
    Skills,
    UnknownEligibilityPolicy,
)
from job_scout.matching import matcher
from job_scout.matching.matcher import match_job
from job_scout.normalization.core import content_fingerprint
from job_scout.search_brief import load_search_brief


def make_job(**changes):
    data = {
        "id": "j1",
        "source": "greenhouse",
        "source_job_id": "1",
        "source_board_id": "acme",
        "title": "Backend Engineer",
        "company": "Acme",
        "description_text": "We use Python and TypeScript.",
        "job_url": "https://example.com/jobs/1",
        "canonical_url": "https://example.com/jobs/1",
        "location_text": "Remote - US",
        "remote_status": RemoteStatus.REMOTE,
        "content_fingerprint": content_fingerprint(
            title="Backend Engineer",
            description="We use Python and TypeScript.",
            location="Remote - US",
            employment_type=None,
        ),
    }
    data.update(changes)
    return Job(**data)


def profile():
    return CandidateProfile(
        client_id="c1",
        target_roles=RoleTargets(include=["Backend Engineer"], exclude=["Manager"]),
        skills=Skills(preferred=["Python", "R"]),
        excluded_keywords=["clearance required"],
    )


def test_transparent_strong_match_and_boundary_skill() -> None:
    result = match_job(make_job(), profile())
    assert result.decision is MatchDecision.STRONG_MATCH
    assert "preferred skill matched: Python" in result.matched_reasons
    assert "preferred skill matched: R" not in result.matched_reasons


def test_unicode_keywords_keep_order_and_repeated_reasons() -> None:
    brief = SearchBrief(
        client_id="c1",
        target_roles=["Backend Engineer"],
        must_have_terms=["STRASSE", "Python", "STRASSE"],
        preferred_terms=["Go", "Straße", "Go"],
    )
    matching = match_job(make_job(description_text="Straße. Python and Go."), brief)

    assert matching.decision is MatchDecision.STRONG_MATCH
    assert matching.score == 6
    assert matching.matched_reasons == [
        "target role matched: Backend Engineer",
        "must-have term matched: STRASSE",
        "must-have term matched: Python",
        "must-have term matched: STRASSE",
        "preferred skill matched: Go",
        "preferred skill matched: Straße",
        "preferred skill matched: Go",
    ]

    embedded = match_job(make_job(description_text="Nebenstraße. Python and Go."), brief)
    assert embedded.decision is MatchDecision.REJECT
    assert embedded.rejection_reasons == [
        "must-have term missing: STRASSE",
        "must-have term missing: STRASSE",
    ]


@pytest.mark.parametrize("description", [None, "", "C++ and C#; not GoLang; Python"])
def test_required_terms_are_checked_once_without_reordering_avoid_or_missing_reasons(monkeypatch, description):
    brief = SearchBrief(
        client_id="c1", target_roles=["Backend Engineer"],
        avoid_terms=["EngineEr", "C++"], must_have_terms=["Python", "Go", "Go", "C#"],
        preferred_terms=["irrelevant"],
    )
    calls = []
    actual = matcher._contains_folded

    def observe(term, text):
        calls.append((term, text))
        return actual(term, text)

    monkeypatch.setattr(matcher, "_contains_folded", observe)
    result = match_job(make_job(description_text=description), brief)
    assert [term for term, _ in calls] == ["EngineEr", "C++", "Python", "Go", "Go", "C#"]
    assert all(text is calls[0][1] for _, text in calls)
    assert result.decision is MatchDecision.REJECT
    expected = ["excluded keyword present: EngineEr"]
    if description:
        expected.extend(["excluded keyword present: C++", "must-have term missing: Go", "must-have term missing: Go"])
    elif description == "":
        expected.extend(f"must-have term missing: {term}" for term in ["Python", "Go", "Go", "C#"])
    assert result.rejection_reasons == expected


def test_explicit_exclusion_rejects() -> None:
    result = match_job(make_job(title="Backend Engineering Manager"), profile())
    assert result.decision is MatchDecision.REJECT
    assert result.rejection_reasons


def test_unknown_remote_is_not_rejected_by_default() -> None:
    p = profile()
    p.remote_policy.allowed = {RemoteStatus.REMOTE}
    assert (
        match_job(make_job(remote_status=RemoteStatus.UNKNOWN), p).decision
        is MatchDecision.NEEDS_REVIEW
    )


def test_seniority_precedence_and_exclusions() -> None:
    p = profile()
    p.target_roles.include = ["Software Engineer", "Engineering Manager"]
    p.excluded_seniority = {
        Seniority.STAFF,
        Seniority.MANAGER,
        Seniority.PRINCIPAL,
        Seniority.LEAD,
        Seniority.DIRECTOR,
    }
    for title in (
        "Senior Staff Software Engineer",
        "Senior Engineering Manager",
        "Principal Software Engineer",
        "Lead Software Engineer",
        "Director of Software Engineering",
    ):
        assert match_job(make_job(title=title), p).decision is MatchDecision.REJECT


def test_title_seniority_outranks_incidental_description_terms() -> None:
    p = profile()
    p.excluded_seniority = {Seniority.MANAGER, Seniority.DIRECTOR}
    job = make_job(
        title="Junior Backend Engineer",
        description_text=(
            "Build with Python and collaborate with senior managers and directors across the company."
        ),
    )
    assert match_job(job, p).decision is MatchDecision.STRONG_MATCH


def test_unknown_country_requires_review_unless_explicitly_allowed() -> None:
    p = profile()
    p.countries = {"United States"}
    assert match_job(make_job(country=None), p).decision is MatchDecision.NEEDS_REVIEW
    p.unknown_country_policy = UnknownEligibilityPolicy.ALLOW
    assert match_job(make_job(country=None), p).decision is MatchDecision.STRONG_MATCH


def test_explicit_wrong_country_rejects_and_no_constraint_does_not_review() -> None:
    p = profile()
    p.countries = {"United States"}
    assert match_job(make_job(country="Canada"), p).decision is MatchDecision.REJECT
    p.countries = set()
    assert match_job(make_job(country=None), p).decision is MatchDecision.STRONG_MATCH


def test_unknown_remote_follows_explicit_policy() -> None:
    p = profile()
    p.remote_policy.allowed = {RemoteStatus.REMOTE}
    p.remote_policy.unknown_policy = UnknownEligibilityPolicy.REJECT
    assert (
        match_job(make_job(remote_status=RemoteStatus.UNKNOWN), p).decision is MatchDecision.REJECT
    )
    p.remote_policy.unknown_policy = UnknownEligibilityPolicy.ALLOW
    assert (
        match_job(make_job(remote_status=RemoteStatus.UNKNOWN), p).decision
        is MatchDecision.STRONG_MATCH
    )


def test_unknown_employment_type_follows_explicit_policy() -> None:
    p = profile()
    p.employment_types = {EmploymentType.FULL_TIME}
    assert match_job(make_job(employment_type=None), p).decision is MatchDecision.NEEDS_REVIEW
    p.unknown_employment_type_policy = UnknownEligibilityPolicy.REJECT
    assert match_job(make_job(employment_type=None), p).decision is MatchDecision.REJECT


ATTENDANCE_REJECTION = "recurring in-person attendance is required or expected"
STRICT_US_PATH = "config/search_briefs/taiwo_software_remote_us_v2.json"


@pytest.mark.parametrize(
    "description",
    [
        "This US remote role expects staff to join quarterly in-person planning sessions.",
        "On-site office visits are required once per month.",
        "You must attend sessions in the office every three months.",
        "Attend a monthly in-person retreat. Participation in the weekly on-site meeting is mandatory.",
        "Quarterly in-person gatherings aren't optional.",
        "Quarterly in-person offsites are optional, but you must meet at the office each week.",
        "Expect to meet in person every quarter.",
        "Expected quarterly in-person team sessions.",
        "Quarterly retreats are optional, and staff must attend monthly meetings in person.",
        "Team members should expect to get together every three months for on-site work sessions.",
        "On-site attendance is mandatory twice a year.",
        "You must attend biweekly in-person meetings.",
        "You must travel to our office every Monday.",
        "You must attend annual in-person retreats.",
        "You must attend weekly in-person meetings or join remotely with prior approval.",
        "You must attend weekly in-person meetings; you can attend optional training remotely.",
        (
            "You must attend weekly in-person meetings or join remotely. "
            "You must travel to our office every Monday."
        ),
    ],
)
def test_recurring_in_person_requirement_only_blocks_opted_in_strict_us_brief(description):
    job = make_job(eligible_countries=["United States"], description_text=description)

    legacy = load_search_brief(STRICT_US_PATH)
    unchanged = match_job(job, legacy)
    assert unchanged.decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}

    strict = load_search_brief(STRICT_US_PATH)
    strict.work_mode.reject_recurring_in_person_attendance = True
    rejected = match_job(job, strict)
    assert rejected.decision is MatchDecision.REJECT
    assert rejected.rejection_reasons == [ATTENDANCE_REJECTION]


@pytest.mark.parametrize(
    "description",
    [
        "Quarterly in-person retreats are optional.",
        "Employees can voluntarily attend quarterly on-site gatherings.",
        "We offer optional quarterly offsites in person. Design and write production services.",
        "Applicants must attend an in-person final interview.",
        "Quarterly in-person interviews with our customers are optional.",
        "You are not expected to attend quarterly in-person gatherings.",
        "Quarterly in-person meetings aren't required.",
        "There are no required quarterly in-person team sessions.",
        "There are no expected quarterly on-site working sessions.",
        "We don't require in-person attendance at quarterly meetings.",
        "Optional annual in-person meetings.",
        "You must attend weekly virtual meetings.",
        "You must attend weekly in-person meetings or join remotely.",
        "You must attend biweekly on-site team sessions, or you may attend via video.",
        "No required travel: code with stakeholders at quarterly virtual sessions.",
        "You must not attend weekly in-person client meetings.",
        "Collaborate with customer engineering teams on quarterly reviews.",
        "You must write tooling for quarterly in-person meetings.",
        "You must attend a yearly in-person event once during onboarding.",
        "Quarterly in-person meetings happen, and written reporting is required.",
        "Quarterly in-person meetings happen and written reporting is required.",
        "You must join quarterly video conferences from home.",
        "Own quarterly releases. Offices are available for remote staff.",
        "Work in person with an interviewer once if selected.",
    ],
)
def test_unrelated_or_optional_physical_attendance_keeps_strict_remote_match(description):
    job = make_job(eligible_countries=["United States"], description_text=description)
    strict = load_search_brief(STRICT_US_PATH)
    strict.work_mode.reject_recurring_in_person_attendance = True

    result = match_job(job, strict)
    assert result.decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}
    assert ATTENDANCE_REJECTION not in result.rejection_reasons


def test_remote_attendance_opt_in_does_not_change_country_or_other_modes():
    job = make_job(eligible_countries=["Canada"], description_text="Fully remote in Canada.")
    strict = load_search_brief(STRICT_US_PATH)
    strict.work_mode.reject_recurring_in_person_attendance = True
    assert match_job(job, strict).rejection_reasons == [
        "target market countries [Canada] do not match the brief"
    ]

    mode = type(strict.work_mode)
    with pytest.raises(ValueError, match="remote-only"):
        mode(modes={RemoteStatus.REMOTE, RemoteStatus.HYBRID}, intent="must",
             reject_recurring_in_person_attendance=True)


def test_attendance_flag_preserves_disabled_brief_shape_and_round_trips_when_active():
    brief = load_search_brief(STRICT_US_PATH)
    assert brief.model_dump(mode="json")["work_mode"] == {
        "intent": "must", "modes": ["remote"], "unknown_policy": "reject",
    }

    brief.work_mode.reject_recurring_in_person_attendance = True
    restored = type(brief).model_validate_json(brief.model_dump_json())
    assert restored.work_mode.reject_recurring_in_person_attendance is True


# Separate synthetic description and application-only controls. No ATS fields or
# application-question ingestion are added by the strict matcher.
RECURRING_REQUIREMENT = (
    "What we are looking for in you\n"
    "Experience maintaining software systems.\n"
    "Ability to travel internationally twice a year for company gatherings."
)
RECURRING_APPLICATION_TEXT = "We require all colleagues to meet in person 2–4 times per year."


@pytest.mark.parametrize("description", [
    RECURRING_REQUIREMENT,
    RECURRING_APPLICATION_TEXT,
    "Requirements: Ability to travel abroad twice yearly to attend internal company events.",
    "We require all employees to attend 2–4 in-person company events/year.",
])
def test_recurring_employer_travel_requires_strict_opt_in(description, monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 14, 19, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(models, "datetime", FixedClock)
    job = make_job(eligible_countries=["United States"], description_text=description)
    legacy = load_search_brief(STRICT_US_PATH)
    baseline = match_job(job, legacy)

    def never(_description):
        pytest.fail("disabled attendance gate must not read description for this rule")

    with monkeypatch.context() as patch:
        patch.setattr(matcher, "has_recurring_physical_attendance", never)
        untouched = match_job(job, legacy)
    assert baseline.model_dump_json() == untouched.model_dump_json()
    assert untouched.decision in {MatchDecision.STRONG_MATCH, MatchDecision.POSSIBLE_MATCH}

    strict = load_search_brief(STRICT_US_PATH)
    strict.work_mode.reject_recurring_in_person_attendance = True
    assert match_job(job, strict).rejection_reasons == [ATTENDANCE_REJECTION]


@pytest.mark.parametrize("description", [
    "Ability to travel internationally twice a year for company gatherings.",
    "Benefits\nAbility to travel twice a year for company gatherings.",
    "Requirements\nBenefits: Ability to travel abroad twice a year for company gatherings.",
    "Requirements\nAbility to travel abroad twice yearly for customer company events.",
    "Requirements\nAbility to travel abroad twice a year for optional company retreats.",
    "Requirements\nAbility to travel internationally for a one-off company event and quarterly planning.",
    "Requirements\nAbility to travel internationally to company events as needed.",
    "Requirements\nAbility to travel abroad twice a year for a series of interviews.",
    "We do not require all colleagues to meet in person 2–4 times per year.",
    "We require all colleagues to meet in person 2–4 times per year for customer visits.",
    "We require all colleagues to meet in person once for onboarding and work on quarterly reports.",
    "We invite all colleagues to optional in-person company gatherings twice yearly.",
    "We require all colleagues to attend 2–4 virtual company events/year.",
    "We require all colleagues to meet in person and file quarterly administrative reports.",
    "We require all colleagues to meet in person twice a year or via video.",
])
def test_travel_or_event_wording_without_scoped_recurring_obligation_is_not_blocked(description):
    job = make_job(eligible_countries=["United States"], description_text=description)
    brief = load_search_brief(STRICT_US_PATH)
    brief.work_mode.reject_recurring_in_person_attendance = True
    assert ATTENDANCE_REJECTION not in match_job(job, brief).rejection_reasons


def test_strict_employer_event_rule_does_not_supply_missing_location_or_country():
    brief = load_search_brief(STRICT_US_PATH)
    brief.work_mode.reject_recurring_in_person_attendance = True
    missing_status = make_job(
        eligible_countries=["United States"], description_text=RECURRING_REQUIREMENT,
        remote_status=RemoteStatus.UNKNOWN,
    )
    missing = match_job(missing_status, brief)
    assert missing.decision is MatchDecision.REJECT
    assert ATTENDANCE_REJECTION not in missing.rejection_reasons

    europe = make_job(eligible_countries=["Germany"], description_text=RECURRING_REQUIREMENT)
    result = match_job(europe, brief)
    assert result.decision is MatchDecision.REJECT
    assert "target market countries [Germany] do not match the brief" in result.rejection_reasons
