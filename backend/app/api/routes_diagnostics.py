"""Bounded manual-source diagnostic API. No portal fetch, browser or submission capability."""
from __future__ import annotations
from typing import Literal
from urllib.parse import urlsplit
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from app.diagnostics.service import manager
from app.diagnostics.evidence import retained_jobs, run131

router=APIRouter(prefix='/api/diagnostics',tags=['diagnostics'])
class Strict(BaseModel):model_config=ConfigDict(extra='forbid')
class Start(Strict):
    frontend_revision:str=Field(default="unreported",max_length=100)
class Screening(Strict):
    question:str=Field(min_length=3,max_length=2000)
    field_type:Literal['text','textarea','number','select','radio','checkbox','date']='text'
    options:list[str]=Field(default_factory=list,max_length=100)
    required:bool=True
class Listing(Strict):
    portal:Literal['naukri','linkedin','instahyre']
    title:str=Field(min_length=2,max_length=300)
    company:str=Field(default='',max_length=300)
    url:str=Field(min_length=8,max_length=2000)
    description:str=Field(min_length=1,max_length=64000)
    observed_at:str=Field(max_length=60)
    posted_at:str|None=Field(default=None,max_length=60)
    posted_text:str=Field(default='',max_length=300)
    posted_date_only:bool=False
    posting_evidence:str=Field(min_length=3,max_length=2000)
    location:str=Field(default='',max_length=200)
    experience_text:str=Field(default='',max_length=300)
    salary_text:str=Field(default='',max_length=200)
    skills:list[str]=Field(default_factory=list,max_length=100)
    questions:list[Screening]=Field(default_factory=list,max_length=20)
    search_query:str=Field(default='',max_length=300)
    search_url:str=Field(default='',max_length=2000)
    requested_filter_days:Literal[1,3,7]|None=None
    observed_filter:str=Field(default='UNKNOWN',max_length=500)
    page:int|None=Field(default=None,ge=1,le=100)
    requisition_id:str|None=Field(default=None,max_length=100)
    @field_validator('url','search_url')
    @classmethod
    def safe_url(cls,v):
        if not v:return v
        p=urlsplit(v)
        if p.scheme not in {'http','https'}or not p.hostname or p.username or p.password:raise ValueError('Use an original http(s) listing URL without credentials')
        if p.hostname in {'localhost','127.0.0.1','::1'}:raise ValueError('Localhost fixtures cannot be submitted as fresh jobs')
        return v
    @field_validator('observed_at','posted_at')
    @classmethod
    def timezone_required(cls,v):
        from app.diagnostics.service import utc
        if v:utc(v)
        return v
class Import(Strict):
    listings:list[Listing]=Field(min_length=1,max_length=135)
    manually_collected:Literal[True]
class Review(Strict):
    decision:Literal['APPLY','SKIP','MANUAL_REVIEW','UNKNOWN']
    reason:str=Field(min_length=10,max_length=4000)
    reviewer:str=Field(min_length=3,max_length=100)
    expected_resume_id:Literal['frontend','fullstack','ai']|None=None
class Regression(Strict):
    baseline_run_id:str=Field(min_length=10,max_length=100)
class Historical(Strict):
    job_ids:list[int]=Field(min_length=1,max_length=30)

def call(fn,*args,**kwargs):
    try:return fn(*args,**kwargs)
    except FileNotFoundError:raise HTTPException(404,'Saved diagnostic evidence not found')from None
    except (ValueError,BlockingIOError)as exc:raise HTTPException(409,str(exc))from None

@router.get('/runtime')
def runtime():return manager.clean(manager.runtime())
@router.get('/activity')
def activity():return manager.dashboard_activity()
@router.get('/state')
def state(after:int=Query(0,ge=0)):return manager.snapshot(after)
@router.post('/start')
def start(body:Start|None=None):return call(manager.start,body.frontend_revision if body else "unreported")
@router.post('/pause')
def pause():return call(manager.control,'pause')
@router.post('/resume')
def resume():return call(manager.control,'resume')
@router.post('/stop')
def stop():return call(manager.control,'stop')
@router.post('/import')
def import_listings(body:Import):
    records=[]
    for listing in body.listings:
        r=listing.model_dump();r['provenance']={'source':'manual_candidate_supplied','posting_evidence':r.pop('posting_evidence'),'independently_fetched':False};records.append(r)
    return call(manager.ingest,records)
@router.get('/run131')
def inspect131():return manager.clean(run131())
@router.post('/historical')
def historical(body:Historical):return call(manager.ingest,retained_jobs(body.job_ids),'historical')
@router.get('/jobs/{trace_id}')
def detail(trace_id:str):return call(manager.detail,trace_id)
@router.post('/jobs/{trace_id}/review')
def review(trace_id:str,body:Review):return call(manager.review,trace_id,body.decision,body.reason,body.reviewer,body.expected_resume_id)
@router.get('/export')
def export():
    data=call(manager.export)
    return Response(data,media_type='application/zip',headers={'Content-Disposition':f'attachment; filename="{manager.state["id"]}.zip"','Cache-Control':'no-store'})

@router.post('/regression')
def regression(body:Regression):return call(manager.regression,body.baseline_run_id)
