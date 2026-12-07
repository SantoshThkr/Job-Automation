"""Bounded, offline optimization and end-to-end integration checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import event, select

from app.ai.provider import AIUnavailable, OllamaProvider
from app.answers.answerer import Answerer, MemoryHit
from app.answers.cache import VerifiedAnswerCache
from app.answers.question_bank import QuestionContext
from app.browser.engine import BrowserEngine
from app.candidate import CandidateEvidence
from app.db import get_engine, session_scope
from app.engine.submission import SubmissionWatcher
from app.matching.requirements import _skill_spans, skill_spans
from app.matching.skills import _extract_skills, extract_skills
from app.models import Job
from app.portals.queries import compile_queries
from app.profile import CandidateFact
from tests.test_step5_workflow import BANK, BASE, Adapter, posting
from tests.test_step5_workflow import candidate as candidate  # noqa: PLC0414
from tests.test_step5_workflow import orch as orch  # noqa: PLC0414


@pytest.mark.parametrize("row", BANK, ids=lambda r: str(r["id"]))
async def test_pipeline_discovery_through_fake_confirmation(orch, candidate, row, record_property):
    p = posting(row, ext=str(row["id"]))
    adapter = Adapter()
    adapter.fetch_details = AsyncMock(return_value=p)
    assert compile_queries(p.portal, candidate.search.queries)
    await orch.handle_posting(adapter, p, query="offline retained JD fixture")
    with session_scope() as s:
        j = s.scalar(select(Job).where(Job.external_id == str(row["id"])))
        jid = j.id
        expected = BASE[row["id"]]
        assert j.decision == expected["decision"]

    # Screening runs through the shared engine and persisted application callback.
    async def screening(ctx):
        ans = await ctx.answer(QuestionContext("Last drawn annual CTC in INR", field_type="number", required=True))
        assert ans.value == "1100000" and not ans.needs_review
        return await Adapter().apply(p, ctx)

    adapter.action = screening
    await orch.apply_job(jid, adapter, p)
    with session_scope() as s:
        j = s.get(Job, jid)
        ready = expected["resume_adequacy"]["readiness_status"] == "READY"
        assert bool(j.application and j.application.confirmed) == ready
        if ready:
            assert j.application.resume_id == expected["resume_id"]
        else:
            assert adapter.calls == 0
        record_property(
            "integration",
            json.dumps(
                {
                    "job_id": row["id"],
                    "portal": row["portal"],
                    "decision": j.decision,
                    "expected_decision": expected["decision"],
                    "readiness": expected["resume_adequacy"]["readiness_status"],
                    "resume_id": j.application.resume_id if j.application else "",
                    "fake_confirmed": bool(j.application and j.application.confirmed),
                    "authorization": "explicit fake origins only",
                    "no_actual_portal_activity": True,
                }
            ),
        )


def test_revision_compatible_nested_edits_expiry_documents_and_saved_facts(candidate, tmp_path):
    ev = CandidateEvidence(candidate)
    docs = [
        (r.id, __import__("app.candidate", fromlist=["document_digest"]).document_digest(r.absolute_path))
        for r in candidate.resumes
    ]
    original = {
        "profile": candidate.model_dump(mode="json"),
        "facts": [f.model_dump(mode="json") for f in ev.facts],
        "documents": docs,
        "current_states": [ev.current(f) for f in ev.facts],
    }
    assert ev.revision() == hashlib.sha256(json.dumps(original, sort_keys=True, default=str).encode()).hexdigest()
    before = ev.revision()
    candidate.skills.primary.append("Synthetic evidence update")
    assert CandidateEvidence(candidate).revision() != before
    f = CandidateFact(
        key="skill.Synthetic",
        value=True,
        source="fixture",
        verification="confirmed",
        expires_at="2030-01-01T00:00:00+00:00",
    )
    candidate.candidate_facts.append(f)
    assert (
        CandidateEvidence(candidate, now=datetime(2029, 12, 31, tzinfo=UTC)).revision()
        != CandidateEvidence(candidate, now=datetime(2030, 1, 2, tzinfo=UTC)).revision()
    )
    path = tmp_path / "document.pdf"
    path.write_bytes(candidate.resumes[0].absolute_path.read_bytes())
    candidate.resumes[0].path = str(path)
    before = CandidateEvidence(candidate).revision()
    path.write_bytes(path.read_bytes() + b"\n% changed")
    assert CandidateEvidence(candidate).revision() != before
    key = VerifiedAnswerCache(candidate).key(QuestionContext("Describe your React experience", field_type="textarea"))
    candidate.professional.summary += " changed"
    assert (
        VerifiedAnswerCache(candidate).key(QuestionContext("Describe your React experience", field_type="textarea"))
        != key
    )


def test_pure_caches_copy_results_and_bound_size():
    a = extract_skills("React and Python")
    a["fabricated"] = 999
    assert "fabricated" not in extract_skills("React and Python")
    b = skill_spans("React OR Angular")
    b.clear()
    assert skill_spans("React OR Angular")
    for i in range(300):
        extract_skills("React " + str(i))
        skill_spans("Angular " + str(i))
    assert _extract_skills.cache_info().currsize <= 128 and _skill_spans.cache_info().currsize <= 128
    before = _skill_spans.cache_info().currsize
    skill_spans("a" * 65000)
    assert _skill_spans.cache_info().currsize == before


class FakePage:
    url = "https://fixture.test/jobs/1"
    main_frame = None

    def __init__(self):
        self.listeners = defaultdict(list)
        self.main_frame = self
        self.closed = False

    def on(self, name, fn):
        self.listeners[name].append(fn)

    def remove_listener(self, name, fn):
        if fn in self.listeners[name]:
            self.listeners[name].remove(fn)

    def emit(self, name):
        for fn in self.listeners[name]:
            fn(self)

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True
        self.emit("close")


@pytest.mark.parametrize("cancelled", [True, False])
async def test_browser_cleanup_completes_after_cancel_or_failure(cancelled):
    e = BrowserEngine()
    ctx = SimpleNamespace(
        close=AsyncMock(side_effect=asyncio.CancelledError() if cancelled else RuntimeError("close failed"))
    )
    browser = SimpleNamespace(close=AsyncMock())
    pw = SimpleNamespace(stop=AsyncMock())
    e._context = ctx
    e._browser = browser
    e._pw = pw
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await e.stop()
    else:
        await e.stop()
    browser.close.assert_awaited_once()
    pw.stop.assert_awaited_once()
    assert e._context is e._browser is e._pw is None
    await e.stop()  # idempotent


async def test_closed_crashed_page_ids_and_submission_listeners_tasks_are_released():
    e = BrowserEngine()
    for _ in range(100):
        page = FakePage()
        e._watch_page(page)
        page.emit("crash")
        await page.close()
    assert not e._watched and not e._crashed_pages
    page = FakePage()
    w = SubmissionWatcher(page)
    w.snapshot = AsyncMock(return_value=SimpleNamespace())
    await w.begin()
    assert sum(len(v) for v in page.listeners.values()) == 3
    task = asyncio.create_task(asyncio.sleep(30))
    w._tasks.append(task)
    w.stop()
    await asyncio.gather(task, return_exceptions=True)
    assert not w._tasks and not sum(len(v) for v in page.listeners.values()) and task.cancelled()


async def test_verified_memory_does_not_invoke_ai_classification(candidate):
    assistant = SimpleNamespace(available=AsyncMock(return_value=True), provider=SimpleNamespace())
    hit = MemoryHit(
        answer="sample-handle",
        question="Engineering handle for this application?",
        scope="global",
        updated_at=datetime.now(UTC).replace(tzinfo=None),
    )
    with patch("app.answers.answerer.classify_with_llm", AsyncMock(return_value=None)) as classify:
        a = Answerer(candidate, assistant, memory_lookup=lambda q: hit)
        for _ in range(20):
            assert (await a.answer(QuestionContext(hit.question, required=True))).source == "memory"
        classify.assert_not_awaited()
        assistant.available.assert_not_awaited()


async def test_provider_timeout_is_bounded_and_circuit_breaker_avoids_repeat_requests():
    calls = []

    async def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("synthetic timeout")

    p = OllamaProvider(enabled=True, transport=httpx.MockTransport(handler), timeout=0.01)
    for _ in range(2):
        with pytest.raises(AIUnavailable):
            await p.chat("system", "fixture")
    assert len(calls) == 1


def test_recent_events_uses_one_query_and_preserves_payload(clean_db):
    from app.api.routes_misc import recent_events
    from app.engine.recorder import add_event, upsert_job

    with session_scope() as s:
        for n in range(30):
            j, _ = upsert_job(s, posting(ext=str(n)))
            add_event(s, j.id, "fixture", "same data")
    statements = []
    engine = get_engine()

    def capture(*args):
        statements.append(args[2])

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with session_scope() as s:
            rows = recent_events(30, s)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(statements) == 1 and len(rows) == 30 and all(r["job_title"] for r in rows)


def test_isolated_sqlite_contention_times_out_without_history_loss(tmp_path):
    path = tmp_path / "contention.db"
    a = sqlite3.connect(path, timeout=0.02)
    b = sqlite3.connect(path, timeout=0.02)
    a.execute("create table t(id integer primary key, evidence text)")
    a.execute("insert into t values(1,'preserved')")
    a.commit()
    a.execute("begin immediate")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        b.execute("update t set evidence='lost' where id=1")
    b.rollback()
    a.rollback()
    assert b.execute("select evidence from t").fetchone()[0] == "preserved"
    a.close()
    b.close()


async def test_repeated_discovery_retains_one_job_and_one_evaluation(orch):
    p = posting()
    adapter = Adapter()
    for _ in range(100):
        await orch.handle_posting(adapter, p)
    with session_scope() as s:
        from app.models import ApplicationEvent

        assert len(list(s.scalars(select(Job)))) == 1
        assert len(list(s.scalars(select(ApplicationEvent).where(ApplicationEvent.type == "evaluated")))) == 1
    assert orch.stats["seen_before"] == 99 and adapter.calls == 0


async def test_bounded_page_replacement_returns_to_one_owned_page():
    class Context:
        def __init__(self):
            self.all = []

        @property
        def pages(self):
            return [p for p in self.all if not p.closed]

        async def new_page(self):
            page = FakePage()
            self.all.append(page)
            return page

        async def close(self):
            for page in self.pages:
                await page.close()

    e = BrowserEngine()
    ctx = Context()
    e._context = ctx
    e._page = await ctx.new_page()
    e._watch_page(e._page)
    for _ in range(100):
        await e.fresh_page()
        assert len(ctx.pages) == 1 and len(e._watched) == 1
    await e.stop()
    assert not ctx.pages and not e._watched


async def test_shutdown_timeout_still_releases_other_owners(monkeypatch):
    original = asyncio.wait_for

    async def bounded(awaitable, timeout):
        assert timeout == 5
        return await original(awaitable, timeout=0.01)

    monkeypatch.setattr("app.browser.engine.asyncio.wait_for", bounded)
    e = BrowserEngine()
    e._context = SimpleNamespace(close=lambda: asyncio.sleep(30))
    browser = SimpleNamespace(close=AsyncMock())
    pw = SimpleNamespace(stop=AsyncMock())
    e._browser = browser
    e._pw = pw
    await e.stop()
    browser.close.assert_awaited_once()
    pw.stop.assert_awaited_once()
    assert e._context is e._pw is None


async def test_worker_releases_lock_and_state_if_browser_cleanup_is_cancelled(clean_db, monkeypatch):
    from unittest.mock import Mock

    from app import agent
    from app.models import AgentState

    released = Mock()
    lock = SimpleNamespace(acquire=lambda: True, release=released, path="fake-lock")
    control = SimpleNamespace(
        update=lambda **kw: None, snapshot=lambda **kw: SimpleNamespace(desired="STOPPED"), checkpoint=AsyncMock()
    )
    engine = SimpleNamespace(stop=AsyncMock(side_effect=asyncio.CancelledError()))
    runner = SimpleNamespace(run=AsyncMock(return_value={"status": "STOPPED"}))
    monkeypatch.setattr(agent, "setup_logging", lambda *args: None)
    monkeypatch.setattr(agent, "init_db", lambda: None)
    monkeypatch.setattr(agent, "AgentLock", lambda: lock)
    monkeypatch.setattr(agent, "AgentControl", lambda: control)
    monkeypatch.setattr(agent, "agent_is_alive", lambda state: False)
    monkeypatch.setattr(agent, "BrowserEngine", lambda **kw: engine)
    monkeypatch.setattr(agent, "Orchestrator", lambda *args, **kw: runner)
    monkeypatch.setattr(agent, "get_settings", lambda: SimpleNamespace(ai_enabled=False))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *args: None)
    with pytest.raises(asyncio.CancelledError):
        await agent.run_agent(repeat_minutes=0)
    released.assert_called_once()
    with session_scope() as s:
        st = AgentState.get(s)
        assert st.pid is None and st.desired_state == st.actual_state == "STOPPED"
    await asyncio.sleep(0)
