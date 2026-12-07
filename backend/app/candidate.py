"""Shared, bounded candidate evidence projection over the existing profile and fact memory.

No new database or inference. Source assertions, scope, uncertainty and explicit negatives
remain distinct; document/role dates never establish exact technology tenure.
"""

from __future__ import annotations

import hashlib
import json
import re
import calendar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from app.profile import CandidateFact, Profile

_ALIASES = {
    "react.js": "React",
    "reactjs": "React",
    "react": "React",
    "nextjs": "Next.js",
    "next.js": "Next.js",
    "nodejs": "Node.js",
    "node.js": "Node.js",
    "node js": "Node.js",
    "express.js": "Express",
    "expressjs": "Express",
    "genai": "Generative AI",
    "llm": "Generative AI",
    "generative ai": "Generative AI",
    "ai agents": "AI Agents",
    "multi-agent": "AI Agents",
    "ai chat ui": "AI Chat UI",
    "generative ai ui": "AI Chat UI",
    "llm ui": "AI Chat UI",
    "c#": ".NET",
    "dotnet": ".NET",
    ".net": ".NET",
    "ci/cd": "CI/CD",
    "k8s": "Kubernetes",
    "service workers": "Service Workers",
    "service worker": "Service Workers",
    "offline support": "Offline Support",
    "push notifications": "Push Notifications",
    "claude chat": "Claude AI",
    "claude ai": "Claude AI",
    "html5": "HTML",
    "hooks": "React Hooks",
    "postgresql": "PostgreSQL",
    "postgres": "PostgreSQL",
    "mysql": "MySQL",
    "ms sql": "SQL Server",
    "sql server": "SQL Server",
}


@lru_cache(maxsize=512)
def identity(topic: str) -> str:
    raw = re.sub(r"\s+", " ", topic).strip()
    from app.matching.skills import all_skills

    return _ALIASES.get(raw.lower(), next((d.name for d in all_skills() if d.name.casefold() == raw.casefold()), raw))


@dataclass(frozen=True)
class Duration:
    minimum: float
    maximum: float | None
    source: str
    scope: str
    approximate: bool = False

    @property
    def exact(self):
        return self.maximum is not None and self.minimum == self.maximum and not self.approximate


class CandidateEvidence:
    def __init__(self, profile: Profile, extra_facts=(), now: datetime | None = None):
        self.profile = profile
        self.now = now or datetime.now(UTC)
        self.facts = [*profile.candidate_facts, *saved_duration_facts(), *extra_facts]

    def engagement(self):
        """Only a current explicit arrangement establishes freelance/permanent status."""
        f = self.fact("employment.engagement_type", "employment")
        return f.value if f else None

    def documented_chronology(self, today=None):
        """Union supported intervals using bounds for month-only dates, never guessed exact days.

        This diagnostic does not replace reported discipline/technology durations.
        Permanent totals exclude roles whose employment type has never been confirmed.
        """
        today = today or self.now.date()
        def bounds(value, ongoing=False):
            if value.lower() in {"present", "current", "now"} or ongoing and not value:
                return today, today
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                d = date.fromisoformat(value); return d, d
            if re.fullmatch(r"\d{4}-\d{2}", value):
                y, m = map(int, value.split("-"))
                return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
            raise ValueError("Unsupported date precision")
        def days(intervals):
            total = 0; end = None
            for start, stop in sorted(intervals):
                if stop < start: continue
                if end is None or start > end:
                    total += (stop-start).days; end = stop
                elif stop > end:
                    total += (stop-end).days; end = stop
            return total
        roles=[]; invalid=[]
        for w in self.profile.professional.work_history:
            try:
                start=bounds(w.start); stop=bounds(w.end, True)
                # Inclusive working-day endpoints; starts retain their actual known precision.
                lo=(start[1], min(stop[0], today)+timedelta(days=1))
                hi=(start[0], min(stop[1], today)+timedelta(days=1))
                if hi[1] < hi[0]: raise ValueError("Invalid interval")
                roles.append((w,lo,hi))
            except ValueError: invalid.append(w.company)
        result={"as_of":today.isoformat(),"method":"Union of inclusive supported intervals; month-only dates are bounds, not asserted days", "invalid_roles":invalid}
        for category in ["professional", "permanent", "freelance", "unspecified"]:
            subset=[r for r in roles if category=="professional" or r[0].employment_type==category]
            low=days([r[1] for r in subset]); high=days([r[2] for r in subset])
            result[category]={"minimum_days":low,"maximum_days":high,"minimum_years":low/365.25,"maximum_years":high/365.25,
                              "companies":[r[0].company for r in subset]}
        result["uncovered_gaps"]=[]
        frontier=None
        for role in sorted(roles,key=lambda r:r[2][0]):
            if frontier and frontier[2][1] < role[2][0]:
                result["uncovered_gaps"].append({"after":frontier[0].end,"before":role[0].start})
            if frontier is None or role[2][1] > frontier[2][1]: frontier=role
        return result

    def current(self, fact):
        if fact.verification != "confirmed":
            return False
        try:
            expiry = datetime.fromisoformat(fact.expires_at) if fact.expires_at else None
            if expiry is None and fact.key.startswith("experience.") and fact.confirmed_at:
                expiry = datetime.fromisoformat(fact.confirmed_at) + timedelta(days=90)
            if expiry and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            return expiry is None or expiry > self.now
        except ValueError:
            return False

    def records(self, key, scope=None):
        # Multiple disagreeing current confirmations remain a conflict; caller must resolve explicitly.
        return [f for f in self.facts if f.key.casefold() == key.casefold() and (scope is None or f.scope == scope)]

    def fact(self, key, scope=None):
        records = self.records(key, scope)
        active = [f for f in records if self.current(f)]
        signatures = {(str(f.value), f.minimum, f.maximum, f.unit, f.level, f.approximate) for f in active}
        if len(signatures) == 1:
            return active[0]

        # A later explicit confirmation is an update; equally current contradictions remain unresolved.
        def timestamp(f):
            try:
                dt = datetime.fromisoformat(f.confirmed_at)
                return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
            except ValueError:
                return datetime.min.replace(tzinfo=UTC)

        dated = sorted(active, key=timestamp, reverse=True)
        if len(dated) > 1 and timestamp(dated[0]) > timestamp(dated[1]):
            return dated[0]
        return None

    def duration(self, topic, scope="professional"):
        topic = identity(topic)
        records = self.records("experience." + topic, scope)
        if records:
            fact = self.fact("experience." + topic, scope)
            if fact is None or fact.minimum is None:
                return None
            scale = 1 / 12 if fact.unit == "months" else 1
            return Duration(
                fact.minimum * scale,
                None if fact.maximum is None else fact.maximum * scale,
                "candidate_facts:" + fact.key + "; " + fact.source,
                scope,
                fact.approximate,
            )
        denial = self.fact("skill." + topic, "professional")
        if scope == "professional" and denial and denial.value is False:
            return Duration(0, 0, "explicit no professional experience; " + denial.source, scope)
        # Legacy explicit numbers/ranges stay usable; only date-based inference is removed.
        if scope != "professional":
            return None
        for name, years in self.profile.skills.years.items():
            if identity(name).casefold() == topic.casefold() and years is not None:
                return Duration(years, years, "skills.years:" + name, scope)
        axis = {"overall": "overall", "frontend": "frontend", "backend": "backend", "fullstack": "fullstack"}.get(
            topic.lower()
        )
        if axis and axis in self.profile.professional.experience_ranges:
            f = self.profile.professional.experience_ranges[axis]
            return Duration(f.minimum, f.maximum, f.source, scope, f.approximate)
        if axis in {"overall", "frontend"}:
            years = (
                self.profile.professional.total_experience_years
                if axis == "overall"
                else self.profile.professional.relevant_experience_years
            )
            if years is not None:
                return Duration(years, years, "professional." + axis + "_experience_years", scope)
        return None

    def usage(self, topic, scope="professional", level="hands_on"):
        """True, False or unknown. Familiarity cannot establish hands-on/production/ownership."""
        topic = identity(topic)
        records = self.records("skill." + topic, scope)
        if records:
            fact = self.fact("skill." + topic, scope)
            if fact is None:
                return None
            if fact.value is False:
                return False
            levels = {"familiarity": 0, "hands_on": 1, "production": 2, "ownership": 3, "leadership": 4}
            return True if fact.value is True and levels.get(fact.level, 0) >= levels.get(level, 1) else None
        if level == "hands_on" and self.duration(topic, scope) is not None:
            return self.duration(topic, scope).minimum > 0
        if scope == "professional" and level == "hands_on":
            # Explicit general hands-on capability is useful for ordinary skill questions, not professional scope.
            if any(
                identity(t).casefold() == topic.casefold()
                for w in self.profile.professional.work_history
                for t in w.technologies
            ):
                return True
            return None
        return None

    def confirmed_skills(self, scope="professional"):
        out = set()
        for f in self.facts:
            if f.key.startswith("experience.") and self.duration(f.key[11:], scope):
                out.add(identity(f.key[11:]))
            if f.key.startswith("skill.") and self.usage(f.key[6:], scope) is True:
                out.add(identity(f.key[6:]))
        return out

    def denied_skills(self, scope="professional"):
        return {
            identity(f.key[6:])
            for f in self.facts
            if f.key.startswith("skill.") and self.usage(f.key[6:], scope) is False
        }

    def revision(self):
        # Full profile plus document bytes: includes ranges, negatives, degree content and scope/freshness.
        documents = []
        for r in self.profile.resumes:
            path = r.absolute_path
            documents.append((r.id, document_digest(path)))
        return _revision(self.profile.model_dump_json(), tuple(f.model_dump_json() for f in self.facts),
                         tuple(documents), tuple(self.current(f) for f in self.facts))


@lru_cache(maxsize=8)
def _revision(profile_json, fact_json, documents, current_states):
    # Keys still inspect nested edits, document changes, saved memory and expiry on every call.
    # Reconstruct the original canonical payload so existing revision/cache keys remain identical.
    data = {"profile": json.loads(profile_json), "facts": [json.loads(f) for f in fact_json],
            "documents": documents, "current_states": current_states}
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


@lru_cache(maxsize=24)
def _digest(path, mtime, size):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def document_digest(path):
    try:
        st = path.stat()
        return _digest(str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return "missing"


def saved_duration_facts():
    """Read-only snapshot of explicit user-confirmed, globally reusable duration answers.

    Form acceptance and historical QA are never fact verification. Legacy rows without
    user provenance, employer answers, malformed values and expired/quarantined rows are excluded.
    """
    from app.config import get_settings

    try:
        url = get_settings().database_url
        if not url.startswith("sqlite:///"):
            return []
        path = Path(url.removeprefix("sqlite:///")).resolve()
        if not path.is_file():
            return []
        stamps = tuple(
            (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in [path, Path(str(path) + "-wal")]
        )
        return list(_saved_durations(str(path), stamps))
    except (OSError, ValueError):
        return []


@lru_cache(maxsize=8)
def _saved_durations(path, stamps):
    import sqlite3

    try:
        with sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True) as c:
            c.row_factory = sqlite3.Row
            rows = list(
                c.execute(
                    "SELECT * FROM answer_memory WHERE status='active' AND scope IN ('category','global') AND (normalized_question LIKE 'skill years: %' OR fact_kind='experience')"
                )
            )
    except sqlite3.Error:
        return ()
    result = []
    for row in rows:
        try:
            p = json.loads(row["provenance"] or "{}")
        except (ValueError, TypeError):
            continue
        if p.get("source") != "user":
            continue
        if row["scope"] == "category":
            topic = identity(row["normalized_question"].removeprefix("skill years: "))
        else:
            from app.answers.intent import question_skills

            names = question_skills(row["question"])
            if len(names) != 1:
                continue
            topic = identity(names[0])
        value = re.fullmatch(
            r"\s*(?:about\s+|approximately\s+)?(\d+(?:\.\d+)?)\s*(?:(?:[-–]|to)\s*(\d+(?:\.\d+)?))?\s*(years?|yrs?|months?)?\s*",
            row["answer"] or "",
            re.IGNORECASE,
        )
        if not value:
            continue
        lo = float(value[1])
        hi = float(value[2]) if value[2] else lo
        if hi < lo or hi > 80:
            continue
        from app.answers.intent import question_skills

        requested = question_skills(row["question"])
        if len(requested) != 1 or identity(requested[0]).casefold() != topic.casefold():
            continue
        scope = (
            "personal"
            if re.search(r"personal|hobby", row["question"], re.IGNORECASE)
            else "production"
            if re.search(r"production", row["question"], re.IGNORECASE)
            else "professional"
        )
        result.append(
            CandidateFact(
                key="experience." + topic,
                minimum=lo,
                maximum=hi,
                approximate=value[2] is not None,
                unit="months"
                if row["scope"] != "category" and (value[3] or "").lower().startswith("month")
                else "years",
                scope=scope,
                verification="confirmed",
                source="answer_memory:" + str(row["id"]),
                confirmed_at=p.get("confirmed_at") or row["updated_at"],
                expires_at=row["expires_at"] or "",
            )
        )
    return tuple(result)
