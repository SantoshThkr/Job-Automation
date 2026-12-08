"""Confirmed diagnostic regressions, synthetic JDs only; no candidate/portal data."""
from datetime import timedelta
import pytest
from sqlalchemy import select
from app.matching.analyzer import JobInput
from app.matching.requirements import analyze_requirements, evaluate_experience, evaluate_obligations
from app.matching.matcher import JobMatcher
from app.matching.revisions import valid, revisions
from app.matching.posting import Window
from app.engine.reconsider import refresh_match, safe_to_reconsider, reconsider_skipped, release_recency
from app.db import session_scope
from app.models import Job, JobStatus, Application, ApplicationEvent, utcnow
from tests.test_step21_matching import candidate


def req(text, title="Software Engineer", **kw):
    return analyze_requirements(JobInput(title=title, description=text, **kw))

@pytest.mark.parametrize('header', ['Must-Have Technical Skills:', 'Required Technical SkillsBackend', 'What Should You Bring Along:'])
def test_d02_mandatory_headers(header, candidate):
    r = req(header + '\nJava and React.', 'Java Full Stack Developer')
    assert evaluate_obligations(r, candidate, {'React'})[0]

def test_d02_unheaded_skilled_prose(candidate):
    r = req('We need an engineer skilled in Java, Spring Boot, and Angular/React.', 'Java Full Stack Developer')
    assert evaluate_obligations(r, candidate, {'React'})[0]

@pytest.mark.parametrize('text,paths', [
    ('Java + Angular/React + Python', [{'Java','Angular','Python'}, {'Java','React','Python'}]),
    ('(Python and Django) or (Node.js and Express)', [{'Python','Django'}, {'Node.js','Express'}]),
    ('React or Angular and Generative AI', [{'React','Generative AI'}, {'Angular','Generative AI'}]),
    ('(Java + Angular/React) and (AWS/Azure or GCP)', [
        {'Java','Angular','AWS'}, {'Java','React','AWS'}, {'Java','Angular','Azure'},
        {'Java','React','Azure'}, {'Java','Angular','GCP'}, {'Java','React','GCP'}]),
])
def test_d03_nested_paths(text, paths):
    r=req('Requirements: ' + text)
    assert {frozenset(p) for p in r.obligations[0].paths} == {frozenset(p) for p in paths}

def test_d04_scopes_are_not_general_tenure(candidate):
    r=req('Requirements:\n3+ years senior-level delivery.\n3-5 years shipping production frontend code in React.\nA track record of architectural ownership across services or multiple teams.')
    assert any(e.axis=='seniority' for e in r.experience)
    assert evaluate_experience(r, candidate)[1]
    assert evaluate_obligations(r,candidate,{'React'})[1]
    checks=evaluate_experience(r,candidate)[2]
    assert all(c['state']=='unknown' for c in checks)

@pytest.mark.parametrize('text', [
    'Minimum 8 years of relevant technology experience, with hands-on software engineering, AI engineering, machine learning engineering, or data engineering.',
    '10+ years in software engineering with full-stack development exposure.',
    '6+ years in applied AI, machine learning or software development.',
])
def test_d05_overall_head_and_alternatives(text):
    r=req('Requirements: '+text)
    assert r.experience[0].axis=='overall'
    assert not any(o.strength=='required' and 'Machine Learning' in o.skills for o in r.obligations)

def test_d06_ai_application_track_and_research_exclusion():
    text='Key Skills:;Python, GenAI, LLM, RAG, agentic AI.\nBuilt AI agents for document applications.'
    assert 'fullstack_ai' in req(text).tracks
    assert 'fullstack_ai' not in req(text+'\nTrain foundation models for ML research.').tracks

def test_d07_preferred_suffix_does_not_leak():
    r=req('Must-have skills:\nPython\nGood-to-have skills:\nMCP and .NET')
    assert all(o.strength=='preferred' for o in r.obligations if o.skills & {'MCP','.NET'})

def test_d08_consumption_not_backend_ownership(candidate):
    r=req('Requirements: Experience integrating frontend with Python backends (FastAPI, Django) and RESTful APIs.')
    assert not any('Django' in o.skills for o in r.obligations)
    assert any('Django' in o.skills for o in req('Requirements: Experience developing Python backends with Django.').obligations)

def test_d09_company_age_not_tenure():
    r=req('With over 25+ years of expertise, Example develops mapping products.\nRequirements:\n2-5 years of frontend experience.', experience_text='2-5 years')
    assert [e.minimum for e in r.experience]==[2]
    assert not r.ambiguities
    assert req('Requirements: 35 years of professional experience.',experience_text='3-6 years').ambiguities

@pytest.mark.parametrize('title,text', [
    ('Customer Relationship Executive','Documentation officer for international BPO. No calling. Basic computer knowledge.'),
    ('Search Engine Optimization Manager','Manage SEO accounts and marketing campaigns.'),
    ('Freelance Content Creator & Fashion Model','Create media content and model clothing.'),
    ('Software Engineer','Provision AWS infrastructure using CDK and TypeScript, administer IAM and VPC.'),
])
def test_d14_unrelated_duties(title,text):
    assert req(text,title).non_engineering

def test_d14_preserves_mixed_engineering():
    assert not req('Build frontend web applications using React. Deploy services on AWS with IAM and VPC.').non_engineering


def test_d10_d11_atomic_refresh_revisions_and_history(profile):
    with session_scope() as s:
        j=Job(portal='test',external_id='cache-refresh',title='Frontend Developer',company='Synthetic Cache',
              description='Requirements:\nReact, TypeScript, JavaScript, HTML, CSS.\nResponsibilities:\nBuild frontend web applications using React.',
              location='Bangalore',status=JobStatus.SKIPPED,posted_at=utcnow()-timedelta(days=2),posted_source='page',
              match_details={'profile_rev':'same-legacy-profile'})
        s.add(j);s.flush();jid=j.id
        s.add(ApplicationEvent(job_id=jid,type='evaluated',message='Original evidence'))
        proposed,result=refresh_match(s,j,profile,Window(days=1))
        assert proposed==JobStatus.SKIPPED and j.decision=='SKIP'
        assert valid(profile,j,Window(days=1))
        assert not valid(profile,j,Window(days=3))
        refresh_match(s,j,profile,Window(days=3))
        assert j.decision==j.match_details['decision'] and j.match_score==j.match_details['score']
        assert valid(profile,j,Window(days=3))
        j.description += '\nRust is mandatory.'
        assert not valid(profile,j,Window(days=3))
        profile.matching.apply_threshold+=1
        assert not valid(profile,j,Window(days=3))
        assert s.scalar(select(ApplicationEvent).where(ApplicationEvent.job_id==jid,ApplicationEvent.message=='Original evidence'))
        s.rollback()

@pytest.mark.parametrize('state,attempted,confirmed,user', [
    (JobStatus.APPLIED,False,True,False), (JobStatus.SKIPPED,True,False,False),
    (JobStatus.SKIPPED,False,False,True), (JobStatus.APPLYING,False,False,False),
])
def test_d10_preserves_protected_records(state,attempted,confirmed,user):
    j=Job(status=state,status_reason='Skipped by you' if user else '',match_details={})
    j.application=Application(submit_attempted=attempted,confirmed=confirmed)
    assert not safe_to_reconsider(j)


async def test_bounded_batches_resume_without_repeating_queries(clean_db, profile):
    from tests.test_discovery_runs import _SamePortal, _orch
    portal = _SamePortal()
    o = _orch(portal, profile)
    o.profile.search.max_queries_per_portal = 6
    await o.discover_portal('instahyre', search_budget=3)
    assert len(portal.searched)==3 and 'instahyre' not in o._discovery_done
    first=list(portal.searched)
    await o.discover_portal('instahyre', search_budget=3)
    assert len(portal.searched)==6 and 'instahyre' in o._discovery_done
    assert len(set(portal.searched))==6 and portal.searched[:3]==first


def test_legacy_recency_release_stores_apply_payload(clean_db, profile):
    with session_scope() as s:
        j=Job(portal='synthetic',external_id='legacy-age',title='Frontend Developer',company='Sample Co',
              location='Bengaluru',description='Requirements: React, TypeScript, JavaScript, HTML, CSS.\nResponsibilities: Build frontend web applications with React.',
              posted_at=utcnow()-timedelta(days=2),posted_source='page',status=JobStatus.SKIPPED,
              status_reason='Posted outside your job-recency window',match_details={},decision=None)
        s.add(j);s.flush();jid=j.id
    release_recency(profile,Window(days=3))
    with session_scope() as s:
        j=s.get(Job,jid)
        assert j.status==JobStatus.QUEUED and j.decision=='APPLY'
        assert 'resume_comparison' in j.match_details and j.match_details['revisions']['rules']
        assert j.match_details['resume_adequacy']['readiness_status']=='NO_ADEQUATE_RESUME'
        assert j.match_score==j.match_details['score'] and valid(profile,j,Window(days=3))


def test_revision_changes_with_evidence_resume_and_rules(profile, tmp_path, monkeypatch):
    from app.profile import CandidateFact
    import app.matching.revisions as cache
    resume=tmp_path/'synthetic.pdf'
    resume.write_bytes(b'%PDF-1.4 synthetic first')
    profile.resumes[0].path=str(resume)
    job=Job(title='Frontend Developer',description='Build React applications',skills=[],posted_at=utcnow())
    before=cache.revisions(profile,job,Window(days=3))
    resume.write_bytes(b'%PDF-1.4 synthetic changed content')
    changed=cache.revisions(profile,job,Window(days=3))
    assert changed['resumes']!=before['resumes'] and changed['evidence']!=before['evidence']
    profile.candidate_facts.append(CandidateFact(key='experience.React',minimum=5,maximum=6,unit='years',scope='professional',source='synthetic regression'))
    assert cache.revisions(profile,job,Window(days=3))['evidence']!=changed['evidence']
    monkeypatch.setattr(cache,'MATCHING_RULE_REVISION','next-synthetic-rule')
    assert cache.revisions(profile,job,Window(days=3))['rules']!=before['rules']


async def test_handled_stale_decision_is_reevaluated_but_user_skip_is_preserved(clean_db, profile):
    from tests.test_discovery_runs import _SamePortal, _orch, JD
    from app.portals.types import JobPosting
    portal=_SamePortal();o=_orch(portal,profile)
    posting=JobPosting('instahyre','stale','https://instahyre.test/stale','Frontend Developer','Synthetic Stale',
                       location='Bengaluru',description=JD,details_loaded=True,posted_at=utcnow())
    await o.handle_posting(portal,posting)
    with session_scope() as s:
        j=s.scalar(select(Job).where(Job.external_id=='stale'))
        j.status=JobStatus.SKIPPED;j.decision='SKIP';j.match_details={'profile_rev':'unchanged-old-profile'}
    await o.handle_posting(portal,posting)
    with session_scope() as s:
        j=s.scalar(select(Job).where(Job.external_id=='stale'))
        assert j.status==JobStatus.QUEUED and j.decision=='APPLY' and valid(o.profile,j,o.window)
        j.status=JobStatus.SKIPPED;j.status_reason='Skipped by you';j.match_details={}
    await o.handle_posting(portal,posting)
    with session_scope() as s:
        j=s.scalar(select(Job).where(Job.external_id=='stale'))
        assert j.status==JobStatus.SKIPPED and j.status_reason=='Skipped by you'


def test_profile_readiness_is_not_submission_permission(profile, monkeypatch):
    from types import SimpleNamespace
    from app.api import routes_profile
    monkeypatch.setattr(routes_profile,'get_profile_store',lambda:SimpleNamespace(load=lambda:profile,path='synthetic-profile',last_error=''))
    monkeypatch.setattr(routes_profile,'validate_profile',lambda p:[])
    result=routes_profile.get_profile()
    assert result['profile_ready'] and not result['ready_for_submission']
    assert not result['submission_authorized'] and not result['permitted_workflow_configured']
    assert result['candidate_display']['current_income'] is None


def test_ai_company_marketing_is_not_candidate_qualifications():
    r=req('About Us:\nOur GenAI business uses Python, RAG and AI agents.\nResponsibilities:\nMaintain customer documentation.')
    assert 'fullstack_ai' not in r.tracks
    r=req('Requirements: Candidate with over 25 years of expertise in frontend development.')
    assert r.experience[0].minimum==25


@pytest.mark.parametrize('portal', ['naukri','linkedin','instahyre'])
@pytest.mark.parametrize('days', [1,3,7])
async def test_irrelevant_cards_do_not_consume_useful_query_quota(portal, days, monkeypatch):
    import importlib
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from app.portals.base import SearchQuery
    from app.portals.types import JobPosting
    module=importlib.import_module('app.portals.'+portal)
    page=Mock();page.evaluate=AsyncMock(return_value=None);page.locator.return_value.count=AsyncMock(return_value=0)
    engine=SimpleNamespace(page=page,goto=AsyncMock(),wait_for_any=AsyncMock(return_value=('cards',None)),scroll_to_load_all=AsyncMock())
    adapter=getattr(module,{'naukri':'NaukriAdapter','linkedin':'LinkedInAdapter','instahyre':'InstahyreAdapter'}[portal])(engine, 'https://'+portal+'.test')
    monkeypatch.setattr(adapter,'_check_session',AsyncMock() if portal=='naukri' else Mock())
    monkeypatch.setattr(module,'extract_cards',AsyncMock(return_value=[{'id':'1','title':'Sales Executive'}, {'id':'2','title':'Frontend Developer','date':'21 days ago'}, {'id':'3','title':'Frontend Developer','date':'2 hours ago'}]))
    monkeypatch.setattr(adapter,'_card_to_job',lambda c:JobPosting(portal,c['id'],'https://example.test/'+c['id'],c['title'],'Synthetic',posted_text=c.get('date','')))
    query=SearchQuery('React',max_pages=1,max_jobs=1,posted_within_days=days)
    found=[j async for j in adapter.search(query)]
    assert [j.external_id for j in found]==['1','2','3']
    from urllib.parse import parse_qs, urlsplit
    params = parse_qs(urlsplit(engine.goto.await_args.args[0]).query)
    if portal == 'naukri':
        assert params['jobAge'] == [str(days)]
    elif portal == 'linkedin':
        assert params['f_TPR'] == [f'r{days*86400}']
    else:
        assert query.extra['metrics']['portal_date_filter_applied'] is False
        assert query.extra['metrics']['requested_local_days'] == days
    assert query.extra['metrics']['excluded_age_cards'] == 1
    assert query.extra['metrics']['useful_cards']==1 and query.extra['metrics']['excluded_occupation_cards']==1


async def test_three_portals_share_bounded_batches_with_one_sequential_worker(clean_db, profile, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.engine.orchestrator import Orchestrator
    from app.engine.control import AgentControl
    from app.models import AgentState
    calls=[]
    class Feed:
        def __init__(self, name):self.name=self.display_name=name
        async def ensure_logged_in(self, gate):pass
        async def search(self,q):
            calls.append((self.name,q.keywords))
            if False:yield
    portals=['naukri','linkedin','instahyre']
    profile.search.portals=portals;profile.search.max_queries_per_portal=6
    from app.portals.queries import TARGET_TITLES
    profile.search.queries=[q for titles in TARGET_TITLES.values() for q in titles]
    with session_scope() as s:
        st=AgentState.get(s);st.desired_state='RUNNING';st.mode='dry_run';st.portals=portals
    monkeypatch.setattr('app.engine.orchestrator.get_profile_store',lambda:SimpleNamespace(load=lambda **kw:profile))
    engine=SimpleNamespace(alive=False,start=AsyncMock())
    o=Orchestrator(engine,AgentControl(cache_s=0),adapter_factory=lambda name,e:Feed(name));o.search_only=True
    monkeypatch.setattr(o,'_report_ai_status',AsyncMock());monkeypatch.setattr(o,'_resources',AsyncMock());monkeypatch.setattr(o,'_memory_blocked',AsyncMock(return_value=False))
    result=await o.run()
    assert result['status']=='COMPLETED'
    assert [p for p,q in calls]==['naukri']*3+['linkedin']*3+['instahyre']*3+['naukri']*3+['linkedin']*3+['instahyre']*3
    assert len(set(calls))==18


def test_dashboard_distinguishes_attempts_confirmations_and_run_sightings(clean_db):
    from app.api.routes_misc import stats
    from app.models import Run
    with session_scope() as s:
        s.add(Run(mode='dry_run',portals=['synthetic'],status='STOPPED',stats={'discovered':30,'unique_listings':12}))
        for i,confirmed in enumerate([True,False]):
            j=Job(portal='synthetic',external_id='counter'+str(i),title='Frontend Developer',status=JobStatus.MANUAL_ACTION_REQUIRED)
            s.add(j);s.flush();s.add(Application(job_id=j.id,status=JobStatus.MANUAL_ACTION_REQUIRED,submit_attempted=True,confirmed=confirmed))
        s.flush();result=stats(s)
        assert result['raw_sightings']==30 and result['unique_jobs']==12
        assert result['actual_submission_attempts']==2 and result['confirmed_submissions']==1


def test_mixed_title_cannot_override_explicit_application_engineering_duties():
    assert not req('Build frontend web applications in React. Support SEO reporting.', 'Search Engine Optimization Manager').non_engineering


def test_explicit_production_prerequisite_does_not_borrow_general_framework_tenure(candidate):
    r=req('Requirements: Sustained production experience with React 18 and Node.js.')
    b,f,c=evaluate_obligations(r,candidate,{'React','Node.js'})
    assert not b and f
    assert not evaluate_obligations(req('Responsibilities: Build production-ready React applications.'),candidate,{'React'})[1]


def test_management_and_leadership_duration_cannot_borrow_overall_tenure(candidate):
    r=req('Requirements:\n5+ years in engineering/project management in distributed teams.\n4+ years in technical leadership.')
    assert [e.axis for e in r.experience]==['management','leadership']
    assert all(c['state']=='unknown' for c in evaluate_experience(r,candidate)[2])


def test_explicit_optional_experience_keeps_neighboring_requirements():
    r = req("Required:\nReact.\nOptional:\n.NET experience.\nRequired:\nPython is required but C# experience is not required.")
    required = {skill for ob in r.obligations if ob.strength == "required" for skill in ob.skills}
    preferred = {skill for ob in r.obligations if ob.strength == "preferred" for skill in ob.skills}
    assert required == {"React", "Python"}
    assert ".NET" in preferred


def test_fullstack_duration_scope():
    for text in ("Full-stack experience: 3 years.",
                 "3 years of full-stack development (Python, Django).",
                 "3 years of full-stack development experience, familiarity with Django."):
        assert [(r.axis, r.skills) for r in req("Requirements: " + text).experience] == [("fullstack", [])]
    explicit = req("Requirements: 3 years of full-stack experience and 5 years of Django experience.")
    assert [(r.axis, r.minimum, r.skills) for r in explicit.experience] == [
        ("fullstack", 3, []), ("skill", 5, ["Django"])]
    for text in ("3 years of full-stack development using Python.", "3 years of Java full-stack development."):
        requirement = req("Requirements: " + text).experience[0]
        assert requirement.skills == (["Java"] if "Java" in text else ["Python"])


def test_contract_preference_resolves_arrangement_only(profile):
    profile.work_preferences.open_to_contract = True
    base = "Build React web applications and develop Node.js backend APIs using JavaScript and TypeScript."
    match = lambda term: JobMatcher(profile, None).evaluate_rules_only(JobInput("Full Stack Engineer", base + "\n" + term))
    for term in ("Freelance role", "Employment type: Contract"):
        assert not any("Employment terms" in f for f in match(term).flags)
    assert any("part-time" in f for f in match("Part-time freelance role").flags)
    profile.work_preferences.open_to_contract = None
    assert any("contract" in f for f in match("Contract role").flags)


@pytest.mark.parametrize("title", ["Customer Service Representative", "Business Development Executive"])
def test_nonengineering_decision_and_card_filter_agree(profile, title):
    from app.portals.queries import unrelated_occupation
    assert unrelated_occupation(title)
    result = JobMatcher(profile, None).evaluate_rules_only(JobInput(title, "Handle customer calls and renewals."))
    assert result.decision == "SKIP"
    assert not unrelated_occupation(title + " / Full Stack Engineer")
