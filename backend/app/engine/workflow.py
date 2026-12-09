"""Application boundary checks using existing evidence, matcher, identity and event history."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from urllib.parse import urlsplit

from sqlalchemy import select

from app.engine.recorder import add_event, set_status
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher, preparation_match
from app.models import ApplicationEvent, JobStatus
from app.resumes import get_resume


def origin(url):
    p = urlsplit(url or "")
    return f"{p.scheme.lower()}://{p.netloc.lower()}" if p.scheme in {"http", "https"} and p.netloc else ""


def read_reason(profile, url, stage):
    workflow = profile.workflow
    allowed = workflow.discovery_origins if stage == "discovery" else workflow.description_origins
    site = origin(url)
    if site and site in {origin(u) for u in [*allowed, *workflow.permitted_origins]}:
        return ""
    return f"Platform restriction: {stage} access is not authorized for {site}"


def authorization_reason(profile, url, *, submitting=False):
    site = origin(url)
    if not site or site not in {origin(u) for u in profile.workflow.permitted_origins}:
        return f"Platform restriction: no permitted workflow recorded for this origin ({site or 'unknown origin'})"
    if submitting and not profile.workflow.submission_authorized:
        return "Employer-specific approval: submission authorization is required"
    return ""


def jd_revision(job):
    return hashlib.sha256(
        json.dumps(
            {
                k: getattr(job, k, None)
                for k in ("title", "company", "description", "location", "skills", "experience_text", "salary_text")
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


@dataclass
class Preparation:
    reason: str = ""
    resume: object = None
    metadata: dict | None = None
    result: object = None


def prepare(job, profile):
    """Always resolve current rules/readiness, never a default or a stale resume ID."""
    selected_id = getattr(job, "resume_id", None)
    if selected_id:
        selected = get_resume(profile, selected_id)
        try:
            valid = (
                selected is not None
                and selected.approved_sha256
                and selected.absolute_path.is_file()
                and hashlib.sha256(selected.absolute_path.read_bytes()).hexdigest() == selected.approved_sha256
            )
        except OSError:
            valid = False
        if not valid:
            return Preparation("Resume readiness failure: previous selected approved file is missing or changed")
    result = preparation_match(JobMatcher(profile, None), job,
        JobInput(
            title=job.title,
            description=job.description or "",
            company=job.company,
            location=job.location or "",
            skills=job.skills or [],
            experience_text=job.experience_text or "",
            salary_text=job.salary_text or "",
        )
    )
    if job.decision not in {"APPLY", None} or result.decision != "APPLY":
        return Preparation("Eligibility review: current matching decision is not APPLY", result=result)
    if result.resume_adequacy.get("readiness_status") != "READY":
        return Preparation("Resume readiness failure: NO_ADEQUATE_RESUME", result=result)
    resume = get_resume(profile, result.resume_id)
    if resume is None or not resume.absolute_path.is_file():
        return Preparation("Resume readiness failure: selected approved file is unavailable", result=result)
    try:
        digest = hashlib.sha256(resume.absolute_path.read_bytes()).hexdigest()
    except OSError:
        return Preparation("Resume readiness failure: cannot read selected approved file", result=result)
    if not resume.approved_sha256 or digest != resume.approved_sha256:
        return Preparation("Resume readiness failure: approved content hash is missing or changed", result=result)
    ranked = next((r for r in result.resume_comparison if result.resume_id in r.get("aliases", [r["id"]])), {})
    if ranked.get("sha256") != digest:
        return Preparation("Resume readiness failure: document changed during evidence evaluation", result=result)
    return Preparation(
        resume=resume,
        result=result,
        metadata={
            "resume_id": resume.id,
            "resume_path": str(resume.absolute_path),
            "resume_sha256": digest,
            "evidence_revision": ranked.get("evidence_revision"),
            "profile_revision": result.profile_rev,
            "jd_revision": jd_revision(job),
            "readiness": "READY",
        },
    )


def last_attempt(session, job_id):
    event = session.scalar(
        select(ApplicationEvent)
        .where(ApplicationEvent.job_id == job_id, ApplicationEvent.type == "application_prepared")
        .order_by(ApplicationEvent.id.desc())
        .limit(1)
    )
    return event.data if event else None


def changed_attempt(old, new):
    return bool(
        old
        and any(
            old.get(k) != new.get(k)
            for k in ("resume_id", "resume_sha256", "evidence_revision", "jd_revision", "profile_revision")
        )
    )


def classify(reason):
    text = (reason or "").lower()
    patterns = [
        ("uncertain_submission", ("confirmation not verified", "uncertain submission", "right after submitting")),
        (
            "platform_restriction",
            ("platform restriction", "access denied", "rate limit", "portal limit", "not accepting more"),
        ),
        ("captcha_or_otp", ("captcha", "otp", "security check")),
        ("authentication_required", ("login", "log in", "sign in", "sign-in", "authentication", "session expired")),
        ("resume_readiness_failure", ("resume readiness", "resume verification", "resume unavailable", "upload", "resume file")),
        ("potential_duplicate", ("potential duplicate", "identity review", "requisition")),
        ("fresh_availability", ("availability", "available", "joining date", "interview slot")),
        ("unsupported_numeric_precision", ("exact", "precision", "range", "whole number", "decimal")),
        ("employer_specific_approval", ("consent", "authorization", "approval", "commitment", "agree", "bond")),
        (
            "form_interpretation_failure",
            (
                "validation",
                "field",
                "option",
                "label",
                "form",
                "dropdown",
                "button not found",
                "unknown application platform",
                "could not find",
                "could not tell",
            ),
        ),
        ("retryable_failure", ("navigationfailed", "timeout", "connection", "browser closed")),
    ]
    return next((kind for kind, terms in patterns if any(t in text for t in terms)), "missing_candidate_fact")


def hold(session, job, reason, *, run_id=None):
    set_status(session, job, JobStatus.MANUAL_ACTION_REQUIRED, reason)
    if job.application:
        job.application.manual_action_reason = reason
    add_event(
        session,
        job.id,
        "workflow_hold",
        reason,
        level="warning",
        run_id=run_id,
        application_id=job.application.id if job.application else None,
        data={"category": classify(reason), "state": "AWAITING_ACTION"},
    )


def submission_state(app):
    if app.verification_state == "user_reported" and not app.confirmed:
        return "USER_REPORTED_COMPLETION"
    if app.confirmed:
        return "SUBMISSION_CONFIRMED"
    if app.submit_attempted:
        if app.verification_state == "failed":
            return "SUBMISSION_FAILED"
        if not app.finished_at and app.status in {"APPLYING", "AWAITING_APPROVAL"}:
            return "SUBMISSION_ATTEMPTED"
        return "SUBMISSION_UNCERTAIN"
    if app.status == "AWAITING_APPROVAL":
        return "AWAITING_AUTHORIZATION"
    if app.status == "FAILED":
        return "PREPARATION_FAILED"
    return "APPLICATION_PREPARED" if app.last_step in {"prepared", "dry_run"} else "PREPARING_OR_HELD"
