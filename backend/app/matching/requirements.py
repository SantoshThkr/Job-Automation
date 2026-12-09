"""JD obligations and experience axes. Eligibility uses evidence, not keyword frequencies or FE share."""

from __future__ import annotations

import re
from functools import lru_cache
from dataclasses import asdict, dataclass, field
from itertools import pairwise, product

from app.answers.topics import fact_skill, precise_topics
from app.matching.logic import paths_for_chain
from app.matching.skills import all_skills

# These are requirement identities, not extra candidate skills. Keep them out of global answering aliases.
_NAMED = {
    "LangChain": r"\bLangChain\b",
    "LangGraph": r"\bLangGraph\b",
    "Apollo Client": r"\bApollo Client\b",
    "Apollo Server": r"\bApollo Server\b",
    "Module Federation": r"\bModule Federation\b",
    "Service Workers": r"\bService Workers?\b",
    "Offline Support": r"\bOffline Support\b",
    "Push Notifications": r"\bPush Notifications\b",
    "Workbox": r"\bWorkbox\b",
    "Azure": r"\b(?:Microsoft\s+)?Azure\b",
    "GCP": r"\bGCP\b|\bGoogle\s+Cloud(?:\s+Platform)?\b",
    "Distributed systems": r"\bdistributed\s+systems?\b",
    "Claude Code": r"\bClaude Code\b",
    "BI tool": r"\b(?:BI|business intelligence) tool\b",
    "SharePoint": r"\bSharePoint(?: Online)?\b",
    "SPFx": r"\bSPFx\b|SharePoint Framework",
    "AEM": r"\bAEM(?:aaCS)?\b|Adobe Experience Manager",
    "MCP": r"\bMCP\b|Model Context Protocol",
    "Cursor": r"\bCursor(?: AI)?\b",
    "GitHub Copilot": r"\bGitHub Copilot\b",
    "SWR": r"\bSWR\b",
    "RTK Query": r"\bRTK Query\b",
    "Architecture leadership": r"(?:Proven expertise leading system architecture|Demonstrated technical leadership|experience leading and coordinating technical initiatives|leading technical direction|track record[^.;]{0,60}architectural ownership)",
    "Model fine-tuning": r"\bfine[- ]tun(?:e|ing)\b",
    "GPU model serving": r"\bvLLM\b|\bKServe\b|NVIDIA Triton",
    "Python asyncio": r"\bPython asyncio\b",
    ".NET async/await": r"\bC# async/await\b",
    "SFCC": r"\bSFCC\b|Salesforce Commerce Cloud",
    "PWA Kit": r"\bPWA Kit\b",
    "Retail React App": r"\bRetail React App\b",
    "Commerce SDK": r"\bCommerce SDK\b",
    "CQRS": r"\bCQRS\b",
    "Command-based architecture": r"\bcommand[ -]based\b",
    "Event sourcing": r"\bevent[ -]sourcing\b",
    "Snowflake": r"\bSnowflake\b",
    "Flux": r"\bFlux\b",
    "Model selection": r"\bmodel selection\b",
    "Production application support": r"\bL[23]\s*/\s*L?[23]\b|(?:application|production) support\s*/\s*(?:production|site) support",
    "US/Europe client delivery": r"(?:worked|experience) with (?:US|United States)\s*(?:/|and)\s*(?:Europe|European)(?:[- ]based)? clients",
    "AI production ownership": r"(?:architecture and )?production ownership of (?:complex )?AI systems",
    "Boomi AtomSphere": r"\bBoomi(?: AtomSphere)?\b",
    "SAP BTP": r"\bSAP BTP\b",
    "SAP UI5": r"\bSAP UI5\b",
    "ABAP": r"\bABAP\b",
    "AgentCore": r"\bAgentCore\b",
    "Cosmos DB": r"\bCosmos\s?DB\b",
    "D365 Commerce": r"\bD365 Commerce\b|Dynamics 365 Commerce",
    "D365 F&O": r"\bD365 F&O\b|Dynamics 365 Finance\s*(?:&|and)\s*Operations",
    "Spryker": r"\bSpryker\b",
    "Team leadership": r"(?:previous|prior|proven|experience (?:in|with)).{0,35}(?:team lead|leadership|mentoring)|experience leading (?:technical initiatives|engineering teams)",
}
_REQUIRED = r"Must[ -]Haves?|Mandatory Requirements|Qualification, Competencies Experience|What we look for|Technical and Professional Requirements|Technical skillsets|Mandatory Technical Skills|Mandatory AI Skills|Core Technical Skills|Experience\s*(?:&|and)\s*Qualifications|Requirements Qualifications|Qualifications for the role|Key Skills|Primary Skills|Minimum Qualifications|Required Skills\s*(?:&|and)?\s*Qualifications|Required Technical Skills|Required Qualifications|Required Skills|Mandatory Skills|Must[ -]Have (?:Technical )?Skills(?:\s*\(Primary\))?|Must[ -]Have Qualifications|Requirements added by the job poster|Skill Requirements|Qualifications|All About You|What You.?ll Bring|What We.?re Looking (?:For|to Hire)|What Should You Bring Along|What You.?ll Need|Requirements"
_OPTIONAL = r"Preferred candidate profile|Preferred\s*/\s*Advantage|Strong preference|Preferred / Advantage|Additional\s*/\s*Good to Have|Optional Skills|Optional Tools|Secondary Skills|Recommended Qualifications|Preferred Qualifications|Preferred Skills|Preferred exposure|Nice[ -]to[ -]Haves?(?: Skills)?|Good[ -]to[ -]Haves?(?: Skills)?|Bonus(?: Points(?: If You)?)?|Desirable Skills|Additional skills preferred"
_DUTIES = (
    r"Roles?\s*(?:&|and)\s*responsibilities|Day[ -]To[ -]Day Responsibilities|Key Responsibilities|Responsibilities|What You.?ll Be Doing|What you will do|Your Impact|Your Role\s*&\s*Impact"
)
_OTHER = r"Perks and benefits|Role Summary|Detailed JD|Company Description|About the Company|About Us|Benefits|What We Offer|Required Details|How to Apply|Education Qualification"
_HEADERS = re.compile(r"\b(" + _OPTIONAL + "|" + _REQUIRED + "|" + _DUTIES + "|" + _OTHER + r")\s*:?\s*", re.IGNORECASE)
_OPTIONAL_CUE = re.compile(
    r"\bnot (?:strictly )?(?:required|mandatory|essential)\b|\boptional\b|\bpreferred\b|nice.to.have|good.to.have|\bbonus\b|desirable|beneficial|advantage|\ba (?:strong |big )?plus\b|willingness to learn|willing to learn",
    re.IGNORECASE,
)
_MUST = re.compile(
    r"\bmust\b|mandatory|required|minimum|at least|atleast|strong|solid|proficien|expert|hands.on|proven|skilled\s+in|experience\s+(?:with|in|building|developing)|knowledge\s+of|familiarity\s+with",
    re.IGNORECASE,
)
_ACTION = re.compile(
    r"\b(?:build|develop|design|implement|maintain|own|create|deliver|integrate|write|contribute|work)\w*\b",
    re.IGNORECASE,
)
_FRONT = re.compile(
    r"front[ -]?end|user[ -]facing|\bUI\b|user interfaces?|\bReact\b(?![ -]*Native)|\bAngular\b|Next\.?js",
    re.IGNORECASE,
)
_BACK = re.compile(r"back[ -]?end|server[ -]?side|\bAPIs?\b|microservices|BFF\b|database architecture", re.IGNORECASE)
_AI_WORK = re.compile(
    r"(?:build|develop|implement|integrat|design|connect)\w*[^.;\n]{0,90}(?:\bLLMs?\b|\bRAG\b|AI agents?|multi.agent|agentic|AI (?:features|applications)|AI.powered (?:features|interfaces|applications|user experiences)|AI.driven chat)",
    re.IGNORECASE,
)
_NON_ENGINEERING = re.compile(
    r"experience in communication roles|protein expression|microbiome analysis|immunoassay|develop and execute sales strategies|analy[sz]e sales data|cold calling|lead generation|brand partnerships|creative strateg|video production|spare parts catalog|HR policies|employee onboarding|executive calendars|staffing.{0,30}sales",
    re.IGNORECASE,
)


@dataclass
class Obligation:
    # Any alternative path may satisfy the clause; all skills inside a path are needed.
    paths: list[list[str]]
    strength: str
    evidence: str
    usage_scope: str = ""
    implementation: bool = False

    @property
    def skills(self):
        return {s for path in self.paths for s in path}


@dataclass
class ExperienceRequirement:
    axis: str
    minimum: float
    maximum: float | None
    mandatory: bool
    ceiling: bool
    evidence: str
    source: str = "description"
    skills: list[str] = field(default_factory=list)
    any_skill: bool = False


@dataclass
class Requirements:
    obligations: list[Obligation] = field(default_factory=list)
    experience: list[ExperienceRequirement] = field(default_factory=list)
    tracks: list[str] = field(default_factory=list)
    duties: list[str] = field(default_factory=list)
    non_engineering: bool = False
    learning_accepted: bool = False
    degree_clauses: list[tuple[str, str]] = field(default_factory=list)
    primary_platforms: list[str] = field(default_factory=list)
    ambiguities: list[str] = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


def scoped_description(title, description):
    """A multi-post advert is source data, not one combined job description."""
    if not re.search(r"qualifications and experience differ from post to post|Post Name\(s\)", description, re.I):
        return description, ""
    lines = description.splitlines()
    headings = []
    for i, line in enumerate(lines[:-1]):
        following = next((v.strip() for v in lines[i + 1:] if v.strip()), "")
        if (len(line.strip()) < 90 and re.match(r"Experience\s*:", following, re.I)
                and re.search(r"developer|engineer|designer|analyst|writer|\bhead\b", line, re.I)):
            headings.append((i, line.strip()))
    if len(headings) < 2:
        return description, ""

    def normalize(value):
        return re.sub(r"[^a-z0-9]", "", value.lower())

    chosen = next((k for k, (_, name) in enumerate(headings) if normalize(name) == normalize(title)), None)
    if chosen is None:
        return "", "Multi-vacancy advert: selected role section is missing; obtain that role's full description"
    start, name = headings[chosen]
    end = headings[chosen + 1][0] if chosen + 1 < len(headings) else len(lines)
    return "\n".join(lines[start:end]), "Scoped multi-vacancy advert to selected role: " + name


def clauses(text: str):
    # Split inline headings as well as bullet/newline JDs. Do not use the title or portal tags as obligations.
    text = re.sub(r"(?i)(Required Technical Skills)(?=Backend|Frontend)", r"\1:\n", text or "")
    text = re.sub(r"(?<=[a-z])\.(?=[A-Z][a-z])", ".\n", text or "")
    text = re.sub(r"\s+(?=(?:Technical skillsets|Additional\s*/\s*Good to Have)\s*:)", "\n", text, flags=re.I)
    text = re.sub(
        r"(?im)^[ \t]*[^\n:]{1,70}\((mandatory|required|preferred|good to have)\)[ \t]*:?[ \t]*$",
        lambda m: "Requirements:" if m[1].lower() in {"mandatory", "required"} else "Preferred Skills:",
        text,
    )
    text=re.sub(r"(?im)^(\s*(?:Must[ -]Haves?|Required Skills|Requirements))\s*\([^)]*\)\s*:?\s*$",r"\1:\n",text)
    # Generic words like "requirements" inside a sentence are not section boundaries.
    text = re.sub(r"(?im)^([ \t]*)(optional|required|mandatory)(?:[ \t]*:|[ \t]*(?=$))",
                  lambda m: "Optional Skills:" if m[2].lower() == "optional" else "Required Skills:", text)
    heading_pattern = f"{_OPTIONAL}|{_REQUIRED}|{_DUTIES}|{_OTHER}"
    text = re.sub(
        r"(?im)^[ \t*#]*(" + heading_pattern + r")[ \t]*:?[ \t]*(?=\n|$)", lambda m: "\n@@" + m[1] + "\n", text
    )
    text = re.sub(
        r"(?im)^[ \t*#]*(" + heading_pattern + r")[ \t]*:[ \t]*(?=\S)",
        lambda m: (
            m[0]
            if re.fullmatch(r"Good[ -]to[ -]Have|Nice[ -]to[ -]Have|Preferred exposure", m[1], re.IGNORECASE)
            else "\n@@" + m[1] + "\n"
        ),
        text,
    )
    text = re.sub(r"(?i)\b(required|mandatory|optional)(?:[ \t]*,[ \t]*(?:but[ \t]+)?|[ \t]+but[ \t]+)(?=[^;\n]{1,100}\b(?:required|mandatory|optional)\b)", r"\1; ", text)
    text = re.sub(r"(?i),\s*(?:but\s+)?(?=(?:familiarity with|exposure to)\b)", "; ", text)
    section = "context"
    for line in re.split(r"\n|;|(?<=[.!?])\s+(?=[A-Z•●])", text):
        line = re.sub(r"\s+", " ", line).strip(" \t•●*-").lstrip("#").strip()
        if not line:
            continue
        if re.search(r"beneficial but not required|one or more of the following is beneficial",line,re.I):
            section="preferred"
        if line.startswith("@@"):
            heading = line[2:]
            section = (
                "preferred"
                if re.fullmatch(_OPTIONAL, heading, re.IGNORECASE)
                else "required"
                if re.fullmatch(_REQUIRED, heading, re.IGNORECASE)
                else "duties"
                if re.fullmatch(_DUTIES, heading, re.IGNORECASE)
                else "context"
            )
            continue
        optional_parentheses=list(re.finditer(r"\(([^()]{1,80}\b(?:preferred|optional|good to have))\)",line,re.I))
        for item in optional_parentheses:
            yield item[1], "preferred", section
        for item in reversed(optional_parentheses):
            line=line[:item.start()]+line[item.end():]
        preference = re.search(r",\s*(?:preferably|ideally)\s+", line, re.I)
        if preference:
            prefix = line[:preference.start()]
            strength = "required" if section == "required" or _MUST.search(prefix) else "duty" if section == "duties" else "context"
            yield prefix, strength, section
            yield line[preference.end():], "preferred", section
            continue
        # An item-level preference does not change the section for subsequent mandatory items.
        strength = (
            "required"
            if re.search(r"\bmust\b|\bmandatory\b", line, re.IGNORECASE) and not _OPTIONAL_CUE.search(line)
            else "preferred"
            if section == "preferred" or _OPTIONAL_CUE.search(line)
            else "required"
            if section == "required" or _MUST.search(line)
            else "duty"
            if section == "duties"
            else "context"
        )
        yield line, strength, section


def skill_spans(text: str):
    if len(text) > 64_000:
        return list(_skill_spans.__wrapped__(text))
    return list(_skill_spans(text))


@lru_cache(maxsize=128)
def _skill_spans(text: str):
    spans = []
    for d in all_skills():
        if not d.signal_only:
            for m in re.finditer(d.pattern, text, re.IGNORECASE):
                # Relevance aliases can span "Node and Express"; obligations must retain both operands.
                start = m.start()
                if d.name == "Express" and (label := re.search(r"express", m[0], re.IGNORECASE)):
                    start += label.start()
                if d.name == "Web Performance" and re.search(r"Snowflake|Delta Lake|Synapse|database|SQL quer", text[max(0,start-55):start], re.I) and not re.search(r"web|page|vitals|render", text, re.I):
                    continue
                spans.append((start, m.end(), d.name))
    for name, rx in _NAMED.items():
        spans.extend((m.start(), m.end(), name) for m in re.finditer(rx, text, re.IGNORECASE))
    spans.sort(key=lambda x: (x[0], -(x[1] - x[0]), x[2] not in _NAMED))
    result = []
    for span in spans:
        if result and span[0] < result[-1][1]:
            continue
        result.append(span)
    return tuple(result)


def _groups(text: str, strength: str):
    original = text
    text = re.sub(r"(\b(?:Angular|React|Next\.?js|Vue)\s*(?:v\s*)?\d+(?:\.\d+)*)\+", r"\1", text, flags=re.I)
    # A parenthesized alias must not break one library-choice list into separate prerequisites.
    if re.match(r"(?:Client-side state management|Server-state/data fetching)\s*:", text, re.IGNORECASE):
        names = list(dict.fromkeys(span[2] for span in skill_spans(text)))
        return [Obligation([[name] for name in names], strength, text)] if names else []

    def notation(m):
        body = m[1]
        if re.fullmatch(r"ES\d+(?:\.\d+)?\+?", body.strip(), re.IGNORECASE):
            return " "
        envelope = re.search(
            r"(?:tools|frameworks|languages|solutions|pipelines|systems|technologies)[^()]{0,40}$",
            text[: m.start()],
            re.IGNORECASE,
        )
        logical = len(skill_spans(body)) >= 2 and re.search(r"\band\b|\bor\b|/|&", body, re.IGNORECASE)
        return m[0] if envelope or logical else " " + body + " "

    # Parenthetical notation such as ES6+ or "using Jest" is not a Boolean group.
    text = re.sub(r"\(([^()]*)\)", notation, text)
    envelopes = list(
        re.finditer(
            r"(?:tools|frameworks|languages|solutions|pipelines|systems|technologies)[^()]{0,40}\(([^()]*)\)",
            text,
            re.IGNORECASE,
        )
    )
    groups = []
    covered = []
    # Example lists may contain unrecognized products; those tokens must not split one OR list into several ANDs.
    example = re.search(r"(?:such as|e\.?g\.?[,]?|for example|\blike)\s+", text, re.IGNORECASE)
    if example and not any(a.start() <= example.start() < a.end() for a in envelopes):
        tail = re.split(
            r"\s+(?:and (?:experience|expertise|knowledge)|including|while|with strong)\b",
            text[example.end() :],
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        names = list(dict.fromkeys(span[2] for span in skill_spans(tail)))
        if len(names) >= 2:
            groups.append(Obligation([[name] for name in names], strength, text))
            covered.append((example.end(), example.end() + len(tail)))
    for envelope in envelopes:
        names = list(dict.fromkeys(s[2] for s in skill_spans(envelope[1])))
        if len(names) >= 2 and not re.search(r"\ball\b|\band\b", envelope[1], re.IGNORECASE):
            groups.append(Obligation([[name] for name in names], strength, text))
            covered.append(envelope.span())
    spans = [span for span in skill_spans(text) if not any(a <= span[0] < b for a, b in covered)]
    chains = []
    for span in spans:
        if chains and re.fullmatch(
            r"[\s(),]*(?:(?:and/or|and|or|/|&|\+)[\s(),]*)*", text[chains[-1][-1][1] : span[0]], re.IGNORECASE
        ):
            chains[-1].append(span)
        else:
            chains.append([span])
    for chain in chains:
        names = list(dict.fromkeys(x[2] for x in chain))
        part = text[chain[0][0] : chain[-1][1]]
        prefix = text[: chain[0][0]]
        example = bool(
            re.search(
                r"(?:such as|e\.?g\.?|for example|\blike|languages?\s*[:(]|frameworks?\s*[:(]|at least one[^.]{0,60}|one of[^.]{0,40})[,\s]*$",
                prefix,
                re.IGNORECASE,
            )
        )
        stack_choices = (
            bool(re.search(r"\bstack\b", prefix, re.IGNORECASE))
            and len(set(names) & {"Python", "Java", "Node.js", ".NET", "Rust", "Go", "PHP"}) > 1
        )
        if stack_choices:
            example = False
        alternative = (
            bool(re.search(r"/|\bor\b", part, re.IGNORECASE))
            or example
            or bool(re.match(r"\s*,?\s*or (?:another|similar|equivalent)", text[chain[-1][1] :], re.IGNORECASE))
            or bool(
                re.search(
                    r"language.agnostic|often includes|modern build tools|(?:tools|frameworks|technologies|solutions|systems)[^.]{0,30}\(\s*$",
                    prefix,
                    re.IGNORECASE,
                )
            )
        )
        # Framework/language example sets mean an applicable implementation path, never every named language.
        if re.search(
            r"(?:client.side|server.side)?\s*state management\s*:|data.fetching\s*:", text, re.IGNORECASE
        ) and not re.search(r"\band\b|\bboth\b", part, re.IGNORECASE):
            alternative = True
        if (
            example
            or re.search(r"often includes|language.agnostic|modern build tools", text, re.IGNORECASE)
            or (alternative and len(chain) == 1)
        ):
            groups.append(Obligation([[n] for n in names], strength, text))
        else:
            gaps = [text[left[1] : right[0]] for left, right in pairwise(chain)]
            opening = re.search(r"\(*\s*$", prefix)[0]
            closing = re.match(r"\s*\)*", text[chain[-1][1] :])[0]
            paths = paths_for_chain([x[2] for x in chain], gaps, opening, closing, standard_precedence=stack_choices)
            if alternative and re.match(
                r"\s*,?\s*or (?:another|similar|equivalent)", text[chain[-1][1] :], re.IGNORECASE
            ):
                paths = [[name] for name in names]
            groups.append(Obligation(paths, strength, text))
    for group in groups:
        group.evidence = original
    return groups


def _obligations(text: str, strength: str):
    if re.search(r"and/or\s+(?:experience|expertise|proficien)", text, re.IGNORECASE):
        paths = []
        for part in re.split(r"\s+and/or\s+", text, flags=re.IGNORECASE):
            combined = [[]]
            for group in _groups(part, strength):
                combined = [list(dict.fromkeys(a + b)) for a, b in product(combined, group.paths)]
            paths.extend(combined)
        return [Obligation([path for path in paths if path], strength, text)] if any(paths) else []
    return _groups(text, strength)


_EXP = re.compile(
    r"(?<![\d.])(\d{1,2}(?:\.\d+)?)\s*(?:(?:[-–—]|to)\s*(\d{1,2}(?:\.\d+)?)\s*)?(\+)?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)


def experience_requirements(text: str, strength: str):
    def tenure_spans(value):
        # Keep matching's broad SQL taxonomy for relevance; experience axes stay product-specific.
        products=[(m.start(),m.end(),precise_topics(m[0])[0])for m in re.finditer(
            r"\bpostgres(?:ql)?\b|\bmysql\b|\bms\s+sql\b|\bsql\s+server\b|\boracle\s+(?:db|database)\b|\bpl/?sql\b", value, re.I)]
        return list(dict.fromkeys(next((p for p in products if p[0]<end and start<p[1]),(start,end,skill))
                                  if skill=="SQL"else(start,end,skill)for start,end,skill in skill_spans(value)))
    found = []
    matches = list(_EXP.finditer(text))
    for i, m in enumerate(matches):
        if i and matches[i - 1].end() + 4 >= m.start():
            continue
        lo = float(m[1])
        hi = float(m[2]) if m[2] else None
        if lo > 40 or (hi is not None and hi < lo):
            continue
        tail = text[m.end() : matches[i + 1].start() if i + 1 < len(matches) else len(text)]
        before = text[max(0, m.start() - 70) : m.start()]
        if re.search(r"\bage\b|\baged\b", before, re.I) and not re.match(r"\s*(?:of\s+)?(?:work |professional |relevant )?experience", tail, re.I):
            continue
        if re.search(r"of (?:industry presence|history|excellence)|in business", tail, re.IGNORECASE) or (re.search(r"\bwith (?:over |more than )?$", before, re.I) and re.match(r"\s*of expertise[, ]", tail, re.I) and not re.search(r"candidate|applicant|you|must|required|minimum|looking for|seeking", text, re.I)):
            continue
        if re.search(r"company|founded|established|legacy", before, re.IGNORECASE) and not re.search(
            r"you|candidate|required|experience", text, re.IGNORECASE
        ):
            continue
        if re.search(r"full.time education|years? of education|schooling", text, re.IGNORECASE):
            continue
        scope = tail[:170]
        if re.search(
            r"(?:company|organization|firm).{0,35}(?:industry experience|years)", text, re.IGNORECASE
        ) or re.search(r"years of industry experience.{0,30}(?:organization|company)", text, re.IGNORECASE):
            continue
        lower = scope.lower()
        axis = "overall"
        skills = []
        if re.match(r"[’'\s]*(?:(?:of|in)\s+)?(?:(?:experience|professional experience)\s+(?:in|with)\s+)?(?:engineering\s*/\s*project management|engineering management|project management|team management)", scope, re.I):
            axis = "management"
        elif re.search(r"leadership|as (?:a )?(?:technical |team )?lead", re.split(r",|\bincluding\b", lower, maxsplit=1)[0]):
            axis = "leadership"
        elif re.search(r"senior[ -]level", lower):
            axis = "seniority"
        elif re.match(r"[’\'\s]*(?:(?:of|in)\s+)?(?:(?:relevant|professional|hands.on)\s+)*(?:experience (?:in|with)\s+)?(?:software (?:engineering|development)|(?:relevant )?technology experience)", scope, re.I):
            axis = "overall"
        elif re.search(r"(?:ai|machine learning).{0,70}\bor\s+software (?:development|engineering)", lower):
            axis = "overall"  # explicit alternative; this does not prove AI production ownership
        elif re.search(r"overall|total|professional software", lower):
            axis = "overall"
        elif re.search(r"building integrations (?:against|with|using) (?:REST )?APIs?",scope,re.I):
            axis = "activity:REST API integrations"
        elif re.search(r"distributed systems?", lower):
            axis = "distributed_systems"
        elif (re.search(r"full[ -]?stack|front[ -]?end\s+(?:and|&)\s+back[ -]?end", lower)
              or re.search(r"full[ -]?stack (?:development )?experience\s*:\s*$", before, re.I)):
            axis = "fullstack"
        elif (
            (specific := re.search(r"(?:experience\s+)?(?:in|with|using)\s+", scope, re.IGNORECASE))
            and not re.search(
                r"\b(?:building|developing|designing|maintaining|applications?|systems?)\b",
                scope[: specific.start()],
                re.IGNORECASE,
            )
            and (named := tenure_spans(scope[specific.end() :]))
            and named[0][0] < 3
        ):
            axis = "skill"
            skills = [named[0][2]]
            # Keep a directly joined language alternative, but do not extend tenure to later illustrative skills.
            for left, right in pairwise(named):
                if not re.fullmatch(
                    r"\s*(?:/|or|and|and/or|&)\s*",
                    scope[specific.end() + left[1] : specific.end() + right[0]],
                    re.IGNORECASE,
                ):
                    break
                skills.append(right[2])
        elif re.search(r"front[ -]?end|\bUI\b|web (?:applications?|development)", scope, re.IGNORECASE):
            axis = "frontend"
        elif re.search(r"back[ -]?end|server[ -]?side", lower):
            axis = "backend"
        elif re.search(
            r"(?:GenAI|generative AI|AI/ML|AI application|LLM|machine learning|AI.powered|UIs for LLM)",
            scope,
            re.IGNORECASE,
        ):
            axis = "ai_ui" if re.search(r"\bUIs?\b|user experience|front", scope, re.IGNORECASE) else "ai"
        elif re.match(
            r"[’'\s]*(?:(?:of|in)\s+)?(?:(?:relevant|professional|hands.on)\s+)*(?:experience (?:in|with)\s+)?software (?:engineering|development)",
            scope,
            re.IGNORECASE,
        ):
            axis = "overall"
        else:
            skills = list(dict.fromkeys(s[2] for s in tenure_spans(scope)))[:3]
            if skills:
                axis = "skill"
            elif re.search(r"years?\s*(?:in|with|of|using)?\s*$", before, re.IGNORECASE):
                axis = "overall"
        if axis == "fullstack":
            # A generic role duration does not apply to a following stack list. Preserve a
            # tenure qualification explicitly bound to a stack ("development using Python").
            bound = re.search(
                r"full[ -]?stack(?: development| engineering| developer| engineer| applications?)?(?: experience)?\s+(?:using|in|with)\s+",
                scope, re.I)
            platforms = {"Python", "Node.js", "Java", ".NET", "Django", "FastAPI"}
            if bound:
                stack = re.split(r"[,;(]|\b(?:including|such as|for example)\b", scope[bound.end():], 1, flags=re.I)[0]
                named = skill_spans(stack)
                if named and named[0][0] == 0:
                    skills = [s[2] for s in named if s[2] in platforms]
            else:
                skills = [name for _, end, name in skill_spans(scope) if name in platforms
                          and re.match(r"\s+full[ -]?stack\b", scope[end:], re.I)]
        if axis == "skill":
            # General framework tenure never establishes tenure on a particular major version.
            topics = precise_topics(scope)
            if len(skills) == 1 and len(topics) == 1 and skills[0] in {"Generative AI", "RAG"}:
                skills = topics
            skills = [
                next((t for t in topics if t.startswith(s + " ") and t[len(s) + 1 :][:1].isdigit()), s) for s in skills
            ]
        hard = (
            strength == "required"
            or bool(m[3])
            or bool(re.search(r"shipping production|senior.level delivery", scope, re.I))
            or bool(
                re.search(
                    r"minimum|at least|atleast|must|mandatory|maximum|at most|no more than", before, re.IGNORECASE
                )
            )
        )
        found.append(
            ExperienceRequirement(
                axis,
                lo,
                hi,
                hard and strength != "preferred",
                bool(re.search(r"maximum|at most|no more than", before, re.IGNORECASE)),
                text,
                skills=list(dict.fromkeys(skills)),
                any_skill=bool(re.search(r"/|\bor\b", scope, re.IGNORECASE)),
            )
        )
        if axis == "skill" and re.search(r"\band\s+AI application development", scope, re.IGNORECASE):
            found.append(ExperienceRequirement("ai", lo, hi, hard and strength != "preferred", False, text))
    return found


def analyze_requirements(job) -> Requirements:
    out = Requirements()
    out.learning_accepted = bool(
        re.search(r"required hard skills.{0,25}(?:or|/)\s*willingness to learn", job.description, re.IGNORECASE)
    )
    seen = set()
    front = back = ai = False
    parsed_clauses = list(clauses(job.description))
    consumed = set()
    for index, (text, strength, section) in enumerate(parsed_clauses):
        if index in consumed:
            continue
        if re.search(
            r"one or more of(?: the following)?|at least one (?:framework|language|stack)|one of the following",
            text,
            re.IGNORECASE,
        ):
            paths = []
            for offset in range(index + 1, len(parsed_clauses)):
                item, item_strength, _ = parsed_clauses[offset]
                spans = skill_spans(item)
                remainder = item
                for start, end, _name in reversed(spans):
                    remainder = remainder[:start] + remainder[end:]
                if not spans or re.sub(r"[\s,/.&()+-]", "", remainder) or item_strength == "preferred":
                    break
                paths.append(list(dict.fromkeys(span[2] for span in spans)))
                consumed.add(offset)
            if paths:
                out.obligations.append(
                    Obligation(paths, strength, text + " " + "; ".join(" + ".join(path) for path in paths))
                )
                continue
        # Count work assignments, not AI company descriptions or use of code assistants.
        action = bool(_ACTION.search(text))
        collaboration = bool(
            re.search(
                r"(?:work closely|collaborat|partner|coordinat).{0,50}(?:teams?|designers|developers|stakeholders)",
                text,
                re.IGNORECASE,
            )
        )
        is_duty = not collaboration and (
            section == "duties"
            or (section == "context" and action and not re.search(r"company description|about us", text, re.IGNORECASE))
        )
        if re.search(r"(?:exposure|explore|where relevant).*(?:AI-assisted|LangChain|LangGraph)", text, re.IGNORECASE):
            strength = "preferred"
        if is_duty:
            out.duties.append(text)
            front = front or bool(action and _FRONT.search(text))
            back = back or bool(
                re.search(
                    r"\b(?:build|develop|design|implement|maintain|own|write)\w*\b[^.;]{0,100}(?:back[ -]?end|server[ -]?side|\bAPIs?\b|microservices|BFF)",
                    text,
                    re.IGNORECASE,
                )
                and not (
                    re.search(r"integrat|consum", text, re.IGNORECASE)
                    and _FRONT.search(text)
                    and not re.search(r"backend (?:services|development)|server[ -]?side|BFF", text, re.IGNORECASE)
                )
            )
            ai = ai or bool(_AI_WORK.search(text))
        if not collaboration and (strength == "required" or strength == "preferred" or (is_duty and action)):
            # A career-domain alternative is not a cumulative list of mandatory AI/ML skills.
            # Remove only that phrase, preserving explicit requirements before/after it.
            alternative = re.search(
                r"(?:applied\s+)?\b(?:AI|machine learning).{0,70}\bor\s+software (?:development|engineering)|software development\s*[,/]\s*AI\s*/\s*ML(?: related roles)?|software engineering\s*,[^.;]{0,120}\bor\s+data engineering",
                text, re.I,
            )
            obligation_text = text[:alternative.start()] + text[alternative.end():] if alternative else text
            # Consuming a service in a frontend is API integration, not implementation tenure on its frameworks.
            if re.search(r"consum(?:e|ing)|integrat(?:e|ing)", text, re.I) and re.search(r"(?:Python|backend)(?: APIs|[ -]based services| backends?)", text, re.I) and not re.search(r"build|implement|develop|own", text, re.I):
                obligation_text = re.sub(r"\([^)]*(?:FastAPI|Django)[^)]*\)", "", obligation_text)
            for ob in _obligations(obligation_text, strength):
                key = (tuple(tuple(p) for p in ob.paths), ob.strength, ob.evidence)
                if key not in seen:
                    if re.search(r"used in production|in production systems|production.level.*hands.on",text,re.I) and ("BI tool" in ob.skills or "BI tool" not in {v[2] for v in skill_spans(text)}):
                        ob.usage_scope="production"
                    ob.implementation=bool(is_duty and action and strength!="preferred"
                        and re.search(r"\b(?:build|develop|implement|maintain)\w*(?:\s+and\s+(?:integrate|develop|implement|maintain))?\s+(?:(?:scalable|secure|reliable|new|modern|enterprise)\s+){0,3}(?:back[ -]?end\s+(?:services|APIs|applications)|server[ -]?side\s+(?:services|APIs|applications)|(?:REST(?:ful)?\s+)?APIs)\b[^.]{0,60}\b(?:using|in|with)\s",text,re.I)
                        and not re.search(r"optional|exposure|familiarity|learn|where relevant",text,re.I))
                    out.obligations.append(ob)
                    seen.add(key)
        if strength=="required":
            for conjunct in re.finditer(r"\band\s+((?:at least one|one or more|a valid)[^.;]{2,140})",text,re.I):
                predicate=conjunct[1].strip()
                if not skill_spans(predicate):
                    out.ambiguities.append("Unmapped mandatory conjunct needs verified evidence: "+predicate+" ["+text+"]")
        out.experience.extend(experience_requirements(text, strength))
        if re.search(r"experience|professional software development", text, re.IGNORECASE) and any(
            int(m[1]) > 40 for m in re.finditer(r"\b(\d{2,})\s*(?:years|yrs)\b", text, re.IGNORECASE)
        ):
            out.ambiguities.append(
                "Ambiguous employer experience wording; do not infer a missing range separator: " + text
            )
        if re.search(r"bachelor|master|B\.E\.?\b|B\.?Tech|MCA|BCA|degree", text, re.IGNORECASE):
            out.degree_clauses.append((text, strength))
    qualification_text = " ".join(text for text, strength, section in parsed_clauses
                                  if section == "required" or (strength == "required" and
                                      re.search(r"experience|proficiency|skilled in", text, re.I)))
    qualification_ai = bool(
        re.search(r"GenAI|generative AI|agentic AI", qualification_text, re.I)
        and re.search(r"\bRAG\b|LLM|AI agents?", qualification_text, re.I)
        and re.search(r"Python|FastAPI", qualification_text, re.I)
        and not re.search(r"(?:train|pre.train) (?:foundation|large language) models|ML research", job.description, re.I))
    if not out.tracks and re.search(r"full[ -]?stack",job.title+"\n"+"\n".join(out.duties),re.I):
        out.tracks.append("fullstack")
    if ai or qualification_ai:
        out.tracks.append("fullstack_ai")
    if front and back:
        out.tracks.append("fullstack")
    if front:
        out.tracks.append("frontend")
    if not out.tracks:
        # Clear qualifications can establish a track even in a JD with an unlabelled duty paragraph.
        req = {s for ob in out.obligations if ob.strength == "required" for s in ob.skills}
        fe = req & {"React", "Angular", "Next.js", "Vue", "JavaScript", "TypeScript"}
        be = req & {"Python", "Node.js", "FastAPI", "Flask", "Django", "Java", "Spring Boot", ".NET"}
        if fe and be:
            out.tracks.append("fullstack")
        elif fe:
            out.tracks.append("frontend")
        elif back:
            out.tracks.append("backend")
    if (
        front
        and not back
        and re.search(
            r"(?:strong|hands.on|expertise|proficiency)[^.\n]{0,60}(?:Node\.?js|FastAPI|Python|Java|NestJS)",
            job.description,
            re.IGNORECASE,
        )
        and "fullstack" not in out.tracks
    ):
        out.tracks.insert(0, "fullstack")
    application_work = re.search(
        r"(?:build|develop|implement)[^.\n]{0,80}(?:user interface|frontend|front.end|software application|web application|REST API|backend service)",
        job.description, re.I)
    unrelated = (re.search(r"SEO account|Search Engine Optimization Manager|fashion model|content creator|modeling portfolio",
                           job.title, re.I) or re.search(r"international BPO|non.calling|back.office|no calling",
                                                       job.description, re.I)) and not application_work
    infrastructure_text=" ".join(text for text,strength,_ in parsed_clauses if strength in {"required","duty"})
    infrastructure = (re.search(r"\b(?:IAM|VPC)\b", infrastructure_text, re.I)
                      and re.search(r"provision|infrastructure|CDK", infrastructure_text, re.I) and not application_work)
    out.non_engineering = bool(unrelated or infrastructure or (_NON_ENGINEERING.search(job.description) and not (front or back or ai)))
    required_core = {s for ob in out.obligations if ob.strength == "required" for s in ob.skills} & CORE_PLATFORMS
    role_platforms = {s[2] for s in skill_spans(job.title)}
    declared_stack=re.search(r"\b(Java|Python|Node\.?js|\.NET) Full[ -]?Stack (?:Developer|Engineer)\b",job.description[:1000],re.I)
    if declared_stack:role_platforms.update(s[2] for s in skill_spans(declared_stack[0]))
    for text,strength,_ in parsed_clauses:
        if strength=="required" and re.match(r"(?:Java|Python|Node\.?js|\.NET)\b",text,re.I) and re.search(r"production.level.*hands.on",text,re.I):
            role_platforms.update(s[2] for s in skill_spans(text))
    # A core-role mismatch needs a named primary stack, not absence of an arbitrary CV keyword.
    if re.search(r"(?:expertise|proficiency|proficient|expert)\s+(?:in|with)\b", job.description[:600], re.IGNORECASE):
        role_platforms.update(s[2] for s in skill_spans(job.description[:600]))
    out.primary_platforms = sorted(required_core & role_platforms)
    if re.search(r"primarily frontend.focused|frontend[^\n]{0,20}Primary Skill", job.description, re.IGNORECASE):
        out.primary_platforms = [p for p in out.primary_platforms if p in {"SFCC", "PWA Kit", "React Native"}]
    # A missing listing date is handled by recency, not by this requirement model.
    if not out.experience and job.experience_text:
        out.experience.extend(experience_requirements(job.experience_text, "context"))
        for exp in out.experience:
            exp.source = "listing"
    listing = list(_EXP.finditer(job.experience_text or ""))
    if listing and listing[0][2]:
        low, high = float(listing[0][1]), float(listing[0][2])
        for exp in list(out.experience):
            digits = str(int(exp.minimum))
            if (exp.source == "description" and exp.maximum is None and len(digits) == 2
                    and exp.minimum >= 20 and low <= int(digits[0]) < int(digits[1]) <= high):
                out.ambiguities.append(f"Malformed experience token {digits} years conflicts with listing {low:g}-{high:g}; verify the original range")
                out.experience.remove(exp)
    return out


CORE_PLATFORMS = {
    "SAP BTP", "SAP UI5", "ABAP",
    "Java",
    "Spring Boot",
    ".NET",
    "PHP",
    "Rust",
    "C++",
    "Scala",
    "SFCC",
    "D365 Commerce",
    "D365 F&O",
    "Spryker",
    "React Native",
}


def candidate_ranges(profile):
    from app.candidate import CandidateEvidence, identity

    evidence = CandidateEvidence(profile)
    out = {}
    topics = {"overall", "frontend", "backend", "fullstack", "distributed_systems", "Generative AI", "AI Chat UI"}
    topics.update(profile.skills.years)
    topics.update(evidence.denied_skills("professional"))
    topics.update(f.key[11:] for f in evidence.facts if f.key.startswith("experience."))
    for topic in topics:
        duration = evidence.duration(topic)
        if duration:
            key = (
                topic
                if topic in {"overall", "frontend", "backend", "fullstack", "distributed_systems"}
                else "ai"
                if topic == "Generative AI"
                else "ai_ui"
                if topic == "AI Chat UI"
                else "skill:" + identity(topic)
            )
            out[key] = (duration.minimum, duration.maximum, duration.source)
    return out


def evaluate_obligations(requirements, profile, mine, evidence=None):
    if evidence is None:
        from app.answers.knowledge import CandidateKnowledge

        evidence = CandidateKnowledge(profile).facts
    blockers = []
    flags = []
    checks = []
    flags.extend(requirements.ambiguities)
    for ob in requirements.obligations:
        # Match a general capability through a documented implementation, while retaining exact named tools.
        capabilities = {
            "Design Systems": [{"React", "Storybook"}],
            "SSR": [{"Next.js"}],
            "UI/UX": [{"Responsive Design", "Accessibility"}],
        }

        def supported(skill, capabilities=capabilities):
            ordinary = skill in mine or any(path <= mine for path in capabilities.get(skill, []))
            production_required = ob.usage_scope == "production" or (ob.strength == "required" and re.search(
                r"(?:sustained|proven|extensive) production experience|experience[^.;]{0,80}in production systems", ob.evidence, re.I))
            if not ordinary or not production_required:
                return ordinary
            from app.candidate import CandidateEvidence
            candidate = CandidateEvidence(profile)
            topics = precise_topics(ob.evidence)
            topic = next((t for t in topics if t.startswith(skill + " ") and t[len(skill)+1:][:1].isdigit()), skill)
            duration = candidate.duration(topic, scope="production")
            return candidate.usage(topic, level="production") is True or bool(duration and duration.minimum > 0)

        satisfied = any(all(supported(skill) for skill in path) for path in ob.paths)
        check = dict(
            **asdict(ob),
            satisfied=satisfied,
            classification="documented"
            if satisfied
            else "preferred_or_context"
            if ob.strength != "required" and not ob.implementation
            else "missing_evidence",
            exact_skill_evidence=any(all(skill in mine for skill in path) for path in ob.paths),
        )
        checks.append(check)
        if satisfied or (ob.strength != "required" and not ob.implementation):
            continue
        transfer = _transferable_support(ob, mine, evidence)
        if transfer:
            check.update(classification="transferable_support", evidence_sources=transfer, fit_eligible=True)
            continue
        if requirements.learning_accepted and not re.search(r"must have|mandatory", ob.evidence, re.IGNORECASE):
            checks[-1]["learning_accepted"] = True
            continue
        missing = ob.skills - mine
        text = " / ".join(" + ".join(p) for p in ob.paths)
        production_scope = ob.usage_scope=="production" or bool(re.search(
            r"(?:sustained|proven|extensive) production experience|experience[^.;]{0,80}in production systems", ob.evidence, re.I))
        message = ("Required production scope not documented: " if production_scope else "Required capability not documented: ") + f"{text} [{ob.evidence}]"
        # A broad stack summary cannot silently override a detailed, explicit alternative.
        choices = [
            choice.skills
            for choice in requirements.obligations
            if re.search(
                r"one or more of(?: the following)?|at least one (?:framework|language|stack)",
                choice.evidence,
                re.IGNORECASE,
            )
        ]
        ambiguous = (
            any(ob.skills <= choice for choice in choices)
            and not re.search(r"mandatory|must|required|essential|\bboth\b", ob.evidence, re.IGNORECASE)
            and not re.search(
                r"one or more of(?: the following)?|at least one (?:framework|language|stack)",
                ob.evidence,
                re.IGNORECASE,
            )
        )
        core = missing and all(any(s in requirements.primary_platforms for s in set(path) - mine) for path in ob.paths)
        check["classification"] = (
            "ambiguous_employer_requirement" if ambiguous else "core_role_mismatch" if core else "missing_evidence"
        )
        if ambiguous:
            message = "Conflicting stack summary versus detailed alternatives: " + ob.evidence
        elif core:
            message = "Core role mismatch with documented candidate focus: " + text + " [" + ob.evidence + "]"
        # Missing a supporting or unclassified CV keyword is not evidence of incapability.
        (blockers if core and not ambiguous else flags).append(message)
    for text, strength in requirements.degree_clauses:
        if strength == "preferred":
            continue
        required = bool(re.search(r"mandatory|required|must", text, re.IGNORECASE))
        engineering = bool(
            re.search(r"bachelor of engineering|\bB\.E\.?\b|(?-i:\bBE\b)|\bB\.?Tech", text, re.IGNORECASE)
        )
        if (
            required
            and engineering
            and not re.search(r"equivalent|related (?:field|degree)|MCA|BCA", text, re.IGNORECASE)
        ):
            degrees = " ".join(e.degree for e in profile.professional.education)
            if not re.search(r"bachelor of engineering|\bB\.E\.?\b|(?-i:\bBE\b)|\bB\.?Tech", degrees, re.IGNORECASE):
                (blockers if degrees else flags).append("Mandatory engineering degree is not documented: " + text)
        elif engineering and strength=="required" and not re.search(r"equivalent|MCA|BCA",text,re.I):
            degrees=" ".join(e.degree for e in profile.professional.education)
            if not re.search(r"B\.?Tech|B\.E\.?\b|bachelor of engineering",degrees,re.I):
                flags.append("Ambiguous engineering-degree/equivalence requirement: "+text)
    if requirements.non_engineering:
        blockers.append("Core role duties fall outside frontend, full-stack and AI application engineering")
    return list(dict.fromkeys(blockers)), list(dict.fromkeys(flags)), checks


def _transferable_support(ob, mine, evidence):
    """Suitability evidence only: never creates an exact skill or a screening answer."""
    if re.search(
        r"must|mandatory|minimum|\byears?\b|proven|production|hands.on|expertise|proficiency|experience (?:with|in|building)",
        ob.evidence,
        re.IGNORECASE,
    ):
        return []
    owned = [f for f in evidence if f.kind in {"role", "project", "resume_project", "resume_skill"}]
    if (ob.skills - mine <= {"Enzyme", "Flux"}
            and re.search(r"knowledge of React tools including", ob.evidence, re.I)
            and {"React", "Redux"} <= mine and mine & {"Jest", "React Testing Library", "Playwright"}):
        return [f.key for f in owned if re.search(r"Jest|Testing Library|Playwright|Redux", f.text, re.I)]
    if (
        ob.skills <= {"React Query", "SWR", "RTK Query"}
        and re.match(r"Server-state/data fetching\s*:", ob.evidence, re.IGNORECASE)
        and {"React", "GraphQL"} <= mine
    ):
        return [
            f.key for f in owned if re.search(r"Apollo Client|client.side cach|server.state", f.text, re.IGNORECASE)
        ] or (["skills.secondary:Apollo Client"] if "Apollo Client" in mine else [])
    if (
        ob.skills <= {"Docker", "Linux"}
        and re.search(r"fundamentals|basic", ob.evidence, re.IGNORECASE)
        and {"Docker", "AWS"} <= mine
    ):
        return [f.key for f in owned if re.search(r"containeriz|deployments?|CI/CD", f.text, re.IGNORECASE)]
    if ob.skills - mine == {"Microservices"} and {"Python", "FastAPI", "REST APIs"} <= mine:
        return [
            f.key
            for f in owned
            if re.search(r"backend|REST APIs", f.text, re.IGNORECASE)
            and re.search(r"authentication|caching|asynchronous", f.text, re.IGNORECASE)
        ]
    return []


def evaluate_experience(requirements, profile):
    ranges = candidate_ranges(profile)
    blockers = []
    flags = []
    checks = []
    for req in requirements.experience:
        keys = ["skill:" + s for s in req.skills] if req.axis == "skill" else [req.axis]
        # Explicit framework durations on an otherwise full-stack requirement remain separate unknowns.
        if req.axis == "fullstack" and req.skills:
            keys += ["skill:" + s for s in req.skills]
        if req.any_skill and req.skills:
            options = ["skill:" + s for s in req.skills]
            # One proven alternative is enough. An unknown alternative must not become a known incompatibility.
            best = min(
                options,
                key=lambda key: (
                    0
                    if key in ranges and ranges[key][0] >= req.minimum
                    else 2
                    if key in ranges and ranges[key][1] is not None and ranges[key][1] < req.minimum
                    else 1,
                    -(ranges[key][1] if ranges[key][1] is not None else ranges[key][0]) if key in ranges else 0
                ),
            )
            keys = [key for key in keys if key not in options] + [best]
        for key in keys:
            known = ranges.get(key)
            if key.startswith("activity:"):
                from app.candidate import CandidateEvidence
                duration=CandidateEvidence(profile).duration(key.removeprefix("activity:"))
                known=(duration.minimum,duration.maximum,duration.source) if duration else None
            scoped = (
                "administration"
                if re.search(r"administration|administering|infrastructure ownership", req.evidence, re.IGNORECASE)
                else "ownership"
                if re.search(r"owned end.to.end|team leadership|architecture leadership", req.evidence, re.IGNORECASE)
                else "production"
                if re.search(r"production|deployed", req.evidence, re.IGNORECASE)
                else None
            )
            if scoped:
                from app.candidate import CandidateEvidence

                duration = CandidateEvidence(profile).duration(
                    key.removeprefix("skill:")
                    if key.startswith("skill:")
                    else "AI Chat UI"
                    if req.axis == "ai_ui"
                    else "Generative AI" if req.axis == "ai" else req.axis,
                    scope=scoped,
                )
                known = (duration.minimum, duration.maximum, duration.source) if duration else None
            state = "unknown"
            if known:
                lo, hi, source = known
                state = "met" if lo >= req.minimum else "below" if hi is not None and hi < req.minimum else "uncertain"
                if req.ceiling and lo > (req.maximum if req.maximum is not None else req.minimum):
                    state = "above maximum"
            else:
                lo = hi = source = None
            checks.append(
                dict(
                    **asdict(req),
                    candidate_axis=key,
                    candidate_minimum=lo,
                    candidate_maximum=hi,
                    candidate_source=source,
                    state=state,
                )
            )
            if req.mandatory and state != "met":
                message = (
                    f"{key} experience requires {req.minimum:g}+ years; "
                    + (
                        f"documented {lo:g}–{hi:g}"
                        if hi is not None
                        else f"documented {lo:g}+; upper bound unknown"
                        if lo is not None
                        else "duration not documented"
                    )
                    + f" [{req.evidence}]"
                )
                (blockers if state in {"below", "above maximum"} else flags).append(message)
            elif not req.mandatory and state in {"below", "uncertain"} and req.source != "listing":
                if (
                    state == "below"
                    and hi is not None
                    and req.minimum - hi > profile.matching.experience_tolerance_years
                ):
                    blockers.append(
                        f"Advertised {key} minimum {req.minimum:g} years exceeds documented {lo:g}–{hi:g} [{req.evidence}]"
                    )
                    continue
                flags.append(f"Advertised {key} minimum {req.minimum:g} years needs clarification [{req.evidence}]")
    return list(dict.fromkeys(blockers)), list(dict.fromkeys(flags)), checks
