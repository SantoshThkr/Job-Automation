"""Synthetic regressions for confirmed live findings; never reads the private historical bank."""
from datetime import datetime,timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import hashlib
import pytest
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.matching.requirements import analyze_requirements,evaluate_experience,evaluate_obligations
from app.matching.posting import Window,posting_conflict
from app.engine.recency import adjust,final_check
from app.models import Decision


def req(text,title='Software Engineer'):
    return analyze_requirements(JobInput(title=title,description=text))


def test_repeated_duties_reset_preference_and_parenthetical_does_not_leak():
    r=req('Preferred candidate profile\nOptional scripting\nRole & responsibilities\nJava (Spring Boot preferred) and Node.js: strong, production-level hands-on experience')
    java=[o for o in r.obligations if 'Java' in o.skills]
    assert java and all(o.strength=='required' for o in java)
    assert any('Spring Boot' in o.skills and o.strength=='preferred' for o in r.obligations)
    assert not r.non_engineering


def test_nice_to_haves_and_beneficial_list_remain_optional():
    r=req('Must-Haves\nReact\nNice-To-Haves\nExperience with one or more of the following is beneficial but not required:\nPower BI\nSharePoint')
    assert all(o.strength=='preferred' for o in r.obligations if 'Data Analysis' in o.skills or 'SharePoint' in o.skills)


def test_unmapped_mandatory_conjunct_is_not_dropped():
    r=req('Requirements:\nSQL and a valid specialist accreditation.')
    assert any('Unmapped mandatory conjunct' in a for a in r.ambiguities)


def test_sql_does_not_satisfy_bi_production_conjunct(profile):
    r=req("Must-haves (please do not apply unless all are met)\nSQL and at least one BI tool used in production.")
    b,f,checks=evaluate_obligations(r,profile,{'SQL','BI tool'})
    assert not b and f
    assert any(c['usage_scope']=='production' and not c['satisfied'] for c in checks if 'BI tool' in {x for p in c['paths']for x in p})


def test_integration_activity_never_borrows_language_duration(profile):
    profile.skills.years['Python']=12;profile.skills.years['Node.js']=12
    r=req('Requirements:\nAt least 3 years building integrations against REST APIs in Python or Node.js.')
    assert r.experience[0].axis=='activity:REST API integrations'
    b,f,checks=evaluate_experience(r,profile)
    assert not b and f and checks[0]['state']=='unknown'


def test_backend_implementation_vs_consumption_and_exposure(profile):
    impl=req('Responsibilities:\nDevelop and integrate backend services and APIs using Java.')
    assert any(o.implementation for o in impl.obligations if 'Java'in o.skills)
    assert evaluate_obligations(impl,profile,{'React'})[1]
    consumption=req('Responsibilities:\nConsume REST APIs built using Java.\nBuild React interfaces that consume APIs implemented using Java.\nPreferred Skills:\nExposure to Java.')
    assert not evaluate_obligations(consumption,profile,{'React','REST APIs'})[1]


def test_primary_java_role_is_detected_from_jd_not_neutral_title(profile):
    r=req('Java Full Stack Developer\nMust-Have Skills:\nJava, Spring Boot\nResponsibilities:\nDevelop scalable full-stack applications using Java.','Senior Associate')
    assert 'Java'in r.primary_platforms
    assert evaluate_obligations(r,profile,{'React'})[0]


@pytest.mark.parametrize('title,text,track',[('Gen AI Engineer','What you will do\nBuild AI features for web products.\nConnect LLMs to documents and workflows.\nWhat we look for\nPython, plus React or a modern web stack.','fullstack_ai'),('Full stack Developer','Responsibilities:\nDesign and develop software applications.\nStay current with full stack development practices.','fullstack')])
def test_responsibility_tracks(title,text,track):
    assert track in req(text,title).tracks


def test_explicit_frontend_duties_avoid_supporting_vendor_rejection(profile):
    result=JobMatcher(profile,None).evaluate_rules_only(JobInput('Full Stack Developer',description='Responsibilities:\nBuild modern frontend applications using React and TypeScript.\nDevelop backend services using Python and Node.js.\nIntegrate with Power Apps and SharePoint solutions.\nPreferred / Advantage\nPower Apps, SharePoint and Power BI.'))
    assert not any('Platform-specific'in b for b in result.blockers)
    assert not any('Platform-specific'in f for f in result.flags)


def test_ambiguous_degree_is_review_not_invented_equivalence(profile):
    from app.profile import Education
    profile.professional.education=[Education(degree='BCA'),Education(degree='MCA')]
    r=req('Requirements:\nStrong engineering fundamentals and B.tech Computer Science and related fields from top undergraduate programs.')
    b,f,_=evaluate_obligations(r,profile,{'React'})
    assert not b and any('degree'in x for x in f)


def test_conflicting_original_date_is_exposed_and_holds_recency():
    job=SimpleNamespace(description='Originally posted on: 28 Sept 2026',posted_at=datetime.utcnow(),posted_date_only=False,
                        posted_source='page',posted_open_ended=False,posted_spread_s=0,valid_through=None)
    assert posting_conflict(job)
    decision,why,state=adjust(Decision.APPLY,'Eligible',job,Window(days=7))
    assert decision==Decision.MANUAL_REVIEW and state=='unknown' and 'Conflicting'in why
    # Strict out-of-window exclusion still takes precedence over a conflicting source.
    old=SimpleNamespace(**{**vars(job),'posted_at':datetime(2020,1,1)})
    assert adjust(Decision.APPLY,'Eligible',old,Window(days=7))[0]==Decision.SKIP


def test_ambiguous_graduate_audience_is_review_not_an_experience_cap(profile):
    r=JobMatcher(profile,None).evaluate_rules_only(JobInput('Associate Software Engineer',description='Requirements:\nStrong programming fundamentals in Python or JavaScript.\nWho Should Apply?\nFresh Engineering Graduates.\nWe value engineering mindset over years of experience.'))
    assert r.decision=='MANUAL_REVIEW'
    assert not r.blockers and any('career-level'in f for f in r.flags)


def test_prospective_coding_tool_use_is_not_a_hard_professional_requirement(profile):
    r=req('Responsibilities:\nUse AI coding tools including Cursor and Claude Code to build React applications.')
    assert not evaluate_obligations(r,profile,{'React','Cursor'})[0]


@pytest.mark.asyncio
async def test_instahyre_dates_are_local_not_invented_url_parameters():
    from app.portals.base import SearchQuery
    from app.portals.instahyre import InstahyreAdapter
    engine=SimpleNamespace(goto=AsyncMock(side_effect=RuntimeError('synthetic navigation stopped')))
    adapter=InstahyreAdapter(engine,'https://jobs.example.test')
    queries=[SearchQuery('React',posted_within_days=d)for d in [1,3,7]]
    assert len({adapter.search_url(q)for q in queries})==1
    with pytest.raises(RuntimeError,match='synthetic navigation'):await anext(adapter.search(queries[0]))
    assert queries[0].extra['metrics']['date_filter_scope']=='local_recency_only'
    assert queries[0].extra['metrics']['portal_date_filter_applied']is False
