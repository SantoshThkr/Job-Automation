"""Read-only manual preparation and truthful user-reported completion. No portal access."""
from __future__ import annotations

import hashlib
from dataclasses import asdict
from types import SimpleNamespace

from app.answers.answerer import Answerer
from app.answers.question_bank import QuestionContext
from app.diagnostics.evidence import readonly_memory
from app.engine.workflow import authorization_reason
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher, preparation_match
from app.matching.posting import listing_closed, posted_of, posting_conflict, verdict
from app.models import JobStatus
from app.portals.discovery import discovery_duplicate
from app.resumes import get_resume


def approved_bytes(profile, resume_id):
    resume = get_resume(profile, resume_id) if resume_id else None
    if resume is None or not resume.approved_sha256 or not resume.absolute_path.is_file():
        raise ValueError('Selected approved resume is unavailable')
    content = resume.absolute_path.read_bytes()
    if hashlib.sha256(content).hexdigest() != resume.approved_sha256:
        raise ValueError('Selected resume does not match its approved bytes')
    return resume, content


def history_hold(db, job):
    app = job.application
    if app and app.submit_attempted and not app.confirmed:
        return 'An earlier submission was attempted; verify its outcome before any further application.'
    if job.status in {JobStatus.APPLIED, JobStatus.ALREADY_APPLIED} or (app and app.confirmed):
        return 'An application is already recorded for this job; do not apply again.'
    if job.status in {JobStatus.APPLYING, JobStatus.AWAITING_APPROVAL}:
        return 'An application workflow is already in progress.'
    duplicate, potential = discovery_duplicate(db, job, include_queued=False)
    if duplicate:
        return f'Existing application identity: job #{duplicate.id}. Do not apply again.'
    if potential:
        return f'Potential duplicate identity: review job #{potential.id} before applying.'
    return ''


async def handoff(db, job, profile, window):
    inp = JobInput(job.title, job.description or '', company=job.company, location=job.location or '',
                   experience_text=job.experience_text or '', salary_text=job.salary_text or '', skills=job.skills or [])
    match = preparation_match(JobMatcher(profile, None), job, inp).to_dict()
    resume = None
    resume_error = ''
    if match.get('resume_adequacy', {}).get('application_ready'):
        try:
            entry, content = approved_bytes(profile, match.get('resume_id'))
            resume = {'id': entry.id, 'label': entry.label, 'filename': entry.absolute_path.name,
                      'sha256': hashlib.sha256(content).hexdigest(), 'approved': True,
                      'download_url': f'/api/jobs/{job.id}/handoff/resume'}
        except (ValueError, OSError) as exc:
            resume_error = str(exc)
    else:
        resume_error = 'No adequate approved resume for the current eligibility decision.'
    answers = []
    unresolved = []
    answerer = Answerer(profile, None, memory_lookup=readonly_memory(), allow_ai=False)
    retained = job.application.answers if job.application else []
    published = (job.match_details or {}).get("discovery_identity", {}).get("public_questions", [])
    for qa in retained or [SimpleNamespace(**q) for q in published]:
        if qa.field_type == "unknown":
            unresolved.append({"question":qa.question, "required":qa.required, "note":"Unsupported published field type"})
            continue
        ctx = QuestionContext(qa.question, field_type=qa.field_type, options=qa.options or [],
                              required=qa.required, job=inp, portal=job.portal)
        answer = await answerer.answer(ctx)
        item = {'question': qa.question, 'options': qa.options or [], 'required': qa.required,
                **asdict(answer), 'control_verified': False}
        (unresolved if answer.needs_review or not (answer.value or "").strip() else answers).append(item)
    date_state, date_reason = verdict(posted_of(job), window)
    conflict = posting_conflict(job)
    closed = listing_closed(job)
    if conflict: date_state, date_reason = 'unknown', conflict['reason']
    if closed: date_state, date_reason = 'out', closed
    history = history_hold(db, job)
    eligible = match['decision'] == 'APPLY'
    plan_ready = eligible and bool(resume)
    can_review = plan_ready and not history and date_state == 'in'
    questions_available = bool(answers or unresolved)
    form_url = job.external_url or job.url
    return {'job_id': job.id, 'url': form_url, 'decision': match['decision'], 'reasons': match['blockers'] or match['flags'] or match['reasons'],
            'resume': resume, 'resume_error': resume_error, 'answers': answers, 'unresolved_questions': unresolved,
            'permission_blocker': authorization_reason(profile, form_url),
            'submission_authorization_blocker': authorization_reason(profile, form_url, submitting=True),
            'history_blocker': history, 'recency': date_state, 'recency_reason': date_reason, 'posting_conflict': conflict,
            'stages': {'eligible': eligible, 'resume_ready': bool(resume), 'preparation_plan_ready': plan_ready,
                       'screening_evidence_unavailable': not questions_available,
                       'manual_application_ready': can_review and bool(retained) and questions_available and not any(q['required'] for q in unresolved),
                       'manual_form_review_available': can_review,
                       'permission_held': bool(authorization_reason(profile, form_url)),
                       'actual_submission_attempted': bool(job.application and job.application.submit_attempted),
                       'confirmed_application': bool(job.application and job.application.confirmed),
                       'user_reported_completion': bool(job.application and job.application.verification_state == 'user_reported')},
            'notice': 'Manual handoff only. Check the actual employer form, posting date and required answers before submitting. User-reported completion is not independently verified confirmation.'}
