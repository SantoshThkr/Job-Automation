"""Synthetic local diagnostic controls and evidence; no portal/browser/model/production writes."""
import io,json,time,zipfile
from datetime import UTC,datetime,timedelta
from pathlib import Path
import pytest
from app.diagnostics.service import DiagnosticManager,age_bucket
from app.api.routes_diagnostics import Listing


def record(hours=2,**extra):
    now=datetime.now(UTC)
    return {'portal':'naukri','title':'Frontend Developer','company':'Synthetic Diagnostic Co','url':'https://jobs.example.test/openings/1',
        'description':'Requirements: React, TypeScript, JavaScript, HTML, CSS.\nResponsibilities: Build frontend web applications using React.',
        'observed_at':now.isoformat(),'posted_at':(now-timedelta(hours=hours)).isoformat(),'location':'Bengaluru',**extra}

def wait(manager,n=1):
    until=time.monotonic()+5
    while time.monotonic()<until:
        if len(manager.details)>=n:return
        if manager.state['status']=='ERROR':raise AssertionError(manager.state)
        time.sleep(.01)
    raise AssertionError(manager.snapshot())

@pytest.fixture
def manager(tmp_path,profile):
    m=DiagnosticManager(tmp_path/'reports',lambda:profile,tmp_path/'guard')
    yield m
    if m.state and m.state['status']in {'RUNNING','WAITING_FOR_SOURCE','PAUSED','RESOURCE_PAUSED'}:m.control('stop')
    if m.thread:m.thread.join(5)

@pytest.mark.parametrize('hours,bucket',[(1,'0-24h'),(24,'24-72h'),(71,'24-72h'),(72,'72-168h'),(167,'72-168h'),(169,'old')])
def test_nonoverlap(hours,bucket):assert age_bucket(record(hours))[0]==bucket

def test_imprecise_boundary_not_guessed():
    r=record();r.pop('posted_at');r['posted_text']='1 week ago';assert age_bucket(r)[0]in {'old','unknown'}
    r['posted_text']='Today';assert age_bucket(r)[0]in {'unknown','0-24h'}
    r['posted_text']='';assert age_bucket(r)[0]=='unknown'

def test_historical_never_fresh_and_counters_reconcile(manager):
    manager.start();manager.ingest([record()],'historical');wait(manager)
    assert manager.state['counters']['evaluated_historical']==1
    assert manager.state['counters']['evaluated_fresh']==0
    summed={}
    for e in manager.events:
        for k,v in e['delta'].items():summed[k]=summed.get(k,0)+v
    assert all(manager.state['counters'][k]==v for k,v in summed.items())
    assert manager.state['counters']['submission_attempts']==0
    assert manager.state['counters']['permission_holds']==1
    assert manager.state['counters']['screening_ready']==0

def test_controls_single_worker_and_pause_import(manager,tmp_path,profile):
    manager.start();manager.control('pause');manager.ingest([record()])
    time.sleep(.1);assert not manager.details
    with pytest.raises(ValueError):manager.start()
    second=DiagnosticManager(tmp_path/'other',lambda:profile,tmp_path/'guard')
    with pytest.raises(ValueError):second.start()
    manager.control('resume');wait(manager)
    manager.control('stop');manager.thread.join(3)
    assert manager.state['status']=='STOPPED'and manager.guard is None

def test_fixture_and_duplicate_cannot_fill_fresh_quota(manager):
    manager.start();manager.ingest([record(),record()],'localhost_fixture');wait(manager)
    deadline=time.monotonic()+2
    while manager.pending.unfinished_tasks and time.monotonic()<deadline:time.sleep(.01)
    assert manager.state['counters']['repeated_listings']==1
    assert manager.state['counters']['evaluated_fresh']==0
    assert manager.state['counters']['evaluated_fixture']==1

def test_export_unknown_not_self_graded_and_redacts(manager):
    manager.start();r=record();r['description']+='\nContact recruiter@example.test. password=example_private_value'
    manager.ingest([r]);wait(manager)
    z=zipfile.ZipFile(io.BytesIO(manager.export()))
    assert {'SUMMARY.md','RUN_METADATA.json','SEARCH_TRACE.jsonl','JOB_DECISIONS.csv','JOB_DETAILS.jsonl','WORKFLOW_TRACE.jsonl','MATCHING_ERRORS.csv','ROOT_CAUSES.md'}<=set(z.namelist())
    assert b'UNKNOWN'in z.read('MATCHING_ERRORS.csv')
    assert b'recruiter@example.test'not in z.read('JOB_DETAILS.jsonl')
    assert b'example_private_value'not in z.read('JOB_DETAILS.jsonl')
    d=manager.detail(next(iter(manager.details)));assert 'recruiter@example.test'not in d['description']
    manager.review(d['trace_id'],'MANUAL_REVIEW','Independent evidence requires employer clarification','Synthetic reviewer')
    assert manager.detail(d['trace_id'])['independent']['decision']=='MANUAL_REVIEW'

def test_import_rejects_local_fixture_and_naive_time():
    data=record();data['posting_evidence']='Posting time on original listing'
    with pytest.raises(ValueError):Listing(**{**data,'url':'http://127.0.0.1:8765/job'})
    with pytest.raises(ValueError):Listing(**{**data,'posted_at':'2026-01-01T12:00:00'})


def test_http_controls_and_export(manager,monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.api import routes_diagnostics
    monkeypatch.setattr(routes_diagnostics,'manager',manager)
    with TestClient(app)as client:
        assert client.post('/api/diagnostics/start',json={'frontend_revision':'synthetic-ui'}).status_code==200
        assert client.post('/api/diagnostics/start').status_code==409
        assert client.post('/api/diagnostics/pause').json()['run']['status']=='PAUSED'
        assert client.post('/api/diagnostics/import',json={'listings':[],'manually_collected':True}).status_code==422
        r=record();r['posting_evidence']='Exact timestamp copied from original listing'
        assert client.post('/api/diagnostics/import',json={'listings':[r],'manually_collected':False}).status_code==422
        assert client.post('/api/diagnostics/import',json={'listings':[r],'manually_collected':True}).status_code==200
        assert not manager.details
        assert client.post('/api/diagnostics/resume').status_code==200
        wait(manager)
        data=client.get('/api/diagnostics/state').json();assert len(data['jobs'])==1
        assert client.get('/api/diagnostics/export').headers['content-type']=='application/zip'
        assert client.post('/api/diagnostics/stop').json()['run']['status']=='STOPPED'


def test_filter_probes_are_offline_and_not_coverage(manager):
    manager.start()
    probes=manager._lines('SEARCH_TRACE.jsonl')
    assert len(probes)==9
    assert {x['requested_filter_days'] for x in probes}=={1,3,7}
    assert all(not x['portal_request_executed'] for x in probes)
    assert manager.state['counters']['raw_sightings']==0


def test_independent_resume_and_analyst_notes_export(manager):
    manager.start();manager.ingest([record()],'historical');wait(manager)
    trace=next(iter(manager.details))
    d=manager.review(trace,'APPLY','Independent full-JD assessment with evidence','Synthetic reviewer','fullstack')
    assert d['independent']['expected_resume_id']=='fullstack'
    (manager.directory/'ANALYST_NOTES.md').write_text('Confirmed synthetic evidence finding')
    z=zipfile.ZipFile(io.BytesIO(manager.export()))
    assert b'Confirmed synthetic evidence finding' in z.read('ROOT_CAUSES.md')


def test_supplied_screening_evidence_does_not_claim_control_or_consent(manager):
    manager.start()
    manager.ingest([record(questions=[
        {'question':'How many years of experience do you have with React?', 'field_type':'text', 'options':[], 'required':True},
        {'question':'Do you authorize sharing your profile with unrelated employers?', 'field_type':'radio', 'options':['Yes','No'], 'required':True},
    ])],'localhost_fixture')
    wait(manager)
    d=manager.detail(next(iter(manager.details)))
    assert len(d['screening'])==2
    assert d['screening'][0]['answer']['value'] is not None
    assert d['screening'][1]['answer']['needs_review'] or d['screening'][1]['answer']['value'] is None
    assert all(not q['control_verified'] for q in d['screening'])
    assert manager.state['counters']['screening_ready']==0
    assert manager.state['counters']['evaluated_fresh']==0


def test_saved_baseline_regression_retains_labels_and_before(manager):
    manager.start();manager.ingest([record(job_id=999)],'historical');wait(manager)
    trace=next(iter(manager.details));manager.review(trace,'APPLY','Independent synthetic assessment','Synthetic reviewer','fullstack')
    baseline=manager.state['id'];manager.control('stop');manager.thread.join(3)
    manager.regression(baseline);wait(manager)
    d=manager.detail(next(iter(manager.details)))
    assert d['before']['decision']=='APPLY'
    assert 'matching' not in manager.snapshot()['jobs'][0]['before']
    assert d['independent']['reviewer']=='Synthetic reviewer'
    assert manager.state['counters']['evaluated_historical']==1
    assert manager.state['counters']['evaluated_fresh']==0
    assert 'eligible'in d['stages'] and not d['stages']['actual_submission_attempted']
