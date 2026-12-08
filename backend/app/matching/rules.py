"""Deterministic relevance scoring and APPLY / SKIP / MANUAL_REVIEW classification."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from rapidfuzz import fuzz

from app.matching.analyzer import (
    SENIORITY_RANK,
    JobAnalysis,
    JobInput,
    analyze_job,
    normalize_city,
    normalize_title_aliases,
    seniority_for_years,
    title_backend_stack,
)
from app.matching.skills import canonicalize, skill_def
from app.models import Decision
from app.profile import Profile
from app.resumes import resume_skills

WEIGHTS = {"title": 0.25, "frontend_ratio": 0.20, "skills": 0.30, "experience": 0.12,
           "seniority": 0.08, "location": 0.05}

_IMPORTANCE = {"frontend": 1.0, "backend": 1.0, "mobile": 1.0, "data": 1.0, "fullstack_js": 0.8,
               "testing": 0.6, "devops": 0.5, "general": 0.4, "design": 0.4, "ai": 0.7}


@dataclass
class MatchResult:
    score: float
    decision: str
    rule_score: float
    breakdown: dict[str, float]
    frontend_ratio: float | None
    category: str
    matched_skills: list[str] = field(default_factory=list)
    missing_skills: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    analysis: dict[str, Any] = field(default_factory=dict)
    ai: dict[str, Any] | None = None
    resume_id: str | None = None
    resume_comparison: list[dict] = field(default_factory=list)
    revisions: dict = field(default_factory=dict)
    profile_rev: str = ""  # the preferences this decision was made with (see preferences_rev)
    ai_focus: bool = False  # frontend + AI (LLM / RAG / agents) role
    resume_category: str = "frontend"  # frontend | fullstack | ai: which resume flavour fits
    priority: str = ""  # human-readable preference note (React/Next.js first, Angular lower, ...)
    resume_adequacy: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from app.matching.reasons import codes_for, decided_by

        d = asdict(self)
        d["codes"] = codes_for(self.blockers, self.flags)  # structured: code, blocker | flag, the message
        d["decided_by"] = decided_by(self)
        return d


def keyword_in(keyword: str, text: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    left = r"(?<![a-z0-9])" if kw[0].isalnum() else ""
    right = r"(?![a-z0-9])" if kw[-1].isalnum() else ""
    return re.search(left + re.escape(kw) + right, text.lower()) is not None


def _recruiter_title(title: str) -> bool:
    return bool(re.fullmatch(r"(?:(?:us|it|hr|technical|senior|talent acquisition|engineering)\s+)*recruiter",
                             title.strip(), re.I))


def _excluded_title_keyword(profile: Profile, title: str) -> str | None:
    if re.search(r"/|\bor\b|\(",title,re.I) and re.search(r"(?:react|angular|front[ -]?end|full[ -]?stack)[^/)]{0,30}(?:developer|engineer)",title,re.I):
        return None  # mixed roles require the JD; mandatory platforms are still evaluated below
    variants = [title, normalize_title_aliases(title)]
    for keyword in profile.job_preferences.excluded_title_keywords:
        if keyword.strip().casefold() in {"fresher", "junior", "entry-level", "entry level", "senior", "staff", "lead"}:
            continue
        if not any(keyword_in(keyword, v) for v in variants):
            continue
        # The profile excludes ML roles. A frontend role can explicitly name ML as its product domain.
        if keyword.strip().lower() == "machine learning" and re.search(
            r"\b(?:front[ -]?end|ui|react|next\.?js) (?:engineer|developer)\b.*?\bmachine learning\b"
            r"(?![ -]+(?:engineer|developer|scientist))", title, re.I
        ):
            continue
        if keyword.casefold() == "marketing" and re.search(r"\bweb developer\s*\(marketing technology\)", title, re.I):
            continue
        if keyword.casefold() == "java developer" and re.search(r"\bfull[ -]?stack\b.*\breact\b", title, re.I):
            continue
        return keyword.strip()
    return None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9+#. ]+", " ", (s or "").lower()).strip()


def _profile_skill_map(profile: Profile) -> dict[str, str]:
    out: dict[str, str] = {}
    for s in profile.skills.secondary:
        out[canonicalize(s)] = "secondary"
    for s in profile.skills.primary:
        out[canonicalize(s)] = "primary"
    return out


class _Ctx:
    def __init__(self) -> None:
        self.blockers: list[str] = []
        self.flags: list[str] = []  # anything here forces MANUAL_REVIEW instead of APPLY
        self.reasons: list[str] = []
        self.heavy_stack: list[str] = []


def _score_title(profile: Profile, job: JobInput, a: JobAnalysis, ctx: _Ctx) -> float:
    prefs = profile.job_preferences
    title = _norm(job.title)
    if (keyword := _excluded_title_keyword(profile, job.title)) and not (
        keyword.casefold() == "java developer" and a.frontend_skills and a.frontend_ratio is not None
        and a.frontend_ratio >= profile.job_preferences.min_frontend_ratio):
        ctx.blockers.append(f"Title contains excluded keyword '{keyword}'")
        return 0.0
    best_target = max((fuzz.token_set_ratio(title, _norm(t)) for t in prefs.target_titles), default=0)
    best_accept = max((fuzz.token_set_ratio(title, _norm(t)) for t in prefs.acceptable_titles), default=0)
    cat = a.title_category
    tracks = a.requirements.get("tracks", [])
    if tracks and a.requirements.get("duties"):
        ctx.reasons.append("Role fit assessed from JD responsibilities: " + ", ".join(tracks))
        if "fullstack" in tracks or "fullstack_ai" in tracks:
            if not prefs.accept_fullstack:
                ctx.flags.append("Full-stack responsibilities are outside configured role preferences")
            return 80.0
        if "frontend" in tracks:
            return 100.0
    if cat == "fullstack":
        heavy, light = title_backend_stack(job.title)
        if heavy:
            ctx.heavy_stack = heavy
            ctx.reasons.append(f"Title '{job.title}' pairs the frontend with a {'/'.join(heavy)} backend "
                               "(backend-heavy stacks are deprioritised)")
            return 35.0 if prefs.accept_fullstack else 15.0
        if light and prefs.accept_fullstack:
            ctx.reasons.append(f"Title '{job.title}' is frontend + {'/'.join(light)} (accepted)")
            return 72.0
        if prefs.accept_fullstack:
            ctx.reasons.append(f"Title '{job.title}' is full-stack (accepted)")
            return 80.0
        ctx.reasons.append(f"Title '{job.title}' is full-stack (not preferred)")
        return 30.0
    if cat == "frontend" or (best_target >= 92 and cat not in {"backend", "mobile", "devops", "data", "qa"}):
        ctx.reasons.append(f"Title '{job.title}' is a frontend role")
        return 100.0
    if cat in {"backend", "mobile", "devops", "data", "qa"}:
        ctx.reasons.append(f"Title '{job.title}' looks like a {cat} role")
        return 10.0
    if best_accept >= 90:
        ctx.reasons.append(f"Title '{job.title}' matches an acceptable title")
        return 75.0
    if cat == "generic":
        ctx.reasons.append(f"Title '{job.title}' is generic; relying on the JD")
        return 55.0
    ctx.flags.append(f"Unclear role title '{job.title}'")
    return 30.0


def share_evidence(a: JobAnalysis) -> str:
    """What the frontend share rests on, in words: the technologies the description itself names."""
    if not a.frontend_skills:
        return ("the description names no frontend technology"
                + (f" (it names {', '.join(a.backend_skills[:4])})" if a.backend_skills else ""))
    return (f"frontend: {', '.join(a.frontend_skills[:4])}; "
            f"backend/other: {', '.join(a.backend_skills[:4]) or 'none named'}")


def _score_ratio(profile: Profile, job: JobInput, a: JobAnalysis, ctx: _Ctx) -> float:
    ratio = a.frontend_ratio
    min_ratio = profile.job_preferences.min_frontend_ratio
    if a.title_category == "fullstack" or {"fullstack", "fullstack_ai"} & set(a.requirements.get("tracks", [])):
        ctx.reasons.append("Frontend percentage is diagnostic only for full-stack/AI responsibilities")
        return round(100 * ratio, 1) if ratio is not None else 50.0
    if ratio is None:
        ctx.flags.append("No clear frontend/backend signal in the job description")
        return 50.0
    pct = round(ratio * 100)
    if ratio >= 0.7:
        score = 100.0
    elif ratio >= min_ratio:
        score = 75 + (ratio - min_ratio) / max(0.7 - min_ratio, 0.01) * 25
    elif ratio >= min_ratio - 0.2:
        score = 40 + (ratio - (min_ratio - 0.2)) / 0.2 * 35
    else:
        score = ratio / max(min_ratio - 0.2, 0.01) * 40
    ctx.reasons.append(f"Frontend focus ≈ {pct}% (your minimum {round(min_ratio * 100)}%)")
    if a.title_category in {"generic", "other", "fullstack"} and ratio < min_ratio - 0.2 and (
            len(set(a.required_skills) & _HEAVY_BACKEND_SKILLS - set(_profile_skill_map(profile))) >= 2 or
            re.search(r"build distributed backend services|develop backend services exclusively", job.description, re.I)):
        # far below your minimum, measured from the description: not a role to decide about, a role to leave out
        # ("Senior NONMEM Programmer", "Forward Deployed Engineer", "Full Stack Engineer" with a backend description)
        kind = "Backend-heavy full-stack role" if a.title_category == "fullstack" else "Not a frontend role"
        ctx.blockers.append(f"{kind}: frontend focus ≈ {pct}% (your minimum is {round(min_ratio * 100)}%) - "
                            f"{share_evidence(a)}")
    if a.title_category in _OTHER_FAMILIES:
        # "Java or Kotlin & React.js Developer", "Node Js Developer", "QA Engineer (React)": the title names another
        # kind of role and merely mentions a frontend technology. Its score alone never applies (61.5 against a
        # threshold of 60 had queued the first): below your minimum it is left out, above it the decision is yours.
        if ratio < min_ratio:
            if a.requirements.get("tracks") == ["backend"]:
                ctx.blockers.append("Core role mismatch: JD assigns backend/platform duties without frontend or AI-application ownership")
            else:
                ctx.blockers.append(f"Title names a {a.title_category} role and the frontend focus is ≈ {pct}% (your "
                                    f"minimum is {round(min_ratio * 100)}%) - {share_evidence(a)}")
        else:
            ctx.flags.append(f"Title names a {a.title_category} role, although the description is mostly frontend "
                             f"work (≈ {pct}%)")
    if a.title_category == "fullstack" and ratio < min_ratio:
        ctx.flags.append(f"Full-stack role is backend-heavy (frontend ≈ {pct}%; {share_evidence(a)})")
    if a.title_category in {"generic", "other"} and ratio < min_ratio:
        if re.search(r"(?:develop|design|build)[^.\n]{0,65}software applications",job.description,re.I):
            ctx.reasons.append("General software application responsibilities fit candidate engineering evidence; frontend share is diagnostic")
        else:
            ctx.flags.append("Generic role lacks clear target application-engineering responsibilities")
    return max(0.0, min(100.0, score))


def _score_skills(profile: Profile, job: JobInput, a: JobAnalysis, ctx: _Ctx,
                  out_matched: list[str], out_missing: list[str]) -> float:
    pskills = _profile_skill_map(profile)
    jd_skills = {s: n for s, n in a.skills.items() if (d := skill_def(s)) and not d.signal_only}
    total = matched = 0.0
    missing_required: list[str] = []
    for s in jd_skills:
        # Unchosen alternatives and preferences cannot dilute mandatory skill coverage.
        if s in a.optional_skills and s not in a.required_skills:
            if s in pskills:
                out_matched.append(s)
            continue
        d = skill_def(s)
        imp = _IMPORTANCE.get(d.category if d else "general", 0.5)
        w = imp * (2.0 if s in a.required_skills else 1.0)
        total += w
        level = pskills.get(s)
        if level:
            matched += w * (1.0 if level == "primary" else 0.8)
            out_matched.append(s)
        elif s in a.required_skills:
            missing_required.append(s)
    # profile skills outside the taxonomy (e.g. "Shopify") matched literally
    jd_text = f"{job.title}\n{job.description}\n{' '.join(job.skills)}"
    for s, level in pskills.items():
        if skill_def(s) is None and keyword_in(s, jd_text):
            total += 1.0
            matched += 1.0 if level == "primary" else 0.8
            out_matched.append(s)
    out_missing.extend(missing_required)

    if total == 0:
        if (a.title_category == "frontend" and "Web Performance" in pskills and
                re.search(r"front[ -]?end engineering skills.{0,80}high.performance applications", job.description, re.I)
                and re.search(r"own features from concept to production", job.description, re.I)):
            ctx.reasons.append("The posting asks for frontend performance and delivery of features to production; "
                               "your documented frontend performance experience matches")
            return 75.0
        ctx.flags.append("Few recognizable skills in the job description")
        return 50.0
    coverage = matched / total

    jd_fw = a.frameworks
    cand_fw = {s for s in pskills if (d := skill_def(s)) and d.framework}
    if jd_fw:
        fw_fit = 1.0 if jd_fw & cand_fw else 0.0
        if not fw_fit:
            ctx.flags.append(f"Framework mismatch: JD wants {', '.join(sorted(jd_fw))}; "
                             f"profile has {', '.join(sorted(cand_fw)) or 'none'}")
    else:
        fw_fit = 0.7
    score = 100 * (0.65 * coverage + 0.35 * fw_fit)
    txt = f"Skills matched {len(out_matched)}/{len(jd_skills)}"
    if out_matched:
        txt += f": {', '.join(out_matched[:8])}"
    if missing_required:
        txt += f"; missing required: {', '.join(missing_required[:6])}"
    ctx.reasons.append(txt)
    return max(0.0, min(100.0, score))


def _score_experience(profile: Profile, job: JobInput, a: JobAnalysis, ctx: _Ctx) -> float:
    from app.matching.requirements import analyze_requirements, evaluate_experience
    req = analyze_requirements(job)
    blockers, flags, checks = evaluate_experience(req, profile)
    ctx.blockers.extend(blockers)
    ctx.flags.extend(flags)
    a.requirements["experience_checks"] = checks
    ctx.reasons.append("Experience evaluated by overall/frontend/backend/full-stack/framework/AI axis")
    return 0.0 if blockers else 70.0 if flags or not checks else 100.0


def _score_seniority(profile: Profile, a: JobAnalysis, ctx: _Ctx) -> float:
    cand = seniority_for_years(profile.professional.total_experience_years)
    job = a.title_seniority
    if job == "intern":
        ctx.blockers.append("Internship/trainee role")
        return 0.0
    if job == "director":
        ctx.blockers.append("Director/VP/head-level role")
        return 0.0
    if job == "manager":
        ctx.flags.append("People-management role")
        return 35.0
    if job == "unspecified":
        return 90.0
    diff = max(0, SENIORITY_RANK[job] - SENIORITY_RANK[cand])
    score = {0: 100.0, 1: 80.0, 2: 45.0}.get(diff, 15.0)
    ctx.reasons.append(f"Seniority: {job} role vs your level ({cand})")
    return score


def _score_location(profile: Profile, job: JobInput, a: JobAnalysis, ctx: _Ctx) -> float:
    wp = profile.work_preferences
    prefs = [p for p in wp.preferred_locations if p.strip()]
    pref_cities = {c for p in prefs if (c := normalize_city(p))}
    wants_remote = wp.open_to_remote or any(p.lower() == "remote" for p in prefs)
    locs, mode = a.locations, a.work_mode
    if "remote" in locs or mode == "remote":
        if wants_remote:
            ctx.reasons.append("Location: remote role")
            return 100.0
        ctx.flags.append("Remote role but you are not open to remote work")
        return 50.0
    if mode == "onsite" and not wp.open_to_onsite:
        ctx.flags.append("On-site role but you are not open to on-site work")
        return 40.0
    if mode == "hybrid" and not wp.open_to_hybrid:
        ctx.flags.append("Hybrid role but you are not open to hybrid work")
        return 50.0
    if not prefs:
        return 80.0
    matched = [loc for loc in locs if loc in pref_cities]
    if matched:
        ctx.reasons.append(f"Location: {matched[0].title()} matches your preference")
        return 100.0
    if "anywhere" in locs:
        ctx.reasons.append("Location: multiple / pan-India locations")
        return 85.0
    if job.location and any(keyword_in(place, job.location) for place in prefs):
        ctx.reasons.append(f"Location: {job.location} matches your preference")
        return 100.0
    if not locs and job.location and wp.willing_to_relocate:
        ctx.reasons.append(f"Location: {job.location} (you are open to relocation)")
        return 60.0
    if not locs:
        if profile.matching.location_strict and not wp.willing_to_relocate:
            ctx.flags.append(f"Location could not be verified against your preferences ({job.location or 'not stated'})")
        else:
            ctx.reasons.append("Location not stated")
        return 65.0
    if wp.willing_to_relocate:
        ctx.reasons.append(f"Location: {job.location} (you are open to relocation)")
        return 60.0
    if profile.matching.location_strict:
        ctx.blockers.append(f"Location '{job.location}' is not in your preferred locations")
        return 0.0
    ctx.flags.append(f"Location '{job.location}' is not in your preferred locations")
    return 20.0


def evaluate_rules(profile: Profile, job: JobInput, analysis: JobAnalysis | None = None) -> MatchResult:
    from app.matching.requirements import scoped_description
    description, scope_note = scoped_description(job.title, job.description)
    if scope_note:
        job=replace(job,description=description)
        analysis=None
    card_title = job.title
    # Some cards carry an internal grade or one stack keyword. Use an explicit
    # role declaration at the start of the JD when it also specifies both stacks.
    declared = re.search(r"(?:The |seeking (?:a |an )?(?:[\w-]+ ){0,5}|Job Title:\s*)"
                         r"((?:Senior (?:AI & )?)?Full[ -]Stack (?:Engineer|Developer))"
                         r"(?=\b|Location:)", job.description[:400], re.I)
    if (declared and profile.job_preferences.accept_fullstack and
            (re.fullmatch(r"\d+[- ]+(?:Lead |Assistant )*(?:Manager)", card_title, re.I)
             or re.search(r"Software Engineer\s*\(Node\.?js\)", card_title, re.I)) and
            re.search(r"React(?:\.?js)?\b", job.description, re.I) and
            re.search(r"Node\.?js|FastAPI|Flask", job.description, re.I)):
        description = re.sub(r"(?<=[a-z)])\.(?=[A-Z][a-z])", ".\n", job.description)
        description = re.sub(r"(Required Skills and Qualifications|Preferred Skills|Key Responsibilities)(?=[A-Z])",
                             r"\n\1:\n", description)
        job = replace(job, title=declared[1], description=description)
        analysis = None
    a = analysis or analyze_job(job)
    from app.answers.knowledge import CandidateKnowledge
    knowledge = CandidateKnowledge(profile)
    documented = set().union(*(resume_skills(r) for r in profile.resumes))
    documented |= set().union(*(fact.skills for fact in knowledge.facts if fact.kind in {"resume_skill", "resume_project"}))
    documented &= set(a.skills) | {"Claude Code", "Cursor", "GitHub Copilot", "Storybook", "Agile"}
    additional = sorted(documented - set(_profile_skill_map(profile)))
    if additional:
        skills = profile.skills.model_copy(update={"secondary": [*profile.skills.secondary, *additional]})
        profile = profile.model_copy(update={"skills": skills})
    from app.matching.requirements import analyze_requirements, evaluate_obligations
    obligations = analyze_requirements(job)
    mine = set(_profile_skill_map(profile))
    from app.answers.topics import precise_topics
    mine.update(topic for skill in profile.skills.all for topic in precise_topics(skill))
    mine.update(s for s in profile.skills.all if s == "Apollo Client")
    from app.candidate import CandidateEvidence
    shared = CandidateEvidence(profile)
    mine.update(shared.confirmed_skills("professional") | shared.confirmed_skills("general"))
    mine -= shared.denied_skills("professional")
    required, optional = set(), set()
    for ob in obligations.obligations:
        if ob.strength == "required":
            best = min(ob.paths, key=lambda path: (len(set(path) - mine), len(path)))
            required.update(best)
            optional.update(ob.skills - set(best))
        elif ob.strength == "preferred":
            optional.update(ob.skills)
    a = replace(a, required_skills=required, optional_skills=optional - required,
                requirements=obligations.to_dict())
    if obligations.tracks:
        category = "fullstack" if {"fullstack", "fullstack_ai"} & set(obligations.tracks) else obligations.tracks[0]
        a = replace(a, title_category=category)
    ctx = _Ctx()
    if scope_note:
        a.requirements["scoped_description"] = description
        (ctx.flags if not description else ctx.reasons).append(scope_note)
    if re.search(r"(?:\.\.\.|…)\s*$",job.description) and len(job.description)<350:
        ctx.flags.append("Truncated retained description: full requirements must be verified")
    from app.portals.queries import unrelated_occupation
    if unrelated_occupation(job.title):
        ctx.blockers.append("Unrelated occupation: "+job.title)
    matched: list[str] = []
    missing: list[str] = []

    prefs = profile.job_preferences
    eligibility_text = f"{job.title}\n{job.description}"
    restriction = re.search(r"\b(?:only (?:fresh graduates|freshers|current students)|(?:fresh graduates|freshers|current students) only|"
                            r"(?:no prior (?:professional |full.time )?(?:employment|experience)|no prior work experience) (?:allowed|required for eligibility)|"
                            r"must (?:have no prior (?:professional |full.time )?(?:employment|experience)|be (?:a )?currently enrolled student))\b",
                            eligibility_text, re.I)
    if restriction:
        if re.search(r"student|enrolled", restriction[0], re.I):
            ctx.flags.append(f"Verify current enrolment: the employer states '{restriction[0]}'")
        elif profile.professional.total_experience_years:
            ctx.blockers.append(f"Employer explicitly restricts eligibility: '{restriction[0]}'; you have professional experience")
    if (not restriction and re.search(r"fresh engineering graduates|fresh (?:graduates|freshers)",job.description,re.I)
            and profile.professional.total_experience_years>2
            and not re.search(r"experienced (?:candidates|professionals) (?:are )?welcome|all experience levels",job.description,re.I)):
        ctx.flags.append("Ambiguous career-level eligibility: advert targets fresh graduates; verify experienced-candidate eligibility and interest")
    batch = re.search(r"(?:graduation (?:year|batch)|batch of|graduating class of)\s*[:=-]?\s*((?:20\d{2})(?:\s*(?:/|or|,)\s*20\d{2})*)\s*(?:graduates? )?only\b",
                      eligibility_text, re.I) or re.search(
        r"\b(20\d{2}(?:\s*(?:/|or|,)\s*20\d{2})*)\s+graduates?\s+only\b", eligibility_text, re.I) or re.search(
        r"\bonly\s+(20\d{2}(?:\s*(?:/|or|,)\s*20\d{2})*)\s+graduates?\b", eligibility_text, re.I)
    if batch:
        allowed_years = set(re.findall(r"20\d{2}", batch[1]))
        years = {str(e.end_year) for e in profile.professional.education if e.end_year}
        if not years & allowed_years:
            message = f"Employer restricts graduation year: '{batch[0]}'"
            (ctx.blockers if years else ctx.flags).append(message)
    authorization = re.search(r"\bmust (?:already )?be (?:currently |legally )?authori[sz]ed to work in "
                              r"(?:the )?(United States|US|USA|United Kingdom|UK|Canada|India|Germany|Singapore)"
                              r"\b(?=\s*(?:without sponsorship|without the need for sponsorship|[.;\n]|$))",
                              job.description, re.I)
    if authorization:
        aliases = {"us": "united states", "usa": "united states", "uk": "united kingdom"}
        country = aliases.get(authorization[1].lower(), authorization[1].lower())
        allowed = {aliases.get(c.lower(), c.lower()) for c in profile.work_preferences.authorized_countries}
        if allowed and country not in allowed:
            ctx.blockers.append(f"Employer requires existing work authorization in {authorization[1]}; "
                                "the country is outside your configured authorizations")
        elif not allowed:
            ctx.flags.append(f"Verify your authorization to work in {authorization[1]} as required by the employer")
    if _recruiter_title(job.title):
        ctx.blockers.append("Recruiter role: the job title identifies recruiting as the occupation")
    if re.search(r"^(?:(?:senior|junior|lead|assistant|chief) )*(?:accountant|graphic designer|business manager|sales manager)$",
                 job.title.strip(), re.I):
        ctx.blockers.append(f"Non-engineering occupation: {job.title}")
    if re.search(r"\bGTM engineer", job.title, re.I) and re.search(r"outbound into enterprise accounts|own the sales pipeline",
                                                                   job.description, re.I):
        ctx.blockers.append("Sales role: the description assigns outbound prospecting and enterprise account ownership")
    for company in prefs.excluded_companies:
        if company.strip() and company.strip().lower() in (job.company or "").lower():
            ctx.blockers.append(f"Company '{job.company}' is excluded")
    for kw in prefs.excluded_jd_keywords:
        if keyword_in(kw, job.description):
            ctx.blockers.append(f"Job description contains excluded keyword '{kw}'")

    breakdown = {
        "title": _score_title(profile, job, a, ctx),
        "frontend_ratio": _score_ratio(profile, job, a, ctx),
        "skills": _score_skills(profile, job, a, ctx, matched, missing),
        "experience": _score_experience(profile, job, a, ctx),
        "seniority": _score_seniority(profile, a, ctx),
        "location": _score_location(profile, job, a, ctx),
    }
    if job.title != card_title:
        ctx.reasons.insert(0, f"The posting identifies the role as {job.title}; the card lists {card_title}")
    if additional:
        ctx.reasons.append(f"Additional skills listed in your resumes: {', '.join(additional)}")
    if prefs.min_salary_lpa and a.salary_max_lpa is not None and a.salary_max_lpa < prefs.min_salary_lpa:
        ctx.blockers.append(f"Salary up to {a.salary_max_lpa:g} LPA is below your minimum {prefs.min_salary_lpa:g} LPA")
    if a.jd_length < 150 and a.title_category != "frontend":
        ctx.flags.append("Very short job description")
    req_blockers, req_flags, checks = evaluate_obligations(obligations, profile, mine, knowledge.facts)
    ctx.blockers.extend(req_blockers)
    ctx.flags.extend(req_flags)
    a.requirements["skill_checks"] = checks
    a.requirements["eligibility_policy"] = {
        "scope": "job suitability only; screening facts and submission authorization remain separate",
        "screening_answers_assessed": False,
        "submission_authorization_assessed": False,
        "transferable_support": [c for c in checks if c.get("classification") == "transferable_support"],
        "missing_evidence": [c for c in checks if c.get("classification") in {"missing_evidence", "ambiguous_employer_requirement"}],
    }
    ratio = a.frontend_ratio
    language = re.search(r"business.level (Japanese|German|French|Spanish|Mandarin) communication assessment",
                         job.description, re.I)
    if language and not any(language[1].casefold() in name.casefold() for name in profile.professional.languages):
        ctx.flags.append(f"Verify language proficiency: the employer conducts a {language[0]}")
    for must in re.finditer(r"\buse of ([A-Za-z][A-Za-z0-9.+#-]{1,25}) is a must\b", job.description, re.I):
        skill = must[1]
        if canonicalize(skill) not in mine and not keyword_in(skill, profile.professional.model_dump_json()):
            ctx.flags.append(f"Verify mandatory {skill} experience; the posting explicitly requires it")
    requirement = re.search(r"must have (?:hands[ -]on )?experience (?:building|developing) ([^.,;\n]{4,70})",
                            job.description, re.I)
    if requirement:
        product = requirement.group(1).strip()
        if re.search(r"websites?|platforms?|booking systems?|products?", product, re.I):
            history = " ".join([profile.professional.summary, *profile.professional.highlights,
                                *(w.summary for w in profile.professional.work_history),
                                *(p.description for p in profile.projects)])
            if product.casefold() not in history.casefold():
                ctx.flags.append(f"Check mandatory product experience against your work history: {product}")
    if a.title_seniority == "manager" and re.search(r"\b(?:manage|lead and scale)\b[^.\n]{0,75}\bengineering teams?\b",
                                                    job.description, re.I):
        ctx.blockers.append("Management role: the description assigns leadership of engineering teams")
    _employment_and_kind(profile, job, a, ctx)
    if re.search(r"\b(?:developer|engineer) internship\b",job.description[:400],re.I):
        ctx.flags.append("Description identifies an internship; confirm interest rather than treating it as a permanent engineering vacancy")
    weights = dict(WEIGHTS)
    if a.title_category == "fullstack" or {"fullstack", "fullstack_ai"} & set(obligations.tracks):
        # FE share is irrelevant to eligibility for these tracks; normalize the remaining fit components.
        weights.pop("frontend_ratio")
    normalizer = sum(weights.values())
    a.requirements["scoring_weights"] = {k: round(v / normalizer, 4) for k, v in weights.items()}
    score = round(sum(breakdown[k] * w for k, w in weights.items()) / normalizer, 1)
    adjust, priority, ai_focus = _preference(job, a)
    if adjust:
        score = round(max(0.0, min(100.0, score + adjust)), 1)
        ctx.reasons.append(priority)
    breakdown["preference"] = adjust
    m = profile.matching
    if ctx.blockers:
        decision = Decision.SKIP
    elif score >= m.apply_threshold and not ctx.flags:
        decision = Decision.APPLY
    else:
        decision = Decision.MANUAL_REVIEW

    a.requirements["track_assessments"] = {
        track: {"assigned": track in obligations.tracks,
                "candidate_evidence": bool(mine & {"React", "Angular", "Vue", "Next.js"}) if track == "frontend" else
                    bool(mine & {"React", "Angular", "Vue", "Next.js"}) and bool(mine & {"Python", "Node.js", "FastAPI"}) if track == "fullstack" else
                    bool(mine & {"React", "Angular", "Vue", "Next.js"}) and bool(mine & {"Python", "Node.js", "FastAPI"}) and bool(mine & {"RAG", "AI Agents", "OpenAI API"}),
                "decision": decision.value if track in obligations.tracks else "NOT_ASSIGNED",
                "constraints": list(dict.fromkeys(ctx.blockers + ctx.flags)) if track in obligations.tracks else []}
        for track in ("frontend", "fullstack", "fullstack_ai")
    }
    category = a.title_category if a.title_category in {"frontend", "fullstack", "backend"} else (
        "frontend" if (a.frontend_ratio or 0) >= 0.6 else "fullstack")
    resume_category = "ai" if ai_focus else ("fullstack" if category in {"fullstack", "backend"}
                                             or (a.frontend_ratio is not None and a.frontend_ratio < 0.6) else "frontend")
    return MatchResult(
        score=score, decision=decision.value, rule_score=score,
        breakdown={k: round(v, 1) for k, v in breakdown.items()},
        frontend_ratio=None if a.frontend_ratio is None else round(a.frontend_ratio, 2),
        category=category, matched_skills=matched, missing_skills=missing,
        blockers=ctx.blockers, flags=ctx.flags, reasons=ctx.reasons, analysis=a.to_dict(),
        ai_focus=ai_focus, resume_category=resume_category, priority=priority,
    )


_OTHER_FAMILIES = {"backend", "mobile", "devops", "data", "qa"}  # title categories that are not yours by themselves

# backend languages / frameworks: "the backend is in your own stack" when every one a full-stack role requires is yours
_PLATFORMS = {".NET", "C++", "Django", "Go", "Hibernate", "Java", "PHP", "Ruby on Rails", "Rust", "Scala", "Spring Boot",
              "Python", "FastAPI", "Flask", "Node.js", "Express", "NestJS"}
_FRONTEND_CORE = {"React", "Next.js", "TypeScript", "JavaScript", "Angular"}
_MODERN_FRONTEND = {"React", "Next.js", "Angular", "Vue", "Svelte", "TypeScript", "Nuxt", "Remix", "Gatsby"}
_CMS = re.compile(r"\b(word\s?press|shopify|webflow|wix|drupal|joomla|magento|squarespace|elementor)\b", re.I)
# vendor platforms whose developer roles customise the platform (its scripting, its widgets) rather than build a web
# frontend - their descriptions name JavaScript, HTML, CSS and often AngularJS, and scored 86-88 as "frontend roles"
# ("ServiceNow Developer" x2, "Teamcenter AWC Developer" on 2026-10-15; the local model had put them to you)
_PLATFORM_ROLE = re.compile(r"\b(service\s?now|teamcenter|pega(?:systems)?|appian|outsystems|mendix|power\s?apps|"
                            r"dynamics\s?365|d365|sitecore|adobe\s+experience\s+manager|\baem\b|liferay|guidewire|"
                            r"workday|oracle\s+apex|siebel|temenos|sharepoint|opentext|documentum|maximo|adobe\s+msd|"
                            r"adobe\s+(?:campaign|target|commerce|analytics)|marketo|amazon\s+connect|"
                            r"oracle\s+integration\s+cloud|oic)\b", re.I)
# specialist titles your profile does not cover (a blockchain role read as 50 % frontend, game developers queued)
_SPECIALTY = re.compile(r"\b(blockchain|web3|solidity|smart\s+contracts?|game\s+(?:developer|engineer|programmer)|"
                        r"unity|unreal|roblox|firmware)\b", re.I)
# employment terms that are yours to decide (your profile does not say whether you take them)
_TERMS = [
    ("freelance", re.compile(r"\bfree[\s-]?lanc(?:e|er|ing)\b", re.I)),
    ("contract", re.compile(r"\bcontract(?:ual)?\s+(?:role|position|basis|job|opportunity|engagement|to\s+hire)\b|"
                            r"\b(?:employment|job|work)\s+type\s*[:\-]\s*(?:contract|temporary)\b", re.I)),
    ("part-time", re.compile(r"\bpart[\s-]time\b", re.I)),
    ("hourly pay", re.compile(r"(?:\$|usd|₹|inr)\s?\d[\d,]*(?:\.\d+)?\s*(?:/|per)\s*(?:hr|hour|task)\b", re.I)),
    ("walk-in interview", re.compile(r"\bwalk[\s-]?in\s+(?:drive|interview)s?\b|\bface\s+to\s+face\s+(?:interview|walk[\s-]?in)",
                                     re.I)),
    ("night shift / US hours", re.compile(r"\bnight\s+shift\b|\b(?:[6-9]|1[0-2])\s*(?::\d\d)?\s*(?:pm|p\.m\.)\s*(?:to|-|–)\s*"
                                          r"(?:[1-9]|1[0-2])\s*(?::\d\d)?\s*(?:am|a\.m\.)|\b(?:us|uk|pst|est|cst)\s+"
                                          r"(?:shift|hours|time\s*zone)\b", re.I)),
]


def _employment_and_kind(profile: Profile, job: JobInput, a: JobAnalysis, ctx: _Ctx) -> None:
    """What the skill share cannot see: a CMS site-building role, a designer's role, terms that are yours to decide,
    and a share resting on almost no evidence (run 76: a WordPress / Shopify role and a "Freelance Web Designer &
    Developer" - two skill mentions, "responsive" and "accessibility" - were queued at 76.6 and 84.2)."""
    text = f"{job.title}\n{job.description or ''}"
    cms = sorted({m.lower().replace(" ", "") for m in _CMS.findall(text)})
    if cms and (_CMS.search(job.title or "") or len(_CMS.findall(text)) >= 3):
        names = ", ".join(n.title() for n in cms)
        if not set(a.skills) & _MODERN_FRONTEND and a.title_category != "frontend":
            ctx.blockers.append(f"CMS site-building role ({names}): the description names no React, Angular, Vue or "
                                "TypeScript work")
        elif not set(a.skills) & _MODERN_FRONTEND:  # a "Frontend Developer" title over CMS templates: yours to decide
            ctx.flags.append(f"CMS-centred role ({names}): the description names no React, Angular, Vue or TypeScript "
                             "work - check that it is the engineering work you want")  # (a frontend title: yours)
        else:
            ctx.flags.append(f"CMS-centred role ({names}) - check that it is the engineering work you want")
    platforms = sorted({re.sub(r"\s+", " ", m.lower()) for m in _PLATFORM_ROLE.findall(text)})
    if platforms and (_PLATFORM_ROLE.search(job.title or "") or len(_PLATFORM_ROLE.findall(text)) >= 3):
        names = ", ".join(n.title() for n in platforms)
        engineering_duties = [d for d in a.requirements.get("duties",[]) if re.search(
            r"(?:build|develop|implement|maintain|design)[^.]{0,100}(?:React|Angular|TypeScript|front.end|frontend|web applications)",d,re.I)]
        required_platform = any(ob.get("strength")=="required" and _PLATFORM_ROLE.search(ob.get("evidence",""))
                                for ob in a.requirements.get("obligations",[]))
        if not engineering_duties and not set(a.required_skills) & _MODERN_FRONTEND and a.title_category != "frontend":
            ctx.blockers.append(f"Platform-specific role ({names}): customising a vendor platform - the description "
                                "requires no React, Angular, Vue or TypeScript work")
        elif required_platform or _PLATFORM_ROLE.search(job.title or ""):
            ctx.flags.append(f"Platform-specific role ({names}): customising a vendor platform rather than building a "
                             "web frontend - yours to decide")
    if m := _SPECIALTY.search(job.title or ""):
        ctx.flags.append(f"A specialist role ({m.group(1).title()}) - your profile does not list it; yours to decide")
    if re.search(r"\bdesigner\b", job.title or "", re.I):
        ctx.flags.append(f"Title names a design role ('{job.title}') - not a developer role by itself")
    terms = [name for name, rx in _TERMS if rx.search(text)]
    if "contract" in terms or "freelance" in terms:
        from app.candidate import CandidateEvidence
        evidence = CandidateEvidence(profile)
        contract = profile.work_preferences.open_to_contract
        if evidence.records("preference.contract"):
            fact = evidence.fact("preference.contract")
            contract = fact.value if fact and (contract is None or contract == fact.value) else None
        if contract is True:
            terms = [term for term in terms if term not in {"contract", "freelance"}]
    if terms:
        ctx.flags.append(f"Employment terms are yours to decide: {', '.join(terms)}")
    distinct = [s for s in a.skills if (d := skill_def(s)) is not None and not d.signal_only]
    if a.title_category != "frontend" and 0 < len(distinct) < 3:
        ctx.flags.append(f"Few recognizable skills in the job description (only {', '.join(distinct)})")

_HEAVY_BACKEND_SKILLS = {"Java", "Spring Boot", "Hibernate", ".NET", "PHP", "Go", "Ruby on Rails", "Scala", "C++"}

_REACT_TITLE = re.compile(r"\breact(?:\.?js)?\b(?![\s-]*native)|next\.?js", re.I)
_TYPESCRIPT_TITLE = re.compile(r"\btypescript\b", re.I)
_ANGULAR_TITLE = re.compile(r"\bangular(?:js)?\b", re.I)


def _preference(job: JobInput, a: JobAnalysis) -> tuple[float, str, bool]:
    """Your stated priorities on top of the fit score: React / Next.js first, frontend + AI welcome,
    Angular-only roles a little lower. Returns (score adjustment, note, frontend+AI flag)."""
    ai_mentions = sum(n for s, n in a.skills.items() if (d := skill_def(s)) and d.category == "ai")
    frontendish = a.title_category in {"frontend", "fullstack"} or (a.frontend_ratio or 0) >= 0.5
    ai_in_title = bool(re.search(r"\bai\b|\bgen\s?ai\b|\bllm\b|\bml\b", job.title or "", re.I))
    ai_focus = "fullstack_ai" in a.requirements.get("tracks", [])
    adjust, notes = 0.0, []
    if _REACT_TITLE.search(job.title or ""):
        adjust += 3
        notes.append("React/Next.js role (top priority)")
    elif _TYPESCRIPT_TITLE.search(job.title or "") and not _ANGULAR_TITLE.search(job.title or ""):
        adjust += 3
        notes.append("TypeScript role (top priority)")
    elif _ANGULAR_TITLE.search(job.title or ""):
        adjust -= 5
        notes.append("Angular-focused role (React/Next.js preferred)")
    if ai_focus:
        adjust += 3
        notes.append("Frontend + AI role")
    return adjust, "Priority: " + ", ".join(notes) if notes else "", ai_focus


def preferences_rev(profile: Profile) -> str:
    """A short fingerprint of everything in your profile that decides whether a job is relevant. It is stored with
    every decision, so a job skipped under older preferences can be told apart and looked at again."""
    from app.candidate import CandidateEvidence
    return CandidateEvidence(profile).revision()[:12]


def skip_reason(result: MatchResult, apply_threshold: float) -> str:
    """Why a job with hard blockers is skipped, in words that also explain a high score next to it: the score
    measures the overall fit, a hard requirement overrides it."""
    why = "; ".join(result.blockers)
    if result.score >= apply_threshold:
        why += f" (a hard requirement - skipped although the overall fit is {result.score:g})"
    return why


def decision_reason(result: MatchResult, apply_threshold: float) -> str:
    """The sentence recorded with a decision: the hard requirement, the low score with its main reasons, or what
    makes the job yours to decide. Never empty for a skip."""
    if result.blockers:
        return skip_reason(result, apply_threshold)
    if result.decision == Decision.SKIP.value:
        return f"Low match ({result.score}): " + ("; ".join(result.reasons[:2]) or "little of the role fits your profile")
    if result.decision == Decision.MANUAL_REVIEW.value and not result.flags:
        components = sorted((k for k in WEIGHTS if k in result.breakdown), key=result.breakdown.get)
        weakest = ", ".join(f"{k.replace('_', ' ')} {result.breakdown[k]:g}/100" for k in components[:2])
        return f"Match score {result.score:g} (automatic threshold {apply_threshold:g}); {weakest}"
    return "; ".join(result.flags) or (result.reasons[0] if result.reasons else "")


def title_prescreen(profile: Profile, title: str) -> list[str]:
    """Hard blockers visible from the title alone (excluded keywords, intern/director level, clearly
    non-frontend role families). Lets discovery skip a job without opening its page."""
    from app.matching.analyzer import classify_title, title_seniority

    reasons: list[str] = []
    from app.portals.queries import unrelated_occupation
    if unrelated_occupation(title):
        return ["Unrelated occupation: "+title]
    if _recruiter_title(title):
        return ["Recruiter role: the job title identifies recruiting as the occupation"]
    if (keyword := _excluded_title_keyword(profile, title)) and keyword.casefold() != "java developer":
        return [f"Title contains excluded keyword '{keyword}'"]
    level = title_seniority(title)
    if level == "intern":
        reasons.append("Internship/trainee role")
    elif level == "director":
        reasons.append("Director/VP/head-level role")
    cat = classify_title(title)
    if cat in {"mobile", "devops", "data", "qa"} and not re.search(
            r"front[\s-]?end|\breact\b(?![\s-]*native)|\bangular\b|\bui\b|\bweb\b|javascript|typescript", title, re.I):
        reasons.append(f"Title looks like a {cat} role")
    return reasons
