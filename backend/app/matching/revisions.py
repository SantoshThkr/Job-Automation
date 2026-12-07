"""Explicit, content-addressed eligibility cache keys; no database or global cache purge."""
from __future__ import annotations
import hashlib
import json
from dataclasses import asdict
from app.candidate import CandidateEvidence, document_digest

MATCHING_RULE_REVISION = "diagnostic-fixes-2026-12-07-1"

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()

def revisions(profile, job, window=None):
    from app.matching.posting import posted_of, verdict, listing_closed
    result = {
        "rules": MATCHING_RULE_REVISION,
        "evidence": CandidateEvidence(profile).revision(),
        "jd": digest({k: getattr(job, k, None) for k in (
            "title", "company", "description", "location", "skills", "experience_text", "salary_text")}),
        "resumes": digest([(r.id, str(r.absolute_path), document_digest(r.absolute_path)) for r in profile.resumes]),
        "settings": digest({"matching": profile.matching.model_dump(), "preferences": profile.job_preferences.model_dump()}),
    }
    if window is not None:
        result["recency"] = digest({"window": asdict(window), "posted": str(posted_of(job)),
                                    "verdict": verdict(posted_of(job), window)[0], "closed": listing_closed(job)})
    return result

def valid(profile, job, window):
    details = job.match_details or {}
    return (bool(job.decision) and job.decision == details.get("decision")
            and job.match_score == details.get("score") and job.resume_id == details.get("resume_id")
            and (job.status != "QUEUED" or job.decision == "APPLY")
            and details.get("revisions") == revisions(profile, job, window))
