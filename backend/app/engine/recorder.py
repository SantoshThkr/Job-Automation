"""Persistence helpers shared by the agent and the API (jobs, applications, events, answers)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.answers.question_bank import Answer, QuestionContext, normalize_question
from app.db import session_scope
from app.models import (
    AgentMode,
    AnswerMemory,
    Application,
    ApplicationEvent,
    Job,
    JobStatus,
    QuestionAnswer,
    utcnow,
)
from app.portals.types import JobPosting
from app.security import scrub_secrets

_COMPANY_NOISE = re.compile(
    r"\b(?:pvt|private|ltd|limited|llp|inc|corp|corporation|co|company|technologies|technology|tech|"
    r"solutions|services|software|systems|labs|india|global|group)\b\.?", re.I)
_TITLE_NOISE = re.compile(r"\(.*?\)|\[.*?\]|\b(?:urgent(?:ly)?|hiring|opening|immediate\s+joiners?|wfh|remote|"
                          r"hybrid|onsite|for|-)\b", re.I)


def fingerprint(company: str, title: str) -> str:
    c = re.sub(r"[^a-z0-9 ]+", " ", _COMPANY_NOISE.sub(" ", (company or "").lower()))
    t = re.sub(r"[^a-z0-9+#. ]+", " ", _TITLE_NOISE.sub(" ", (title or "").lower()))
    c = re.sub(r"\s+", " ", c).strip()
    t = re.sub(r"\s+", " ", t).strip()
    return f"{c}|{t}" if c or t else ""


def local_day_start_utc(days_ago: int = 0) -> datetime:
    """Midnight (local machine time) N days ago, as naive UTC."""
    now_local = datetime.now().astimezone()
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    return start_local.astimezone(UTC).replace(tzinfo=None)


# ------------------------------------------------------------------ jobs ---

def upsert_job(s: Session, p: JobPosting, *, run_id: int | None = None, query: str = "") -> tuple[Job, bool]:
    """Insert or update a job by (portal, external_id). Returns (job, created)."""
    job = s.scalar(select(Job).where(Job.portal == p.portal, Job.external_id == p.external_id))
    created = job is None
    if job is None:
        job = Job(portal=p.portal, external_id=p.external_id, status=JobStatus.NEW, run_id=run_id,
                  search_query=query)
        s.add(job)
    job.url = p.url or job.url
    job.title = p.title or job.title
    job.company = p.company or job.company
    job.location = p.location or job.location
    job.experience_text = p.experience_text or job.experience_text
    job.salary_text = p.salary_text or job.salary_text
    job.posted_text = p.posted_text or job.posted_text
    record_posted(job, p)
    if p.description and (p.details_loaded or len(p.description) >= len(job.description or "")):
        job.description = p.description
    elif not job.description and p.snippet:
        job.description = p.snippet
    if p.skills:
        job.skills = list(dict.fromkeys(p.skills))
    if p.apply_type != "unknown":
        job.apply_type = p.apply_type
    if p.external_url:
        job.external_url = p.external_url
    job.fingerprint = fingerprint(job.company, job.title)
    s.flush()
    return job, created


def record_posted(job: Job, p: JobPosting | Any) -> None:
    """Keep the best evidence of when the job was posted: the portal's own date beats a relative label, a precise
    label beats an open-ended one ("3+ weeks ago"), and among equals the latest reading wins. A label is read now -
    this moment, not the date the job was first found or its record last changed."""
    from app.matching.posting import Posted, parse_label
    from app.matching.posting import utcnow as now_utc

    if p.valid_through is not None:
        job.valid_through = p.valid_through
    new: Posted | None = None
    if p.posted_at is not None:
        new = Posted(p.posted_at, date_only=p.posted_date_only, source="page")
    elif p.posted_text:
        new = parse_label(p.posted_text, seen=now_utc())
    if new is None:
        return
    if job.posted_at is not None:
        rank = lambda src, open_: (2 if src == "page" else 1, 0 if open_ else 1)  # noqa: E731
        new_rank, old_rank = rank(new.source, new.open_ended), rank(job.posted_source or "label", bool(job.posted_open_ended))
        if new_rank < old_rank:
            return
        confirmed_repost = new.source == "page" and bool(re.search(r"reposted",p.posted_text or "",re.I))
        if new_rank == old_rank and new.at >= job.posted_at - timedelta(hours=1) and not confirmed_repost:
            # the same kind of evidence, read again: "1 day ago" yesterday and "2 days ago" today are one date. Only
            # a clearly earlier one replaces it (an estimate errs towards older) - and a listing seen again
            # unchanged leaves its record untouched
            return
    job.posted_at, job.posted_open_ended = new.at, new.open_ended
    job.posted_date_only, job.posted_source, job.posted_spread_s = new.date_only, new.source, new.spread_s


def find_duplicate(s: Session, job: Job, days: int = 60) -> Job | None:
    """Confirmed identity only; weak company/title similarity is a separate review."""
    from app.portals.discovery import discovery_duplicate
    return discovery_duplicate(s, job, include_queued=False)[0]


def save_match(s: Session, job: Job, result: dict[str, Any]) -> None:
    job.match_score = result.get("score")
    job.decision = result.get("decision")
    job.match_details = result
    job.resume_id = result.get("resume_id")
    job.evaluated_at = utcnow()


def set_status(s: Session, job: Job, status: JobStatus | str, reason: str = "") -> None:
    job.status = str(status)
    if reason:
        job.status_reason = reason
    if job.application is not None and status in {
        JobStatus.APPLYING, JobStatus.AWAITING_APPROVAL, JobStatus.APPLIED, JobStatus.DRY_RUN,
        JobStatus.MANUAL_ACTION_REQUIRED, JobStatus.FAILED, JobStatus.ALREADY_APPLIED, JobStatus.SKIPPED,
        JobStatus.EXPIRED,
    }:
        job.application.status = str(status)


def add_event(s: Session, job_id: int | None, type_: str, message: str, *, level: str = "info",
              application_id: int | None = None, run_id: int | None = None, data: dict | None = None,
              screenshot: str | None = None) -> ApplicationEvent:
    # (what is recorded is shown in the dashboard: no configured or stored secret is ever part of it)
    ev = ApplicationEvent(job_id=job_id, application_id=application_id, run_id=run_id, type=type_,
                          message=scrub_secrets(message)[:4000], level=level, data=_jsonable(data or {}),
                          screenshot=screenshot)
    s.add(ev)
    s.flush()
    return ev


def _jsonable(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, (list, tuple)):
            out[k] = [x if isinstance(x, (str, int, float, bool)) or x is None else str(x) for x in v][:50]
        elif isinstance(v, dict):
            out[k] = _jsonable(v)
        else:
            out[k] = str(v)
    return out


# ---------------------------------------------------------- applications ---

def start_application(s: Session, job: Job, mode: AgentMode | str, *, resume_id: str | None,
                      resume_path: str | None, target: str = "portal") -> Application:
    app = job.application
    if app is not None and (app.confirmed or app.submit_attempted or app.verification_state == "user_reported"):
        raise ValueError("An existing confirmed or uncertain submission cannot be restarted")
    if app is not None and app.attempts:
        add_event(s, job.id, "application_attempt_archived", "Preserved previous attempt before preparation",
                  application_id=app.id, data={
                      "attempt": app.attempts, "status": app.status, "last_step": app.last_step,
                      "started_at": str(app.started_at), "finished_at": str(app.finished_at),
                      "resume_id": app.resume_id, "resume_path": app.resume_path,
                      "failure_reason": app.failure_reason, "manual_action_reason": app.manual_action_reason,
                      "final_url": app.final_url, "resume_url": app.resume_url,
                      "answers": {str(q.id): {c.name: getattr(q, c.name) for c in q.__table__.columns}
                                  for q in app.answers}})
    if app is None:
        app = Application(job_id=job.id)
        s.add(app)
        job.application = app
    app.mode = str(mode)
    app.apply_target = target
    app.resume_id = resume_id
    app.resume_path = resume_path
    app.attempts = (app.attempts or 0) + 1
    app.status = JobStatus.APPLYING
    app.started_at = utcnow()
    app.finished_at = None
    app.failure_reason = ""
    app.manual_action_reason = ""
    app.review_decision = None
    app.last_step = "started"
    job.status = JobStatus.APPLYING
    s.flush()
    return app


def record_answer(s: Session, application_id: int, q: QuestionContext, a: Answer) -> QuestionAnswer:
    nq = normalize_question(q.question)
    existing = s.scalar(select(QuestionAnswer).where(QuestionAnswer.application_id == application_id,
                                                     QuestionAnswer.normalized_question == nq)
                        .order_by(QuestionAnswer.id.desc()))
    app = s.get(Application, application_id)
    if existing is not None and app is not None and existing.created_at < app.started_at:
        existing = None  # a new attempt appends answers; earlier attempt rows remain evidence
    row = existing or QuestionAnswer(application_id=application_id, question=q.question[:2000],
                                     normalized_question=nq)
    row.field_type = q.field_type
    row.options = [o for o in q.options][:60]
    row.required = q.required
    row.answer = a.value
    row.confidence = round(a.confidence, 3)
    row.source = a.source
    row.needs_review = a.needs_review
    row.note = (a.note or "")[:1000]
    row.category = (a.category or "")[:32]
    row.mode = (a.mode or "")[:24]
    row.sources = list(dict.fromkeys(a.sources or []))[:20]
    row.verified = a.verified
    if existing is None:
        s.add(row)
    s.flush()
    return row


_SPECIFICITY = {"job": 0, "company": 1, "portal": 2, "global": 3}


def title_key(title: str) -> str:
    """A job title as a saved-answer key (case, punctuation and spacing do not matter)."""
    return re.sub(r"[^a-z0-9+#]+", " ", (title or "").lower()).strip()[:255]


def _applies(row: AnswerMemory, company: str, portal: str, job_key: str) -> bool:
    scope = row.scope or "global"
    if scope == "job":
        return bool(job_key) and (row.job_key or "") == job_key and (row.company or "") == company
    if scope == "company":
        return not row.company or row.company == company
    if scope == "portal":
        return not row.portal or not portal or row.portal == portal
    return scope in {"global", "category"}  # (a wording-independent key is a general answer)


def quarantine_memory(s: Session, row: AnswerMemory, reason: str) -> None:
    """Keep the original value and an immutable snapshot; exclude it from future reuse."""
    if row.status == "quarantined":
        return
    _snapshot_memory(s, row, reason)
    row.status, row.quarantine_reason = "quarantined", reason


def _snapshot_memory(s: Session, row: AnswerMemory, reason: str) -> None:
    from app.models import AnswerMemoryRevision
    if row.id is None:
        s.flush()
    s.add(AnswerMemoryRevision(memory_id=row.id, reason=reason,
          payload={c.name: (v.isoformat() if isinstance(v, datetime) else v)
                   for c in row.__table__.columns if (v := getattr(row, c.name)) is not None}))


def quarantine_invalid_memory(s: Session) -> list[int]:
    from app.answers.memory_policy import invalid_reason, consent_question
    from app.answers.answerer import canonical_key
    quarantined = []
    for row in s.scalars(select(AnswerMemory)):
        reason = invalid_reason(row.question, row.answer)
        if row.scope == "category" and canonical_key(row.question) != row.normalized_question:
            reason = reason or "legacy fact key conflicts with question identity"
        if consent_question(row.question) and (row.scope not in {"company", "job"} or not row.company):
            reason = reason or "consent requires an explicit employer/job scope"
        if reason and row.status != "quarantined":
            quarantine_memory(s, row, reason)
            quarantined.append(row.id)
    return quarantined


def lookup_memory(s: Session, normalized_question: str, *, company: str | None = None, portal: str = "",
                  title: str = "", count_use: bool = True):
    """Your saved answer for this question: exact wording first, then a close paraphrase (same meaning).

    A question may hold one answer per reuse scope. With ``company`` given (the job being applied to), the most
    specific answer that applies is returned - this job, then this employer, then this portal, then your general
    one. Without it every saved answer for the question is returned and the caller chooses (see Answerer._memory)."""
    from rapidfuzz import fuzz

    from app.answers.answerer import MemoryHit, _norm_company

    plain = AnswerMemory.scope != "category"
    rows = list(s.scalars(select(AnswerMemory).where(AnswerMemory.normalized_question == normalized_question, plain)))
    if not rows:
        row = s.scalar(select(AnswerMemory).where(AnswerMemory.normalized_question == normalized_question))
        rows = [row] if row is not None else []  # a wording-independent key ('skill years: mongodb')
    if not rows and len(normalized_question) >= 12:
        best, best_score = None, 0
        for cand in s.scalars(select(AnswerMemory).where(plain)):
            # Similar wording is not equivalent meaning: Java and JavaScript, or current and expected salary,
            # can have almost identical token scores. Known facts must have the same semantic key.
            from app.answers.answerer import canonical_key
            from app.answers.intent import classify

            key, candidate_key = canonical_key(normalized_question), canonical_key(cand.normalized_question)
            if key != candidate_key or (key is None and
                    classify(normalized_question).category != classify(cand.normalized_question).category):
                continue
            if key is None:  # unknown semantics cannot be established by edit distance alone
                continue
            if key.startswith("skill years: "):
                continue  # the keyed answerer converts years/months; fuzzy raw text would bypass that conversion
            score = fuzz.token_set_ratio(normalized_question, cand.normalized_question)
            lengths = sorted([len(normalized_question), len(cand.normalized_question)])
            if score > best_score and lengths[0] / max(lengths[1], 1) >= 0.6:
                best, best_score = cand, score
        if best is not None and best_score >= 93:
            rows = list(s.scalars(select(AnswerMemory).where(
                AnswerMemory.normalized_question == best.normalized_question, plain)))
    if not rows:
        return None
    from app.answers.memory_policy import invalid_reason, usable
    valid = []
    for row in rows:
        reason = invalid_reason(row.question, row.answer)
        from app.answers.answerer import canonical_key
        if row.scope == "category" and canonical_key(row.question) != row.normalized_question:
            reason = reason or "legacy fact key conflicts with question identity"
        if reason:
            quarantine_memory(s, row, reason)
        if usable(row.question, row.answer, status=row.status or "active", updated_at=row.updated_at,
                  expires_at=row.expires_at, category=row.category or ""):
            valid.append(row)
    rows = valid
    if not rows:
        return None
    rows.sort(key=lambda r: _SPECIFICITY.get(r.scope or "global", 3))

    def hit(r: AnswerMemory):
        return MemoryHit(answer=r.answer, question=r.question, scope=r.scope or "global", company=r.company or "",
                         portal=r.portal or "", job_key=r.job_key or "", status=r.status or "active",
                         updated_at=r.updated_at, expires_at=r.expires_at, provenance=r.provenance or {})

    if company is None:
        return hit(rows[0]) if len(rows) == 1 else [hit(r) for r in rows]
    row = next((r for r in rows if _applies(r, _norm_company(company), portal, title_key(title))), None)
    if row is None:
        return None
    if count_use:
        row.times_used = (row.times_used or 0) + 1
    return hit(row)


def remember_answer(s: Session, question: str, answer: str, *, category: str = "", company: str = "",
                    portal: str = "", title: str = "", scope: str = "auto") -> AnswerMemory:
    """Save your answer with its reuse scope.

    ``scope="auto"``: employer-specific questions (why this company, a dated interview slot...) for that employer,
    questions naming a job portal for that portal, everything else for every future form. An explicit scope
    ("global" | "portal" | "company" | "job") is your choice and wins. Each scope keeps its own answer, so an
    answer given for one employer or job never replaces your general one. A general answer is also kept under a
    wording-independent key when the question has one ('skill years: mongodb', 'fact: date of birth'), so every
    phrasing of it is answered."""
    from app.answers.answerer import _norm_company, canonical_key, memory_scope
    from app.answers.intent import classify

    nq = normalize_question(question)
    category = category or classify(question).category.value
    auto_scope, _key = memory_scope(category, question, company, portal)
    scope = auto_scope if scope == "auto" else scope
    if scope in {"company", "job"} and not _norm_company(company):
        scope = "global"  # nothing to tie it to
    if scope == "job" and not title_key(title):
        scope = "company"
    if scope == "portal" and not portal:
        scope = "global"
    row = _upsert_memory(s, nq, question, answer, scope=scope,
                         company=_norm_company(company) if scope in {"company", "job"} else "",
                         portal=portal if scope == "portal" else "", job_key=title_key(title) if scope == "job" else "")
    from app.answers.memory_policy import consent_question, invalid_reason, lifetime, value_kind
    row.category = category
    row.fact_kind = value_kind(question, category)
    row.provenance = {"source": "user", "question": question, "portal": portal,
                      "company": _norm_company(company), "confirmed_at": utcnow().isoformat()}
    ttl = lifetime(question, category)
    row.expires_at = utcnow() + ttl if ttl else None
    reason = invalid_reason(question, answer)
    if consent_question(question) and (scope not in {"company", "job"} or not _norm_company(company)):
        reason = "consent requires an explicit employer/job scope"
    if reason:
        quarantine_memory(s, row, reason)
        if scope == "global" and (key := canonical_key(question)):
            old_key = s.scalar(select(AnswerMemory).where(AnswerMemory.normalized_question == key,
                                                         AnswerMemory.scope == "category"))
            if old_key is not None and old_key.question == question:
                quarantine_memory(s, old_key, "source answer is quarantined")
        return row
    key = canonical_key(question)
    if key and scope == "global":
        value = answer
        if key.startswith("skill years: "):
            from app.answers.memory_policy import exact_years
            years = exact_years(answer, question)
            value = f"{years:g}" if years is not None else ""
            if years is None:
                old_key = s.scalar(select(AnswerMemory).where(AnswerMemory.normalized_question == key,
                                                             AnswerMemory.scope == "category"))
                if old_key is not None:
                    quarantine_memory(s, old_key, "exact tenure replaced with a range or unresolved duration")
        if value:
            krow = _upsert_memory(s, key, question, value, scope="category")
            krow.category = "EXPERIENCE" if key.startswith("skill years: ") else category
            krow.fact_kind, krow.expires_at, krow.provenance = row.fact_kind, row.expires_at, row.provenance
    s.flush()
    return row


def update_memory(s: Session, row: AnswerMemory, answer: str) -> AnswerMemory:
    """Correct a saved answer: the corrected value replaces the old one everywhere that answer was reused from
    (the row itself and its wording-independent key)."""
    from app.answers.answerer import canonical_key

    return remember_answer(s, row.question, answer, category=row.category or "", company=row.company or "",
                           portal=row.portal or "", title=row.job_key or "", scope=row.scope or "global")


def forget_memory(s: Session, row: AnswerMemory) -> None:
    """Delete a saved answer, together with the wording-independent key that was saved from it."""
    from app.answers.answerer import canonical_key

    if (row.scope or "global") == "global" and (key := canonical_key(row.question)):
        krow = s.scalar(select(AnswerMemory).where(AnswerMemory.normalized_question == key,
                                                   AnswerMemory.scope == "category"))
        if krow is not None and krow.id != row.id and krow.question == row.question:
            s.delete(krow)
    s.delete(row)
    s.flush()


def _upsert_memory(s: Session, nq: str, question: str, answer: str, *, scope: str = "global", company: str = "",
                   portal: str = "", job_key: str = "") -> AnswerMemory:
    row = s.scalar(select(AnswerMemory).where(
        AnswerMemory.normalized_question == nq, AnswerMemory.scope == scope, AnswerMemory.company == company,
        AnswerMemory.portal == portal, AnswerMemory.job_key == job_key))
    if row is None:
        row = AnswerMemory(normalized_question=nq, question=question, answer=answer, scope=scope, company=company,
                           portal=portal, job_key=job_key)
        s.add(row)
    else:
        _snapshot_memory(s, row, "user corrected saved answer")
        row.answer, row.question = answer, question
        row.status, row.quarantine_reason = "active", ""
        row.updated_at = utcnow()
    return row


def memory_lookup_fn():
    """A lookup callable for the Answerer that opens its own short session."""

    def lookup(nq: str, company: str | None = None, portal: str = "", title: str = ""):
        with session_scope() as s:
            return lookup_memory(s, nq, company=company, portal=portal, title=title)

    return lookup


def applications_since(s: Session, since: datetime) -> int:
    return s.scalar(select(func.count(Application.id)).where(
        Application.applied_at.is_not(None), Application.applied_at >= since)) or 0
