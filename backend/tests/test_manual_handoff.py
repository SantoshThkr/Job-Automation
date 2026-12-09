"""Manual handoff tests use isolated SQLite and synthetic PDF bytes only."""
import hashlib
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from app.db import session_scope
from app.models import Application,Job,JobStatus,QuestionAnswer,utcnow
from app.api import routes_jobs
from app.engine import manual_handoff as manual
from app.engine.recorder import start_application


@pytest.fixture
def manual_setup(clean_db,profile,monkeypatch):
    resume=profile.resumes[0]
    resume.approved_sha256=hashlib.sha256(resume.absolute_path.read_bytes()).hexdigest()
    class Matcher:
        def __init__(self,*a,**k):pass
        def evaluate_rules_only(self,*a):
            result={'decision':'APPLY','resume_id':resume.id,'resume_adequacy':{'application_ready':True},'blockers':[],'flags':[],'reasons':['Synthetic verified fit']}
            return SimpleNamespace(**result,to_dict=lambda:result)
    monkeypatch.setattr(manual,'JobMatcher',Matcher);monkeypatch.setattr(routes_jobs,'JobMatcher',Matcher)
    monkeypatch.setattr(routes_jobs,'get_profile',lambda:profile)
    with session_scope()as s:
        job=Job(portal='naukri',external_id='synthetic-manual-1',url='https://jobs.example.test/opening/1',title='Frontend Engineer',company='Synthetic Handoff',description='Build React applications.',decision='APPLY',status=JobStatus.MANUAL_ACTION_REQUIRED,posted_at=utcnow(),posted_source='page',match_details={'resume_comparison':[{'coverage_pct':100}]})
        s.add(job);s.flush();jid=job.id
    from app.main import create_app
    with TestClient(create_app())as client:yield client,jid,resume


def test_manual_plan_download_and_unknown_screening(manual_setup):
    client,jid,resume=manual_setup
    r=client.get(f'/api/jobs/{jid}/handoff');assert r.status_code==200,r.text
    data=r.json();assert data['stages']['eligible'] and data['stages']['resume_ready']
    assert data['stages']['screening_evidence_unavailable']
    assert not data['stages']['manual_application_ready']
    assert data['stages']['manual_form_review_available']
    assert data['permission_blocker'] and not data['stages']['actual_submission_attempted']
    downloaded=client.get(data['resume']['download_url']);assert downloaded.status_code==200
    assert hashlib.sha256(downloaded.content).hexdigest()==resume.approved_sha256
    assert downloaded.headers['cache-control']=='no-store'
    with session_scope()as s:assert s.get(Job,jid).application is None


def test_recording_completion_is_idempotent_and_never_confirms(manual_setup):
    client,jid,_=manual_setup
    for _ in range(2):
        r=client.post(f'/api/jobs/{jid}/action',json={'action':'record_manual_completion','note':'Completed by candidate on employer form'})
        assert r.status_code==200,r.text
        assert r.json()['application']['confirmed'] is False
        assert r.json()['application']['submit_attempted'] is False
        assert r.json()['application']['workflow_state']=='USER_REPORTED_COMPLETION'
    with session_scope()as s:
        job=s.get(Job,jid);assert len([e for e in job.events if e.type=='user_marked_applied'])==1
        with pytest.raises(ValueError):start_application(s,job,'auto',resume_id=None,resume_path=None)
    for action in ['approve','retry','reset']:
        assert client.post(f'/api/jobs/{jid}/action',json={'action':action}).status_code==409


def test_uncertain_submission_and_duplicate_are_preserved(manual_setup):
    client,jid,_=manual_setup
    with session_scope()as s:
        s.add(Application(job_id=jid,submit_attempted=True,confirmed=False,verification_state='uncertain'))
    assert client.post(f'/api/jobs/{jid}/action',json={'action':'mark_applied'}).status_code==409
    with session_scope()as s:
        original=s.get(Job,jid);assert original.application.submit_attempted and not original.application.confirmed
        other=Job(portal='linkedin',external_id='synthetic-manual-2',url=original.url,title=original.title,company=original.company,status='NEW')
        s.add(other);s.flush();oid=other.id
    assert client.post(f'/api/jobs/{oid}/action',json={'action':'record_manual_completion'}).status_code==409


def test_changed_pdf_is_not_downloadable(manual_setup,monkeypatch):
    client,jid,resume=manual_setup
    resume.approved_sha256='0'*64
    assert client.get(f'/api/jobs/{jid}/handoff/resume').status_code==409
    data=client.get(f'/api/jobs/{jid}/handoff').json()
    assert not data['stages']['resume_ready']


def test_actual_questions_are_split_and_consent_not_inferred(manual_setup):
    client,jid,_=manual_setup
    with session_scope()as s:
        a=Application(job_id=jid);s.add(a);s.flush()
        s.add_all([QuestionAnswer(application_id=a.id,question='How many years of experience do you have with React?',field_type='text',required=True),
                   QuestionAnswer(application_id=a.id,question='Do you authorize us to share your information with unrelated employers?',field_type='radio',options=['Yes','No'],required=True)])
    data=client.get(f'/api/jobs/{jid}/handoff').json()
    assert len(data['answers'])==1 and len(data['unresolved_questions'])==1
    assert data['unresolved_questions'][0]['value'] is None
    assert not data['stages']['manual_application_ready']


def test_published_optional_blank_is_not_an_answer(manual_setup):
    client, jid, _ = manual_setup
    with session_scope() as db:
        job = db.get(Job, jid)
        job.match_details = {**job.match_details, 'discovery_identity': {'public_questions': [
            {'question': 'If yes, please describe:', 'required': False, 'field_type': 'text', 'options': []},
        ]}}
    plan = client.get(f'/api/jobs/{jid}/handoff').json()
    assert plan['answers'] == []
    assert len(plan['unresolved_questions']) == 1 and not plan['unresolved_questions'][0]['required']
