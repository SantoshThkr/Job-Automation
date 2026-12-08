"""Job / application endpoints."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.ai.job_assistant import JobAssistant
from app.api.serializers import job_detail, job_summary, recency_dict
from app.db import get_db
from app.engine.recorder import add_event, save_match, set_status
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher, preparation_match
from app.matching.rules import decision_reason
from app.models import AgentState, Application, Decision, Job, JobStatus, utcnow
from app.profile import get_profile
from app.security import require_ai_budget

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

JobId = Annotated[int, Path(ge=1, le=2**31 - 1)]
Short = Annotated[str, StringConstraints(max_length=300)]
_WORDS = r"^[A-Za-z_,\s]*$"  # status / decision / portal filters are lists of plain names


def _client(request: Request) -> str:
    return request.client.host if request.client else "local"

SORTS = {
    "date": Job.discovered_at.desc(),
    "updated": Job.updated_at.desc(),
    "score": Job.match_score.desc(),
    "company": Job.company.asc(),
}


@router.get("")
def list_jobs(
    db: Session = Depends(get_db),
    status: str | None = Query(None, description="comma separated statuses", max_length=400, pattern=_WORDS),
    portal: str | None = Query(None, max_length=32, pattern=_WORDS),
    decision: str | None = Query(None, max_length=32, pattern=_WORDS),
    q: str | None = Query(None, max_length=200),
    applications_only: bool = False,
    recency: bool = Query(False, description="only jobs posted within the job-recency window (chosen in the dashboard)"),
    include_undated: bool = Query(True, description="with recency: also list jobs whose posting date is unknown"),
    sort: Literal["date", "updated", "score", "company"] = "date",
    page: int = Query(1, ge=1, le=100_000),
    page_size: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    stmt = select(Job).options(selectinload(Job.application))
    count_stmt = select(func.count(Job.id))
    filters = []
    if status:
        filters.append(Job.status.in_([s.strip().upper() for s in status.split(",") if s.strip()]))
    if portal:
        filters.append(Job.portal == portal.lower())
    if decision:
        filters.append(Job.decision == decision.upper())
    if q and q.strip():
        # a bound parameter (never spliced into SQL); % and _ in your text are matched literally
        term = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{term}%"
        filters.append(or_(Job.title.ilike(like, escape="\\"), Job.company.ilike(like, escape="\\"),
                           Job.location.ilike(like, escape="\\")))
    from app.matching.posting import window_from

    stored = AgentState.get(db).recency
    window = window_from(stored)
    if recency and not window.all_dates:
        filters.append(_posted_filter(db, window, include_undated))
    if applications_only:
        stmt = stmt.join(Application, Application.job_id == Job.id)
        count_stmt = count_stmt.join(Application, Application.job_id == Job.id)
    for f in filters:
        stmt = stmt.where(f)
        count_stmt = count_stmt.where(f)
    total = db.scalar(count_stmt) or 0
    order = SORTS.get(sort, SORTS["date"])
    rows = db.scalars(stmt.order_by(order, Job.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [job_summary(j, window) for j in rows], "total": total, "page": page, "page_size": page_size,
            "recency": {**recency_dict(stored), "applied": bool(recency and not window.all_dates)}}


def _posted_filter(db: Session, window, include_undated: bool):
    """Use the agent's interval verdict for filtering and counts before pagination.

    Read only lightweight posting columns, not descriptions or applications. This also handles legacy labels,
    uncertain rounded ages, custom ranges and DST identically to the final submission gate.
    """
    from app.matching.posting import local_tz, posted_of, recency_state

    now = utcnow()
    zone = local_tz()
    rows = db.execute(select(Job.id, Job.posted_at, Job.posted_date_only, Job.posted_open_ended,
                             Job.posted_source, Job.posted_spread_s, Job.posted_text, Job.discovered_at))
    allowed = {"in", "unknown"} if include_undated else {"in"}
    ids = [row.id for row in rows if recency_state(posted_of(row), window, now=now, zone=zone) in allowed]
    return Job.id.in_(ids)


@router.get("/{job_id}")
def get_job(job_id: JobId, db: Session = Depends(get_db)) -> dict[str, Any]:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    from app.engine.recency import current_window

    return job_detail(job, current_window())


class JobAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Annotated[str, StringConstraints(max_length=32)]  # approve|skip|retry|mark_applied|verify|park|reset
    force: bool = False
    note: Annotated[str, StringConstraints(max_length=1000)] = ""


@router.post("/{job_id}/action")
def job_action(job_id: JobId, body: JobAction, db: Session = Depends(get_db)) -> dict[str, Any]:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    action = body.action.lower()
    app = job.application
    if app and app.verification_state=="user_reported" and action in {"approve","retry","reset"}:
        raise HTTPException(409,"Manual completion is already recorded; another application cannot be queued")
    if action == "approve":
        if job.status in {JobStatus.APPLIED, JobStatus.ALREADY_APPLIED}:
            raise HTTPException(409, "Already applied")
        if app and (app.confirmed or app.submit_attempted):
            raise HTTPException(409, "Check the earlier submission before approving another attempt")
        set_status(db, job, JobStatus.QUEUED, "Approved by you - will apply on the next run")
        add_event(db, job.id, "user_approved", "You approved this job for application")
    elif action == "skip":
        set_status(db, job, JobStatus.SKIPPED, "Skipped by you" + (f": {body.note}" if body.note else ""))
        add_event(db, job.id, "user_skipped", "You skipped this job")
    elif action == "retry":
        if job.status in {JobStatus.APPLIED, JobStatus.ALREADY_APPLIED} or (app and app.confirmed):
            raise HTTPException(409, "Already applied")
        if app is not None and app.submit_attempted and not app.confirmed:
            raise HTTPException(409, "A submit was already attempted for this job - check the portal first, "
                                     "then use verification; force cannot authorize another submission")
        if app is not None and app.resume_url:
            from app.engine.workflow import changed_attempt, last_attempt, prepare
            from app.profile import get_profile_store
            current = prepare(job, get_profile_store().load())
            if current.metadata and changed_attempt(last_attempt(db, job.id), current.metadata):
                add_event(db, job.id, "checkpoint_invalidated", "You requested fresh preparation after evidence changed",
                          application_id=app.id, data={"previous_resume_url": app.resume_url,
                                                       "previous_final_url": app.final_url})
                app.resume_url = ""
                app.final_url = ""
        set_status(db, job, JobStatus.QUEUED, "Queued for retry")
        add_event(db, job.id, "user_retry", "You queued this job for another attempt")
    elif action in {"mark_applied", "record_manual_completion"}:
        from app.engine.manual_handoff import history_hold
        if app and app.verification_state == "user_reported" and job.status == JobStatus.APPLIED:
            return job_detail(job)  # idempotent report, not a second application
        hold = history_hold(db, job)
        if hold:
            raise HTTPException(409, hold)
        if app is None:
            app = Application(job_id=job.id, mode="manual", apply_target="manual")
            db.add(app)
            job.application = app
        app.status = JobStatus.APPLIED
        app.verification_state = "user_reported"
        app.confirmation_text = body.note or "Completion reported by you; not independently verified"
        app.applied_at = app.applied_at or utcnow()
        app.finished_at = utcnow()
        set_status(db, job, JobStatus.APPLIED, "Manual completion reported by you; not independently verified")
        add_event(db, job.id, "user_marked_applied", "You reported a manually completed application",
                  application_id=app.id, data={"confirmation_basis": "user_reported", "independently_verified": False,
                                              "submitted_by_system": False})
    elif action == "verify":
        if app is None or not app.submit_attempted:
            raise HTTPException(409, "Nothing was submitted for this job - there is nothing to verify")
        if job.status in {JobStatus.APPLIED, JobStatus.ALREADY_APPLIED}:
            raise HTTPException(409, "Already confirmed as applied")
        app.verify_requested = True
        set_status(db, job, JobStatus.QUEUED, "Re-checking whether the application went through (nothing is "
                                              "submitted again)")
        add_event(db, job.id, "user_verify", "You asked the assistant to verify the earlier submission")
    elif action == "park":
        if job.status in {JobStatus.APPLIED, JobStatus.ALREADY_APPLIED}:
            raise HTTPException(409, "Already applied")
        set_status(db, job, JobStatus.PARKED, body.note or "Parked by you - not retried until you choose Retry")
        add_event(db, job.id, "user_parked", "You parked this job")
    elif action == "reset":
        set_status(db, job, JobStatus.NEW, "Reset by you")
        add_event(db, job.id, "user_reset", "You reset this job")
    else:
        raise HTTPException(400, "Unknown action")
    db.flush()
    return job_detail(job)


class EvaluateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    description: Annotated[str, StringConstraints(max_length=60_000)] = ""
    company: Short = ""
    location: Short = ""
    experience_text: Short = ""
    salary_text: Short = ""
    skills: Annotated[list[Annotated[str, StringConstraints(max_length=80)]], Field(max_length=100)] = []
    use_ai: bool = False


@router.post("/evaluate")
async def evaluate(body: EvaluateRequest, request: Request) -> dict[str, Any]:
    if body.use_ai:
        require_ai_budget(_client(request))
    matcher = JobMatcher(get_profile(), JobAssistant() if body.use_ai else None)
    job = JobInput(title=body.title, description=body.description, company=body.company, location=body.location,
                   experience_text=body.experience_text, salary_text=body.salary_text, skills=body.skills)
    result = await matcher.evaluate(job, use_ai=body.use_ai)
    return result.to_dict()


@router.post("/{job_id}/reevaluate")
async def reevaluate(job_id: JobId, request: Request, use_ai: bool = False,
                     db: Session = Depends(get_db)) -> dict[str, Any]:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    if use_ai:
        require_ai_budget(_client(request))
    matcher = JobMatcher(get_profile(), JobAssistant() if use_ai else None)
    result = await matcher.evaluate(JobInput(title=job.title, description=job.description, company=job.company,
                                             location=job.location, experience_text=job.experience_text,
                                             salary_text=job.salary_text, skills=job.skills or []), use_ai=use_ai)
    details = result.to_dict()
    if identity := (job.match_details or {}).get("discovery_identity"):
        details["discovery_identity"] = identity
    save_match(db, job, details)
    from app.engine.reconsider import _yours

    manual_skip = job.status == JobStatus.SKIPPED and _yours(job)
    if not manual_skip and job.status in {JobStatus.NEW, JobStatus.SKIPPED, JobStatus.REVIEW_PENDING, JobStatus.QUEUED}:
        from app.engine.recency import adjust, current_window

        decision, why, _ = adjust(Decision(result.decision), decision_reason(result, get_profile().matching.apply_threshold),
                                  job, current_window())
        new_status = {Decision.APPLY: JobStatus.QUEUED, Decision.SKIP: JobStatus.SKIPPED,
                      Decision.MANUAL_REVIEW: JobStatus.REVIEW_PENDING}[decision]
        set_status(db, job, new_status, why)
    add_event(db, job.id, "reevaluated", f"Re-evaluated: {result.decision} ({result.score})")
    db.flush()
    return job_detail(job)


@router.get("/{job_id}/handoff")
async def manual_handoff(job_id: JobId, db: Session = Depends(get_db)):
    from app.engine.manual_handoff import handoff
    from app.engine.recency import current_window
    job=db.get(Job,job_id)
    if job is None:raise HTTPException(404,"Job not found")
    return await handoff(db,job,get_profile(),current_window())


@router.get("/{job_id}/handoff/resume")
def download_handoff_resume(job_id: JobId, db: Session = Depends(get_db)):
    from fastapi.responses import Response
    from app.engine.manual_handoff import approved_bytes
    job=db.get(Job,job_id)
    if job is None:raise HTTPException(404,"Job not found")
    profile=get_profile()
    result=preparation_match(JobMatcher(profile,None),job,JobInput(job.title,job.description or "",company=job.company,
        location=job.location or "",skills=job.skills or [],experience_text=job.experience_text or "",salary_text=job.salary_text or ""))
    if result.decision!="APPLY" or not result.resume_adequacy.get("application_ready"):
        raise HTTPException(409,"No adequate approved document for the current eligibility decision")
    try:entry,content=approved_bytes(profile,result.resume_id)
    except (ValueError,OSError)as exc:raise HTTPException(409,str(exc))from None
    filename="resume-"+entry.id+".pdf"
    return Response(content,media_type="application/pdf",headers={"Content-Disposition":f'attachment; filename="{filename}"',
        "Cache-Control":"no-store","X-Resume-SHA256":entry.approved_sha256})
