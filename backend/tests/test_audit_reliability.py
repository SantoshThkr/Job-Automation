"""Regressions reproduced during the December reliability audit (synthetic data only)."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.answers.question_bank import normalize_question
from app.db import session_scope
from app.engine.recorder import lookup_memory, remember_answer, update_memory, upsert_job
from app.matching import posting as P
from app.models import AgentState, Job, JobStatus
from app.portals.types import JobPosting


@pytest.mark.parametrize("days", [1, 3, 7])
def test_date_only_at_rolling_boundary_is_uncertain(monkeypatch, days):
    monkeypatch.setattr(P, "local_tz", lambda: ZoneInfo("Asia/Kolkata"))
    now = datetime(2026, 12, 6, 12, tzinfo=UTC).replace(tzinfo=None)
    boundary_day = (now - timedelta(days=days)).replace(tzinfo=UTC).astimezone(P.local_tz()).date()
    posted = P.parse_date(boundary_day.isoformat(), now=now)
    assert P.verdict(posted, P.Window(days=days), now=now)[0] == "unknown"
    older = P.parse_date((boundary_day - timedelta(days=1)).isoformat(), now=now)
    assert P.verdict(older, P.Window(days=days), now=now)[0] == "out"


def test_future_timestamp_is_not_a_recent_job():
    now = datetime(2026, 12, 6, 12, tzinfo=UTC).replace(tzinfo=None)
    assert P.parse_date("2026-12-06T13:00:00Z", now=now) is None
    assert P.verdict(P.Posted(now + timedelta(hours=1)), P.Window(days=1), now=now)[0] == "unknown"


def test_recent_api_excludes_uncertain_intervals_when_requested(clean_db):
    from app.main import create_app

    now = P.utcnow()
    with session_scope() as s:
        AgentState.get(s).recency = {"days": 1}
        j, _ = upsert_job(s, JobPosting(portal="naukri", external_id="edge", url="https://naukri.test/edge", title="Frontend Engineer",
                                       company="Synthetic", posted_at=now - timedelta(hours=23)))
        j.posted_source, j.posted_spread_s = "label", 7200
    with TestClient(create_app()) as c:
        assert c.get("/api/jobs?recency=true&include_undated=false").json()["total"] == 0
        assert c.get("/api/jobs?recency=true").json()["items"][0]["recency"] == "unknown"


def test_memory_never_matches_a_different_skill_by_token_similarity(clean_db):
    with session_scope() as s:
        remember_answer(s, "How many years of experience do you have with Java?", "5")
        assert lookup_memory(s, normalize_question("How many years of experience do you have with JavaScript?")) is None


def test_correcting_months_keeps_canonical_years_in_years(clean_db):
    with session_scope() as s:
        row = remember_answer(s, "Kubernetes experience (in months)", "18")
        update_memory(s, row, "24")
        assert lookup_memory(s, "skill years: kubernetes").answer == "2"


def test_manual_skip_note_remains_identifiable(clean_db):
    from app.engine.reconsider import _yours
    from app.main import create_app

    with session_scope() as s:
        j, _ = upsert_job(s, JobPosting(portal="naukri", external_id="manual", url="https://naukri.test/manual", title="Frontend Engineer"))
        jid = j.id
    with TestClient(create_app()) as c:
        assert c.post(f"/api/jobs/{jid}/action", json={"action": "skip", "note": "My private preference"}).status_code == 200
    with session_scope() as s:
        assert _yours(s.get(Job, jid))


def test_expired_status_updates_application_too(clean_db):
    from app.engine.recorder import set_status, start_application

    with session_scope() as s:
        j, _ = upsert_job(s, JobPosting(portal="naukri", external_id="closed", url="https://naukri.test/closed", title="Frontend Engineer"))
        a = start_application(s, j, "dry_run", resume_id=None, resume_path=None)
        set_status(s, j, JobStatus.EXPIRED, "Closed")
        assert a.status == j.status == JobStatus.EXPIRED


def test_two_agent_instances_cannot_own_the_browser_profile(tmp_path):
    from app.agent import AgentLock

    first, second = AgentLock(), AgentLock()
    first.path = second.path = tmp_path / "agent.lock"
    try:
        assert first.acquire()
        assert not second.acquire()
        second.release()  # a losing contender must not delete the owner's PID file
        assert first.path.exists()
    finally:
        first.release()
    assert second.acquire()
    second.release()


@pytest.mark.parametrize("body", [b"not JSON", b"[]", b'{"message": []}', b'{"message":{"content":17}}'])
async def test_invalid_ollama_envelopes_raise_response_error(body):
    import httpx

    from app.ai.provider import AIResponseError, OllamaProvider

    provider = OllamaProvider(enabled=True, transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    with pytest.raises(AIResponseError):
        await provider.chat("s", "q")


async def test_answerer_recovers_from_temporary_ai_unavailability(profile, monkeypatch):
    from app.answers import answerer as mod

    class Assistant:
        calls = 0

        async def available(self):
            self.calls += 1
            return self.calls > 1

    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    assistant = Assistant()
    answerer = mod.Answerer(profile, assistant)
    assert not await answerer._ai_available()
    assert not await answerer._ai_available() and assistant.calls == 1
    clock[0] = 31.0
    assert await answerer._ai_available()


def test_exception_after_submit_is_parked_for_verification(clean_db):
    from app.engine.control import AgentControl
    from app.engine.orchestrator import Orchestrator
    from app.engine.recorder import start_application
    from app.portals.types import ApplyOutcome, ApplyResult

    with session_scope() as s:
        j, _ = upsert_job(s, JobPosting(portal="naukri", external_id="uncertain", url="https://naukri.test/uncertain",
                                       title="Frontend Engineer"))
        a = start_application(s, j, "auto", resume_id=None, resume_path=None)
        a.submit_attempted = True
        jid, aid = j.id, a.id
    result = ApplyResult(ApplyOutcome.FAILED, "Renderer crashed", transient="browser crashed")
    Orchestrator(None, AgentControl())._finalize(jid, aid, result)
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.status == JobStatus.MANUAL_ACTION_REQUIRED
        assert j.application.submit_attempted and j.application.verification_state == "uncertain"
        assert result.outcome == ApplyOutcome.MANUAL_ACTION_REQUIRED


async def test_only_accepted_generated_answers_are_cached_with_context(profile, clean_db):
    from sqlalchemy import select

    from app.answers.answerer import Answerer
    from app.answers.cache import VerifiedAnswerCache
    from app.answers.question_bank import Answer, QuestionContext
    from app.matching.analyzer import JobInput
    from app.models import AnswerMemory, GeneratedAnswer

    cache = VerifiedAnswerCache(profile)
    ctx = QuestionContext("Why do you want to join this company?", field_type="textarea", required=True,
                          job=JobInput(title="Frontend Engineer", company="Synthetic Labs"))
    answer = Answer("I enjoy building accessible React applications.", 0.9, "ai", mode="ai_generated",
                    sources=["skills.primary"], verified=False)
    cache.save(ctx, answer)
    assert cache.lookup(ctx) is None
    answer.verified = True
    cache.save(ctx, answer)
    cached = await Answerer(profile, None, answer_cache=cache).answer(ctx)
    assert cached.value == answer.value and cached.source == "ai"
    assert cached.verified is None and "Reused accepted" in cached.note
    other = QuestionContext(ctx.question, field_type="textarea", required=True,
                            job=JobInput(title="Frontend Engineer", company="Other Synthetic Employer"))
    assert cache.lookup(other) is None
    changed = profile.model_copy(deep=True)
    changed.professional.summary += " Updated."
    assert VerifiedAnswerCache(changed).lookup(ctx) is None
    with session_scope() as s:
        assert not list(s.scalars(select(AnswerMemory)))  # generated text never becomes a user-verified fact
        row = s.scalar(select(GeneratedAnswer))
        assert row.payload["sources"] == ["skills.primary"] and row.times_used == 1
        row.expires_at = P.utcnow() - timedelta(seconds=1)
    assert cache.lookup(ctx) is None


async def test_similar_skill_question_converts_months_instead_of_reusing_raw_years(profile, clean_db):
    from app.answers.answerer import Answerer
    from app.answers.question_bank import QuestionContext
    from app.engine.recorder import memory_lookup_fn

    with session_scope() as s:
        remember_answer(s, "How many years of Kubernetes experience do you have?", "2")
    answer = await Answerer(profile, None, memory_lookup=memory_lookup_fn()).answer(
        QuestionContext("How many months of Kubernetes experience do you have?", required=True))
    assert answer.value == "24"


def test_uploading_same_filename_preserves_other_resume_variants(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.profile import ProfileStore
    from app.resumes import save_uploaded_resume
    from tests.conftest import write_test_profile

    store = ProfileStore(write_test_profile(tmp_path))
    monkeypatch.setattr(get_settings(), "resumes_dir", tmp_path / "resumes")
    first = b"%PDF-1.7\n% synthetic frontend\n"
    second = b"%PDF-1.7\n% synthetic fullstack\n"
    one = save_uploaded_resume(store, "resume.pdf", first, "variant-one")
    two = save_uploaded_resume(store, "resume.pdf", second, "variant-two")
    assert one.absolute_path != two.absolute_path
    assert one.absolute_path.read_bytes() == first and two.absolute_path.read_bytes() == second


def test_failed_profile_update_does_not_overwrite_a_resume(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.profile import ProfileStore
    from app.resumes import save_uploaded_resume
    from tests.conftest import write_test_profile

    store = ProfileStore(write_test_profile(tmp_path))
    monkeypatch.setattr(get_settings(), "resumes_dir", tmp_path / "resumes")
    previous = b"%PDF-1.7\n% synthetic original\n"
    one = save_uploaded_resume(store, "resume.pdf", previous, "variant-one")
    before = set((tmp_path / "resumes").iterdir())

    def fail(_updates):
        raise OSError("Synthetic write failure")

    monkeypatch.setattr(store, "update_sections", fail)
    with pytest.raises(OSError):
        save_uploaded_resume(store, "resume.pdf", b"%PDF-1.7\n% replacement\n", "variant-one")
    assert one.absolute_path.read_bytes() == previous
    assert set((tmp_path / "resumes").iterdir()) == before


def test_expired_status_repair_is_idempotent_and_preserves_submission_evidence(clean_db):
    from app.db import _reconcile_expired_applications, get_engine
    from app.engine.recorder import start_application

    with session_scope() as s:
        ids = []
        for sent in (False, True):
            job, _ = upsert_job(s, JobPosting(portal="naukri", external_id=f"repair-{sent}", url="https://naukri.test/repair",
                                             title="Frontend Engineer"))
            app = start_application(s, job, "auto", resume_id=None, resume_path=None)
            job.status = JobStatus.EXPIRED  # reproduce the legacy omission
            app.submit_attempted = sent
            ids.append(job.id)
    _reconcile_expired_applications(get_engine())
    _reconcile_expired_applications(get_engine())
    with session_scope() as s:
        assert s.get(Job, ids[0]).application.status == JobStatus.EXPIRED
        untouched = s.get(Job, ids[1]).application
        assert untouched.submit_attempted and untouched.status == JobStatus.APPLYING


@pytest.mark.parametrize("question", ["I agree to binding arbitration", "I agree to a two-year employment bond",
                                      "I consent to a background check", "I agree to waive my legal claims",
                                      "I agree to the terms and conditions", "I agree"])
async def test_material_consent_is_not_routine_privacy_consent(profile, question):
    from app.answers.answerer import Answerer
    from app.answers.question_bank import QuestionContext

    answer = await Answerer(profile, None).answer(QuestionContext(question, field_type="checkbox", required=True))
    assert answer.needs_review and answer.value is None


def test_account_creation_requires_explicit_opt_in():
    from app.config import Settings

    assert Settings(_env_file=None).ats_create_accounts is False


def test_stats_separate_matching_dates_manual_skips_and_duplicates(clean_db):
    from app.main import create_app

    with session_scope() as s:
        for kind in ("matching", "date", "manual", "duplicate"):
            job, _ = upsert_job(s, JobPosting(portal="naukri", external_id=f"stats-{kind}",
                                             url="https://naukri.test/stats", title="Frontend Engineer"))
            job.status = JobStatus.DUPLICATE if kind == "duplicate" else JobStatus.SKIPPED
            if kind == "date":
                job.match_details = {"recency_skip": {"days": 1}}
            if kind == "manual":
                job.status_reason = "Skipped by you: synthetic preference"
    with TestClient(create_app()) as c:
        stats = c.get("/api/stats").json()
    assert stats["skipped"] == 4
    assert all(stats[k] == 1 for k in ("matching_skipped", "date_excluded", "manually_skipped", "duplicates"))


async def test_date_only_deadline_is_end_of_day_including_leap_day(monkeypatch):
    from types import SimpleNamespace

    from app.portals.common import read_page_dates

    monkeypatch.setattr(P, "local_tz", lambda: ZoneInfo("Asia/Kolkata"))
    monkeypatch.setattr(P, "utcnow", lambda: datetime(2028, 2, 29, 6, tzinfo=UTC).replace(tzinfo=None))

    class Page:
        async def evaluate(self, _script):
            return {"validThrough": "2028-02-29"}

    job = SimpleNamespace(posted_at=None, valid_through=None)
    await read_page_dates(Page(), job)
    assert job.valid_through == datetime(2028, 2, 29, 18, 29, 59, 999999, tzinfo=UTC).replace(tzinfo=None)


def test_reevaluation_updates_score_without_reversing_manual_skip(clean_db):
    from app.main import create_app

    with session_scope() as s:
        job, _ = upsert_job(s, JobPosting(portal="naukri", external_id="manual-recheck", url="https://naukri.test/recheck",
                                         title="Senior Frontend Engineer", location="Bengaluru", experience_text="5-8 years",
                                         description="Build React, Next.js, TypeScript, CSS, Redux and Jest applications. " * 20))
        jid = job.id
    with TestClient(create_app()) as c:
        c.post(f"/api/jobs/{jid}/action", json={"action": "skip", "note": "Synthetic personal choice"})
        r = c.post(f"/api/jobs/{jid}/reevaluate").json()
        assert r["status"] == JobStatus.SKIPPED and r["status_reason"].startswith("Skipped by you")


@pytest.mark.browser
async def test_accepted_answer_cache_reuses_the_original_form_context(profile, clean_db, tmp_path):
    from app.answers.answerer import Answerer
    from app.answers.cache import VerifiedAnswerCache
    from app.browser.engine import BrowserEngine
    from tests.helpers import make_ctx

    engine = BrowserEngine(headless=True, user_data_dir=tmp_path / "browser", screenshot_dir=tmp_path / "shots",
                           human_delays=False)
    cache = VerifiedAnswerCache(profile)
    job = JobPosting(portal="naukri", external_id="cache-form", url="https://synthetic.test/job", title="Frontend Engineer",
                     company="Synthetic Labs", description="Build accessible React applications")

    async def record(_field, question, answer):
        cache.save(question, answer)

    ctx = make_ctx(engine, profile, job)
    ctx.answerer = Answerer(profile, None, answer_cache=cache)
    ctx.record_answer = record
    html = '<label>Why do you want to join this company?<textarea required maxlength="350"></textarea></label>'
    await engine.start()
    try:
        reports = []
        for _ in range(2):
            await engine.page.set_content(html)
            filler = ctx.form_filler()
            filler.page_context = "Synthetic Labs builds accessible React products."
            reports.append(await filler.fill(engine.page))
        first, reused = reports[0].items[0].answer, reports[1].items[0].answer
        assert first.verified and reused.verified and first.value == reused.value
        assert reused.note.startswith("Reused accepted")
        assert ctx.submits == []
    finally:
        await engine.stop()


@pytest.mark.parametrize("confidence", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_answer_confidence_cannot_authorize_a_field(profile, confidence):
    from app.answers.answerer import Answerer
    from app.answers.question_bank import Answer, QuestionContext

    answer = Answerer(profile, None)._finalize(QuestionContext("Synthetic required question", required=True),
                                             Answer("Synthetic answer", confidence, "ai"))
    assert answer.needs_review and answer.confidence == 0.0


@pytest.mark.parametrize("confidence", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_job_confidence_is_rejected(confidence):
    from pydantic import ValidationError

    from app.ai.job_assistant import JobUnderstanding

    with pytest.raises(ValidationError):
        JobUnderstanding.model_validate({"is_frontend_role": True, "frontend_percentage": 90, "relevance_score": 90,
                                         "recommendation": "APPLY", "confidence": confidence})


@pytest.mark.parametrize("day,hours", [("2026-03-08", 23), ("2026-11-01", 25)])
def test_local_zone_retains_daylight_saving_transition_rules(monkeypatch, day, hours):
    from datetime import date

    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "America/New_York")
            P.local_tz.cache_clear()
            posted = P.Posted(P._local_noon_utc(date.fromisoformat(day)), date_only=True)
            first, last = P.posting_bounds(posted)
            assert (last + timedelta(microseconds=1) - first).total_seconds() == hours * 3600
    finally:
        P.local_tz.cache_clear()


@pytest.mark.parametrize("values", [{"ai_min_confidence": -0.1}, {"ai_min_confidence": 1.1},
                                    {"ai_min_confidence": float("nan")}, {"ollama_timeout_s": 0},
                                    {"ollama_timeout_s": float("inf")}])
def test_invalid_ai_confidence_and_timeout_configuration_is_rejected(values):
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


async def test_a_saved_consent_does_not_authorize_another_employer(profile, clean_db):
    from app.answers.answerer import Answerer
    from app.answers.question_bank import QuestionContext
    from app.engine.recorder import memory_lookup_fn
    from app.matching.analyzer import JobInput

    question = "I agree to the terms and conditions"
    with session_scope() as s:
        assert remember_answer(s, question, "Yes", company="Synthetic Labs").scope == "company"
        remember_answer(s, question, "Yes", scope="global")  # reproduce a legacy overly broad consent
    answerer = Answerer(profile, None, memory_lookup=memory_lookup_fn())
    same = await answerer.answer(QuestionContext(question, field_type="checkbox", required=True,
                                                job=JobInput(title="Frontend Engineer", company="Synthetic Labs")))
    other = await answerer.answer(QuestionContext(question, field_type="checkbox", required=True,
                                                 job=JobInput(title="Frontend Engineer", company="Different Synthetic Employer")))
    assert same.value == "Yes" and not same.needs_review
    assert other.value is None and other.needs_review


@pytest.mark.parametrize("label,expected", [("Today", "in"), ("Yesterday", "unknown")])
def test_calendar_labels_are_not_rolling_age_estimates(monkeypatch, label, expected):
    monkeypatch.setattr(P, "local_tz", lambda: ZoneInfo("Asia/Kolkata"))
    seen = datetime(2026, 12, 6, 6, tzinfo=UTC).replace(tzinfo=None)
    posted = P.parse_label(label, seen=seen)
    assert posted.date_only
    assert P.verdict(posted, P.Window(days=1), now=seen + timedelta(hours=1))[0] == expected
