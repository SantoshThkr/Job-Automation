"""Release regressions with synthetic evidence; no portals, browser, models or production writes."""
import fcntl
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.api import routes_agent
from app.db import session_scope
from app.main import app
from app.matching.analyzer import JobInput
from app.matching.requirements import analyze_requirements, evaluate_experience, evaluate_obligations, scoped_description
from app.matching.rules import title_prescreen
from app.models import AgentState, Application, ApplicationEvent, Job, utcnow
from app.portals.discovery import complete_description, identity_relation
from app.portals.queries import TARGET_TITLES, compile_queries, plan_searches
from app.portals.types import JobPosting
from tests.test_step21_matching import candidate


def req(text, **kwargs):
    return analyze_requirements(JobInput(title="Software Engineer", description=text, **kwargs))


def test_framework_versions_are_not_experience_or_empty_boolean_operands(candidate):
    r = req("Requirements:\nExperience with Angular 10+/12+/15+, TypeScript and REST APIs.")
    assert not r.experience and not r.ambiguities
    assert evaluate_obligations(r, candidate, {"Angular", "TypeScript", "REST APIs"})[:2] == ([], [])


def test_preferably_suffix_preserves_mandatory_prefix():
    r = req("Requirements:\nStrong Python backend experience, preferably FastAPI and Django.\nReact is required.")
    assert any(o.strength == "required" and "Python" in o.skills for o in r.obligations)
    assert all(o.strength == "preferred" for o in r.obligations if "Django" in o.skills)
    assert any(o.strength == "required" and "React" in o.skills for o in r.obligations)


def test_new_heading_keeps_java_mandatory(candidate):
    r = req("Technical and Professional Requirements:\nJava Full Stack | React JS\nTechnical skillsets: Java | Spring Boot | REST APIs\nAdditional / Good to Have: Docker, Kafka")
    b, f, _ = evaluate_obligations(r, candidate, {"React", "REST APIs"})
    assert any("Java" in v for v in b + f)
    assert all(o.strength == "preferred" for o in r.obligations if "Kafka" in o.skills)


def test_age_and_malformed_years_are_not_career_disqualifications():
    assert not req("Upper age limit: 30 years").experience
    r = req("Requirements:\n35 years of experience with application delivery.", experience_text="3-6 years")
    assert not any(e.minimum == 35 for e in r.experience)
    assert any("Malformed" in a for a in r.ambiguities)


def test_alternative_software_tenure_does_not_prove_ai_ownership(candidate):
    r = req("Requirements:\n6+ years in applied AI, machine learning or software development, including architecture and production ownership of complex AI systems.")
    assert r.experience[0].axis == "overall"
    assert not any(o.skills == {"Machine Learning"} for o in r.obligations)
    assert any("AI production ownership" in o.skills for o in r.obligations)
    assert evaluate_obligations(r, candidate, {"Python", "Generative AI"})[1]
    r = req("Requirements: 6+ years in AI, machine learning or software development and Rust is mandatory.")
    assert any("Rust" in o.skills and o.strength == 'required' for o in r.obligations)
    r = req("Requirements: Applied knowledge of evaluation-driven model selection or fine-tuning.")
    assert r.obligations[0].paths == [["Model selection"], ["Model fine-tuning"]]


def test_language_or_duration_chooses_supported_axis_without_adding_tenure(candidate):
    candidate.skills.years = {"Python": 4, ".NET": 0}
    r = req("Requirements: 8+ years of practical experience with C# and/or Python development.")
    b, _, checks = evaluate_experience(r, candidate)
    assert b and any(c["candidate_axis"] == "skill:Python" for c in checks)
    assert not any(c["candidate_axis"] == "skill:.NET" for c in checks)


def test_multiple_posts_cannot_share_developer_tenure():
    text = "Post Name(s)\nDeveloper\nExperience: 8+ years of full-stack development.\nContent Writer\nExperience: 2 years in content writing."
    own, note = scoped_description("Content Writer", text)
    assert "8+" not in own and "2 years" in own and note
    own, note = scoped_description("Graphic Designer", text)
    assert not own and "missing" in note


def test_database_optimization_is_not_web_performance():
    from app.matching.skills import extract_skills
    r = req("Requirements:\nSnowflake performance optimization.\nReact development.")
    assert not any("Web Performance" in o.skills for o in r.obligations)
    assert "Web Performance" not in extract_skills("Snowflake performance optimization")
    assert "Web Performance" in extract_skills("Web performance optimization and Core Web Vitals")


@pytest.mark.parametrize("title", ["Accountant", "Content Writer", "Graphic Designer", "Business Analyst", "PPC Lead", "Research Fellow", "Spacecraft Engineer"])
def test_noise_is_rejected_at_card_stage(candidate, title):
    assert title_prescreen(candidate, title)


@pytest.mark.parametrize("title", ["React Developer / SAP BTP Frontend Engineer", "Business Analyst / Full Stack Engineer", "Graphic Designer / React Developer"])
def test_mixed_engineering_card_is_kept_for_full_jd(candidate, title):
    assert not title_prescreen(candidate, title)


@pytest.mark.parametrize("portal", ["naukri", "linkedin", "instahyre"])
def test_query_tracks_and_typescript_coverage(portal):
    titles = [s for values in TARGET_TITLES.values() for s in values]
    specs = compile_queries(portal, titles)
    assert {s.track for s in specs} == set(TARGET_TITLES)
    assert any("typescript" in s.keywords.lower() for s in specs)
    assert any("TypeScript" in s.keywords for s, _ in plan_searches(portal, ["React Developer"], ["Remote"], budget=24))


def test_empty_external_ids_are_not_duplicate_proof():
    a = JobPosting("naukri", "", "https://example.test/job/1", "Engineer", "Example")
    b = JobPosting("naukri", "", "https://example.test/job/2", "Engineer", "Example")
    assert identity_relation(a, b) != "same"
    assert not complete_description("Experience: 3 to 5 years. Seeking an engineer...")


def test_resume_content_focus_and_mandatory_coverage(profile, monkeypatch):
    from app.resume_selection import rank_documents
    from app.profile import ResumeEntry
    entries = profile.resumes
    # Reuse isolated fixture paths, never real documents or filenames.
    profile.resumes = [ResumeEntry(id='general', path=entries[0].path, default=True), ResumeEntry(id='specialist', path=entries[1].path)]
    common = "\nTECHNICAL SKILLS\nReact TypeScript FastAPI\nBuilt React interfaces. Developed FastAPI backend REST APIs. Micro Frontends."
    texts = {str(entries[0].absolute_path): ("a", "PROFILE\nFull-stack engineer."+common), str(entries[1].absolute_path): ("b", "PROFILE\nFrontend engineer."+common)}
    monkeypatch.setattr("app.resume_selection._content", lambda path, *_: texts[path])
    job = JobInput(title="Frontend Engineer", description="Build React interfaces.")
    analysis = {"requirements": {"duties": [job.description], "skill_checks": []}, "required_skills": ["React"]}
    assert rank_documents(profile, job, analysis)[0]['id'] == 'specialist'
    analysis['requirements']['skill_checks'] = [{'strength': 'required', 'paths': [['Rust']]}]
    assert not any(r['adequate'] for r in rank_documents(profile, job, analysis))
    digest, text = texts[str(entries[0].absolute_path)]
    texts[str(entries[0].absolute_path)] = (digest, text + " Rust")
    ranked = rank_documents(profile, job, analysis)
    assert ranked[0]['id'] == 'general' and ranked[0]['adequate']


def lifecycle(monkeypatch):
    settings = routes_agent.get_settings()
    monkeypatch.setattr(routes_agent, 'get_settings', lambda: SimpleNamespace(data_path=settings.data_path, agent_spawn_enabled=True, ensure_dirs=settings.ensure_dirs))


def test_concurrent_duplicate_start_is_idempotent(clean_db, monkeypatch):
    lifecycle(monkeypatch)
    calls = []
    monkeypatch.setattr(routes_agent, 'process_exists', lambda pid: pid == 43210)
    monkeypatch.setattr(routes_agent, 'spawn_agent', lambda: calls.append(1) or 43210)
    with session_scope() as db:
        st = AgentState.get(db); st.pid = None; st.recency = {'days': 3}
    def start():
        with session_scope() as db:
            return routes_agent.start(routes_agent.StartRequest(mode='review'), db)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: start(), range(2)))
    with session_scope() as db:
        st = AgentState.get(db)
        st.heartbeat_at = utcnow() - timedelta(minutes=5)
    start()  # stale heartbeat must not spawn a second process
    with session_scope() as db:
        assert AgentState.get(db).recency == {'days': 3}
        assert db.scalar(select(func.count(ApplicationEvent.id)).where(ApplicationEvent.type == 'agent_start')) == 1
    assert calls == [1]


def test_maintenance_guard_and_spawn_failure_leave_safe_state(clean_db, monkeypatch):
    lifecycle(monkeypatch)
    monkeypatch.setattr(routes_agent, 'process_exists', lambda pid: False)
    settings = routes_agent.get_settings()
    with open(settings.data_path / 'agent.lock.guard', 'a+') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with session_scope() as db, pytest.raises(Exception) as caught:
            routes_agent.start(routes_agent.StartRequest(), db)
        assert caught.value.status_code == 409
    monkeypatch.setattr(routes_agent, 'spawn_agent', lambda: (_ for _ in ()).throw(OSError('synthetic spawn failure')))
    with session_scope() as db, pytest.raises(Exception) as caught:
        routes_agent.start(routes_agent.StartRequest(), db)
    assert caught.value.status_code == 503
    with session_scope() as db:
        st = AgentState.get(db)
        assert st.desired_state == 'STOPPED' and st.actual_state == 'ERROR' and st.pid is None


def test_stale_pid_clear_requires_process_absence(clean_db, monkeypatch):
    with session_scope() as db:
        st = AgentState.get(db); st.pid = 43210; st.actual_state = 'RUNNING'
    monkeypatch.setattr(routes_agent, 'process_exists', lambda pid: True)
    with session_scope() as db:
        routes_agent.stop(db)
        assert AgentState.get(db).pid == 43210
    monkeypatch.setattr(routes_agent, 'process_exists', lambda pid: False)
    with session_scope() as db:
        routes_agent.stop(db)
        assert AgentState.get(db).pid is None and AgentState.get(db).actual_state == 'STOPPED'


def test_idle_startup_and_dashboard_separate_eligibility_from_holds(clean_db, monkeypatch):
    def forbidden():
        pytest.fail('Idle API must never spawn a worker')
    monkeypatch.setattr(routes_agent, 'spawn_agent', forbidden)
    with session_scope() as db:
        st = AgentState.get(db); st.pid = None; st.actual_state = 'STOPPED'; st.desired_state = 'STOPPED'
        db.add_all([
            Job(portal='naukri', external_id='eligible', url='https://example.test/job/1', title='Frontend Engineer', company='Example', decision='APPLY', status='SKIPPED', status_reason='Platform restriction: no permitted workflow recorded for this origin'),
            Job(portal='naukri', external_id='rejected', url='https://example.test/job/2', title='Accountant', company='Example', decision='SKIP', status='SKIPPED'),
            Job(portal='naukri', external_id='review', url='https://example.test/job/3', title='Engineer', company='Example', decision='MANUAL_REVIEW', status='REVIEW_PENDING'),
        ])
        uncertain = Job(portal='naukri', external_id='uncertain', url='https://example.test/job/4', title='Engineer', company='Example', status='MANUAL_ACTION_REQUIRED')
        db.add(uncertain); db.flush()
        db.add(Application(job_id=uncertain.id, status='MANUAL_ACTION_REQUIRED', submit_attempted=True, confirmed=False))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get('/api/health').json()['ok']
        result = client.post('/api/agent/start', json={}).json()
        assert result['desired_state'] == 'STOPPED' and result['pid'] is None
        stats = client.get('/api/stats').json()
        assert stats['relevant_jobs'] == 1 and stats['permission_holds'] == 1
        assert stats['matching_skipped'] == 1 and stats['matching_review'] == 1
        assert stats['uncertain_submissions'] == 1
