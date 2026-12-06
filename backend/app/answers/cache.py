"""Reuse accepted generated text without promoting model output into candidate facts."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from app.answers.question_bank import Answer, QuestionContext, normalize_question
from app.db import session_scope
from app.matching.posting import local_tz
from app.models import GeneratedAnswer, utcnow
from app.profile import Profile


class VerifiedAnswerCache:
    """Exact question/control/job context, full profile revision, and one-day freshness.

    A form accepting a value verifies the interaction, not the truth of an AI inference. The original grounded
    source/mode/confidence remain attached; these rows never enter the user-maintained fact memory.
    """

    def __init__(self, profile: Profile):
        self._profile = profile
        self.profile_rev = hashlib.sha256(profile.model_dump_json().encode()).hexdigest()

    def key(self, ctx: QuestionContext) -> str:
        context = asdict(ctx)
        context["question"] = normalize_question(ctx.question)
        from app.answers.intent import classify, Category
        intent = classify(ctx.question, field_type=ctx.field_type, options=ctx.options)
        if intent.category in {Category.TECHNICAL_EXPERIENCE, Category.PROJECT_EXPERIENCE, Category.ABOUT,
                               Category.STRENGTHS}:
            if intent.category == Category.TECHNICAL_EXPERIENCE and len(intent.skill_focus) == 1:
                # Only plain experience summaries are paraphrases; preserve extra constraints in all other questions.
                simple = re.sub(r"^(?:please\s+)?(?:describe|explain|tell\s+(?:us|me)\s+about|share)\s+(?:your\s+)?", "", context["question"])
                if re.fullmatch(r"[\w.+# -]+ experience\.?", simple) and len(simple.split()) <= 5:
                    context["question"] = "technical experience: " + intent.skill_focus[0].lower()
            context["portal"] = ""  # same question/control/job evidence may be reused across portals
        from app.answers.knowledge import CandidateKnowledge
        context["evidence_revision"] = hashlib.sha256(CandidateKnowledge(self._profile).corpus().encode()).hexdigest()
        context["profile_rev"] = self.profile_rev
        context["day"] = datetime.now(local_tz()).date().isoformat()  # date derivations change with the local day
        return hashlib.sha256(json.dumps(context, sort_keys=True, default=str).encode()).hexdigest()

    def lookup(self, ctx: QuestionContext) -> Answer | None:
        with session_scope() as s:
            row = s.scalar(select(GeneratedAnswer).where(GeneratedAnswer.context_key == self.key(ctx),
                                                        GeneratedAnswer.expires_at > utcnow()))
            if row is None:
                return None
            row.times_used += 1
            data = dict(row.payload)
        # A new form must be checked again; the old form's validation is never copied to it.
        data["verified"] = None
        data["note"] = f"Reused accepted {data.get('mode', 'generated')} answer; {data.get('note', '')}"
        return Answer(**data)

    def save(self, ctx: QuestionContext, answer: Answer) -> None:
        from app.answers.memory_policy import consent_question, invalid_reason
        if consent_question(ctx.question) or invalid_reason(ctx.question, answer.value or ""):
            return
        if (answer.verified is not True or answer.needs_review or not answer.value or answer.confidence < 0.75
                or answer.mode not in {"ai_generated", "composed", "ai_derived"} or not answer.sources):
            return
        now = utcnow()
        with session_scope() as s:
            s.execute(delete(GeneratedAnswer).where(GeneratedAnswer.expires_at <= now))
            key = self.key(ctx)
            row = s.scalar(select(GeneratedAnswer).where(GeneratedAnswer.context_key == key))
            if row is None:
                s.add(GeneratedAnswer(context_key=key, profile_rev=self.profile_rev, payload=asdict(answer),
                                      expires_at=now + timedelta(days=1)))
