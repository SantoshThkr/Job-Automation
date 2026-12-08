"""Model -> JSON helpers for the API."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from app.answers.options import choice_labels
from app.models import AgentState, AnswerMemory, Application, ApplicationEvent, Job, QuestionAnswer, Run


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") + "Z" if dt else None


def screenshot_url(path: str | None) -> str | None:
    return f"/api/screenshots/{Path(path).name}" if path else None


def posting_fields(job: Job, window=None) -> dict[str, Any]:
    """When the job was posted (never when it was found), how old it is, and what the job-recency window says."""
    from app.matching.posting import age_days, describe, listing_closed, posted_of, posting_conflict, utcnow, verdict

    posted = posted_of(job)
    now = utcnow()
    out: dict[str, Any] = {
        "posted_at": iso(posted.at) if posted else None,
        "posted_label": describe(posted, now=now) if posted else "",
        "posted_age_days": round(age_days(posted, now=now), 1) if posted else None,
        "posted_date_only": bool(posted.date_only) if posted else False,
        "posted_open_ended": bool(posted.open_ended) if posted else False,
        "posted_source": posted.source if posted else "",
        "closed_reason": listing_closed(job, now=now),
        "posting_conflict": posting_conflict(job),
        "recency_filter_scope": "local_recency_only; no supported portal-side date filter" if job.portal=="instahyre" else "local safety check",
    }
    if window is not None:
        state, why = verdict(posted, window, now=now)
        out.update({"recency": state, "recency_reason": why})
    return out


def job_summary(job: Job, window=None) -> dict[str, Any]:
    app = job.application
    return {
        **posting_fields(job, window),
        "id": job.id,
        "portal": job.portal,
        "title": job.title,
        "company": job.company,
        "location": job.location,
        "url": job.url,
        "match_score": job.match_score,
        "decision": job.decision,
        "status": job.status,
        "status_reason": job.status_reason,
        "apply_type": job.apply_type,
        "discovered_at": iso(job.discovered_at),
        "updated_at": iso(job.updated_at),
        "resume_id": (app.resume_id if app and app.resume_id else job.resume_id),
        "applied_at": iso(app.applied_at) if app else None,
        "ats_platform": app.ats_platform if app else None,
        "frontend_ratio": (job.match_details or {}).get("frontend_ratio"),
    }


def qa_dict(qa: QuestionAnswer) -> dict[str, Any]:
    return {
        "id": qa.id, "question": qa.question, "field_type": qa.field_type, "options": choice_labels(qa.options),
        "required": qa.required, "answer": qa.answer, "confidence": qa.confidence, "source": qa.source,
        "needs_review": qa.needs_review, "note": qa.note, "category": qa.category or "", "mode": qa.mode or "",
        "sources": qa.sources or [], "verified": qa.verified,
    }


def event_dict(ev: ApplicationEvent) -> dict[str, Any]:
    return {
        "id": ev.id, "job_id": ev.job_id, "ts": iso(ev.ts), "level": ev.level, "type": ev.type,
        "message": ev.message, "data": ev.data or {}, "screenshot": screenshot_url(ev.screenshot),
    }


def application_dict(app: Application | None) -> dict[str, Any] | None:
    if app is None:
        return None
    from app.engine.workflow import submission_state, classify
    return {
        "workflow_state": submission_state(app),
        "hold_category": "uncertain_submission" if app.submit_attempted and not app.confirmed and app.verification_state != "failed" else
            classify(app.manual_action_reason or app.failure_reason) if app.manual_action_reason or app.failure_reason else "",
        "id": app.id, "status": app.status, "mode": app.mode, "apply_target": app.apply_target,
        "ats_platform": app.ats_platform, "resume_id": app.resume_id, "resume_path": app.resume_path,
        "attempts": app.attempts, "last_step": app.last_step, "submit_attempted": app.submit_attempted,
        "confirmed": app.confirmed, "confirmation_basis": "user_reported" if app.verification_state == "user_reported" else "independently_verified" if app.confirmed else "unverified", "confirmation_text": app.confirmation_text,
        "failure_reason": app.failure_reason, "manual_action_reason": app.manual_action_reason,
        "review_decision": app.review_decision, "final_url": app.final_url, "resume_url": app.resume_url or "",
        "steps": app.steps or 0,
        "started_at": iso(app.started_at), "finished_at": iso(app.finished_at), "applied_at": iso(app.applied_at),
        "answers": [qa_dict(q) for q in app.answers],
    }


def _processing_stage(job: Job) -> tuple[str, str]:
    app = job.application
    status = str(job.status)
    if app and app.verification_state == "user_reported" and not app.confirmed:
        return "USER_REPORTED_COMPLETION", "Recorded from your report; no independent confirmation and no retry."
    if app and app.submit_attempted and not app.confirmed and status not in {"APPLIED", "ALREADY_APPLIED"}:
        if app.verification_state == "failed":
            return "SUBMISSION_FAILED", "Inspect the recorded submission failure; no automatic retry."
        return "SUBMISSION_UNVERIFIED", "Check the portal application history before retrying."
    if status in {"FAILED", "MANUAL_ACTION_REQUIRED", "DRY_RUN"} and any(term in
            (job.status_reason or "").lower() for term in ("invalid input", "validation error", "validation failed")):
        return "FORM_VALIDATION_FAILED", "Inspect the rejected fields and provide the requested format before retrying."
    if status == "SKIPPED" and ((job.match_details or {}).get("recency_skip") or
            "outside your job-recency window" in (job.status_reason or "")):
        return "EXCLUDED_BY_DATE", "Check the recorded posting date against the selected window."
    if status == "FAILED" and any(term in (job.status_reason or "").lower() for term in (
            "navigationfailed", "could not load", "timeout", "login", "session expired")):
        return "APPLICATION_BLOCKED", "Restore navigation or the portal session, then retry before submission."
    if status == "FAILED":
        return "APPLICATION_FAILED", "Inspect the failed step and its recorded error before retrying."
    if status == "MANUAL_ACTION_REQUIRED":
        from app.engine.workflow import classify
        kind = classify(job.status_reason)
        return kind.upper(), job.status_reason or "Resolve the recorded issue before continuing."
    if status in {"NEW", "REVIEW_PENDING"} and not job.description:
        return "DETAILS_NEEDED", "Open the posting and verify its responsibilities and eligibility."
    if status == "NEW":
        return "DISCOVERED", "Awaiting job evaluation."
    if status == "REVIEW_PENDING":
        return status, "Check the evidence named in the review reason, then approve or skip."
    if status == "QUEUED":
        return status, "Ready for the application worker, subject to its date and duplicate checks."
    if status in {"APPLIED", "ALREADY_APPLIED", "DUPLICATE", "EXPIRED", "SKIPPED"}:
        return status, "No further application action."
    return status, job.status_reason or "Inspect the job timeline."


def job_detail(job: Job, window=None) -> dict[str, Any]:
    d = job_summary(job, window)
    details = dict(job.match_details or {})
    if job.description and not all("coverage_pct" in r for r in (details.get("resume_comparison") or [{}])):
        from app.matching.analyzer import JobInput, analyze_job
        from app.profile import get_profile
        from app.resumes import rank_resumes

        analysis = analyze_job(JobInput(job.title, job.description, skills=job.skills or []))
        details["resume_comparison"] = rank_resumes(get_profile(), details.get("resume_category") or analysis.title_category,
                                                    list(analysis.skills), sorted(analysis.required_skills))
        details["resume_comparison_recomputed"] = True
    stage, action = _processing_stage(job)
    d.update({
        "processing_stage": stage, "next_action": action,
        "external_id": job.external_id,
        "experience_text": job.experience_text,
        "salary_text": job.salary_text,
        "posted_text": job.posted_text,
        "description": job.description,
        "skills": job.skills or [],
        "external_url": job.external_url,
        "search_query": job.search_query,
        "match_details": details,
        "evaluated_at": iso(job.evaluated_at),
        "application": application_dict(job.application),
        "events": [event_dict(e) for e in job.events],
    })
    return d


def agent_dict(st: AgentState, alive: bool, current_job: Job | None = None) -> dict[str, Any]:
    return {
        "desired_state": st.desired_state, "actual_state": st.actual_state if alive or st.actual_state in
        {"STOPPED", "IDLE", "ERROR"} else "STOPPED", "alive": alive, "mode": st.mode, "portals": st.portals or [],
        "pid": st.pid, "heartbeat_at": iso(st.heartbeat_at), "started_at": iso(st.started_at), "run_id": st.run_id,
        "current_activity": st.current_activity, "message": st.message, "last_error": st.last_error,
        "pending_job_id": st.pending_job_id, "gate_kind": st.gate_kind if alive else None,
        "gate_reason": st.gate_reason if alive else "", "gate_opened_at": iso(st.gate_opened_at),
        "gate_payload": (st.gate_payload or {}) if alive and st.gate_kind else {},
        "repeat_minutes": st.repeat_minutes,
        "recency": recency_dict(st.recency),
        "phase": (st.phase or "") if alive else "",
        "current_step": (st.current_step or "") if alive else "",
        "current_url": (st.current_url or "") if alive else "",
        "current_job": ({"id": current_job.id, "title": current_job.title, "company": current_job.company,
                         "portal": current_job.portal, "url": current_job.url, "status": current_job.status,
                         "match_score": current_job.match_score}
                        if alive and current_job is not None else None),
    }


def recency_dict(stored: dict | None) -> dict[str, Any]:
    """The job-recency window as the dashboard shows and edits it."""
    from app.matching.posting import CHOICES, window_from, window_to_dict

    window = window_from(stored)
    return {**window_to_dict(window), "label": window.label(), "chosen": bool(stored), "choices": list(CHOICES)}


def run_dict(run: Run) -> dict[str, Any]:
    return {"id": run.id, "mode": run.mode, "portals": run.portals or [], "status": run.status,
            "stats": run.stats or {}, "error": run.error, "started_at": iso(run.started_at),
            "finished_at": iso(run.finished_at)}


def memory_dict(m: AnswerMemory) -> dict[str, Any]:
    from app.answers.memory_policy import usable
    return {"id": m.id, "question": m.question, "answer": m.answer, "times_used": m.times_used,
            "updated_at": iso(m.updated_at), "scope": m.scope or "global", "company": m.company or "",
            "portal": m.portal or "", "job": m.job_key or "", "category": m.category or "",
            "reuse_eligible": usable(m.question, m.answer, status=m.status or "active", updated_at=m.updated_at,
                                    expires_at=m.expires_at, category=m.category or ""),
            "status": m.status or "active", "quarantine_reason": m.quarantine_reason or "",
            "fact_kind": m.fact_kind or "", "provenance": m.provenance or {}, "expires_at": iso(m.expires_at)}
