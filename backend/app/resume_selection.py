"""Document-content resume suitability, separate from candidate eligibility and authorization."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from functools import lru_cache

from app.answers.resume_evidence import _document
from app.candidate import CandidateEvidence
from app.matching.skills import extract_skills


@lru_cache(maxsize=24)
def _content(path, mtime, size):
    digest, pages = _document(path, mtime, size)
    return digest, "\n".join(pages)


def chronology_conflicts(profile, text):
    """Compare printed month precision with recorded work dates; never derive tenure."""
    text = re.sub(r"\s+", " ", text)
    month = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    conflicts = []
    for role in profile.professional.work_history:
        company = role.company.split()[0] if role.company else ""
        if not company or not role.end or not re.match(r"\d{4}-\d{2}", role.end):
            continue
        printed = re.search(
            re.escape(company) + r"[^|•●]{0,130}?(" + month + r"\s+\d{4})\s*[–—-]\s*(" + month + r"\s+\d{4})",
            text,
            re.IGNORECASE,
        )
        if not printed:
            continue
        end = printed[2].split()
        normalized = datetime.strptime(end[0][:3].title() + " " + end[1], "%b %Y").replace(tzinfo=UTC).strftime("%Y-%m")
        if normalized != role.end[:7]:
            conflicts.append(f"{company} end date {printed[2]} contradicts confirmed {role.end}")
    return conflicts


def rank_documents(profile, job, analysis):
    ev = CandidateEvidence(profile)
    description = analysis.get("requirements", {}).get("scoped_description", job.description)
    duties = analysis.get("requirements", {}).get("duties", [])
    work = "\n".join(duties) or description
    fe = bool(
        re.search(
            r"(?:build|develop|maintain|design|create)\w*[^.\n]{0,100}(?:front.?end|interfaces|\bUI\b|React|Angular|Next.js)",
            work,
            re.IGNORECASE,
        )
    )
    be = bool(
        re.search(
            r"(?:build|develop|maintain|design|own|write)\w*[^.\n]{0,90}(?:backend|back.end|BFF|API servers|Python|FastAPI|Node\.?js|backend services)",
            work,
            re.IGNORECASE,
        )
    )
    ai = bool(
        re.search(
            r"(?:build|develop|design|integrat)\w*[^.\n]{0,100}(?:\bLLMs?\b|\bRAG\b|AI agents?|agentic|GenAI|AI.powered (?:features|applications|chat|interfaces))",
            work,
            re.IGNORECASE,
        )
    )
    category = (
        "fullstack_ai"
        if ai and (be or "fullstack_ai" in analysis.get("requirements", {}).get("tracks", []))
        else "fullstack"
        if be or not fe and "fullstack" in analysis.get("requirements", {}).get("tracks", [])
        else "frontend"
    )
    mandatory = set(analysis.get("required_skills", []))
    # Only responsibilities and required skills influence suitability. Optional mention counts do not.
    focus = mandatory | (set(extract_skills(work)) - set(analysis.get("optional_skills", [])))
    profiles = {}
    ranked = []
    for entry in profile.resumes:
        path = entry.absolute_path
        if not path.is_file():
            continue
        stat = path.stat()
        digest, text = _content(str(path), stat.st_mtime_ns, stat.st_size)
        if not text:
            continue
        if digest in profiles:
            profiles[digest]["aliases"].append(entry.id)
            if entry.default:
                profiles[digest]["id"], profiles[digest]["default"] = entry.id, True
            continue
        row = {"id": entry.id, "aliases": [entry.id], "sha256": digest, "text": text, "default": entry.default}
        profiles[digest] = row
    for row in profiles.values():
        text = row.pop("text")
        skills = set(extract_skills(text))
        # Integration-only enterprise stacks are not owned backend implementation evidence.
        owned = re.sub(r"\(integrated with[^)]*\)", "", text, flags=re.IGNORECASE)
        has_backend = bool(
            re.search(r"(?:built|implemented|developed)[^.]{0,100}(?:backend|REST APIs|FastAPI)", owned, re.IGNORECASE)
        )
        has_ai = bool(
            re.search(
                r"(?:built|developed|implemented)[^.]{0,100}(?:\bRAG\b|LLM|multi.agent|question.answering)",
                owned,
                re.IGNORECASE,
            )
        )
        has_front = bool(
            re.search(
                r"(?:built|designed|developed|architected)[^.]{0,100}(?:React|Next.js|Angular|front.?end|interfaces)",
                owned,
                re.IGNORECASE,
            )
        )
        strengths = {
            "frontend": has_front,
            "fullstack": has_front and has_backend,
            "fullstack_ai": has_ai and has_backend,
        }
        content_overlap = len(focus & skills) / max(1, len(focus))
        frontend_depth = 1 if re.search(r"Micro Frontends|reusable.*components|accessib", text, re.IGNORECASE) else 0.5
        backend_depth = (
            1 if has_backend and re.search(r"authentication|JWT|Redis|database", owned, re.IGNORECASE) else 0.25
        )
        ai_depth = 1 if has_ai and re.search(r"Client project|client release", text, re.IGNORECASE) else 0.25
        # Content specialization, not filename/default-ID bonuses: the first-page summary
        # carries the candidate-approved document's intended engineering focus.
        summary = text.split("PROFILE", 1)[-1].split("TECHNICAL SKILLS", 1)[0]
        focus_category = (
            "fullstack_ai" if re.search(r"LLM applications|AI application", summary, re.I)
            else "fullstack" if re.search(r"Full.stack engineer", summary, re.I)
            else "frontend" if re.search(r"Frontend engineer", summary, re.I) else None
        )
        specialization = 15 if focus_category == category else 0
        scores = {
            "frontend": round(70 * frontend_depth + 30 * content_overlap, 1),
            "fullstack": round(35 * frontend_depth + 45 * backend_depth + 20 * content_overlap, 1),
            "fullstack_ai": round(25 * frontend_depth + 35 * backend_depth + 30 * ai_depth + 10 * content_overlap, 1),
        }
        conflicts = chronology_conflicts(profile, text)
        gaps = []
        unverified = []
        if re.search(r"5 million|200K|50%|1M\+|Led Angular", text, re.IGNORECASE):
            unverified.append("Production metrics and/or leadership wording remain unconfirmed")
        if (
            "Node.js" in mandatory
            and has_backend
            and re.search(r"Personal project[^\n]*\nStack:[^\n]*NestJS", text, re.IGNORECASE)
            and not re.search(r"(?:built|developed)[^.]{0,100}Node.js", owned, re.IGNORECASE)
        ):
            gaps.append(
                "Professional Node.js duration is confirmed, but named Node/Nest backend ownership is represented only by a personal project"
            )
        if "PWA" in mandatory and not re.search(r"\bPWA\b|Progressive Web", text, re.IGNORECASE):
            gaps.append("Confirmed PWA conversions are absent from PDF content")
        from app.matching.requirements import skill_spans

        skills.update(span[2] for span in skill_spans(owned))
        missing = []
        groups = analysis.get("requirements", {}).get("skill_checks", [])
        for group in groups:
            if group["strength"] != "required":
                continue

            def represented(s, skills=skills):
                return (
                    s in skills
                    or s == "Design Systems"
                    and {"React", "Storybook"} <= skills
                    or s == "SSR"
                    and "Next.js" in skills
                    or s == "UI/UX"
                    and {"Responsive Design", "Accessibility"} <= skills
                )

            if any(all(represented(s) for s in path) for path in group["paths"]):
                continue
            if group.get("classification") == "transferable_support":
                continue
            names = {s for path in group["paths"] for s in path}
            if names == {"Design Systems"} and {"React", "Storybook"} <= skills:
                continue
            if names == {"SSR"} and "Next.js" in skills:
                continue
            if names == {"UI/UX"} and {"Responsive Design", "Accessibility"} <= skills:
                continue
            missing.append(" OR ".join(" + ".join(path) for path in group["paths"]))
        if missing:
            gaps.append("Required details not represented in this document: " + ", ".join(missing))
        if not strengths[category]:
            gaps.append("Document lacks clear owned work for target category " + category)
        row.update(
            score=scores[category] + specialization,
            target_category=category,
            target_scores=scores,
            matched=sorted(focus & skills),
            matched_required=sorted(mandatory & skills),
            source="PDF content and responsibility/project evidence",
            category_match=strengths[category],
            designated=False,
            coverage_pct=round(content_overlap * 100),
            adequate=not conflicts and strengths[category] and not missing,
            conflicts=conflicts,
            coverage_gaps=gaps,
            unverified_claims=unverified,
            evidence_revision=ev.revision(),
            reason="Ranked by actual JD duties, owned project evidence and mandatory representation; optional tools and ID/label bonuses excluded",
        )
        ranked.append(row)
    return sorted(
        ranked, key=lambda r: (not r["conflicts"], r["adequate"], r["category_match"], r["score"], r["default"]), reverse=True
    )
