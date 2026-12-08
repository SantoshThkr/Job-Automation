"""Job matcher: deterministic rules first, then (optionally) the local AI for viable candidates.

The AI can refine the score and resolve MANUAL_REVIEW cases, but it can never override a hard
blocker (excluded keyword, experience gap, location, ...). Without Ollama the rules decide alone.
"""

from __future__ import annotations

import logging

from pydantic import ValidationError

from app.ai.job_assistant import AIResponseError, AIUnavailable, JobAssistant, JobUnderstanding
from app.matching.analyzer import JobInput, analyze_job
from app.matching.rules import MatchResult, evaluate_rules, preferences_rev
from app.models import Decision
from app.matching.revisions import revisions
from app.profile import Profile
from app.resumes import rank_resumes

log = logging.getLogger(__name__)

AI_WEIGHT = 0.3
AI_MIN_CONFIDENCE = 0.6
AI_DECISIVE_CONFIDENCE = 0.75


# flags that say "the rules could not tell" - the only ones the model's reading of the description may settle
AI_MAY_RESOLVE = ("Unclear role title", "Few recognizable skills", "Very short job description",
                  "No clear frontend/backend signal")


class JobMatcher:
    def __init__(self, profile: Profile, assistant: JobAssistant | None = None) -> None:
        self.profile = profile
        self.assistant = assistant

    def evaluate_rules_only(self, job: JobInput) -> MatchResult:
        result = evaluate_rules(self.profile, job, analyze_job(job))
        result.profile_rev = preferences_rev(self.profile)
        self._attach_resume(result, job)
        result.revisions = revisions(self.profile, job)
        return result

    async def evaluate(self, job: JobInput, use_ai: bool | None = None) -> MatchResult:
        result = evaluate_rules(self.profile, job, analyze_job(job))
        m = self.profile.matching
        want_ai = m.use_ai if use_ai is None else use_ai
        if want_ai and self.assistant is not None and not result.blockers:
            await self._apply_ai(job, result)
        elif want_ai and result.blockers:
            result.ai = {"used": False, "reason": "hard blocker - AI not needed"}
        elif want_ai:
            result.ai = {"used": False, "reason": "Ollama assistant unavailable - rules only"}
        else:
            result.ai = {"used": False, "reason": "AI disabled for matching"}
        if result.ai is None:
            result.ai = {"used": False, "reason": "rules were decisive"}
        result.profile_rev = preferences_rev(self.profile)
        self._attach_resume(result, job)
        result.revisions = revisions(self.profile, job)
        return result

    async def _apply_ai(self, job: JobInput, result: MatchResult) -> None:
        assert self.assistant is not None
        if not await self.assistant.available():
            result.ai = {"used": False, "reason": getattr(getattr(self.assistant, "provider", None), "paused", "") or "Ollama unavailable - rules only"}
            return
        try:
            u = await self.assistant.understand_job(self.profile, job)
        except (AIUnavailable, AIResponseError) as exc:
            log.warning("AI job analysis failed: %s", exc)
            result.ai = {"used": False, "reason": f"AI failed: {exc}"}
            return

        self._apply_understanding(result, u)

    def _apply_understanding(self, result: MatchResult, u: JobUnderstanding) -> None:
        info = {"used": True, **u.model_dump()}
        result.ai = info
        rules_ratio = result.frontend_ratio  # what the description itself shows, before the model's opinion
        if u.confidence < AI_MIN_CONFIDENCE:
            info["effect"] = "ignored (low confidence)"
            return

        m = self.profile.matching
        rule_score = result.rule_score
        result.score = round((1 - AI_WEIGHT) * rule_score + AI_WEIGHT * u.relevance_score, 1)
        if result.frontend_ratio is not None:
            result.frontend_ratio = round(0.6 * result.frontend_ratio + 0.4 * u.frontend_percentage / 100, 2)
        else:
            result.frontend_ratio = round(u.frontend_percentage / 100, 2)

        before = result.decision
        decisive = u.confidence >= AI_DECISIVE_CONFIDENCE
        title_unclear = result.analysis.get("title_category") in {"generic", "other", "fullstack"}
        if before == Decision.APPLY:
            if decisive and u.recommendation == "SKIP":
                result.decision = Decision.MANUAL_REVIEW.value
                result.flags.append(f"AI disagrees with rules: {u.summary or 'not a fit'}")
            elif decisive and u.recommendation == "MANUAL_REVIEW" and title_unclear:
                result.decision = Decision.MANUAL_REVIEW.value
                result.flags.append(f"AI is unsure about this role: {u.summary or 'please check'}")
            elif result.score < m.apply_threshold - 5:
                result.decision = Decision.MANUAL_REVIEW.value
        elif before == Decision.MANUAL_REVIEW:
            # The model may settle what the rules could not read (an unclear title, a thin description). It may not
            # overrule what they measured: on 2026-10-13 it had called 145 flagged jobs "frontend, apply" - 54 of
            # them with less than half the description about frontend work ("Forward Deployed Engineer", 15%;
            # "Full Stack Engineer", backend-heavy at 22%) - and they were applied to or parked on questions about
            # distributed systems and full-stack years.
            readable = all(f.startswith(AI_MAY_RESOLVE) for f in result.flags)
            supported_track = bool({"fullstack", "fullstack_ai"} & set(result.analysis.get("requirements", {}).get("tracks", [])))
            frontend_enough = supported_track or (rules_ratio is not None and rules_ratio >= self.profile.job_preferences.min_frontend_ratio)
            if decisive and u.recommendation == "APPLY" and (u.is_frontend_role or supported_track) and readable and frontend_enough \
                    and result.score >= m.apply_threshold - 5:
                result.decision = Decision.APPLY.value
            elif decisive and u.recommendation == "APPLY" and not (readable and frontend_enough):
                info["note"] = "the model's 'apply' was not followed: the rules measured a reason for your review"
            elif decisive and u.recommendation == "SKIP" and result.score < m.apply_threshold:
                result.flags.append(f"Local model recommends review of fit: {u.summary}")
        elif before == Decision.SKIP:
            if result.score >= m.skip_threshold and u.recommendation != "SKIP":
                result.decision = Decision.MANUAL_REVIEW.value
        info["effect"] = f"{before} -> {result.decision}" if before != result.decision else "confirmed"
        result.reasons.append(f"AI: {u.summary} (relevance {u.relevance_score}, "
                              f"frontend {u.frontend_percentage}%, confidence {u.confidence:.2f})")

    def _attach_resume(self, result: MatchResult, job: JobInput) -> None:
        result.resume_comparison = rank_resumes(self.profile, result.resume_category or result.category,
                                                list(result.analysis["skills"]), result.analysis["required_skills"], job=job, analysis=result.analysis)
        best = result.resume_comparison[0] if result.resume_comparison else None
        ready = next((r for r in result.resume_comparison if r.get("adequate") and not r.get("conflicts")), None)
        eligible = result.decision == Decision.APPLY.value
        result.resume_id = ready["id"] if eligible and ready else None
        result.resume_adequacy = {"candidate_eligibility": result.decision,
            "target_category": best.get("target_category") if best else None,
            "adequate": bool(best and best.get("adequate")),
            "coverage_gaps": best.get("coverage_gaps", []) if best else ["No readable resume content"],
            "conflicts": best.get("conflicts", []) if best else [],
            "diagnostic_resume_id": best["id"] if best else None,
            "document_status": "ADEQUATE" if ready else "NO_ADEQUATE_RESUME",
            "readiness_status": "NOT_APPLICABLE" if result.decision == Decision.SKIP.value else
                "ELIGIBILITY_REVIEW" if not eligible else "READY" if ready else "NO_ADEQUATE_RESUME",
            "application_ready": bool(eligible and ready),
            "submission_authorized": False}

def preparation_match(matcher: JobMatcher, stored_job, job: JobInput) -> MatchResult:
    """Recheck current rules and reuse verified matching inputs without repeating inference."""
    result = matcher.evaluate_rules_only(job)
    cached = getattr(stored_job, "match_details", None) or {}
    ai = cached.get("ai") or {}
    if ai.get("used") is not True or result.blockers:
        return result
    saved = cached.get("revisions") or {}
    # Discovery fingerprints the persisted ORM row; dashboard reevaluation fingerprints JobInput.
    expected = result.revisions
    if any(saved.get(key) != value for key, value in expected.items() if key != "jd"):
        return result
    if saved.get("jd") != expected["jd"] and saved.get("jd") != revisions(matcher.profile, stored_job)["jd"]:
        return result
    try:
        understanding = JobUnderstanding.model_validate(ai)
    except ValidationError:
        return result
    matcher._apply_understanding(result, understanding)
    matcher._attach_resume(result, job)
    return result
