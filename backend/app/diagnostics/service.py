"""Sequential, observable manual-source diagnostics. Never opens a portal or submits an application."""
from __future__ import annotations
import asyncio
import csv
import fcntl
import hashlib
import io
import json
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
import zipfile
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from app.answers.answerer import Answerer
from app.answers.question_bank import QuestionContext
from app.browser.resources import system_memory, memory_state
from app.candidate import CandidateEvidence
from app.config import PROJECT_ROOT, get_settings
from app.engine.workflow import authorization_reason
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.matching.posting import Posted, parse_label, posting_bounds
from app.matching.revisions import MATCHING_RULE_REVISION, revisions
from app.matching.rules import title_prescreen
from app.portals.discovery import identity_relation, complete_description
from app.portals.types import JobPosting
from app.profile import get_profile_store
from app.security import RedactingFilter

LOADED_AT = datetime.now(UTC).isoformat()
LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

PORTALS = ('naukri', 'linkedin', 'instahyre')
BUCKETS = ('0-24h', '24-72h', '72-168h')
COUNTERS = ('raw_sightings','unique_listings','repeated_listings','fresh_jobs','old_jobs','date_uncertain',
 'jd_success','jd_failure','relevant_jobs','eligibility_passed','title_skips','matching_skips','manual_reviews',
 'resume_ready','screening_ready','permission_holds','preparation_attempts','preparation_completed',
 'submission_attempts','confirmed_applications','errors','timeouts','evaluated_fresh','evaluated_historical','evaluated_fixture')
REPORTS = ('SUMMARY.md','RUN_METADATA.json','SEARCH_TRACE.jsonl','JOB_DECISIONS.csv','JOB_DETAILS.jsonl',
           'WORKFLOW_TRACE.jsonl','MATCHING_ERRORS.csv','ROOT_CAUSES.md')
ACTIVE = {'RUNNING','WAITING_FOR_SOURCE','PAUSED','RESOURCE_PAUSED'}

def stamp(): return datetime.now(UTC).isoformat()
def utc(value):
    d = datetime.fromisoformat(value.replace('Z','+00:00')) if isinstance(value,str) else value
    if d.tzinfo is None: raise ValueError('Timestamp needs a timezone; discovery time is not posting evidence')
    return d.astimezone(UTC).replace(tzinfo=None)

def age_bucket(record, now=None):
    now = now or datetime.now(UTC).replace(tzinfo=None)
    observed = utc(record['observed_at'])
    if observed > now + timedelta(minutes=5) or now-observed > timedelta(hours=24):
        return 'unknown', {'reason':'Source observation is future-dated or more than 24 hours old'}
    if record.get('posted_at'):
        posted = Posted(utc(record['posted_at']), date_only=record.get('posted_date_only',False), source='manual_posting_evidence')
    else: posted = parse_label(record.get('posted_text',''),seen=observed)
    if posted is None: return 'unknown', {'reason':'No interpretable posting evidence'}
    first,last = posting_bounds(posted)
    low,high = (now-last).total_seconds()/3600,(now-first).total_seconds()/3600
    evidence = {'earliest_posted_utc':first.isoformat()+'Z','latest_posted_utc':last.isoformat()+'Z',
                'minimum_age_hours':low,'maximum_age_hours':high,'open_ended':posted.open_ended,
                'observed_at':record['observed_at'],'evaluated_at':now.isoformat()+'Z'}
    if high < 0 or low < -0.01: return 'unknown', {**evidence,'reason':'Posting evidence may be in the future'}
    if low >= 168: return 'old', evidence
    if posted.open_ended: return 'unknown', {**evidence,'reason':'Open-ended age cannot establish a non-overlapping bucket'}
    for label,a,b in zip(BUCKETS,(0,24,72),(24,72,168)):
        if low >= a and high < b: return label,evidence
    return 'unknown',{**evidence,'reason':'Posting interval crosses a bucket boundary'}

class DiagnosticManager:
    def __init__(self, root=None, profile_loader=None, guard_path=None):
        self.root=Path(root) if root else PROJECT_ROOT/'reports/live-diagnostic'
        self.profile_loader=profile_loader or (lambda:get_profile_store().load())
        self.guard_path=Path(guard_path) if guard_path else get_settings().data_path/'agent.lock.guard'
        self.lock=threading.RLock();self.wake=threading.Event();self.thread=None;self.guard=None
        self.state=None;self.events=[];self.details={};self.descriptions={};self.pending=queue.Queue();self.seen=[]
        self.profile=None;self.redactor=RedactingFilter();self.personal=[]
        latest=self.root/'LATEST.json'
        if latest.is_file():
            rid=json.loads(latest.read_text()).get('id','')
            if re.fullmatch(r'diag-[A-Za-z0-9_-]{1,80}',rid):
                p=self.root/rid/'STATE.json'
                if p.is_file():
                    self.state=json.loads(p.read_text())
                    for e in self._lines('EVENTS.jsonl'):self.events.append(e)
                    for content in self._lines('JD_CONTENT.jsonl'):self.descriptions[content['sha256']]=content['description']
                    for d in self._lines('JOB_DETAILS.jsonl'):
                        self.details[d['trace_id']]=d
                        if 'description' in d:self.descriptions[d['description_ref']]=d['description']
                    if self.state['status'] in ACTIVE:
                        self.state['status']='INTERRUPTED';self.state['blocker']='API restarted; explicit restart required. No job is resubmitted.'
    @property
    def directory(self): return self.root/self.state['id']
    def _lines(self,name):
        p=self.directory/name
        return [json.loads(l)for l in p.read_text().splitlines() if l]if p.exists()else []
    def clean(self,value):
        if isinstance(value,dict):return {k:('[redacted]'if re.search(r'password|cookie|authorization_token|api_token|credential',k,re.I)else self.clean(v))for k,v in value.items()}
        if isinstance(value,list):return [self.clean(v)for v in value]
        if not isinstance(value,str):return value
        text=self.redactor.scrub(value)
        for p in self.personal:
            if len(p)>5:text=text.replace(p,'[candidate contact redacted]')
        text=re.sub(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}','[email redacted]',text)
        return text
    def _write(self,name,value):
        p=self.directory/name;tmp=p.with_suffix(p.suffix+'.tmp')
        tmp.write_text(json.dumps(self.clean(value),ensure_ascii=False,indent=2,default=str)+'\n');tmp.chmod(0o600);tmp.replace(p)
    def _append(self,name,value):
        with (self.directory/name).open('a')as f:f.write(json.dumps(self.clean(value),ensure_ascii=False,default=str)+'\n')
        (self.directory/name).chmod(0o600)
    def _save(self):self._write('STATE.json',self.state)
    def event(self,stage,*,trace_id=None,delta=None,source='system',duration_ms=None,**data):
        with self.lock:
            if len(self.events)>=20000:raise RuntimeError('Bounded diagnostic event limit reached')
            e=self.clean({'seq':len(self.events)+1,'timestamp':stamp(),'run_id':self.state['id'],'trace_id':trace_id,
                'stage':stage,'source':source,'duration_ms':duration_ms,'delta':delta or {},**data})
            self._append('EVENTS.jsonl',e);self.events.append(e)
            for k,v in e['delta'].items():
                self.state['counters'][k]=self.state['counters'].get(k,0)+v
                scoped=self.state.setdefault('counters_by_source',{}).setdefault(source,{})
                scoped[k]=scoped.get(k,0)+v
            self.state['current']={**self.state.get('current',{}),'stage':stage,'trace_id':trace_id,**{k:data[k]for k in ['portal','query','location','date_filter','page','title','company']if k in data}}
            self.state['last_event_at']=e['timestamp'];self._save()
            return e
    def runtime(self):
        p=self.profile_loader();s=get_settings();m=system_memory()
        build=PROJECT_ROOT/'frontend/.next/BUILD_ID'
        from app.diagnostics.evidence import connection
        with connection() as conn:
            row=conn.execute('SELECT desired_state,actual_state,pid,run_id,recency FROM agent_state LIMIT 1').fetchone()
            worker=dict(row) if row else None
        return {'git_commit':os.popen('git rev-parse HEAD').read().strip(), 'backend_pid':os.getpid(),
            'backend_loaded_at':LOADED_AT,'backend_loaded_source_sha256':LOADED_SOURCE_SHA256,'backend_source_revision':MATCHING_RULE_REVISION,'matching_rule_revision':MATCHING_RULE_REVISION,
            'production_worker':worker,'worker_spawning_enabled':s.agent_spawn_enabled,'ai_enabled':s.ai_enabled,
            'candidate_revision':CandidateEvidence(p).revision(),'settings':{'search':p.search.model_dump(),'matching':p.matching.model_dump(),
            'job_preferences':p.job_preferences.model_dump(),'work_preferences':p.work_preferences.model_dump()},
            'permissions':{'permitted_origins':p.workflow.permitted_origins,'submission_authorized':p.workflow.submission_authorized},
            'resumes':[{'id':r.id,'category_tags':r.tags,'approved_sha256':r.approved_sha256,
                'actual_sha256':hashlib.sha256(r.absolute_path.read_bytes()).hexdigest()if r.absolute_path.is_file()else None}for r in p.resumes],
            'run131':__import__('app.diagnostics.evidence',fromlist=['run131']).run131(),
            'frontend':{'package_version':json.loads((PROJECT_ROOT/'frontend/package.json').read_text())['version'],'next_version':json.loads((PROJECT_ROOT/'frontend/node_modules/next/package.json').read_text())['version']if (PROJECT_ROOT/'frontend/node_modules/next/package.json').exists()else None,'build_id':build.read_text().strip()if build.exists()else None,
                        'note':'The connected browser reports its own frontend bundle revision separately.'},
            'resources':asdict(m),'guard':memory_state(m),'resource_guards_enabled':s.memory_guard,
            'diagnostic_policy':{'source_mode':'manual_fresh_import','browser_concurrency':0,'worker_concurrency':1,
                'ai_calls':0,'portal_navigation':False,'submission_enabled':False}}
    def start(self,frontend_revision='unreported'):
        with self.lock:
            if self.state and self.state['status'] in ACTIVE:raise ValueError('A diagnostic is already active')
            if self.thread and self.thread.is_alive():raise ValueError('Previous diagnostic worker is stopping')
            self.guard_path.parent.mkdir(parents=True,exist_ok=True)
            guard=self.guard_path.open('a+')
            try:fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:guard.close();raise ValueError('Production worker or maintenance lock is held')from None
            self.guard=guard
            try:
                self.profile=self.profile_loader();self.initial_candidate_revision=CandidateEvidence(self.profile).revision();person=self.profile.personal.model_dump()
                self.personal=[str(person.get(k)or'')for k in ['email','phone','linkedin_url','github_url','portfolio_url','address','date_of_birth']]
                self.personal.append(' '.join([person.get('first_name',''),person.get('last_name','')]).strip())
                rid='diag-'+datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
                self.root.mkdir(parents=True,exist_ok=True);self.root.chmod(0o700)
                (self.root/rid).mkdir(mode=0o700)
                self.state={'id':rid,'status':'RUNNING','started_at':stamp(),'ended_at':None,'target':135,
                    'source_mode':'manual_fresh_import','counters_by_source':{},'counters':{k:0 for k in COUNTERS},
                    'coverage':{p:{b:0 for b in BUCKETS}for p in PORTALS},'target_per_cell':15,'source_counts_note':'Live counters can be filtered by source; historical/fixture data never increments fresh coverage',
                    'blocker':'Awaiting manually supplied fresh listings/JDs. No live portal access is configured.',
                    'current':{},'last_event_at':None,'pending':0,'resources':None,'peak_resources':{},'reviews':{}}
                self.events=[];self.details={};self.descriptions={};self.seen=[];self.pending=queue.Queue()
                (self.root/'LATEST.json').write_text(json.dumps({'id':rid}));(self.root/'LATEST.json').chmod(0o600)
                for name in ['EVENTS.jsonl','JOB_DETAILS.jsonl','SEARCH_TRACE.jsonl','WORKFLOW_TRACE.jsonl','INPUTS.jsonl','JD_CONTENT.jsonl']:(self.directory/name).touch(mode=0o600)
                self._write('RUN_METADATA.json',self.runtime()|{'frontend_client_revision':frontend_revision})
                self.event('diagnostic_started',reason='Manual source; no portal or submission authorization is granted by Start')
                self.filter_probes()
                self.state['current']={}
                self.export_reports()
                self.thread=threading.Thread(target=self._loop,name='live-diagnostic',daemon=True);self.thread.start()
                return self.snapshot()
            except Exception:
                guard.close();self.guard=None;raise
    def regression(self,baseline_id):
        if not re.fullmatch(r'diag-[A-Za-z0-9_-]{1,80}',baseline_id):raise ValueError('Invalid baseline run ID')
        folder=self.root/baseline_id
        baseline=json.loads((folder/'STATE.json').read_text())
        prior=[json.loads(line) for line in (folder/'JOB_DETAILS.jsonl').read_text().splitlines() if line]
        if not prior or len(prior)>30:raise ValueError('Regression requires 1–30 retained cases')
        inputs={r['job_id']:r for r in map(json.loads,(folder/'INPUTS.jsonl').read_text().splitlines())}
        descriptions={r['sha256']:r['description'] for r in map(json.loads,(folder/'JD_CONTENT.jsonl').read_text().splitlines())}
        records=[]
        for d in prior:
            r={k:v for k,v in inputs[d['job_id']].items() if k not in {'input_id','source','received_at','description_ref'}}
            r['description']=descriptions[d['description_ref']]
            r['before']={k:d.get(k) for k in ['decision','score','resume_id','outcome']}|{k:d['matching'].get(k) for k in ['flags','blockers','reasons']}
            r['independent_label']=baseline.get('reviews',{}).get(d['trace_id'],d['independent'])
            records.append(r)
        self.start('manual-live-diagnostic-v1')
        with self.lock:
            self.state['regression_baseline']=baseline_id
            self.event('regression_started',source='historical',baseline=baseline_id,cases=len(records),reason='Saved independent labels; no fresh coverage or production writes')
        return self.ingest(records,'historical')

    def filter_probes(self):
        from urllib.parse import parse_qs
        from app.portals.base import SearchQuery
        from app.portals.naukri import NaukriAdapter
        from app.portals.linkedin import LinkedInAdapter
        from app.portals.instahyre import InstahyreAdapter
        for portal,cls,base in [('naukri',NaukriAdapter,'https://www.naukri.com'),('linkedin',LinkedInAdapter,'https://www.linkedin.com'),('instahyre',InstahyreAdapter,'https://www.instahyre.com')]:
            adapter=cls(None,base)
            for days in [1,3,7]:
                q=SearchQuery('React Developer',location='Noida',posted_within_days=days,max_pages=1)
                url=adapter.search_url(q)if portal=='instahyre'else adapter.search_url(q,1)
                row={'run_id':self.state['id'],'timestamp':stamp(),'source':'offline_filter_serialization_probe',
                    'portal':portal,'generated_query':q.keywords,'requested_filter_days':days,'serialized_search_url':url,
                    'serialized_filters':parse_qs(urlsplit(url).query),'portal_request_executed':False,
                    'date_filter_scope':'local_recency_only; no supported portal-side date parameter' if portal=='instahyre' else 'portal_parameter_serialized; server response unverified',
                    'observed_response_filter':'UNKNOWN; no live portal request permitted','results_received':None,'duration_ms':None}
                self._append('SEARCH_TRACE.jsonl',row)
                self.event('filter_serialization_checked',source='offline_filter_probe',portal=portal,date_filter=days,
                    reason='Serialized by actual adapter; portal response/filter acknowledgement is not observed')
    def dashboard_activity(self):
        """Small polling response; full private event payloads stay in the monitor."""
        with self.lock:
            if not self.state:
                return None
            job = next(reversed(self.details.values()), None)
            latest = None
            if job:
                match = job['matching']
                reasons = job.get('title_prescreen') or match.get('blockers') or match.get('flags') or match.get('reasons') or []
                latest = {k:job.get(k) for k in ('title','portal','source','decision','score','resume_id','screening_status','outcome')}
                latest['reason'] = '; '.join(reasons)
            return {key:self.state.get(key) for key in ('status','current','pending','blocker','last_event_at')} | {
                'fresh': self.state['counters']['evaluated_fresh'], 'historical': self.state['counters']['evaluated_historical'],
                'ai_calls': self.state['peak_resources'].get('ai_calls', 0), 'latest': latest}

    def snapshot(self,after=0):
        with self.lock:
            if not self.state:return {'run':None,'events':[],'jobs':[]}
            return {'run':json.loads(json.dumps(self.state)), 'events':([e for e in self.events if e['seq']>after][:300]if after else self.events[-200:]),
                'jobs':[{k:d.get(k)for k in ['trace_id','job_id','source','portal','bucket','title','company','decision','score','resume_id','outcome','duration_ms','independent','stages']}|{'before':{k:d['before'].get(k) for k in ['decision','score','resume_id']} if d.get('before') else None}
                        for d in self.details.values()]}
    def control(self,action):
        with self.lock:
            if not self.state or self.state['status'] not in ACTIVE:raise ValueError('No active diagnostic')
            if action=='pause':self.state['status']='PAUSED'
            elif action=='resume':self.state['status']='RUNNING'
            elif action=='stop':self.state['status']='STOPPED';self.state['ended_at']=stamp()
            else:raise ValueError('Unknown diagnostic action')
            self.event('control_'+action);self.wake.set();return self.snapshot()
    def ingest(self,records,source='manual_fresh'):
        with self.lock:
            if not self.state or self.state['status'] not in ACTIVE:raise ValueError('Start a diagnostic before importing')
            if len(self.details)+self.pending.qsize()+len(records)>200:raise ValueError('Bounded diagnostic record limit is 200; fresh target remains 135')
            for supplied in records:
                r=dict(supplied);r['input_id']=uuid.uuid4().hex[:16]
                description=r.get('description','');digest=hashlib.sha256(description.encode()).hexdigest()
                if digest not in self.descriptions:
                    self.descriptions[digest]=self.clean(description)
                    self._append('JD_CONTENT.jsonl',{'sha256':digest,'description':description})
                self._append('INPUTS.jsonl',{k:v for k,v in r.items()if k!='description'}|{'description_ref':digest,'source':source,'received_at':stamp()})
                self.pending.put((r,source))
            self.state['pending']=self.pending.qsize();self.event('source_received',count=len(records),source=source)
            if self.state['status']=='WAITING_FOR_SOURCE':self.state['status']='RUNNING';self._save()
            self.wake.set();return {'accepted':len(records),'run_id':self.state['id']}
    def _checkpoint(self):
        while True:
            with self.lock:
                status=self.state['status']
                if status not in ACTIVE:return False
                if status not in {'PAUSED','RESOURCE_PAUSED'}:return True
            self.wake.wait(.3);self.wake.clear()
    def _resource(self):
        m=system_memory();level,reason=memory_state(m)
        import resource,sys
        rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/(1048576 if sys.platform=='darwin'else 1024)
        with self.lock:
            self.state['resources']={**asdict(m),'guard':level,'reason':reason}
            peak=self.state['peak_resources'];peak['diagnostic_process_peak_rss_mib']=rss;peak['browser_concurrency']=0;peak['ai_calls']=0;peak['swap_used_mb']=max(peak.get('swap_used_mb',0),m.swap_used_mb)
            peak['pressure_level']=max(peak.get('pressure_level',0),m.pressure_level)
            peak['minimum_disk_free_gib']=min(peak.get('minimum_disk_free_gib',m.disk_free_gb),m.disk_free_gb)
            if get_settings().memory_guard and level=='critical':self.state['status']='RESOURCE_PAUSED';self.state['blocker']=reason
            self.event('resource_sample',resource=self.state['resources'])
        return level!='critical' or not get_settings().memory_guard
    def _loop(self):
        try:
            self._resource();processed=0
            while self._checkpoint():
                try:record,source=self.pending.get(timeout=.3)
                except queue.Empty:
                    with self.lock:
                        if self.state['status']=='RUNNING':self.state['status']='WAITING_FOR_SOURCE';self.event('waiting_for_source',reason=self.state['blocker'])
                    self.wake.wait(.5);self.wake.clear();continue
                if processed%5==0 and not self._resource():
                    self.pending.put((record,source));self.pending.task_done();continue
                if CandidateEvidence(self.profile_loader()).revision()!=self.initial_candidate_revision:
                    self.pending.put((record,source));self.pending.task_done()
                    with self.lock:self.state['status']='PAUSED';self.state['blocker']='Candidate evidence changed; stop and restart for a consistent diagnostic';self.event('evidence_changed')
                    continue
                started=time.perf_counter()
                try:self._process(record,source)
                except Exception as exc:self.event('job_error',source=source,trace_id=record.get('input_id'),delta={'errors':1},reason=type(exc).__name__+': '+str(exc)[:200],duration_ms=(time.perf_counter()-started)*1000)
                finally:self.pending.task_done();processed+=1
                with self.lock:
                    self.state['pending']=self.pending.qsize();self._save();self.export_reports()
                    if sum(sum(c.values())for c in self.state['coverage'].values())>=135:
                        self.state['status']='COMPLETE';self.state['ended_at']=stamp();self.event('target_completed');break
        except Exception as exc:
            with self.lock:self.state['status']='ERROR';self.state['blocker']=type(exc).__name__+': '+str(exc)[:180];self.event('worker_error')
        finally:
            with self.lock:
                self.export_reports()
                if self.guard:self.guard.close();self.guard=None
    def _process(self,r,source):
        t=time.perf_counter();trace=r.get('input_id')or uuid.uuid4().hex[:16];portal=r['portal'];job_id=r.get('job_id')or trace
        base={'trace_id':trace,'source':source,'portal':portal,'job_id':job_id,'title':r['title'],'company':r.get('company','')}
        def emit(stage,**data):return self.event(stage,**base,**data)
        if not self._checkpoint():return
        emit('listing_discovered',delta={'raw_sightings':1},query=r.get('search_query'),location=r.get('location'),date_filter=r.get('requested_filter_days'),page=r.get('page'))
        posting=JobPosting(portal,str(job_id),r.get('url',''),r['title'],r.get('company',''),description=r.get('description',''),extra={'requisition_id':r.get('requisition_id')})
        duplicate=next((x for x,seen_source in self.seen if seen_source==source and identity_relation(x,posting)=='same'),None)
        emit('duplicate_checked',duplicate=bool(duplicate),identity_rule='app.portals.discovery.identity_relation')
        if duplicate:emit('repeat_listing',delta={'repeated_listings':1});return
        self.seen.append((posting,source));emit('unique_listing',delta={'unique_listings':1})
        bucket,evidence=age_bucket(r)
        fresh=source=='manual_fresh' and bucket in BUCKETS
        emit('posting_date_evaluated',bucket=bucket,evidence=evidence,delta={('fresh_jobs'if fresh else 'old_jobs'if bucket=='old' else 'date_uncertain'):1}if source=='manual_fresh'else{})
        selected=fresh and self.state['coverage'][portal][bucket]<15
        if fresh and not selected:emit('coverage_cell_full',reason='Cell already has 15 evaluated jobs; not counted toward target')
        description=r.get('description','');complete=bool(description.strip()) and complete_description(description)
        emit('jd_extracted'if description.strip()else'jd_extraction_failed',completeness='complete_by_existing_heuristic'if complete else'incomplete_or_unverified',
             delta={'jd_success'if description.strip()else'jd_failure':1},method='manual_text_import; no live extraction claimed')
        if not description.strip():return
        inp=JobInput(title=r['title'],company=r.get('company',''),description=description,location=r.get('location',''),experience_text=r.get('experience_text',''),salary_text=r.get('salary_text',''),skills=r.get('skills',[]))
        match_started=time.perf_counter();result=JobMatcher(self.profile,None).evaluate_rules_only(inp).to_dict();result['ai']={'used':False,'reason':'Diagnostic rules-only; no model loaded'};matching_ms=(time.perf_counter()-match_started)*1000
        early=title_prescreen(self.profile,r['title']);decision='SKIP'if early else result['decision']
        analysis=result.get('analysis',{});requirements=analysis.get('requirements',{})
        for stage,key in [('role_classified','tracks'),('mandatory_requirements_extracted','obligations'),('experience_evaluated','experience')]:
            emit(stage,result=requirements.get(key,[]),function='app.matching.requirements.analyze_requirements',timing='included in measured matcher total')
        emit('candidate_evidence_compared',candidate_revision=CandidateEvidence(self.profile).revision(),matched=result['matched_skills'],missing=result['missing_skills'])
        emit('matching_calculated',decision=decision,score=result['score'],breakdown=result['breakdown'],duration_ms=matching_ms,
             reason=early or result.get('blockers')or result.get('flags')or result.get('reasons'),rule_revision=MATCHING_RULE_REVISION,cache='bypassed for diagnostic; production cache preserved',
             delta={'title_skips':1}if early else{'matching_skips':1}if decision=='SKIP'else{'manual_reviews':1}if decision=='MANUAL_REVIEW'else{'eligibility_passed':1,'relevant_jobs':1})
        continue_preparation=self._checkpoint()  # Persist completed matching even when stopped at this boundary.
        resume=None;questions=[];outcome=('MATCHING_'+decision if continue_preparation else 'STOPPED_AFTER_MATCHING');screening='NOT_REACHED';permission='NOT_REACHED';submission=authorization_reason(self.profile,r.get('url',''),submitting=True)
        if decision=='APPLY' and continue_preparation:
            emit('diagnostic_queue_inserted',reason='Isolated diagnostic queue; no production insertion')
            emit('diagnostic_queue_consumed',delta={'preparation_attempts':1},method='offline application planning only; no form opened')
            entry=next((e for e in self.profile.resumes if e.id==result.get('resume_id')),None)
            digest=hashlib.sha256(entry.absolute_path.read_bytes()).hexdigest()if entry and entry.absolute_path.is_file()else None
            ready=bool(entry and entry.approved_sha256 and digest==entry.approved_sha256 and result.get('resume_adequacy',{}).get('application_ready'))
            resume={'id':entry.id if entry else None,'approved_sha256':entry.approved_sha256 if entry else None,'actual_sha256':digest,'verified':ready,
                'upload_verified':False,'ranking':result.get('resume_comparison',[]),'adequacy':result.get('resume_adequacy',{})}
            emit('resume_selected_and_verified',resume=resume,delta={'resume_ready':1}if ready else{})
            from app.diagnostics.evidence import readonly_memory
            answerer=Answerer(self.profile,None,memory_lookup=readonly_memory(),allow_ai=False)
            supplied=r.get('questions',[])
            emit('screening_evidence_received',count=len(supplied),method='manually supplied actual questions/options'if supplied else'No actual form questions supplied; not evidence of zero screening requirements')
            for q in supplied:
                ctx=QuestionContext(question=q['question'],field_type=q.get('field_type','text'),options=q.get('options',[]),required=q.get('required',True),job=inp,portal=portal)
                answer=asyncio.run(answerer.answer(ctx));item={'question':asdict(ctx)|{'job':None},'answer':asdict(answer),'control_verified':False,
                    'validation':'compatible_answer_prepared'if answer.value is not None and not answer.needs_review else'manual_hold','source':'manual_question_evidence','memory_lookup':'existing scope/validation lookup through read-only SQLite; usage/quarantine writes rolled back'}
                questions.append(item);emit('answer_prepared_and_validated',result=item)
            screening='ANSWERS_PREPARED_CONTROL_UNVERIFIED'if supplied and all(not q['answer']['needs_review']and q['answer']['value']is not None for q in questions if q['question']['required'])else'UNKNOWN_OR_HELD'
            permission=authorization_reason(self.profile,r.get('url',''))
            emit('workflow_permission_checked',permission_hold=permission,submission_authorization=submission,
                 delta={'permission_holds':1}if permission or submission else{})
            outcome=permission or submission or ('Resume readiness hold'if not ready else 'Manual form verification required: diagnostic has no live form or submission capability')
            emit('application_preparation_held',reason=outcome,screening_status=screening,live_form_opened=False,live_preparation_complete=False)
            self._append('WORKFLOW_TRACE.jsonl',{'run_id':self.state['id'],**base,'timestamp':stamp(),'resume_verified':ready,'screening':screening,'permission':permission,'authorization':submission,'outcome':outcome,'submission_attempted':False})
        if selected:
            with self.lock:self.state['coverage'][portal][bucket]+=1
        delta={'evaluated_fresh':1}if selected else{'evaluated_historical':1}if source=='historical'else{'evaluated_fixture':1}if source=='localhost_fixture'else{}
        emit('final_status',decision=decision,outcome=outcome,delta=delta,duration_ms=(time.perf_counter()-t)*1000)
        digest=hashlib.sha256(description.encode()).hexdigest();detail={**base,'bucket':bucket,'counted_fresh':selected,'title':r['title'],'company':r.get('company',''),
          'url':r.get('url',''),'location':r.get('location',''),'search_query':r.get('search_query',''),'posting_evidence':evidence,'original_posting_text':r.get('posted_text',''),
          'before':r.get('before'),'description_ref':digest,'extraction_complete':complete,'decision':decision,'score':result['score'],'title_prescreen':early,
          'matching':result,'cache_before':r.get('cache_before'),'resume':resume,'resume_id':result.get('resume_id'),'screening':questions,
          'screening_status':screening,'permission':permission,'submission_authorization':submission,'outcome':outcome,'duration_ms':round((time.perf_counter()-t)*1000,3),
          'independent':{'decision':'UNKNOWN','reviewer':None,'reason':'Awaiting independent full-JD/evidence review; engine is not its own grader'},
          'provenance':r.get('provenance',{}),'started_at':datetime.fromtimestamp(time.time()-(time.perf_counter()-t),UTC).isoformat(),'finished_at':stamp()}
        if digest not in self.descriptions:
            self.descriptions[digest]=self.clean(description);self._append('JD_CONTENT.jsonl',{'sha256':digest,'description':description})
        detail=self.clean(detail)
        from types import SimpleNamespace
        from app.matching.posting import Window,posted_of,posting_conflict,verdict
        posted=utc(r['posted_at']) if r.get('posted_at') else None
        date_job=SimpleNamespace(description=description,posted_at=posted,posted_date_only=r.get('posted_date_only',False),posted_text=r.get('posted_text',''),posted_source='retained',posted_open_ended=False,posted_spread_s=0,discovered_at=utc(r['observed_at']))
        conflict=posting_conflict(date_job)
        date_state,date_reason=verdict(posted_of(date_job),Window(days=7))
        if conflict:date_state,date_reason='unknown',conflict['reason']
        detail['recency']={'state':date_state,'reason':date_reason,'conflict':conflict,'scope':'local_recency_only' if portal=='instahyre' else 'local_safety_check; portal filter acknowledgement unverified'}
        detail['stages']={'eligible':decision=='APPLY','resume_ready':bool(resume and resume['verified']),
            'preparation_plan_ready':bool(resume and resume['verified']),
            'screening_evidence_unavailable':decision=='APPLY' and not questions,
            'manual_application_ready':bool(resume and resume['verified'] and questions and screening=='ANSWERS_PREPARED_CONTROL_UNVERIFIED' and date_state=='in'),
            'permission_held':bool(permission not in {'NOT_REACHED',''} or submission) if decision=='APPLY' else False,
            'actual_submission_attempted':False,'confirmed_application':False}
        detail=self.clean(detail)
        with self.lock:
            if r.get('independent_label'):self.state['reviews'][trace]=self.clean(r['independent_label'])
            self._append('JOB_DETAILS.jsonl',detail);self.details[trace]=detail
            self.event('readiness_statuses_recorded',**base,statuses=detail['stages'],recency=detail['recency'])
        if r.get('search_url'):
            self._append('SEARCH_TRACE.jsonl',{'run_id':self.state['id'],**base,'search_url':r['search_url'],'requested_filter_days':r.get('requested_filter_days'),
                'observed_filter':r.get('observed_filter','UNKNOWN'),'actual_submitted_query':r.get('search_query',''),'page':r.get('page'),'source':'manual_attestation','portal_request_executed_by_diagnostic':False})
    def detail(self,trace):
        with self.lock:
            if trace not in self.details:raise ValueError('Unknown trace')
            d=dict(self.details[trace]);d['description']=self.descriptions.get(d['description_ref'],'');d['independent']=self.state['reviews'].get(trace,d['independent'])
            return d
    def review(self,trace,decision,reason,reviewer,expected_resume_id=None):
        with self.lock:
            if trace not in self.details:raise ValueError('Unknown trace')
            self.state['reviews'][trace]=self.clean({'decision':decision,'reason':reason,'reviewer':reviewer,'expected_resume_id':expected_resume_id,'reviewed_at':stamp()})
            self.event('independent_review_recorded',trace_id=trace,expected=decision,reviewer=reviewer)
            self.export_reports();return self.detail(trace)
    def _csv(self,name,rows,fields):
        f=io.StringIO();w=csv.DictWriter(f,fieldnames=fields);w.writeheader()
        for r in rows:
            w.writerow({k:("'"+str(r.get(k,''))if str(r.get(k,'')).startswith(('=','+','-','@','\t','\r'))else r.get(k,''))for k in fields})
        p=self.directory/name;p.write_text(f.getvalue());p.chmod(0o600)
    def _groups(self):
        groups={}
        for d in self.details.values():
            if not d.get('counted_fresh'):continue
            tracks=d['matching'].get('analysis',{}).get('requirements',{}).get('tracks',[])
            key=' / '.join([d['portal'],d['bucket'],tracks[0]if tracks else d['matching'].get('category','unknown')])
            g=groups.setdefault(key,{'evaluated':0,'APPLY':0,'SKIP':0,'MANUAL_REVIEW':0,'independent_reviewed':0,'incorrect_APPLY':0,'incorrect_SKIP':0,'unnecessary_REVIEW':0,'duration_ms_total':0,'resume_ready':0,'screening_control_verified':0})
            g['evaluated']+=1;g[d['decision']]+=1;g['duration_ms_total']+=d['duration_ms'];g['resume_ready']+=int(bool(d.get('resume',{}).get('verified'))if d.get('resume')else False)
            expected=self.state['reviews'].get(d['trace_id'],d['independent'])['decision']
            if expected!='UNKNOWN':
                g['independent_reviewed']+=1
                if d['decision']=='APPLY'and expected!='APPLY':g['incorrect_APPLY']+=1
                if d['decision']=='SKIP'and expected=='APPLY':g['incorrect_SKIP']+=1
                if d['decision']=='MANUAL_REVIEW'and expected=='APPLY':g['unnecessary_REVIEW']+=1
        return groups
    def _rates(self,source='manual_fresh'):
        fresh=[d for d in self.details.values() if (d.get('counted_fresh') if source=='manual_fresh' else d['source']==source)]
        reviewed=[(d,self.state['reviews'].get(d['trace_id'],d['independent']))for d in fresh]
        reviewed=[(d,r)for d,r in reviewed if r['decision']!='UNKNOWN']
        engine_apply=[(d,r)for d,r in reviewed if d['decision']=='APPLY']
        expected_apply=[(d,r)for d,r in reviewed if r['decision']=='APPLY']
        resume_labels=[(d,r)for d,r in reviewed if d['decision']=='APPLY' and r.get('expected_resume_id')]
        def rate(n,denom):return {'numerator':n,'denominator':denom,'rate':n/denom if denom else None}
        return {'eligibility':rate(sum(d['decision']=='APPLY'for d in fresh),len(fresh)),
            'false_positive':rate(sum(r['decision']!='APPLY'for d,r in engine_apply),len(engine_apply)),
            'false_negative':rate(sum(d['decision']=='SKIP'for d,r in expected_apply),len(expected_apply)),
            'unnecessary_review':rate(sum(d['decision']=='MANUAL_REVIEW'for d,r in expected_apply),len(expected_apply)),
            'matching_agreement':rate(sum(d['decision']==r['decision']for d,r in reviewed),len(reviewed)),
            'correct_resume_selection':rate(sum(d.get('resume_id')==r['expected_resume_id'] for d,r in resume_labels),len(resume_labels)),
            'screening_control_validation':{'numerator':0,'denominator':0,'rate':None,'reason':'No live form controls exercised'},
            'live_preparation_completion':{'numerator':0,'denominator':0,'rate':None,'reason':'Offline planning only'},
            'average_processing_ms':sum(d['duration_ms']for d in fresh)/len(fresh)if fresh else None}
    def export_reports(self):
        if not self.state:return
        rows=[];errors=[]
        for trace,d in self.details.items():
            rev=self.state['reviews'].get(trace,d['independent']);expected=rev['decision'];decision=d['decision']
            comparison='UNKNOWN'if expected=='UNKNOWN'else'correct'if expected==decision else'incorrect_APPLY'if decision=='APPLY'else'incorrect_SKIP'if decision=='SKIP'else'unnecessary_REVIEW'if expected=='APPLY'else'disagreement'
            row={k:d.get(k)for k in ['trace_id','job_id','source','portal','bucket','title','company','decision','score','resume_id','outcome','duration_ms']}
            before=d.get('before') or {}
            old_match=before.get('matching',before)
            row.update(before_reason='; '.join(old_match.get('blockers') or old_match.get('flags') or old_match.get('reasons') or []),
                       after_reason='; '.join(d['matching'].get('blockers') or d['matching'].get('flags') or d['matching'].get('reasons') or []))
            row.update(before_decision=d.get('before',{}).get('decision') if d.get('before') else None,before_resume_id=d.get('before',{}).get('resume_id') if d.get('before') else None,expected=expected,comparison=comparison,review_reason=rev['reason'],expected_resume_id=rev.get('expected_resume_id'),resume_agreement=(d.get('resume_id')==rev['expected_resume_id']) if rev.get('expected_resume_id') else None);rows.append(row)
            errors.append({**row,'independent_reviewer':rev.get('reviewer')})
        fields=['trace_id','job_id','source','portal','bucket','title','company','before_decision','decision','score','expected','comparison','before_reason','after_reason','before_resume_id','resume_id','expected_resume_id','resume_agreement','outcome','duration_ms']
        self._csv('JOB_DECISIONS.csv',rows,fields)
        self._csv('MATCHING_ERRORS.csv',errors,['trace_id','job_id','source','portal','bucket','decision','expected','comparison','review_reason','independent_reviewer'])
        fresh=[d for d in self.details.values()if d.get('counted_fresh')];reviewed=[r for r in rows if r['source']=='manual_fresh'and r['expected']!='UNKNOWN']
        summary={'fresh_coverage':len(fresh),'target':135,'coverage':self.state['coverage'],'counters':self.state['counters'],'counters_by_source':self.state.get('counters_by_source',{}),
            'independently_reviewed_fresh':len(reviewed),'measured_rates':self._rates(),'historical_measured_rates':self._rates('historical'), 'rates':{'false_positive':'UNKNOWN until independent expected labels exist; denominator independently reviewed engine APPLY',
            'false_negative':'UNKNOWN until independent expected labels exist; denominator independently reviewed expected APPLY',
            'screening_control_validation':'UNKNOWN: actual live controls not exercised','live_search_relevance':'UNKNOWN: no live portal search executed'},
            'peak_resources':self.state['peak_resources'],'by_portal_bucket_track':self._groups(),'state':self.state['status']}
        self._write('METRICS.json',summary)
        body='# Live diagnostic '+self.state['id']+'\n\n'+f"Status: {self.state['status']}. Fresh evaluated coverage: {len(fresh)}/135. Historical and localhost fixtures are excluded.\n\n"
        body+='Manual listings/JDs are candidate-supplied evidence, not independently fetched portal results. No live search, form navigation or submission is performed by this diagnostic mode. No AI calls.\n\n'
        body+='Coverage and counters:\n```json\n'+json.dumps(summary,indent=2)+'\n```\n\nIndependent UNKNOWN is never counted as agreement. Permission is separate from suitability. Full job evidence and reviewer labels are exportable; identical descriptions use content references in JD_CONTENT.jsonl, keyed by description_ref.\n'
        (self.directory/'SUMMARY.md').write_text(self.clean(body))
        meta=json.loads((self.directory/'RUN_METADATA.json').read_text());historical=meta.get('run131',{})
        causes='# Confirmed causes and limitations\n\n'
        if historical.get('available'):
            causes+=f"Run #131: {historical['eligible_count']} eligible jobs; {historical['permission_held']} permission-held; {historical['attempt_events']} attempt events. Reproduce with GET /api/diagnostics/run131. Trace: backend/app/engine/orchestrator.py:process_queue → backend/app/engine/workflow.py:authorization_reason → hold. No threshold change grants portal permission.\n\n"
        notes=self.directory/'ANALYST_NOTES.md'
        if notes.is_file():causes+=notes.read_text()+'\n\n'
        if self.state.get('regression_baseline'):
            causes+='Historical regression baseline: '+self.state['regression_baseline']+'. Before/after decisions and saved independent labels are in JOB_DECISIONS.csv and MATCHING_ERRORS.csv. Matching fixes in the working tree use revision '+MATCHING_RULE_REVISION+'. Production cache/history remains unchanged.\n\n'
        causes+='Fresh coverage is blocked until manually supplied fresh listings/JDs with defensible posting evidence are imported. Actual 24h/3d/7d portal response/filter behaviour and live extraction/preparation remain untested. localhost fixtures and retained jobs are never fresh coverage.\n\nIndependent full-JD labels are required before claiming matching error rates. Substage timestamps reflect completed matcher outputs; only total matching and job durations are measured. No live portal/submission capability is granted by this diagnostic.\n'
        (self.directory/'ROOT_CAUSES.md').write_text(causes)
        for name in ['SUMMARY.md','ROOT_CAUSES.md']:(self.directory/name).chmod(0o600)
    def export(self):
        with self.lock:
            if not self.state:raise ValueError('No diagnostic to export')
            self.export_reports();b=io.BytesIO()
            with zipfile.ZipFile(b,'w',zipfile.ZIP_DEFLATED)as z:
                for name in [*REPORTS,'METRICS.json','EVENTS.jsonl','INPUTS.jsonl','JD_CONTENT.jsonl','REPORT.md','verification.json','UI_VERIFICATION.json']:
                    if (self.directory/name).is_file():z.writestr(name,(self.directory/name).read_bytes())
            return b.getvalue()

manager=DiagnosticManager()
