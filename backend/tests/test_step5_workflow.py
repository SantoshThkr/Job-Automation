"""Local audit replay with private assets; skipped in clean checkouts, never ships those assets."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.answers.answerer import Answerer
from app.answers.question_bank import Answer, QuestionContext
from app.api.serializers import application_dict
from app.browser.errors import LoginRequired, ManualActionRequired, NavigationFailed, StopRequested
from app.browser.forms import FilledField, FillReport, FormField, FormFiller
from app.db import session_scope
from app.engine.context import ApplyContext, GateResult, SubmitDecision
from app.engine.orchestrator import Orchestrator
from app.engine.recorder import find_duplicate, record_answer, start_application, upsert_job
from app.engine.workflow import classify, last_attempt, prepare
from app.matching.posting import Window
from app.models import AgentMode, ApplicationEvent, Job, JobStatus, QuestionAnswer, utcnow
from app.portals.discovery import discovery_duplicate
from app.portals.types import ApplyOutcome, ApplyResult, JobPosting
from app.profile import Profile

ROOT = Path(__file__).resolve().parents[2]
# This optional audit module deliberately keeps real profile/PDF/report bytes out of Git.
# Public matching regressions use fixtures/matching_audit_60.json independently.
_REQUIRED_LOCAL_FILES = [
    ROOT / "reports/phase-1-audit/_evidence/sample.json",
    ROOT / "reports/phase-2-step-4/_evidence/activated-resume-replay.json",
    ROOT / "config/profile.json",
]
if not all(path.is_file() for path in _REQUIRED_LOCAL_FILES):
    pytest.skip(
        "Private local audit assets are unavailable; public synthetic regressions remain enabled",
        allow_module_level=True,
    )
BANK = json.loads((ROOT / "reports/phase-1-audit/_evidence/sample.json").read_text())
BASE = {
    r["job_id"]: r["result"]
    for r in json.loads((ROOT / "reports/phase-2-step-4/_evidence/activated-resume-replay.json").read_text())["rows"]
}
READY = [j for j in BANK if BASE[j["id"]]["resume_adequacy"]["readiness_status"] == "READY"]


@pytest.fixture
def candidate(monkeypatch):
    p = Profile.model_validate_json((ROOT / "config/profile.json").read_text())
    p.workflow.permitted_origins = [
        "https://naukri.test",
        "https://linkedin.test",
        "https://instahyre.test",
        "https://ats.test",
    ]
    p.workflow.submission_authorized = True
    monkeypatch.setattr("app.engine.orchestrator.get_profile_store", lambda: SimpleNamespace(load=lambda: p))
    return p


def posting(row=None, ext="t1", portal=None):
    row = row or READY[0]
    portal = portal or row.get("portal", "naukri")
    skills = row["skills"]
    return JobPosting(
        portal=portal,
        external_id=ext,
        url=f"https://{portal}.test/jobs/{ext}",
        title=row["title"],
        company=row["company"],
        location=row["location"],
        description=row["description"],
        skills=json.loads(skills) if isinstance(skills, str) else skills,
        experience_text=row["experience_text"] or "",
        salary_text=row.get("salary_text") or "",
        posted_at=utcnow() - timedelta(hours=2),
        details_loaded=True,
    )


def queue(p):
    with session_scope() as s:
        j, _ = upsert_job(s, p)
        j.decision = "APPLY"
        j.status = JobStatus.QUEUED
        return j.id


class Engine:
    alive = False

    def __init__(self):
        self.page = SimpleNamespace(url="https://naukri.test/jobs/t1", is_closed=lambda: False)
        self.context = SimpleNamespace(pages=[self.page])
        self.opened = 0

    async def fresh_page(self):
        self.opened += 1

    def use_page(self, p):
        self.page = p


class Control:
    def snapshot(self, **kwargs):
        return SimpleNamespace(mode="auto")

    def live(self, **kwargs):
        pass

    def activity(self, *args):
        pass

    async def checkpoint(self):
        pass


@pytest.fixture
def orch(clean_db, candidate, monkeypatch):
    o = Orchestrator(Engine(), Control())
    o.mode = AgentMode.AUTO
    o.profile = candidate
    monkeypatch.setattr(o, "_resources", AsyncMock())
    monkeypatch.setattr(o, "_safe_capture", AsyncMock(return_value=None))
    return o


class Adapter:
    name = "naukri"
    display_name = "Fake"

    def __init__(self, action=None):
        self.calls = 0
        self.submits = 0
        self.paths = []
        self.action = action

    async def apply(self, p, ctx):
        self.calls += 1
        self.paths.append(str(ctx.resume_path))
        if self.action:
            return await self.action(ctx)
        d = await ctx.decide_submit(ctx.engine.page, unresolved=[])
        if d != SubmitDecision.SUBMIT:
            return ApplyResult(ApplyOutcome.MANUAL_ACTION_REQUIRED, ctx.submission_blocked)
        await ctx.mark_submit_attempt()
        self.submits += 1
        return ApplyResult(
            ApplyOutcome.APPLIED,
            "Fake fixture confirmation",
            confirmation_text="Application received TEST-1234",
            submit_attempted=True,
            verification="confirmed",
            evidence=["fixture: application ID TEST-1234"],
        )


@pytest.mark.parametrize("row", BANK, ids=lambda j: str(j["id"]))
def test_original_sixty_current_readiness(candidate, row):
    p = posting(row)
    j = SimpleNamespace(**vars(p))
    j.decision = BASE[row["id"]]["decision"]
    r = prepare(j, candidate)
    expected = BASE[row["id"]]
    assert r.result.decision == expected["decision"]
    if expected["resume_adequacy"]["readiness_status"] == "READY":
        assert not r.reason and r.resume.id == expected["resume_id"]
        assert r.metadata["resume_sha256"] == hashlib.sha256(r.resume.absolute_path.read_bytes()).hexdigest()
    else:
        assert r.reason and r.resume is None


@pytest.mark.parametrize("row", READY, ids=lambda j: str(j["id"]))
async def test_twenty_ready_execute_correct_approved_resume(orch, row, record_property):
    p = posting(row)
    jid = queue(p)
    a = Adapter()
    r = await orch.apply_job(jid, a, p)
    assert r.outcome == ApplyOutcome.APPLIED and a.submits == 1
    with session_scope() as s:
        j = s.get(Job, jid)
        meta = last_attempt(s, jid)
        assert j.application.confirmed and j.application.resume_id == BASE[row["id"]]["resume_id"]
        assert meta["resume_id"] == j.application.resume_id and meta["resume_sha256"] and meta["evidence_revision"]
        assert application_dict(j.application)["workflow_state"] == "SUBMISSION_CONFIRMED"
        record_property(
            "resume_execution",
            json.dumps(
                {
                    "job_id": row["id"],
                    "portal": row["portal"],
                    **meta,
                    "fake_submit_count": a.submits,
                    "confirmed": j.application.confirmed,
                }
            ),
        )


@pytest.mark.parametrize("decision", ["SKIP", "MANUAL_REVIEW"])
async def test_review_skip_cannot_execute(orch, decision):
    p = posting()
    jid = queue(p)
    with session_scope() as s:
        s.get(Job, jid).decision = decision
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.calls == 0 and orch.engine.opened == 0


async def test_6383_missing_coverage_is_not_substituted(orch):
    p = posting(next(j for j in BANK if j["id"] == 6383))
    jid = queue(p)
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.calls == 0
    with session_scope() as s:
        assert "NO_ADEQUATE_RESUME" in s.get(Job, jid).status_reason


@pytest.mark.parametrize("change", ["missing", "changed", "unapproved"])
async def test_resume_file_integrity_holds(orch, candidate, tmp_path, change):
    p = posting()
    jid = queue(p)
    selected = prepare(SimpleNamespace(**vars(p), decision="APPLY"), candidate).resume
    with session_scope() as s:
        s.get(Job, jid).resume_id = selected.id
    copy = tmp_path / "resume.pdf"
    copy.write_bytes(selected.absolute_path.read_bytes())
    selected.path = str(copy)
    if change == "missing":
        copy.unlink()
    if change == "changed":
        copy.write_bytes(b"%PDF changed fixture")
    if change == "unapproved":
        selected.approved_sha256 = ""
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.calls == 0 and orch.engine.opened == 0


@pytest.mark.parametrize(
    "variant,expected",
    [
        ("same_ats", "same"),
        ("distinct_native", "distinct"),
        ("distinct_requisition", "distinct"),
        ("cross_portal", "potential"),
        ("old_confirmed_ats", "same"),
        ("uncertain_ats", "same"),
    ],
)
def test_duplicate_identity_contract(clean_db, variant, expected):
    with session_scope() as s:
        first, _ = upsert_job(s, posting(ext="one"))
        app = start_application(s, first, AgentMode.AUTO, resume_id=None, resume_path=None)
        app.confirmed = variant != "uncertain_ats"
        app.submit_attempted = variant == "uncertain_ats"
        first.status = JobStatus.APPLIED
        other, _ = upsert_job(s, posting(ext="two", portal="linkedin" if variant == "cross_portal" else "naukri"))
        if variant in {"same_ats", "old_confirmed_ats", "uncertain_ats"}:
            first.external_url = other.external_url = "https://ats.test/jobs/REQ-123"
        if variant == "distinct_requisition":
            first.match_details = {"discovery_identity": {"requisition_id": "AAA"}}
            other.match_details = {"discovery_identity": {"requisition_id": "BBB"}}
            first.external_url = other.external_url = "https://ats.test/shared"
        if variant == "old_confirmed_ats":
            first.updated_at = utcnow() - timedelta(days=200)
        s.flush()
        duplicate, potential = discovery_duplicate(s, other, include_queued=False)
        actual = "same" if duplicate else "potential" if potential else "distinct"
        assert actual == expected and (find_duplicate(s, other) is not None) == (expected == "same")


async def test_uncertain_submission_never_restarts(orch):
    p = posting()
    jid = queue(p)
    with session_scope() as s:
        j = s.get(Job, jid)
        app = start_application(s, j, AgentMode.AUTO, resume_id=None, resume_path=None)
        app.submit_attempted = True
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.calls == 0 and orch.engine.opened == 0
    from app.api.routes_jobs import JobAction, job_action

    with session_scope() as s:
        with pytest.raises(HTTPException):
            job_action(jid, JobAction(action="retry", force=True), s)
        with pytest.raises(ValueError):
            start_application(s, s.get(Job, jid), AgentMode.AUTO, resume_id=None, resume_path=None)


async def test_confirmed_submission_never_restarts(orch):
    p = posting()
    jid = queue(p)
    with session_scope() as s:
        j = s.get(Job, jid)
        app = start_application(s, j, AgentMode.AUTO, resume_id=None, resume_path=None)
        app.confirmed = True
    a = Adapter()
    r = await orch.apply_job(jid, a, p)
    assert r.outcome == ApplyOutcome.ALREADY_APPLIED and a.calls == 0


async def test_expired_recovery_never_opens_browser(orch):
    p = posting()
    jid = queue(p)
    orch.window = Window(days=1)
    with session_scope() as s:
        s.get(Job, jid).posted_at = utcnow() - timedelta(days=5)
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.calls == 0 and orch.engine.opened == 0
    with session_scope() as s:
        assert s.get(Job, jid).status == JobStatus.SKIPPED


async def test_changed_jd_before_submit_is_held(orch):
    p = posting()
    jid = queue(p)

    async def change(ctx):
        with session_scope() as s:
            s.get(Job, jid).description += "\nMandatory C# .NET production development."
        d = await ctx.decide_submit(ctx.engine.page, unresolved=[])
        assert d == SubmitDecision.MANUAL
        return ApplyResult(ApplyOutcome.MANUAL_ACTION_REQUIRED, "held")

    a = Adapter(change)
    await orch.apply_job(jid, a, p)
    assert a.submits == 0


@pytest.mark.parametrize("action", ["permission", "authorization", "origin"])
async def test_submission_permissions_are_separate_from_suitability(orch, candidate, action):
    p = posting()
    jid = queue(p)
    if action == "permission":
        candidate.workflow.permitted_origins = []
    if action == "authorization":
        candidate.workflow.submission_authorized = False
    if action == "origin":
        orch.engine.page.url = "https://other.test/apply"
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.submits == 0
    if action == "permission":
        assert a.calls == 0


@pytest.mark.parametrize(
    "reason",
    [
        "CAPTCHA required",
        "OTP required",
        "Platform restriction: access denied",
        "Authentication required: session expired",
    ],
)
async def test_user_action_holds_continue_other_jobs(orch, reason):
    p = posting()
    jid = queue(p)

    async def manual(ctx):
        raise ManualActionRequired(reason)

    a = Adapter(manual)
    await orch.apply_job(jid, a, p)
    with session_scope() as s:
        assert s.get(Job, jid).status == JobStatus.MANUAL_ACTION_REQUIRED
    p2 = posting(ext="next")
    p2.company = "Independent company"
    jid2 = queue(p2)
    good = Adapter()
    await orch.apply_job(jid2, good, p2)
    assert good.submits == 1


async def test_safe_transient_retry_is_bounded(orch):
    p = posting()
    jid = queue(p)

    async def broken(ctx):
        raise NavigationFailed("net::ERR_CONNECTION_RESET")

    a = Adapter(broken)
    for attempt in range(1, 4):
        await orch.apply_job(jid, a, p)
        orch._requeue_transient(jid, "connection reset")
        with session_scope() as s:
            j = s.get(Job, jid)
            assert j.application.attempts == attempt
            assert j.status == (JobStatus.QUEUED if attempt < 3 else JobStatus.FAILED)
    assert a.calls == 3 and jid in orch.broke_this_run


async def test_exception_after_marker_is_uncertain_not_retryable(orch):
    p = posting()
    jid = queue(p)

    async def broken(ctx):
        assert await ctx.decide_submit(ctx.engine.page, unresolved=[]) == SubmitDecision.SUBMIT
        await ctx.mark_submit_attempt()
        raise NavigationFailed("net::ERR_CONNECTION_RESET")

    await orch.apply_job(jid, Adapter(broken), p)
    orch._requeue_transient(jid, "connection reset")
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.status == JobStatus.MANUAL_ACTION_REQUIRED and j.application.submit_attempted
        assert application_dict(j.application)["workflow_state"] == "SUBMISSION_UNCERTAIN"


async def test_interrupt_resume_changed_is_held(orch):
    p = posting()
    jid = queue(p)

    async def interrupted(ctx):
        raise StopRequested()

    with pytest.raises(StopRequested):
        await orch.apply_job(jid, Adapter(interrupted), p)
    with session_scope() as s:
        j = s.get(Job, jid)
        j.application.apply_target = "external"
        j.application.resume_url = "https://ats.test/apply"
        j.description += "\nAdditional responsibility: accessibility reviews."
        j.status = JobStatus.QUEUED
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.calls == 0
    with session_scope() as s:
        assert "changed" in s.get(Job, jid).status_reason


def test_attempts_keep_questions_and_provenance(clean_db):
    with session_scope() as s:
        j, _ = upsert_job(s, posting())
        app = start_application(s, j, AgentMode.AUTO, resume_id="frontend", resume_path="old.pdf")
        q = QuestionContext(question="React experience?", required=True)
        old = record_answer(
            s, app.id, q, Answer(value=None, confidence=0, source="none", needs_review=True, note="old evidence")
        )
        old.created_at = utcnow() - timedelta(seconds=5)
        oldid = old.id
        start_application(s, j, AgentMode.AUTO, resume_id="frontend", resume_path="new.pdf")
        new = record_answer(s, app.id, q, Answer(value="7", confidence=1, source="profile", needs_review=False))
        assert new.id != oldid and s.get(QuestionAnswer, oldid).note == "old evidence"
        archived = s.scalar(select(ApplicationEvent).where(ApplicationEvent.type == "application_attempt_archived"))
        assert str(oldid) in archived.data["answers"]
        from app.engine.needs_you import pending_questions

        assert not pending_questions(j)


@pytest.mark.parametrize("unresolved,required", [([], False), (["Production leadership scope unknown"], True)])
async def test_required_answers_block_optional_blanks_do_not(candidate, unresolved, required):
    ctx = ApplyContext(
        Engine(),
        candidate,
        Answerer(candidate, None),
        AgentMode.AUTO,
        posting(),
        candidate.resumes[0].absolute_path,
        SimpleNamespace(),
    )
    d = await ctx.decide_submit(ctx.engine.page, unresolved=unresolved)
    assert d == (SubmitDecision.MANUAL if required else SubmitDecision.SUBMIT)


async def test_approval_cannot_override_unvalidated_required_answers(candidate):
    gate = SimpleNamespace(wait=AsyncMock(return_value=GateResult.APPROVE))
    ctx = ApplyContext(
        Engine(),
        candidate,
        Answerer(candidate, None),
        AgentMode.REVIEW,
        posting(),
        candidate.resumes[0].absolute_path,
        gate,
    )
    assert await ctx.decide_submit(ctx.engine.page, unresolved=["Required field"]) == SubmitDecision.MANUAL


async def test_submit_rechecks_after_approval(candidate):
    ctx = ApplyContext(
        Engine(),
        candidate,
        Answerer(candidate, None),
        AgentMode.AUTO,
        posting(),
        candidate.resumes[0].absolute_path,
        SimpleNamespace(),
    )
    assert await ctx.decide_submit(ctx.engine.page, unresolved=[]) == SubmitDecision.SUBMIT
    candidate.workflow.submission_authorized = False
    with pytest.raises(ManualActionRequired):
        await ctx.mark_submit_attempt()


@pytest.mark.parametrize("required", [True, False])
def test_optional_and_required_report_contract(required):
    f = FormField(id="one", type="text", label="Unknown fact", required=required)
    r = FillReport(
        items=[
            FilledField(
                f,
                "Unknown fact",
                Answer(value=None, confidence=0, source="none", needs_review=True),
                "unresolved",
                "missing fact",
            )
        ]
    )
    assert bool(r.unresolved) == required


@pytest.mark.parametrize(
    "text,kind",
    [
        ("Exact experience range needed", "unsupported_numeric_precision"),
        ("Current availability", "fresh_availability"),
        ("I consent to employer processing", "employer_specific_approval"),
        ("Resume readiness failure", "resume_readiness_failure"),
        ("Potential duplicate requisition", "potential_duplicate"),
        ("CAPTCHA", "captcha_or_otp"),
        ("OTP", "captcha_or_otp"),
        ("Authentication required", "authentication_required"),
        ("Platform restriction", "platform_restriction"),
        ("Unknown field options", "form_interpretation_failure"),
        ("Uncertain submission", "uncertain_submission"),
        ("Unknown candidate fact", "missing_candidate_fact"),
    ],
)
def test_actionable_hold_categories(text, kind):
    assert classify(text) == kind


@pytest.mark.parametrize("kind", ["radio", "checkbox", "select", "number", "text"])
async def test_shared_answers_and_widget_validation(candidate, monkeypatch, kind):
    from app.browser.forms import FormOption

    # Only the native control boundary is mocked: real shared answer interpretation/conversions run.
    fields = {
        "radio": FormField(
            id="a",
            type="radio",
            label="Do you have at least 5 years of React experience?",
            required=True,
            options=[FormOption("Yes", "y"), FormOption("No", "n")],
        ),
        "checkbox": FormField(
            id="a", type="checkbox", label="I consent to this employer processing my data", required=True
        ),
        "select": FormField(
            id="a",
            type="select",
            label="Years of React experience",
            required=True,
            options=[FormOption("5-8 years", "1"), FormOption("0-2 years", "2")],
        ),
        "number": FormField(id="a", type="number", label="Last drawn annual CTC in INR", required=True),
        "text": FormField(id="a", type="text", label="Python experience in years", required=True),
    }
    f = fields[kind]
    filler = FormFiller(
        Engine(),
        Answerer(candidate, None),
        resume_path=candidate.resumes[0].absolute_path,
        job=posting().to_job_input(),
        portal="naukri",
    )
    monkeypatch.setattr("app.browser.forms._root_locator", lambda root, sel: SimpleNamespace())
    setter = AsyncMock(return_value=True)
    monkeypatch.setattr(filler, "set_value", setter)
    monkeypatch.setattr(filler, "verify", AsyncMock(return_value=(True, "")))
    r = await filler._fill_one(SimpleNamespace(), f, False)
    if kind == "checkbox":
        assert r.status == "unresolved" and setter.await_count == 0
    else:
        assert r.status == "filled" and r.verified is True
        assert r.answer.value == {"radio": "Yes", "select": "5-8 years", "number": "1100000", "text": "3–4 years"}[kind]


async def test_optional_unknown_is_blank_and_conditional_required_is_held(candidate, monkeypatch):
    filler = FormFiller(
        Engine(),
        Answerer(candidate, None),
        resume_path=candidate.resumes[0].absolute_path,
        job=posting().to_job_input(),
        portal="naukri",
    )
    optional = FormField(
        id="o", type="text", label="How many years of professional Rust experience do you have?", required=False
    )
    required = FormField(id="r", type="number", label="Exact professional Rust experience in years", required=True)
    monkeypatch.setattr("app.browser.forms._root_locator", lambda root, sel: SimpleNamespace())
    scan = AsyncMock(side_effect=[[optional], [required]])
    monkeypatch.setattr("app.browser.forms.scan_fields", scan)
    filler.engine.checkpoint = AsyncMock()
    first = await filler.fill(SimpleNamespace())
    second = await filler.fill(SimpleNamespace())
    assert first.items[0].status == "skipped" and not first.unresolved
    assert second.unresolved and second.items[0].status == "unresolved"


@pytest.mark.parametrize("verified", [True, False])
async def test_manual_continue_and_answers_revalidate_required_controls(candidate, monkeypatch, verified):
    from app.engine.questions import ask_and_fill

    f = FormField(id="r", type="text", label="Required detail", required=True, value="candidate value")
    ctx = ApplyContext(
        Engine(),
        candidate,
        Answerer(candidate, None),
        AgentMode.AUTO,
        posting(),
        candidate.resumes[0].absolute_path,
        SimpleNamespace(),
    )
    monkeypatch.setattr(ctx, "ask_questions", AsyncMock(return_value={}))
    monkeypatch.setattr("app.browser.forms.scan_fields", AsyncMock(return_value=[f]))
    ctx.record_answer = AsyncMock()
    filler = SimpleNamespace(verify=AsyncMock(return_value=(verified, "")))
    root = SimpleNamespace(locator=lambda s: SimpleNamespace(first=SimpleNamespace()))
    r = await ask_and_fill(ctx, ctx.engine.page, root, filler, [FilledField(f, f.label, None, "unresolved")])
    assert r.answered == verified and bool(r.still_missing) == (not verified)
    assert ctx.record_answer.await_count == int(verified)


@pytest.mark.parametrize(
    "verification,evidence,expected",
    [
        ("", [], False),
        ("uncertain", [], False),
        ("confirmed", [], False),
        ("confirmed", ["fixture application ID"], True),
    ],
)
def test_final_status_requires_supported_confirmation(orch, verification, evidence, expected):
    p = posting()
    jid = queue(p)
    with session_scope() as s:
        j = s.get(Job, jid)
        app = start_application(s, j, AgentMode.AUTO, resume_id=None, resume_path=None)
        aid = app.id
    orch._finalize(
        jid,
        aid,
        ApplyResult(
            ApplyOutcome.APPLIED,
            "fake result",
            confirmation_text="Application received",
            submit_attempted=True,
            verification=verification,
            evidence=evidence,
        ),
    )
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.application.confirmed == expected
        assert j.status == (JobStatus.APPLIED if expected else JobStatus.MANUAL_ACTION_REQUIRED)


@pytest.mark.parametrize(
    "attempts,submitted,confirmed,expected",
    [
        (1, False, False, "QUEUED"),
        (3, False, False, "MANUAL_ACTION_REQUIRED"),
        (1, True, False, "MANUAL_ACTION_REQUIRED"),
        (1, True, True, "APPLIED"),
    ],
)
def test_interrupted_recovery_preserves_checkpoint_and_bounds(orch, attempts, submitted, confirmed, expected):
    p = posting()
    jid = queue(p)
    with session_scope() as s:
        j = s.get(Job, jid)
        a = start_application(s, j, AgentMode.AUTO, resume_id=None, resume_path=None)
        a.attempts = attempts
        a.submit_attempted = submitted
        a.confirmed = confirmed
        a.resume_url = "https://ats.test/step2"
    orch.recover_interrupted()
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.status == expected and j.application.resume_url == "https://ats.test/step2"


async def test_real_login_expiry_stays_needs_you(orch):
    p = posting()
    jid = queue(p)

    async def lost(ctx):
        raise LoginRequired("naukri", "Session expired")

    await orch.apply_job(jid, Adapter(lost), p)
    orch._session_lost("naukri", "Session expired", job_id=jid)
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.status == JobStatus.MANUAL_ACTION_REQUIRED
        assert application_dict(j.application)["hold_category"] == "authentication_required"


@pytest.mark.parametrize("during", ["availability", "file", "expiration", "authorization"])
async def test_changes_after_decision_before_marker_never_submit(orch, candidate, tmp_path, during):
    p = posting()
    jid = queue(p)
    # Copy files only in isolated profile so mutation never touches approved production bytes.
    if during == "file":
        with session_scope() as s:
            selected = prepare(s.get(Job, jid), candidate).resume
        copy = tmp_path / "approved.pdf"
        copy.write_bytes(selected.absolute_path.read_bytes())
        selected.path = str(copy)

    async def change(ctx):
        assert await ctx.decide_submit(ctx.engine.page, unresolved=[]) == SubmitDecision.SUBMIT
        if during == "availability":
            candidate.professional.notice_period_days = 5
        if during == "file":
            copy.write_bytes(b"%PDF mutated fixture")
        if during == "expiration":
            with session_scope() as s:
                s.get(Job, jid).valid_through = utcnow() - timedelta(minutes=1)
        if during == "authorization":
            candidate.workflow.submission_authorized = False
        with pytest.raises(ManualActionRequired):
            await ctx.mark_submit_attempt()
        return ApplyResult(ApplyOutcome.MANUAL_ACTION_REQUIRED, "held before fake click")

    a = Adapter(change)
    await orch.apply_job(jid, a, p)
    assert a.submits == 0
    with session_scope() as s:
        assert not s.get(Job, jid).application.submit_attempted


async def test_pending_required_database_hold_cannot_be_ignored_by_adapter(orch):
    p = posting()
    jid = queue(p)

    async def unresolved(ctx):
        await ctx.answer(QuestionContext(question="Exact professional Rust years?", field_type="number", required=True))
        assert await ctx.decide_submit(ctx.engine.page, unresolved=[]) == SubmitDecision.MANUAL
        return ApplyResult(ApplyOutcome.MANUAL_ACTION_REQUIRED, "required hold")

    await orch.apply_job(jid, Adapter(unresolved), p)
    with session_scope() as s:
        assert not s.get(Job, jid).application.submit_attempted


async def test_linkedin_filename_match_does_not_skip_local_upload(candidate):
    from app.portals.linkedin import LinkedInAdapter

    cards = SimpleNamespace(count=AsyncMock(return_value=1))
    upload = SimpleNamespace(count=AsyncMock(return_value=1), first=SimpleNamespace())
    modal = SimpleNamespace(locator=lambda q: upload if q == 'input[type="file"]' else cards)
    filler = SimpleNamespace(_attach=AsyncMock(), mark_resume_handled=lambda: None)
    ctx = SimpleNamespace(resume_path=candidate.resumes[0].absolute_path, event=AsyncMock())
    a = LinkedInAdapter(SimpleNamespace(), "https://linkedin.test")
    await a._select_resume(modal, ctx, filler)
    filler._attach.assert_awaited_once_with(upload.first, ctx.resume_path)
    upload.count = AsyncMock(return_value=0)
    with pytest.raises(ManualActionRequired):
        await a._select_resume(modal, ctx, filler)


@pytest.mark.parametrize("attached", [None, {"name": "wrong.pdf", "size": 1}])
async def test_failed_upload_is_not_marked_handled(candidate, attached):
    filler = FormFiller(
        Engine(),
        Answerer(candidate, None),
        resume_path=candidate.resumes[0].absolute_path,
        job=posting().to_job_input(),
    )
    # First evaluate is the existing optional bound-trigger probe, then file identity verification.
    loc = SimpleNamespace(
        page=SimpleNamespace(), evaluate=AsyncMock(side_effect=["", attached]), set_input_files=AsyncMock()
    )
    from playwright.async_api import Error

    with pytest.raises(Error):
        await filler._attach(loc, candidate.resumes[0].absolute_path)
    assert "resume" not in filler._handled


def test_same_ats_across_url_fields_blocks_even_after_many_different_requisitions(clean_db):
    with session_scope() as s:
        first, _ = upsert_job(s, posting(ext="historic"))
        first.external_url = "https://ats.test/jobs/OLD-123?utm_source=first"
        first.status = JobStatus.APPLIED
        first.updated_at = utcnow() - timedelta(days=300)
        for n in range(105):
            other, _ = upsert_job(s, posting(ext=f"separate-{n}"))
            other.status = JobStatus.APPLIED
        new, _ = upsert_job(s, posting(ext="new", portal="linkedin"))
        new.url = "https://ats.test/jobs/OLD-123?utm_source=second"
        assert find_duplicate(s, new).id == first.id


async def test_explicit_retry_invalidates_only_stale_external_checkpoint(orch, candidate, monkeypatch):
    from app.api.routes_jobs import JobAction, job_action

    monkeypatch.setattr("app.profile.get_profile_store", lambda: SimpleNamespace(load=lambda: candidate))
    p = posting()
    jid = queue(p)

    async def park(ctx):
        return ApplyResult(
            ApplyOutcome.MANUAL_ACTION_REQUIRED, "Required unknown fact", resume_url="https://ats.test/step2"
        )

    await orch.apply_job(jid, Adapter(park), p)
    with session_scope() as s:
        j = s.get(Job, jid)
        j.application.apply_target = "external"
        j.application.final_url = "https://ats.test/step2"
        j.description += "\nAdditional responsibility: accessibility reviews."
        job_action(jid, JobAction(action="retry"), s)
        assert j.application.resume_url == "" and j.application.final_url == ""
        assert s.scalar(select(ApplicationEvent).where(ApplicationEvent.type == "checkpoint_invalidated")).data[
            "previous_resume_url"
        ]
    a = Adapter()
    await orch.apply_job(jid, a, p)
    assert a.submits == 1


@pytest.mark.parametrize(
    "state,expected",
    [
        ("prepared", "APPLICATION_PREPARED"),
        ("authorization", "AWAITING_AUTHORIZATION"),
        ("attempted", "SUBMISSION_ATTEMPTED"),
        ("uncertain", "SUBMISSION_UNCERTAIN"),
        ("failed", "SUBMISSION_FAILED"),
    ],
)
def test_application_api_distinguishes_workflow_states(clean_db, state, expected):
    with session_scope() as s:
        j, _ = upsert_job(s, posting())
        a = start_application(s, j, AgentMode.AUTO, resume_id=None, resume_path=None)
        if state == "prepared":
            a.last_step = "prepared"
        if state == "authorization":
            a.status = "AWAITING_APPROVAL"
        if state in {"attempted", "uncertain", "failed"}:
            a.submit_attempted = True
        if state in {"uncertain", "failed"}:
            a.finished_at = utcnow()
            a.status = "MANUAL_ACTION_REQUIRED"
        if state == "failed":
            a.verification_state = "failed"
        assert application_dict(a)["workflow_state"] == expected


async def test_prepare_page_navigation_failure_is_caught_and_bounded(orch):
    p = posting()
    jid = queue(p)
    orch.engine.fresh_page = AsyncMock(side_effect=NavigationFailed("net::ERR_CONNECTION_RESET"))
    a = Adapter()
    result = await orch.apply_job(jid, a, p)
    assert result.transient and a.calls == 0
    orch._requeue_transient(jid, result.transient)
    with session_scope() as s:
        assert s.get(Job, jid).status == JobStatus.QUEUED


def test_different_explicit_requisitions_win_over_shared_url_and_company_alias(clean_db):
    with session_scope() as s:
        first, _ = upsert_job(s, posting(ext="one"))
        first.status = JobStatus.APPLIED
        second, _ = upsert_job(s, posting(ext="two", portal="linkedin"))
        second.company = first.company + " Ltd"
        first.match_details = {"discovery_identity": {"requisition_id": "ONE"}}
        second.match_details = {"discovery_identity": {"requisition_id": "TWO"}}
        first.external_url = second.external_url = "https://ats.test/shared"
        assert discovery_duplicate(s, second, include_queued=False) == (None, None)


async def test_required_prefilled_salary_is_resolved_again_from_verified_facts(candidate, monkeypatch):
    filler = FormFiller(
        Engine(),
        Answerer(candidate, None),
        resume_path=candidate.resumes[0].absolute_path,
        job=posting().to_job_input(),
    )
    f = FormField(id="salary", type="number", label="Last drawn annual CTC in INR", required=True, value="9999999")
    monkeypatch.setattr("app.browser.forms._root_locator", lambda root, sel: SimpleNamespace())
    setter = AsyncMock(return_value=True)
    monkeypatch.setattr(filler, "set_value", setter)
    monkeypatch.setattr(filler, "verify", AsyncMock(return_value=(True, "")))
    result = await filler._fill_one(SimpleNamespace(), f, False)
    assert result.status == "filled" and result.answer.value == "1100000"
    assert setter.await_args.args[2] == "1100000"


@pytest.mark.parametrize("cleared", [True, False])
async def test_optional_prechecked_consent_never_carries_implicit_authorization(candidate, monkeypatch, cleared):
    filler = FormFiller(
        Engine(),
        Answerer(candidate, None),
        resume_path=candidate.resumes[0].absolute_path,
        job=posting().to_job_input(),
    )
    f = FormField(
        id="consent",
        type="checkbox",
        label="I consent to this employer processing my personal data",
        required=False,
        value="true",
    )
    monkeypatch.setattr("app.browser.forms._root_locator", lambda root, sel: SimpleNamespace())
    setter = AsyncMock(return_value=cleared)
    monkeypatch.setattr(filler, "set_value", setter)
    monkeypatch.setattr(filler, "verify", AsyncMock(return_value=(cleared, "")))
    result = await filler._fill_one(SimpleNamespace(), f, False)
    assert setter.await_args.args[2] == "No"
    assert result.status == ("skipped" if cleared else "unresolved")
    assert f.required == (not cleared)


@pytest.mark.parametrize("attempts,expected", [(1, JobStatus.QUEUED), (3, JobStatus.MANUAL_ACTION_REQUIRED)])
def test_platform_limit_deferral_is_bounded(orch, attempts, expected):
    p = posting()
    jid = queue(p)
    with session_scope() as s:
        j = s.get(Job, jid)
        a = start_application(s, j, AgentMode.AUTO, resume_id=None, resume_path=None)
        a.attempts = attempts
        aid = a.id
    orch._finalize(
        jid, aid, ApplyResult(ApplyOutcome.MANUAL_ACTION_REQUIRED, "daily quota", portal_limit="daily quota reached")
    )
    with session_scope() as s:
        j = s.get(Job, jid)
        assert j.status == expected and not j.application.submit_attempted


async def test_manual_continue_cannot_authorize_unchanged_prechecked_consent(candidate, monkeypatch):
    from app.engine.questions import ask_and_fill

    f = FormField(
        id="consent",
        type="checkbox",
        label="I consent to this employer processing my data",
        required=True,
        value="true",
    )
    ctx = ApplyContext(
        Engine(),
        candidate,
        Answerer(candidate, None),
        AgentMode.AUTO,
        posting(),
        candidate.resumes[0].absolute_path,
        SimpleNamespace(),
    )
    monkeypatch.setattr(ctx, "ask_questions", AsyncMock(return_value={}))
    monkeypatch.setattr("app.browser.forms.scan_fields", AsyncMock(return_value=[f]))
    ctx.record_answer = AsyncMock()
    ctx.remember = AsyncMock()
    filler = SimpleNamespace(verify=AsyncMock(return_value=(True, "")))
    root = SimpleNamespace(locator=lambda s: SimpleNamespace(first=SimpleNamespace()))
    result = await ask_and_fill(ctx, ctx.engine.page, root, filler, [FilledField(f, f.label, None, "unresolved")])
    assert not result.answered and result.still_missing
    ctx.record_answer.assert_not_awaited()
    ctx.remember.assert_not_awaited()
