"""Safely refresh stale unsubmitted eligibility and recency decisions, preserving history."""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select

from app.db import session_scope
from app.engine.recorder import add_event, find_duplicate, save_match, set_status
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher, preparation_match
from app.engine.recency import adjust, current_window
from app.matching.posting import Window, listing_closed, posted_of, verdict
from app.matching.rules import decision_reason
from app.models import Decision, Job, JobStatus, utcnow
from app.profile import Profile

_YOURS = ("rejected by you", "skipped by you")


def _yours(job: Job) -> bool:
    """You skipped / rejected it yourself: that decision is never revisited."""
    if (job.status_reason or "").strip().lower().startswith(_YOURS):
        return True
    for event in reversed(job.events):
        if event.type == "user_skipped":
            return True  # also protects legacy custom-note skips
        if event.type in {"user_approved", "user_retry"}:
            return False  # your later explicit choice supersedes the earlier rejection
    return False


def safe_to_reconsider(job):
    app = job.application
    return (job.status in {JobStatus.NEW, JobStatus.SKIPPED, JobStatus.REVIEW_PENDING, JobStatus.QUEUED}
            and not _yours(job) and not (app and (app.submit_attempted or app.confirmed or app.verify_requested)))


def refresh_match(s, job, profile, window, *, run_id=None, dry=False):
    """One transaction updates eligibility, resume, revision and status. Caller owns the transaction."""
    from app.matching.revisions import revisions
    if not safe_to_reconsider(job):
        raise ValueError("Only safe unsubmitted eligibility records may be refreshed")
    result = preparation_match(JobMatcher(profile, None), job, JobInput(
        title=job.title, description=job.description or "", company=job.company or "",
        location=job.location or "", experience_text=job.experience_text or "",
        salary_text=job.salary_text or "", skills=list(job.skills or [])))
    previous_reason = job.status_reason or ""
    original = result.decision
    decision, why, age = adjust(Decision(original), decision_reason(result, profile.matching.apply_threshold), job, window)
    if decision.value != original:
        result.decision = decision.value
        (result.blockers if decision == Decision.SKIP else result.flags).append(why)
        result.resume_id = None
        result.resume_adequacy.update(candidate_eligibility=decision.value, application_ready=False,
                                     readiness_status="NOT_APPLICABLE" if decision == Decision.SKIP else "ELIGIBILITY_REVIEW")
    dup = find_duplicate(s, job) if decision == Decision.APPLY else None
    potential = None
    if decision == Decision.APPLY and dup is None:
        from app.portals.discovery import discovery_duplicate
        dup, potential = discovery_duplicate(s, job)
    if potential is not None:
        decision = Decision.MANUAL_REVIEW
        result.decision = decision.value
        why = f"Potential duplicate: requisition identity requires review against job #{potential.id}"
        result.flags.append(why)
        result.resume_id = None
        result.resume_adequacy.update(candidate_eligibility=decision.value, application_ready=False,
                                     readiness_status="ELIGIBILITY_REVIEW")
    result.revisions = revisions(profile, job, window)
    detail = result.to_dict()
    detail["discovery_identity"] = {**(job.match_details or {}).get("discovery_identity", {}),
                                    "potential_duplicate_job_id": potential.id if potential else None}
    if age == "out":
        from app.matching.posting import window_to_dict
        detail["recency_skip"] = window_to_dict(window)
    proposed = {Decision.APPLY: JobStatus.QUEUED, Decision.SKIP: JobStatus.SKIPPED,
                Decision.MANUAL_REVIEW: JobStatus.REVIEW_PENDING}[decision]
    if dup:
        proposed, why = JobStatus.DUPLICATE, f"Same role already handled as job #{dup.id}"
    if not dry:
        save_match(s, job, detail)
        set_status(s, job, proposed, why or decision_reason(result, profile.matching.apply_threshold))
        add_event(s, job.id, "reconsidered", f"Previously: {previous_reason}; now {decision.value}: {job.status_reason}", run_id=run_id,
                  data={"decision": decision.value, "score": result.score, "revisions": result.revisions})
    return proposed, result


def reconsider_skipped(profile: Profile, *, run_id=None, max_age_days=30, dry=False, changes=None, window=None, recency_only=False):
    from app.matching.revisions import valid
    window = window or current_window()
    out = {}
    with session_scope() as s:
        jobs = s.scalars(select(Job).where(Job.status.in_([JobStatus.SKIPPED, JobStatus.REVIEW_PENDING, JobStatus.QUEUED]),
                                          Job.discovered_at >= utcnow() - timedelta(days=max_age_days))).all()
        for job in jobs:
            if recency_only:
                details = job.match_details or {}
                reasons = " ".join([job.status_reason or "", *details.get("blockers", []), *details.get("flags", [])])
                if not details.get("recency_skip") and not re.search(r"outside.*(?:window|days)|job.recency|posting date|too old", reasons, re.I):
                    continue
                if verdict(posted_of(job), window)[0] == "out" or listing_closed(job):
                    out["unchanged"] = out.get("unchanged", 0) + 1
                    continue
            if not safe_to_reconsider(job) or valid(profile, job, window):
                continue
            if not (job.description or "").strip():
                if not dry:
                    set_status(s, job, JobStatus.NEW, "Matching rules/evidence changed; read the full JD before eligibility")
                    add_event(s, job.id, "reconsidered", job.status_reason, run_id=run_id)
                key = "to_read_again"
            else:
                proposed, result = refresh_match(s, job, profile, window, run_id=run_id, dry=dry)
                if changes is not None:
                    from app.cli import change_row
                    changes.append(change_row(job, str(proposed), decision_reason(result, profile.matching.apply_threshold), result, profile))
                key = {JobStatus.QUEUED: "queued", JobStatus.REVIEW_PENDING: "needs_decision",
                       JobStatus.DUPLICATE: "duplicate"}.get(proposed, "unchanged")
            out[key] = out.get(key, 0) + 1
    return out


def release_recency(profile: Profile, window: Window, *, run_id=None, dry=False, changes=None, max_age_days=120):
    # The same atomic path also handles legacy exclusions with no recency_skip marker.
    return reconsider_skipped(profile, run_id=run_id, window=window, dry=dry, changes=changes, max_age_days=max_age_days, recency_only=True)
