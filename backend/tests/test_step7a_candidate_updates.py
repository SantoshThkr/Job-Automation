"""Synthetic regressions for confirmed freelance status, scoped facts and chronology."""
from datetime import UTC, date, datetime, timedelta

import pytest

from app.answers.answerer import Answerer, MemoryHit
from app.answers.question_bank import QuestionContext
from app.candidate import CandidateEvidence
from app.profile import CandidateFact, Education, Profile, WorkExperience


@pytest.fixture
def freelancer():
    p = Profile()
    now = datetime.now(UTC)
    p.professional.employed = True
    p.professional.engagement_type = "freelance"
    p.professional.current_company = "Example Client"
    p.professional.current_title = "Freelance Software Engineer"
    p.professional.last_employer = "Example Former Employer"
    p.professional.last_working_day = "2026-04-02"
    p.professional.last_drawn_ctc_lpa = 11
    p.professional.notice_period_days = 0
    p.personal.current_city = "Metro City"
    p.personal.hometown = "Example Town, Example State, India"
    p.professional.education = [Education(degree="10th", grade="45%", grade_unit="percentage"),
                                Education(degree="12th", grade="61%", grade_unit="percentage")]
    values = [("employment.engagement_type", {"value": "freelance", "scope": "employment"}),
              ("employment.employed", {"value": True, "scope": "employment"}),
              ("employment.permanent_employed", {"value": False, "scope": "employment"}),
              ("experience.MongoDB", {"minimum": 5, "maximum": 5, "scope": "professional", "unit": "years"}),
              ("experience.PostgreSQL", {"minimum": 3, "maximum": 3, "scope": "professional", "unit": "years"}),
              ("experience.SQL", {"minimum": 4, "maximum": 5, "scope": "professional", "unit": "years"})]
    p.candidate_facts = [CandidateFact(key=k, source="Synthetic explicit confirmation", verification="confirmed",
                                     confirmed_at=now.isoformat(), **v) for k, v in values]
    return p


async def ask(p, question, kind="text", options=(), memory=None):
    return await Answerer(p, allow_ai=False, memory_lookup=memory).answer(
        QuestionContext(question, field_type=kind, options=list(options), required=True))


async def test_freelance_status_is_not_permanent_or_unemployed(freelancer):
    a = await ask(freelancer, "Current employment status")
    assert "freelancing" in a.value and "not in permanent employment" in a.value
    assert not a.needs_review
    a = await ask(freelancer, "Current employment status", "select", ["Employed", "Unemployed"])
    assert a.needs_review
    a = await ask(freelancer, "Current employment status", "select", ["Freelance", "Employed", "Unemployed"])
    assert a.value == "Freelance" and not a.needs_review
    assert (await ask(freelancer, "Are you currently working?", "radio", ["Yes", "No"])).value == "Yes"
    assert (await ask(freelancer, "Are you currently permanently employed?", "radio", ["Yes", "No"])).value == "No"


async def test_current_and_last_permanent_employer(freelancer):
    assert "freelance engagement" in (await ask(freelancer, "Current company")).value
    assert (await ask(freelancer, "Current designation")).value == "Freelance Software Engineer"
    assert (await ask(freelancer, "Last permanent employer")).value == "Example Former Employer"
    a = await ask(freelancer, "Are you on the direct payroll of your current employer?")
    assert a.needs_review


async def test_freelance_income_not_derived_from_previous_ctc(freelancer):
    a = await ask(freelancer, "Current CTC")
    assert "freelancing" in a.value and "not confirmed" in a.value and "11 LPA" in a.value
    assert "unemployed" not in a.value.lower() and not a.needs_review
    assert (await ask(freelancer, "Current CTC", "number")).needs_review
    assert (await ask(freelancer, "Last drawn CTC (LPA)", "number")).value == "11"
    assert (await ask(freelancer, "Why are you leaving your current job?")).needs_review


async def test_school_percentages_preserve_scale_and_combined_meaning(freelancer):
    assert (await ask(freelancer, "10th Percentage", "number")).value == "45"
    assert (await ask(freelancer, "12th Percentage", "number")).value == "61"
    assert (await ask(freelancer, "10th CGPA", "number")).needs_review
    assert (await ask(freelancer, "10th CGPA / Percentage")).value == "45%"
    a = await ask(freelancer, "Percentage in 10th & 12th")
    assert "45%" in a.value and "61%" in a.value
    assert (await ask(freelancer, "Percentage in 10th & 12th", "number")).needs_review


async def test_hometown_is_separate(freelancer):
    assert (await ask(freelancer, "Hometown City")).value == "Example Town"
    assert (await ask(freelancer, "Current City")).value == "Metro City"
    assert (await ask(freelancer, "Hometown full address")).needs_review


async def test_range_and_product_scope_cannot_be_overridden_by_saved_scalar(freelancer):
    hit = MemoryHit("4", question="How many years of SQL experience?", updated_at=datetime.now(UTC))
    a = await ask(freelancer, "How many years of SQL experience?", "number", memory=lambda q: hit)
    assert a.needs_review and a.value is None
    a = await ask(freelancer, "How many years of SQL experience?")
    assert "4–5" in a.value and not a.needs_review
    for tool in ["SQL Server", "MySQL"]:
        assert (await ask(freelancer, f"How many years of {tool} experience?", "number")).needs_review
    assert (await ask(freelancer, "How many years of production MongoDB experience?", "number")).needs_review
    assert (await ask(freelancer, "How many years of PostgreSQL experience?", "number")).value == "3"
    assert (await ask(freelancer, "How many years with the MERN stack (MongoDB, React, Express.js, Node.js)?")).needs_review
    assert (await ask(freelancer, "What backend language do you write daily? What % of your time is backend?")).needs_review


def test_database_experience_axes_remain_product_specific(freelancer):
    from app.matching.analyzer import JobInput
    from app.matching.requirements import analyze_requirements,evaluate_experience
    req=analyze_requirements(JobInput(title="Full Stack Engineer", description="Mandatory: minimum 5 years of experience in PostgreSQL."))
    blockers,flags,checks=evaluate_experience(req,freelancer)
    assert blockers and checks[0]['candidate_axis']=='skill:PostgreSQL' and checks[0]['candidate_maximum']==3
    req=analyze_requirements(JobInput(title="Full Stack Engineer", description="Mandatory: minimum 4 years of experience in SQL Server."))
    blockers,flags,checks=evaluate_experience(req,freelancer)
    assert not blockers and flags and checks[0]['candidate_minimum']is None


async def test_old_unemployed_memory_is_retained_but_not_reused(freelancer):
    hit = MemoryHit("Unemployed", question="Current employment status", updated_at=datetime.now(UTC)-timedelta(days=1))
    a = await ask(freelancer, "Current employment status", "select", ["Employed", "Unemployed"], memory=lambda q: hit)
    assert a.needs_review and a.value is None
    assert hit.answer == "Unemployed"


def test_union_bounds_preserve_exact_dates_and_overlaps():
    p = Profile()
    p.professional.work_history = [
        WorkExperience(company="Employee role", start="2024-01-01", end="2024-01-10", employment_type="permanent"),
        WorkExperience(company="Overlapping freelance role", start="2024-01-05", end="2024-01-15", employment_type="freelance"),
        WorkExperience(company="Month precision", start="2024-03", end="present", employment_type="freelance")]
    c = CandidateEvidence(p).documented_chronology(date(2024, 3, 31))
    assert c['professional']['minimum_days'] == 16
    assert c['professional']['maximum_days'] == 46
    assert c['permanent']['minimum_days'] == 10
    assert c['freelance']['minimum_days'] == 12
    assert c['uncovered_gaps'] == [{"after": "2024-01-15", "before": "2024-03"}]
