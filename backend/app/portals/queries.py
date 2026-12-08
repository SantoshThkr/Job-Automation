"""Deterministic three-track discovery queries; titles never establish eligibility."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TARGET_TITLES = {
    "frontend": [
        "Senior Frontend Engineer",
        "Senior Frontend Developer",
        "Senior React Developer",
        "React.js Developer",
        "Next.js Developer",
        "UI Engineer",
        "Frontend Lead",
        "JavaScript Developer",
        "TypeScript Developer",
        "Angular Developer",
        "Frontend Software Engineer",
    ],
    "fullstack": [
        "Senior Full-Stack Engineer",
        "Full-Stack Developer",
        "Python Full-Stack Developer",
        "React Python Developer",
        "React FastAPI Developer",
        "Node.js Full-Stack Developer",
        "MERN Stack Developer",
        "Full-Stack Software Engineer",
        "Software Engineer Full Stack",
    ],
    "fullstack_ai": [
        "Full-Stack AI Engineer",
        "AI Application Engineer",
        "Generative AI Developer",
        "GenAI Engineer",
        "LLM Application Developer",
        "RAG Developer",
        "AI Integration Engineer",
        "Agentic AI Developer",
        "Python AI Developer",
        "AI Software Engineer",
    ],
}
_OFF = re.compile(
    r"\b(?:manager|management|sales|accountant|graphic|designer|recruiter|marketing|director|internship|mobile|native|devops|tester|qa|research|scientist|training)\b",
    re.IGNORECASE,
)

def unrelated_occupation(title):
    """Conservative card filter; an explicitly mixed engineering vacancy needs its JD."""
    relevant = re.search(r"(?:front[ -]?end|react(?:\.?js)?|next\.?js|angular|full[ -]?stack|(?:gen|agentic|application)\s*ai|ai application)[^/]{0,35}(?:developer|engineer)|(?:developer|engineer)[^/]{0,30}(?:front[ -]?end|full[ -]?stack)", title, re.I)
    if relevant:
        return False
    return bool(re.search(r"\b(?:accountants?|content writers?|graphic designers?|business analysts?|ppc (?:lead|manager|specialist)|research fellows?|spacecraft engineers?|social media managers?|sales executives?|customer (?:service|support) representatives?|business development executives?)\b", title, re.I))


@dataclass
class QuerySpec:
    keywords: str
    track: str
    group: str
    aliases: list[str] = field(default_factory=list)


def query_track(title):
    low = title.lower()
    if _OFF.search(low):
        return None
    if not re.search(r"engineer|developer|development|\blead\b", low) and not re.fullmatch(
        r"react(?:\.?js)?|next\.?js|angular|typescript|javascript|full[ -]?stack(?: ai)?|mern", low
    ):
        return None
    if re.search(
        r"\b(?:genai|generative ai|llm|rag|agentic)\b|\bai (?:application|integration|software|developer)|\bpython ai\b|full[ -]?stack ai",
        low,
    ):
        return "fullstack_ai"
    if re.search(r"full[ -]?stack|\bmern\b|react (?:python|fastapi)", low):
        return "fullstack"
    if re.search(r"front[ -]?end|\bui\b|react|next\.?js|javascript|typescript|angular", low):
        return "frontend"
    return None


def compile_queries(portal, queries):
    groups = {}
    for raw in queries:
        title = " ".join(raw.split())
        track = query_track(title)
        if not track:
            continue
        low = title.lower()
        if track == "fullstack_ai":
            family = next(
                (
                    v
                    for rx, v in [
                        ("agentic", "agents"),
                        (r"\brag\b", "rag"),
                        (r"\bllm\b", "llm"),
                        ("integration", "integration"),
                        ("python", "python"),
                        ("full[ -]?stack", "fullstack"),
                        ("genai|generative", "genai"),
                    ]
                    if re.search(rx, low)
                ),
                "application",
            )
        elif track == "fullstack":
            family = next(
                (
                    v
                    for rx, v in [("fastapi", "fastapi"), ("python", "python"), ("node", "node"), ("mern", "mern")]
                    if re.search(rx, low)
                ),
                "general",
            )
        else:
            family = next(
                (
                    v
                    for rx, v in [
                        ("next", "next"),
                        ("angular", "angular"),
                        ("react", "react"),
                        ("javascript", "javascript"),
                        ("typescript", "typescript"),
                        (r"\blead\b", "lead"),
                        (r"\bui\b", "ui"),
                    ]
                    if re.search(rx, low)
                ),
                "general",
            )
        key = track + ":" + family
        if portal == "instahyre":
            if track == "fullstack_ai":
                title = "Full Stack AI"
                key = track + ":ai"
            elif track == "fullstack":
                title = {
                    "general": "Full Stack React",
                    "python": "Full Stack Python",
                    "fastapi": "Full Stack FastAPI",
                    "node": "Full Stack Node.js",
                    "mern": "MERN",
                }[family]
            else:
                title = {
                    "next": "Next.js",
                    "angular": "Angular",
                    "react": "React",
                    "javascript": "JavaScript",
                    "typescript": "TypeScript",
                    "ui": "JavaScript",
                    "lead": "JavaScript",
                    "general": "JavaScript",
                }[family]
                key = track + ":" + title.lower()
        else:
            # Broad family queries also find senior postings; requiring "Senior" drops valid mid-level vacancies.
            title = re.sub(r"^Senior\s+", "", title, flags=re.I)
        groups.setdefault(key, QuerySpec(title, track, key)).aliases.append(raw)
    return list(groups.values())


def frontend_queries(portal: str, queries: list[str]) -> list[str]:
    """Compatibility entry point, including all three tracks."""
    return [s.keywords for s in compile_queries(portal, queries)]


def plan_searches(portal, queries, locations, *, history=None, budget=24, seed=0):
    """Interleave tracks; explore one less-tested family per track before productive queries."""
    queries = list(queries)
    if any(query_track(q) == "frontend" for q in queries) and not any("typescript" in q.lower() for q in queries):
        queries.append("TypeScript Developer")
    specs = compile_queries(portal, queries)
    history = history or {}
    ordered = []
    tracks = {track: [s for s in specs if s.track == track] for track in TARGET_TITLES}
    for items in tracks.values():

        def score(s):
            h = history.get(s.group, {})
            return (h.get("relevant_unique", 0) + 1) / (h.get("unique", 0) + 4 * h.get("searches", 0) + 4)

        items.sort(key=score, reverse=True)
        if items:
            explore = sorted(items, key=lambda s: (history.get(s.group, {}).get("searches", 0), s.group))
            least = history.get(explore[0].group, {}).get("searches", 0)
            explore = [s for s in explore if history.get(s.group, {}).get("searches", 0) == least]
            chosen = explore[seed % len(explore)]
            items.remove(chosen)
            items.insert(0, chosen)
    track_items = list(tracks.values())
    offset = seed % len(track_items)
    track_items = track_items[offset:] + track_items[:offset]
    for i in range(max((len(v) for v in tracks.values()), default=0)):
        for items in track_items:
            if i < len(items):
                ordered.append(items[i])
    cities = list(dict.fromkeys(x.strip() for x in locations)) or [""]
    pairs = []
    for rotation in range(len(cities)):
        for i, spec in enumerate(ordered):
            pairs.append((spec, cities[(rotation + i + seed) % len(cities)]))
    return pairs[: max(0, budget)]
