"""Shared confirmed facts, uncertainty, cache revisions and responsibility-based resume content."""

from datetime import UTC, datetime, timedelta

import pytest

from app.answers.answerer import Answerer
from app.answers.cache import VerifiedAnswerCache
from app.answers.knowledge import CandidateKnowledge
from app.answers.question_bank import QuestionContext
from app.candidate import CandidateEvidence
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.matching.requirements import analyze_requirements, candidate_ranges, evaluate_experience
from app.matching.rules import preferences_rev
from app.profile import CandidateFact, Profile, ResumeEntry, WorkExperience
from app.resume_selection import rank_documents


def fact(key, **kw):
    return CandidateFact(
        key=key,
        source="explicit test user confirmation",
        verification="confirmed",
        confirmed_at=datetime.now(UTC).isoformat(),
        **kw,
    )


@pytest.fixture
def confirmed():
    p = Profile()
    p.candidate_facts = [
        fact("experience.React", minimum=7, maximum=7, unit="years", scope="professional"),
        fact("experience.Python", minimum=3, maximum=4, unit="years", scope="professional", approximate=True),
        fact("experience.Flask", minimum=6, maximum=6, unit="months", scope="professional"),
        fact("experience.overall", minimum=7, unit="years", scope="professional", approximate=True),
        fact("experience.AI Chat UI", minimum=2, maximum=3, unit="years", scope="professional", approximate=True),
        fact("skill..NET", value=False, scope="professional"),
        fact("skill.Django", value=True, scope="general", level="familiarity"),
        fact("skill.PWA", value=True, scope="general"),
        fact("capability.PWA_projects", value=3, unit="projects"),
        fact("employment.employed", value=False),
        fact("preference.expected_ctc", minimum=15, maximum=16, unit="LPA"),
        fact(
            "availability.joining_days",
            minimum=5,
            maximum=7,
            unit="days",
            expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
        ),
    ]
    p.professional.employed = False
    p.professional.last_drawn_ctc_lpa = 11
    p.professional.notice_period_days = 0
    return p


async def ask(p, q, kind="number", options=None):
    return await Answerer(p, None, allow_ai=False).answer(
        QuestionContext(q, field_type=kind, options=options or [], required=True)
    )


async def test_exact_years_are_shared(confirmed):
    a = await ask(confirmed, "How many years of React experience do you have?")
    assert a.value == "7" and not a.needs_review
    assert CandidateKnowledge(confirmed).skill_years("React")[0] == 7
    assert candidate_ranges(confirmed)["skill:React"][:2] == (7, 7)


async def test_range_cannot_become_a_scalar(confirmed):
    a = await ask(confirmed, "How many years of Python experience do you have?")
    assert a.needs_review and a.value is None
    a = await ask(confirmed, "How many years of Python experience do you have?", "text")
    assert "3–4" in a.value and not a.needs_review


async def test_compatible_range_option_not_floor_or_upper_endpoint(confirmed):
    a = await ask(confirmed, "How many years of Python experience?", "select", ["2 years", "3 years", "4 years"])
    assert a.needs_review
    a = await ask(confirmed, "How many years of Python experience?", "select", ["0-2 years", "3-5 years", "6+ years"])
    assert a.value == "3-5 years" and not a.needs_review


@pytest.mark.parametrize("threshold,expected", [("3", "Yes"), ("4", None), ("5", "No")])
async def test_range_thresholds(confirmed, threshold, expected):
    a = await ask(confirmed, f"Do you have at least {threshold} years of Python experience?", "radio", ["Yes", "No"])
    assert a.value == expected and a.needs_review == (expected is None)


async def test_months_are_not_rounded_into_years(confirmed):
    a = await ask(confirmed, "How many months of Flask experience?")
    assert a.value == "6" and not a.needs_review
    a = await ask(confirmed, "How many years of Flask experience?")
    assert a.value == "0.5" and not a.needs_review


async def test_open_overall_bound_is_not_exact_seven(confirmed):
    a = await ask(confirmed, "Total experience in years")
    assert a.needs_review and a.value is None
    assert CandidateKnowledge(confirmed).total_years_phrase()[0] == "7+ years"


async def test_general_ui_duration_does_not_satisfy_production_ui(confirmed):
    a = await ask(confirmed, "How many years building production LLM UI?")
    assert a.needs_review
    job = JobInput(
        title="Full Stack AI Engineer",
        description="Minimum 1 year of hands-on experience building UIs for LLM features deployed in production.",
    )
    b, f, checks = evaluate_experience(analyze_requirements(job), confirmed)
    assert not b and f and checks[0]["state"] == "unknown"


async def test_no_professional_does_not_become_personal_negative(confirmed):
    a = await ask(confirmed, "Do you have professional C# experience?", "radio", ["Yes", "No"])
    assert a.value == "No" and not a.needs_review
    a = await ask(confirmed, "Do you have personal C# experience?", "radio", ["Yes", "No"])
    assert a.needs_review


async def test_familiarity_is_not_professional_production(confirmed):
    a = await ask(confirmed, "Are you familiar with Django?", "radio", ["Yes", "No"])
    assert a.value == "Yes" and not a.needs_review
    a = await ask(confirmed, "Do you have professional production Django experience?", "radio", ["Yes", "No"])
    assert a.needs_review


async def test_pwa_projects_are_not_workbox_years(confirmed):
    a = await ask(confirmed, "How many projects have you converted into PWAs?")
    assert a.value == "3"
    a = await ask(confirmed, "Do you have Workbox experience?", "radio", ["Yes", "No"])
    assert a.needs_review


async def test_current_last_ctc_and_expected_range_are_separate(confirmed):
    a = await ask(confirmed, "Current CTC in LPA")
    assert a.needs_review and a.value is None
    a = await ask(confirmed, "Last drawn CTC in LPA")
    assert a.value == "11"
    a = await ask(confirmed, "Expected CTC in LPA")
    assert a.needs_review
    a = await ask(confirmed, "Expected CTC in LPA", "select", ["10-15 LPA", "15-20 LPA", "20-25 LPA"])
    assert a.value == "15-20 LPA" and not a.needs_review


async def test_zero_notice_is_not_a_firm_immediate_start(confirmed):
    a = await ask(confirmed, "Notice period in days")
    assert a.value == "0"
    a = await ask(confirmed, "Can you join immediately?", "radio", ["Yes", "No"])
    assert a.needs_review
    a = await ask(confirmed, "When can you join?", "text")
    assert "5–7" in a.value and "subject" in a.value


def test_conflicting_same_timestamp_facts_are_unresolved(confirmed):
    f = confirmed.candidate_facts[0]
    confirmed.candidate_facts.append(f.model_copy(update={"minimum": 5, "maximum": 5}))
    assert CandidateEvidence(confirmed).duration("React") is None


def test_later_confirmation_invalidates_caches_and_decisions(confirmed):
    ctx = QuestionContext("Describe your React experience", field_type="textarea")
    old = preferences_rev(confirmed)
    cache = VerifiedAnswerCache(confirmed)
    key = cache.key(ctx)
    confirmed.candidate_facts[0].minimum = 8
    confirmed.candidate_facts[0].maximum = 8
    assert preferences_rev(confirmed) != old and cache.key(ctx) != key


def test_stale_experience_does_not_fall_back_to_old_scalar(confirmed):
    confirmed.candidate_facts[0].expires_at = "2000-01-01T00:00:00+00:00"
    confirmed.skills.years["React"] = 7
    assert CandidateEvidence(confirmed).duration("React") is None


async def test_stale_employment_does_not_reuse_zero_notice(confirmed):
    f = next(f for f in confirmed.candidate_facts if f.key == "employment.employed")
    f.expires_at = "2000-01-01T00:00:00+00:00"
    assert (await ask(confirmed, "Notice period in days")).needs_review


async def test_stale_contract_preference_does_not_fall_back_to_raw_profile(confirmed):
    confirmed.work_preferences.open_to_contract = True
    confirmed.candidate_facts.append(fact("preference.contract", value=True, expires_at="2000-01-01T00:00:00+00:00"))
    assert (await ask(confirmed, "Are you looking for contract roles?", "radio", ["Yes", "No"])).needs_review


def test_no_employment_interval_duration_inference():
    p = Profile()
    p.professional.work_history = [WorkExperience(start="2010-01", end="2020-01", technologies=["Python"])]
    assert CandidateKnowledge(p).skill_years("Python")[0] is None


def test_legacy_dob_is_mapped_without_reasking():
    p = Profile.model_validate({"personal": {"Date_of_Birth": "1996-01-15"}})
    assert p.personal.date_of_birth == "1996-01-15"


def test_range_validation_rejects_bad_boundaries():
    with pytest.raises(ValueError):
        fact("experience.Python", minimum=4, maximum=3)
    with pytest.raises(ValueError):
        fact("experience.Python", minimum=float("nan"))


def test_rag_is_not_matched_inside_leveraging():
    r = analyze_requirements(
        JobInput(
            title="Software Engineer",
            description="Responsibilities:\nBuild backend services leveraging AWS and scalable technologies.",
        )
    )
    assert "fullstack_ai" not in r.tracks


def pdf(path, text):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    stream = DecodedStreamObject()
    lines = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in text.splitlines()]
    stream.set_data(
        ("BT /F1 10 Tf 30 750 Td " + " 0 -20 Td ".join("(" + line + ") Tj" for line in lines) + " ET").encode()
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as f:
        writer.write(f)


def test_identical_resume_contents_are_one_candidate(tmp_path, confirmed):
    text = "Built React interfaces and frontend components.\nBuilt backend REST APIs with Python FastAPI and authentication.\nClient project: Built RAG document question-answering applications."
    a = tmp_path / "a.pdf"
    pdf(a, text)
    b = tmp_path / "b.pdf"
    b.write_bytes(a.read_bytes())
    confirmed.resumes = [ResumeEntry(id="ai", path=str(a)), ResumeEntry(id="fullstack", path=str(b), default=True)]
    job = JobInput(
        title="Frontend Engineer",
        description="Responsibilities:\nBuild React frontend interfaces.\nUse GitHub Copilot for coding.",
    )
    result = JobMatcher(confirmed, None).evaluate_rules_only(job)
    assert len(result.resume_comparison) == 1 and result.resume_comparison[0]["aliases"] == ["ai", "fullstack"]
    assert result.resume_comparison[0]["target_category"] == "frontend"
    assert result.resume_adequacy["diagnostic_resume_id"] == "fullstack"
    assert result.resume_id is None and result.resume_adequacy["readiness_status"] == "ELIGIBILITY_REVIEW"


def test_confirmed_chronology_conflict_makes_document_ineligible(tmp_path, confirmed):
    a = tmp_path / "old.pdf"
    pdf(a, "Built React frontend interfaces.\nExample Employer: April 2016 - March 2018")
    b = tmp_path / "good.pdf"
    pdf(b, "Built React frontend interfaces.\nBuilt REST APIs with Python and authentication.")
    confirmed.resumes = [ResumeEntry(id="frontend", path=str(a)), ResumeEntry(id="fullstack", path=str(b))]
    confirmed.professional.work_history = [WorkExperience(company="Example Employer", start="2016-04", end="2017-03-05")]
    ranked = rank_documents(
        confirmed, JobInput(title="React Engineer", description="Build React frontend interfaces."), {}
    )
    assert ranked[0]["id"] == "fullstack" and ranked[1]["conflicts"]


def test_document_change_invalidates_revision(tmp_path, confirmed):
    a = tmp_path / "a.pdf"
    pdf(a, "Built React interfaces.")
    confirmed.resumes = [ResumeEntry(id="frontend", path=str(a))]
    rev = preferences_rev(confirmed)
    pdf(a, "Built React and Angular interfaces with accessibility.")
    assert preferences_rev(confirmed) != rev


def test_unknown_version_does_not_inherit_general_react(confirmed):
    assert CandidateEvidence(confirmed).duration("React 18") is None


def test_only_user_scoped_memory_facts_are_projected(confirmed, clean_db):
    from app.db import session_scope
    from app.engine.recorder import remember_answer

    with session_scope() as s:
        remember_answer(s, "How many years of FastAPI experience do you have?", "2")
    assert CandidateEvidence(confirmed).duration("FastAPI").minimum == 2
    with session_scope() as s:
        remember_answer(s, "How many years of FastAPI experience do you have?", "3")
    assert CandidateEvidence(confirmed).duration("FastAPI").minimum == 3


def test_verified_saved_range_is_reused_without_alias_scalar(confirmed, clean_db):
    from app.db import session_scope
    from app.engine.recorder import remember_answer

    with session_scope() as s:
        remember_answer(s, "How many years of FastAPI experience?", "2–3 years")
    duration = CandidateEvidence(confirmed).duration("FastAPI")
    assert duration.minimum == 2 and duration.maximum == 3 and not duration.exact


def test_explicit_professional_negative_meets_no_positive_minimum(confirmed):
    b, f, _ = evaluate_experience(
        analyze_requirements(JobInput(title="Software Engineer", description="Minimum 1 year of experience with C#.")),
        confirmed,
    )
    assert b and not f
    confirmed.skills.primary.append(".NET")
    assert not CandidateKnowledge(confirmed).has_skill(".NET")


async def test_technical_narrative_uses_confirmed_tenure(confirmed):
    answer = await ask(confirmed, "Describe your React experience.", "textarea")
    assert "7 years" in answer.value and not answer.needs_review


async def test_aws_years_do_not_prove_administration(confirmed):
    confirmed.candidate_facts.append(fact("experience.AWS", minimum=2, maximum=2, unit="years", scope="professional"))
    a = await ask(confirmed, "Do you have 2 years of AWS administration experience?", "radio", ["Yes", "No"])
    assert a.needs_review and a.value is None
    _, flags, checks = evaluate_experience(
        analyze_requirements(
            JobInput(title="Full Stack Engineer", description="Minimum 2 years of AWS administration experience.")
        ),
        confirmed,
    )
    assert flags and checks[0]["state"] == "unknown"


async def test_last_drawn_rupees_and_foreign_currency_are_not_confused(confirmed):
    a = await ask(confirmed, "Last drawn annual CTC in INR")
    assert a.value == "1100000"
    a = await ask(confirmed, "Expected salary in USD", "text")
    assert a.needs_review


async def test_generic_ai_duration_does_not_become_provider_or_framework_tenure(confirmed):
    confirmed.candidate_facts.append(
        fact("experience.Generative AI", minimum=3, maximum=3, unit="years", scope="professional")
    )
    for topic in ["OpenAI", "LangGraph"]:
        a = await ask(confirmed, f"How many years of {topic} experience do you have?")
        assert a.needs_review


@pytest.mark.parametrize(
    "question",
    [
        "How many REST APIs have you developed?",
        "How many total year of experince you have with Salesforce Commerce cloud?",
        "How many years of React Hooks experience?",
        "How many years of Azure DevOps experience?",
    ],
)
async def test_related_facts_do_not_answer_distinct_counts_or_topics(confirmed, question):
    a = await ask(confirmed, question)
    assert a.needs_review and a.value is None


async def test_current_company_mention_does_not_answer_notice_or_restrictions(confirmed):
    a = await ask(confirmed, "What is the notice period in your current company? (mention in days)")
    assert a.value == "0"
    assert (await ask(confirmed, "How many days is your notice period?")).value == "0"
    a = await ask(
        confirmed, "Are you subject to post-employment restrictions with your current employer?", "radio", ["Yes", "No"]
    )
    assert a.needs_review


def test_timezone_equivalent_conflicts_are_not_ordered_by_string(confirmed):
    a = confirmed.candidate_facts[0]
    a.confirmed_at = "2026-12-07T12:00:00+05:30"
    confirmed.candidate_facts.append(
        a.model_copy(update={"minimum": 5, "maximum": 5, "confirmed_at": "2026-12-07T06:30:00+00:00"})
    )
    assert CandidateEvidence(confirmed).duration("React") is None


def test_role_categories_and_optional_tools_are_independent(tmp_path, confirmed):
    path = tmp_path / "resume.pdf"
    pdf(
        path,
        "Built accessible React frontend interfaces and reusable components.\nBuilt backend services with Python FastAPI and JWT authentication.\nClient project: Built RAG document question-answering and LLM applications.",
    )
    confirmed.resumes = [ResumeEntry(id="frontend", path=str(path))]
    jobs = [
        ("frontend", "Build React frontend interfaces."),
        ("fullstack", "Build React frontend interfaces.\nDevelop Python backend services."),
        (
            "fullstack_ai",
            "Build React frontend interfaces.\nDevelop Python backend services.\nBuild LLM and RAG applications.",
        ),
    ]
    for target, description in jobs:
        job = JobInput(title="Software Engineer", description="Responsibilities:\n" + description)
        r = JobMatcher(confirmed, None).evaluate_rules_only(job)
        assert r.resume_comparison[0]["target_category"] == target
    base = JobInput(title="Frontend Engineer", description="Responsibilities:\nBuild React frontend interfaces.")
    a = JobMatcher(confirmed, None).evaluate_rules_only(base)
    base.description += "\nPreferred Skills:\nRust and SFCC and Terraform."
    b = JobMatcher(confirmed, None).evaluate_rules_only(base)
    assert a.resume_comparison[0]["score"] == b.resume_comparison[0]["score"]
