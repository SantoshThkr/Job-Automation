"""Step 3.1: compatible fact reuse, strict options and diagnostic/ready resume separation."""

from datetime import UTC, datetime

import pytest

from app.answers.answerer import Answerer
from app.answers.question_bank import QuestionContext
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.matching.rules import MatchResult
from app.profile import CandidateFact, Profile, WorkExperience


@pytest.fixture
def candidate(clean_db):
    p = Profile()

    def f(key, **kw):
        return CandidateFact(
            key=key,
            verification="confirmed",
            source="candidate confirmation",
            confirmed_at=datetime.now(UTC).isoformat(),
            **kw,
        )

    p.candidate_facts = [
        f("employment.employed", value=False),
        f("preference.expected_ctc", minimum=15, maximum=16, unit="LPA"),
        f("experience.React", minimum=7, maximum=7, unit="years", scope="professional"),
        f("experience.Python", minimum=3, maximum=4, unit="years", scope="professional", approximate=True),
        f("experience.backend", minimum=3, maximum=4, unit="years", scope="professional", approximate=True),
        f("experience.overall", minimum=7, unit="years", scope="professional", approximate=True),
    ]
    p.professional.employed = False
    p.professional.last_drawn_ctc_lpa = 11
    p.professional.last_employer = "Example Ltd."
    p.professional.work_history = [
        WorkExperience(
            company="Example Ltd.",
            title="Senior Engineer",
            end="2026-04",
            technologies=["React", "Redux", "Python"],
            summary="Built React components and optimized performance.",
        )
    ]
    p.work_preferences.willing_to_relocate = True
    return p


async def ask(p, q, kind="text", options=None, **kw):
    return await Answerer(p, allow_ai=False).answer(
        QuestionContext(q, field_type=kind, options=options or [], required=True, **kw)
    )


@pytest.mark.parametrize(
    "question,value",
    [
        ("Desired Pay", "15–16 LPA"),
        ("What is your ECTC?", "15–16 LPA"),
        ("Expected annual compensation in INR", "1500000–1600000"),
        ("Expected monthly salary in INR", "125000–133333.33"),
        ("Last drawn annual CTC in INR", "1100000"),
        ("Last drawn CTC in thousands", "1100"),
        ("Last drawn monthly CTC equivalent", "91666.67"),
    ],
)
async def test_salary_meaning_and_units(candidate, question, value):
    a = await ask(candidate, question)
    assert not a.needs_review and value in a.value


@pytest.mark.parametrize(
    "question",
    [
        "Expected CTC",
        "Expected Annual",
        "Minimum acceptable salary",
        "Last drawn gross monthly salary",
        "Last drawn take-home salary",
        "Expected base salary",
        "Expected compensation in USD",
    ],
)
async def test_precision_components_and_currency_remain_held(candidate, question):
    a = await ask(candidate, question, "number")
    assert a.needs_review and a.value is None


async def test_current_is_labelled_not_replaced_with_last(candidate):
    a = await ask(candidate, "What is your current salary?")
    assert not a.needs_review and "Not currently employed" in a.value and "Last drawn" in a.value
    a = await ask(candidate, "Current CTC", "number")
    assert a.needs_review and a.value is None
    a = await ask(candidate, "Current CTC", max_length=8)
    assert a.needs_review


@pytest.mark.parametrize(
    "question",
    [
        "This role is purely equity based, no compensation until funding. Are you interested?",
        "Are you willing to accept a salary of 12 LPA?",
        "Is your minimum acceptable salary 15 LPA?",
    ],
)
async def test_employer_offer_is_not_negotiability(candidate, question):
    assert (await ask(candidate, question)).needs_review


async def test_negotiability_is_explicit_and_separate(candidate):
    a = await ask(candidate, "Is your expected salary negotiable?", "radio", ["Yes", "No"])
    assert a.value == "Yes" and not a.needs_review
    candidate.professional.salary_negotiable = False
    a = await ask(candidate, "Is your expected salary negotiable?", "radio", ["Yes", "No"])
    assert a.value == "No" and not a.needs_review


async def test_range_options_use_entire_interval_and_printed_units(candidate):
    a = await ask(
        candidate, "Expected annual compensation in INR", "select", ["10,00,000-15,00,000", "15,00,000-20,00,000"]
    )
    assert a.value == "15,00,000-20,00,000" and not a.needs_review
    a = await ask(candidate, "Expected CTC", "select", ["15 LPA", "16 LPA"])
    assert a.needs_review


async def test_open_duration_comparisons_preserve_exact_labels(candidate):
    a = await ask(candidate, "Experience", "select", ["5 Years", "> 5 Years"])
    assert a.value == "> 5 Years" and not a.needs_review
    a = await ask(candidate, "React experience in years", "select", ["0 to 4 years", "4.1 yrs and above"])
    assert a.value == "4.1 yrs and above" and not a.needs_review
    a = await ask(candidate, "Experience", "select", ["Experienced", "Fresher"])
    assert a.value == "Experienced" and not a.needs_review
    assert (await ask(candidate, "Total experience", "number")).needs_review
    assert (
        await ask(candidate, "Total additional months of experience", "select", ["0 months", "1 month"])
    ).needs_review


async def test_yes_no_experience_select_is_not_duration_select(candidate):
    a = await ask(
        candidate, "Do you have professional Python backend experience?", "select", ["Select...", "Yes", "No"]
    )
    assert a.value == "Yes" and not a.needs_review
    a = await ask(candidate, "Do you have 4 years of Python experience?", "radio", ["Yes", "No"])
    assert a.needs_review


async def test_multiselect_uses_each_offered_fact(candidate):
    a = await ask(
        candidate,
        "Which of the following React skills do you have professional experience with?",
        "checkbox_group",
        ["Components", "State Management", "Rust", "None of the Above"],
    )
    assert a.choices == ["Components", "State Management"] and not a.needs_review


async def test_employment_labels_keep_explicit_scope(candidate):
    a = await ask(candidate, "Most Recent Job Title")
    assert a.value == "Senior Engineer" and not a.needs_review
    a = await ask(candidate, "Current Organisation")
    assert a.value == "Not currently employed"
    a = await ask(candidate, "Job Title")
    assert a.needs_review  # no section or current/last meaning is supplied
    candidate.professional.last_working_day = "2 April 2026"
    a = await ask(candidate, "Why are you leaving your current position?", "textarea")
    assert not a.needs_review and "not currently employed" in a.value and "2 April 2026" in a.value


async def test_relocation_is_not_preferred_or_current_city(candidate):
    q = "Please select the city you are currently residing or willing to relocate to"
    a = await ask(candidate, q, "checkbox_group", ["Bengaluru, Karnataka", "Pune, Maharashtra", "Skip this question"])
    assert a.choices == ["Bengaluru, Karnataka", "Pune, Maharashtra"]
    a = await ask(candidate, "Preferred working location", "select", ["Pune", "Bengaluru"])
    assert a.needs_review


@pytest.mark.parametrize(
    "decision,adequate,expected",
    [
        ("APPLY", True, "READY"),
        ("APPLY", False, "NO_ADEQUATE_RESUME"),
        ("SKIP", True, "NOT_APPLICABLE"),
        ("MANUAL_REVIEW", True, "ELIGIBILITY_REVIEW"),
    ],
)
def test_readiness_does_not_select_diagnostic_fallback(candidate, monkeypatch, decision, adequate, expected):
    row = {
        "id": "fullstack",
        "adequate": adequate,
        "conflicts": [],
        "coverage_gaps": [] if adequate else ["Required detail absent"],
        "target_category": "frontend",
    }
    monkeypatch.setattr("app.matching.matcher.rank_resumes", lambda *a, **kw: [row])
    r = MatchResult(
        score=90,
        rule_score=90,
        decision=decision,
        breakdown={},
        frontend_ratio=1,
        category="frontend",
        analysis={"skills": [], "required_skills": []},
    )
    JobMatcher(candidate, None)._attach_resume(
        r, JobInput(title="Frontend Engineer", description="Build React interfaces.")
    )
    assert r.resume_adequacy["diagnostic_resume_id"] == "fullstack"
    assert r.resume_adequacy["readiness_status"] == expected
    assert r.resume_id == ("fullstack" if expected == "READY" else None)
    assert r.decision == decision and r.resume_adequacy["submission_authorized"] is False
