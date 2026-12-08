"""Read-only production evidence; never a source of fresh coverage."""
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.config import get_settings
from app.engine.recorder import lookup_memory


def connection():
    url=get_settings().db_url
    if not url.startswith('sqlite:///'):raise ValueError('Diagnostic retained-record reader requires SQLite')
    path=Path(url[10:]).resolve()
    conn=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    return conn


def readonly_memory():
    # Reuse existing scope/quarantine validation, but never flush or commit. SQLite itself enforces read-only.
    engine=create_engine('sqlite://',creator=connection)
    def lookup(nq,company=None,portal='',title=''):
        with Session(engine,autoflush=False)as s:
            hit=lookup_memory(s,nq,company=company,portal=portal,title=title,count_use=False)
            s.rollback()
            return hit
    return lookup


def run131():
    try:
        with connection()as c:
            run=c.execute('select * from runs where id=131').fetchone()
            if run is None:return {'available':False,'reason':'No retained run #131'}
            events=[dict(e)for e in c.execute('select * from events where run_id=131 order by id')]
            eligible=[e for e in events if e['type']=='evaluated'and json.loads(e.get('data')or'{}').get('decision')=='APPLY']
            ids=list(dict.fromkeys(e['job_id']for e in eligible));rows=[]
            for jid in ids:
                job=dict(c.execute('select * from jobs where id=?',(jid,)).fetchone())
                trace=[{'type':e['type'],'at':e['ts'] if 'ts'in e else e.get('created_at'),'message':e['message'],'data':json.loads(e.get('data')or'{}')}for e in events if e['job_id']==jid]
                app=c.execute('select submit_attempted,confirmed,status from applications where job_id=?',(jid,)).fetchone()
                rows.append({'job_id':jid,'portal':job['portal'],'title':job['title'],'company':job['company'],
                    'decision':job['decision'],'status':job['status'],'reason':job['status_reason'],'events':trace,'application':dict(app)if app else None})
            return {'available':True,'run':dict(run),'eligible_jobs':rows,'eligible_count':len(rows),
              'permission_held':sum(any(e['type']=='workflow_hold'and 'no permitted workflow' in e['message']for e in r['events'])for r in rows),
              'attempt_events':sum(e['type']in {'apply_started','submit'}for e in events),'confirmed_events':sum(e['type']=='applied'for e in events),
              'searches_started':sum(e['type']=='search'for e in events),'searches_finished':sum(e['type']=='search_done'for e in events)}
    except (sqlite3.Error,OSError)as e:return {'available':False,'reason':type(e).__name__}


def retained_jobs(ids):
    records=[]
    with connection()as c:
        for jid in list(dict.fromkeys(ids))[:30]:
            row=c.execute('select * from jobs where id=?',(jid,)).fetchone()
            if row is None:continue
            j=dict(row);questions=[]
            for q in c.execute('select q.* from question_answers q join applications a on q.application_id=a.id where a.job_id=? order by q.id',(jid,)):
                questions.append({'question':q['question'],'field_type':q['field_type'],'options':json.loads(q['options']or'[]'),'required':bool(q['required'])})
            records.append({k:j.get(k)or''for k in ['portal','title','company','url','description','location','experience_text','salary_text','posted_text']}|
              {'job_id':jid,'observed_at':datetime.now(UTC).isoformat(),'posted_at':j['posted_at'].replace(' ','T')+'Z'if j.get('posted_at')else None,
               'posted_date_only':bool(j.get('posted_date_only')),'skills':json.loads(j['skills']or'[]'), 'questions':questions[:20],
               'cache_before':json.loads(j['match_details']or'{}'),'provenance':{'source':'historical_production_readonly','production_job_id':jid,
                 'original_discovered_at':j.get('discovered_at'),'note':'Not fresh coverage; current observed_at is replay time only'}})
    return records
