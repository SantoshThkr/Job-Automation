"""Phase 2 Step 1: typed personal facts, consent, retained history, narrative evidence and offline operation."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.answers.answerer import Answerer, MemoryHit, canonical_key
from app.answers.cache import VerifiedAnswerCache
from app.answers.memory_policy import exact_years
from app.answers.question_bank import QuestionContext
from app.db import session_scope
from app.engine.recorder import (
    lookup_memory,
    memory_lookup_fn,
    quarantine_invalid_memory,
    remember_answer,
    update_memory,
)
from app.matching.analyzer import JobInput
from app.models import AnswerMemory, AnswerMemoryRevision

JOB = JobInput(title="Full Stack Engineer", company="Acme Labs", description="Python FastAPI React PostgreSQL RAG APIs")


def ctx(q, kind="text", options=None, portal="naukri", job=JOB):
    return QuestionContext(q, field_type=kind, options=options or [], required=True, job=job, portal=portal)


@pytest.mark.parametrize(
    "topic",
    [
        "Claude Code",
        "Claude AI",
        "Cursor",
        "Generative AI UI",
        "React 18",
        "Angular 16",
        "Next.js 14",
        "Fullstack Python",
    ],
)
async def test_broad_years_never_answer_precise_topic(profile, topic):
    p = profile.model_copy(deep=True)
    p.skills.years.update({"Generative AI": 3, "React": 6, "Angular": 5, "Next.js": 4, "Python": 4})
    a = Answerer(
        p,
        allow_ai=False,
        memory_lookup=lambda key: (
            MemoryHit("3", question="Years of Generative AI?") if key == "skill years: generative ai" else None
        ),
    )
    ans = await a.answer(ctx(f"How many years of experience do you have in {topic}?", "number"))
    assert ans.needs_review and ans.value is None, (topic, ans)


@pytest.mark.parametrize(
    "one,two",
    [
        ("Cursor", "Generative AI"),
        ("Claude Code", "Claude AI"),
        ("Generative AI UI", "Generative AI"),
        ("React 18", "React"),
        ("Fullstack Python", "Python"),
    ],
)
def test_precise_keys_are_distinct(one, two):
    assert canonical_key(f"Years of experience in {one}?") != canonical_key(f"Years of experience in {two}?")


async def test_explicit_version_duration_can_answer(profile):
    p = profile.model_copy(deep=True)
    p.skills.years["React 18"] = 2
    a = await Answerer(p, allow_ai=False).answer(ctx("How many years of React 18 experience?", "number"))
    assert a.value == "2" and not a.needs_review


@pytest.mark.parametrize("answer", ["3-4", "3–4 years", "3+ years", "about 4 years", "NaN", "inf", "-2"])
def test_range_or_approximation_is_not_an_exact_duration(answer):
    assert exact_years(answer) is None


async def test_quarantine_preserves_raw_value_and_history(profile, clean_db):
    question = "Have you independently built applications using AI coding tools?"
    with session_scope() as s:
        row = remember_answer(s, question, question)
        rid = row.id
        assert row.status == "quarantined" and row.answer == question
        assert lookup_memory(s, question.lower(), company="Acme Labs") is None
        assert quarantine_invalid_memory(s) == []  # idempotent
        assert (
            s.scalar(select(AnswerMemoryRevision).where(AnswerMemoryRevision.memory_id == rid)).payload["answer"]
            == question
        )
    a = await Answerer(profile, allow_ai=False, memory_lookup=memory_lookup_fn()).answer(ctx(question))
    assert a.value != question and a.needs_review
    with session_scope() as s:
        row = s.get(AnswerMemory, rid)
        update_memory(s, row, "Yes")
        assert row.answer == "Yes" and row.status == "active"
        assert len(list(s.scalars(select(AnswerMemoryRevision).where(AnswerMemoryRevision.memory_id == rid)))) >= 2


async def test_raw_legacy_echo_cannot_reuse_even_without_db_metadata(profile):
    q = "Which of our products interests you most?"
    ans = await Answerer(profile, allow_ai=False, memory_lookup=lambda key: MemoryHit(q, question=q)).answer(ctx(q))
    assert ans.needs_review and ans.value is None


async def test_consent_needs_same_employer_and_explicit_user_answer(profile, clean_db):
    question = "I agree to storage and use of my personal data under the privacy policy"
    p = profile.model_copy(deep=True)
    from app.profile import CustomAnswer

    p.custom_answers.append(CustomAnswer(pattern="privacy", answer="Yes"))
    engine = Answerer(p, allow_ai=False, memory_lookup=memory_lookup_fn())
    assert (await engine.answer(ctx(question, "checkbox"))).needs_review
    with session_scope() as s:
        bad = remember_answer(s, question, "Yes", scope="global")
        assert bad.status == "quarantined"
        remember_answer(s, question, "Yes", company="Acme Labs", scope="company")
    assert (await engine.answer(ctx(question, "checkbox"))).value == "Yes"
    assert (await engine.answer(ctx(question, "checkbox", portal="linkedin"))).value == "Yes"
    assert (await engine.answer(ctx(question, "checkbox", job=replace(JOB, company="Other Employer")))).needs_review
    assert (await engine.answer(ctx(question + " including marketing", "checkbox"))).needs_review


async def test_changing_fact_expires_but_permanent_fact_reuses(profile, clean_db):
    with session_scope() as s:
        row = remember_answer(s, "Reason for change", "Seeking a product role")
        s.flush()
        for saved in s.scalars(select(AnswerMemory)):
            saved.updated_at = datetime.utcnow() - timedelta(days=45)
            saved.expires_at = saved.updated_at + timedelta(days=30)
        remember_answer(s, "Hometown", "Mysuru")
    a = Answerer(profile, allow_ai=False, memory_lookup=memory_lookup_fn())
    assert (await a.answer(ctx("Reason for change"))).needs_review
    assert (await a.answer(ctx("Native place", portal="linkedin"))).value == "Mysuru"


async def test_four_retained_mapping_gaps_work_offline(profile):
    p = profile.model_copy(deep=True)
    p.personal.current_city = "Noida"
    p.work_preferences.preferred_locations = ["Noida"]
    p.work_preferences.open_to_onsite = True
    p.professional.notice_period_days = 0
    e = Answerer(p, allow_ai=False)
    for q, expected in [
        ("What is your current/last drawn CTC? (for 15 LPA, type 15)", "28"),
        ("Are you comfortable working from the Noida location?", "Yes"),
        ("Can you join us immediately (In 3 weeks)?", "Yes"),
        ("Are you comfortable working from the Noida office, 5 days a week?", "Yes"),
    ]:
        a = await e.answer(ctx(q))
        assert a.value == expected and not a.needs_review, (q, a)


async def test_employment_conflict_and_formatted_joining(profile, monkeypatch):
    from datetime import date

    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 6)

    monkeypatch.setattr("app.answers.question_bank.date", Today)
    p = profile.model_copy(deep=True)
    p.professional.last_working_day = "2 April 2026"
    p.professional.serving_notice = False
    p.professional.notice_period_days = 0
    e = Answerer(p, allow_ai=False)
    assert (
        await e.answer(ctx("What is your current employment status?", "select", ["Employed", "Unemployed"]))
    ).needs_review
    assert (await e.answer(ctx("Joining date (DD/MM/YYYY)"))).value == "06/12/2026"
    assert (await e.answer(ctx("Joining date", "date"))).value == "2026-12-06"


async def test_scoped_employment_confirmation_handles_both_wordings(profile, clean_db):
    p = profile.model_copy(deep=True)
    p.professional.last_working_day = "2 April 2026"
    p.professional.serving_notice = False
    with session_scope() as s:
        remember_answer(s, "Are you currently employed?", "No")
    ans = await Answerer(p, allow_ai=False, memory_lookup=memory_lookup_fn()).answer(
        ctx("What is your current employment status?", "select", ["Employed", "Unemployed"])
    )
    assert ans.value == "Unemployed" and not ans.needs_review


async def test_generated_cache_is_portal_compatible_but_not_consent(profile, clean_db):
    from app.answers.question_bank import Answer

    cache = VerifiedAnswerCache(profile)
    q = ctx("Describe your React experience", "textarea")
    ans = Answer(
        "I build React interfaces.", 0.9, "generated", mode="composed", sources=["skills.primary"], verified=True
    )
    cache.save(q, ans)
    other = replace(q, portal="linkedin")
    hit = cache.lookup(other)
    assert hit and hit.verified is None and hit.source == "generated"
    cache.save(ctx("I agree to the privacy policy", "checkbox"), ans)
    assert cache.lookup(ctx("I agree to the privacy policy", "checkbox")) is None
    with session_scope() as s:
        assert list(s.scalars(select(AnswerMemory))) == []


async def test_range_correction_quarantines_old_exact_alias(profile, clean_db):
    q = "How many years of experience do you have in Kubernetes?"
    with session_scope() as s:
        row = remember_answer(s, q, "4")
        update_memory(s, row, "3–4 years")
        key = s.scalar(select(AnswerMemory).where(AnswerMemory.scope == "category"))
        assert key.status == "quarantined" and key.answer == "4"
    a = await Answerer(profile, allow_ai=False, memory_lookup=memory_lookup_fn()).answer(
        ctx("Kubernetes experience in months", "number")
    )
    assert a.needs_review and a.value != "48"


async def test_legacy_wrong_alias_is_quarantined(profile, clean_db):
    with session_scope() as s:
        row = AnswerMemory(
            question="How many years of Claude Code experience?",
            normalized_question="skill years: generative ai",
            answer="3",
            scope="category",
        )
        s.add(row)
        s.flush()
        assert quarantine_invalid_memory(s) == [row.id]
        assert row.answer == "3" and row.status == "quarantined"
    a = await Answerer(profile, allow_ai=False, memory_lookup=memory_lookup_fn()).answer(
        ctx("How many years of Generative AI experience?", "number")
    )
    assert a.needs_review


@pytest.mark.parametrize(
    "q",
    [
        "Are you comfortable working from the Noida location?",
        "Can you join us immediately (In 3 weeks)?",
        "Are you comfortable working from the Noida office, 5 days a week?",
    ],
)
async def test_retained_unreadable_choices_are_never_guessed(profile, q):
    p = profile.model_copy(deep=True)
    p.personal.current_city = "Noida"
    p.work_preferences.preferred_locations = ["Noida"]
    p.professional.notice_period_days = 0
    a = await Answerer(p, allow_ai=False).answer(ctx(q, "radio", [q, q]))
    assert a.value == "Yes" and a.needs_review and "labels repeat" in a.note


async def test_unresolved_auto_gate_returns_without_blocking_next_question(profile):
    from app.models import AgentMode
    from app.portals.types import JobPosting
    from tests.helpers import make_ctx

    context = make_ctx(
        None,
        profile,
        JobPosting(
            portal="naukri",
            external_id="local-only",
            url="https://example.test/job",
            title="Frontend Engineer",
            company="Acme",
        ),
        AgentMode.AUTO,
        auto_wait=0,
    )
    assert await context.ask_questions([{"id": "unknown", "question": "Years of Claude Code?", "options": []}]) is None
    assert any(e[0] == "manual_required" for e in context.events)
    next_answer = await context.answerer.answer(ctx("Current city"))
    assert next_answer.value == profile.personal.current_city and not next_answer.needs_review
    assert context.submits == []


@pytest.mark.browser
async def test_radio_group_question_does_not_replace_explicit_option_label(profile, tmp_path):
    from app.browser.engine import BrowserEngine
    from app.browser.forms import FormFiller, scan_fields

    e = BrowserEngine(
        headless=True, user_data_dir=tmp_path / "browser", screenshot_dir=tmp_path / "shots", human_delays=False
    )
    await e.start()
    try:
        await e.page.set_content("""<form><fieldset><legend id="q">Can you join us immediately?</legend>
        <input id="yes" name="join" type="radio" value="Yes" aria-labelledby="q" required><label for="yes">Yes</label>
        <input id="no" name="join" type="radio" value="No" aria-labelledby="q"><label for="no">No</label></fieldset></form>""")
        fields = await scan_fields(e.page)
        assert fields[0].option_labels == ["Yes", "No"]
        p = profile.model_copy(deep=True)
        p.professional.notice_period_days = 0
        await FormFiller(e, Answerer(p, allow_ai=False), resume_path=None, job=JOB).fill(e.page)
        assert await e.page.locator("#yes").is_checked()
    finally:
        await e.stop()


def _project_pdf(path):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    stream = DecodedStreamObject()
    stream.set_data(
        b"BT /F1 12 Tf 40 700 Td (SELECTED PROJECTS) Tj 0 -20 Td (Contracts Assistant | Client project) Tj 0 -20 Td (Stack: Python, FastAPI, PostgreSQL) Tj 0 -20 Td (\\225 Built document APIs with FastAPI and PostgreSQL.) Tj 0 -20 Td (EDUCATION) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as f:
        writer.write(f)


async def test_pdf_project_claims_ground_ai_and_offline_fallback(profile, tmp_path):
    from app.ai.job_assistant import JobAssistant
    from app.profile import ResumeEntry
    from tests.conftest import fake_ollama

    path = tmp_path / "project.pdf"
    _project_pdf(path)
    p = profile.model_copy(deep=True)
    p.resumes = [ResumeEntry(id="fullstack", path=str(path)), ResumeEntry(id="ai", path=str(path))]
    engine = Answerer(p, allow_ai=False)
    assert len(engine.knowledge.resume_projects) == 1  # duplicate variants are not double evidence
    q = ctx(
        "Describe a backend service or API you developed using Python, including your coding contribution.", "textarea"
    )
    fallback = await engine.answer(q)
    assert (
        not fallback.needs_review
        and "FastAPI" in fallback.value
        and any(k.startswith("resume.") for k in fallback.sources)
    )
    key = next(iter(engine.knowledge.resume_projects))
    provider = fake_ollama(
        [{"answer": "I built document APIs with FastAPI and PostgreSQL.", "confidence": 0.95, "sources": [key]}]
    )
    ai = await Answerer(p, JobAssistant(provider)).answer(q)
    assert not ai.needs_review and ai.mode == "ai_generated" and key in ai.sources
    assert "Contracts Assistant" in provider.calls[-1]["messages"][-1]["content"]


async def test_paraphrased_technical_summary_cache_preserves_extra_constraints(profile, clean_db):
    from app.answers.question_bank import Answer

    cache = VerifiedAnswerCache(profile)
    cache.save(
        ctx("Describe your React experience", "textarea"),
        Answer(
            "I build React interfaces.", 0.9, "generated", mode="composed", sources=["skills.primary"], verified=True
        ),
    )
    assert cache.lookup(ctx("Tell us about your React experience", "textarea", portal="linkedin")) is not None
    assert (
        cache.lookup(
            ctx("Describe your React experience including production incidents", "textarea", portal="linkedin")
        )
        is None
    )


def test_project_delivery_time_is_not_ai_tenure(profile):
    from app.answers.grounding import check_claims
    from app.answers.knowledge import CandidateKnowledge

    p = profile.model_copy(deep=True)
    p.skills.secondary += ["Python", "FastAPI"]
    p.professional.highlights.append("Delivered an API project in five weeks.")
    assert check_claims("I have five years of experience with FastAPI.", CandidateKnowledge(p))
    assert check_claims("I developed Java backend services.", CandidateKnowledge(p))


async def test_unavailable_provider_does_not_receive_inference_request(profile):
    from app.ai.job_assistant import JobAssistant
    from tests.conftest import fake_ollama

    provider = fake_ollama([])
    provider.paused = "memory guard: pressure warning"
    answer = await Answerer(profile, JobAssistant(provider)).answer(ctx("Describe your React experience", "textarea"))
    assert answer.value and not answer.needs_review and provider.calls == []


def test_memory_only_migration_quarantines_without_changing_application_history(tmp_path):
    import sqlite3, subprocess, sys, json
    from pathlib import Path
    from tests.test_saved_answers import LEGACY_DDL

    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute(LEGACY_DDL)
        db.execute("CREATE TABLE applications(id INTEGER PRIMARY KEY, evidence TEXT)")
        db.execute("INSERT INTO applications VALUES(1,'uncertain submission: never retry')")
        db.execute(
            "INSERT INTO answer_memory VALUES(1,'which editor','Which editor?','Which editor?',0,'2026-12-01','2026-12-01','','global','','')"
        )
    script = Path(__file__).resolve().parents[2] / "scripts/quarantine_answer_memory.py"
    result = subprocess.run(
        [sys.executable, str(script), "--database", str(path), "--apply"], capture_output=True, text=True, check=True
    )
    receipt = json.loads(result.stdout)
    assert receipt["quarantined_ids"] == [1]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT answer,status FROM answer_memory").fetchone() == ("Which editor?", "quarantined")
        assert db.execute("SELECT evidence FROM applications").fetchone() == ("uncertain submission: never retry",)
        assert db.execute("SELECT count(*) FROM answer_memory_revisions").fetchone() == (1,)
    with sqlite3.connect(receipt["backup"]) as db:
        assert db.execute("SELECT answer FROM answer_memory").fetchone() == ("Which editor?",)
    subprocess.run(
        [sys.executable, str(script), "--database", str(path), "--apply"], capture_output=True, text=True, check=True
    )
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM answer_memory_revisions").fetchone() == (1,)


async def test_old_scoped_consent_is_not_an_indefinite_permission(profile, clean_db):
    q = "I agree to the privacy policy"
    with session_scope() as s:
        r = remember_answer(s, q, "Yes", company="Acme Labs")
        r.updated_at = datetime.utcnow() - timedelta(days=31)
        r.expires_at = None
    a = await Answerer(profile, allow_ai=False, memory_lookup=memory_lookup_fn()).answer(ctx(q, "checkbox"))
    assert a.needs_review and a.value is None


async def test_compensation_in_terms_of_ctc_is_not_consent(profile):
    a = await Answerer(profile, allow_ai=False).answer(ctx("What is your expected salary in terms of CTC in INR?"))
    assert not a.needs_review and a.value == "3800000"


async def test_production_scale_question_stays_parked_with_only_a_project_draft(profile, tmp_path):
    from app.profile import ResumeEntry

    path = tmp_path / "project.pdf"
    _project_pdf(path)
    p = profile.model_copy(deep=True)
    p.resumes = [ResumeEntry(id="fullstack", path=str(path))]
    a = await Answerer(p, allow_ai=False).answer(
        ctx(
            "Tell me one backend service you owned end-to-end in production. What does it do, what traffic/scale, and what were you accountable for?",
            "textarea",
        )
    )
    assert a.needs_review and "confirmation" in a.note


async def test_saved_duration_converts_dropdown_month_units_without_rounding(profile, clean_db):
    with session_scope() as s:
        remember_answer(s, "How many years of experience do you have in Kubernetes?", "1.33")
    e = Answerer(profile, allow_ai=False, memory_lookup=memory_lookup_fn())
    value = await e.answer(ctx("Kubernetes experience in months", "number"))
    assert value.value == "15.96" and not value.needs_review
    selected = await e.answer(
        ctx("Kubernetes experience in months", "select", ["0-6 months", "7-12 months", "13-24 months"])
    )
    assert selected.value == "13-24 months" and not selected.needs_review


@pytest.mark.parametrize(
    "question",
    [
        "This is an immediate requirement. Can you join within 15 days?",
        "We are looking for a candidate who is willing to join us within 15 days. Are you available to join us within this timeframe.",
        "This is a remote role for candidates based out of India. Are you comfortable with working in Remote setup?",
    ],
)
async def test_common_notice_and_remote_wordings_use_verified_preferences(profile, question):
    p = profile.model_copy(deep=True)
    p.professional.notice_period_days = 0
    p.work_preferences.open_to_remote = True
    a = await Answerer(p, allow_ai=False).answer(ctx(question, "radio", ["Yes", "No"]))
    assert a.value == "Yes" and not a.needs_review


async def test_preferred_working_location_wording(profile):
    a = await Answerer(profile, allow_ai=False).answer(ctx("What is your preferred working location?"))
    assert a.value and not a.needs_review and "Bengaluru" in a.value


async def test_unspecified_claude_is_not_assumed_to_be_chat_or_code(profile):
    p = profile.model_copy(deep=True)
    p.skills.years["Claude AI"] = 3
    a = await Answerer(p, allow_ai=False).answer(ctx("How many years of Claude experience?", "number"))
    assert a.value is None and a.needs_review
    assert canonical_key("How many years of Claude experience?") not in {
        canonical_key("How many years of Claude AI experience?"),
        canonical_key("How many years of Claude Code experience?"),
    }


@pytest.mark.parametrize("topic", ["Claude Code", "Cursor", "GitHub Copilot", "ChatGPT", "React 18"])
async def test_generic_skill_does_not_prove_specific_usage_or_threshold(profile, topic):
    p = profile.model_copy(deep=True)
    p.skills.secondary += ["Generative AI"]
    p.skills.years["Generative AI"] = 3
    e = Answerer(p, allow_ai=False)
    for q in [
        f"Do you have hands-on experience with {topic}?",
        f"Do you have at least 2 years of experience with {topic}?",
    ]:
        a = await e.answer(ctx(q, "radio", ["Yes", "No"]))
        assert a.value is None and a.needs_review, (q, a)


async def test_verified_usage_is_distinct_from_duration_and_supports_or_choices(profile):
    p = profile.model_copy(deep=True)
    p.skills.secondary.append("Cursor")
    e = Answerer(p, allow_ai=False)
    a = await e.answer(ctx("Do you have hands-on experience with Cursor or Claude Code?", "radio", ["Yes", "No"]))
    assert a.value == "Yes" and not a.needs_review
    b = await e.answer(ctx("How many years of Cursor experience?", "number"))
    assert b.value is None and b.needs_review


async def test_resume_tool_claim_supports_usage_but_not_duration(profile, tmp_path):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    from app.profile import ResumeEntry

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
    stream.set_data(
        b"BT /F1 12 Tf 40 700 Td (CORE SKILLS) Tj 0 -20 Td (Tools: Cursor AI, Claude AI, GitHub Copilot) Tj 0 -20 Td (PROFESSIONAL EXPERIENCE) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "tools.pdf"
    with path.open("wb") as f:
        writer.write(f)
    p = profile.model_copy(deep=True)
    p.resumes = [ResumeEntry(id="frontend", path=str(path))]
    e = Answerer(p, allow_ai=False)
    usage = await e.answer(ctx("Do you have hands-on experience with Cursor?", "radio", ["Yes", "No"]))
    assert usage.value == "Yes" and not usage.needs_review and any(s.startswith("resume.") for s in usage.sources)
    duration = await e.answer(ctx("How many years of Cursor experience?", "number"))
    assert duration.needs_review and duration.value is None
    code = await e.answer(ctx("Do you have hands-on experience with Claude Code?", "radio", ["Yes", "No"]))
    assert code.needs_review and code.value is None
