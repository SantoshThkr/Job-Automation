"""Validation and freshness policy for user facts, distinct from generated-response cache."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta

from app.answers.question_bank import normalize_question


def consent_question(question: str) -> bool:
    return bool(
        re.search(
            r"\b(?:agree|consent|acknowledge|accept|certify|authori[sz]e)\b|privacy|terms\s+(?:and|&|of\s+(?:service|use))|newsletter|"
            r"(?:text|sms|email).{0,40}(?:updates|openings|marketing)|\bwilling\b.{0,60}\b(?:drug|background|bond|non[ -]?compete)\b",
            question,
            re.IGNORECASE,
        )
    )


def value_kind(question: str, category: str = "") -> str:
    if consent_question(question):
        return "company_consent"
    if category in {"WHY_COMPANY", "WHY_ROLE", "WHY_HIRE", "COVER_LETTER"}:
        return "company_response"
    if re.search(
        r"ctc|salary|compensation|notice|joining|join\b|availability|interview|currently|employment\s+status|reason\s+for\s+change|shifts?|preferred|willing|comfortable|open\s+to",
        question,
        re.IGNORECASE,
    ):
        return "changing"
    if re.search(r"years?|months?|how\s+long", question, re.IGNORECASE):
        return "experience"
    return "permanent"


def lifetime(question: str, category: str = "") -> timedelta | None:
    kind = value_kind(question, category)
    if kind == "company_consent":
        return timedelta(days=30)
    if kind == "changing":
        return timedelta(
            days=1 if re.search(r"interview|joining|start\s+date|availability", question, re.IGNORECASE) else 30
        )
    if kind == "experience":
        return timedelta(days=90)
    return None


def exact_years(answer: str, question: str = "") -> float | None:
    # Never convert a range, threshold or approximate claim into an exact point value.
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(years?|yrs?|months?)?\s*", answer or "", re.IGNORECASE)
    if not m:
        return None
    value = float(m[1])
    unit = (m[2] or "").lower()
    months = unit.startswith("month") or (not unit and bool(re.search(r"\bmonths?\b", question, re.IGNORECASE)))
    value = value / 12 if months else value
    return value if math.isfinite(value) and 0 <= value <= 80 else None


def invalid_reason(question: str, answer: str) -> str:
    q = normalize_question(re.sub(r"[^\w\s]", " ", question or ""))
    a = normalize_question(re.sub(r"[^\w\s]", " ", answer or ""))
    if not a:
        return "empty answer"
    if q == a:
        return "answer repeats its question"
    if re.fullmatch(r"(?:your[ _].*|todo|tbd|unknown|not sure|insert .*|<.*>|\[.*\])", answer.strip(), re.IGNORECASE):
        return "placeholder or unresolved value"
    if re.search(r"how many|how long|years? of experience", question, re.IGNORECASE):
        if re.fullmatch(r"(?:nan|[-+]?inf(?:inity)?|-\d+(?:\.\d+)?)", answer.strip(), re.IGNORECASE):
            return "invalid numeric duration"
        if re.fullmatch(r"\d+(?:\.\d+)?", answer.strip()) and exact_years(answer, question) is None:
            return "duration outside valid range"
    return ""


def usable(
    question: str,
    answer: str,
    *,
    status: str = "active",
    updated_at: datetime | None = None,
    expires_at: datetime | None = None,
    category: str = "",
    now: datetime | None = None,
) -> bool:
    if status != "active" or invalid_reason(question, answer):
        return False
    now = now or datetime.now(UTC).replace(tzinfo=None)

    def naive(d):
        return d.astimezone(UTC).replace(tzinfo=None) if d and d.tzinfo else d

    expiry = naive(expires_at)
    ttl = lifetime(question, category)
    if expiry is None and updated_at and ttl:
        expiry = naive(updated_at) + ttl
    # Legacy changing facts without a timestamp cannot be treated as refreshed user decisions.
    if ttl and updated_at is None and expires_at is None:
        return False
    return expiry is None or expiry > naive(now)


def experience_option_scale(question: str, options: list[str]) -> float:
    """Options use months while the underlying numeric fact remains years."""
    joined = " ".join(options).lower()
    return (
        1 / 12
        if "year" not in joined and ("month" in joined or re.search(r"\bmonths?\b", question, re.IGNORECASE))
        else 1.0
    )
