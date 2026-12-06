"""Answer-only identities. Matching's broad skill taxonomy must not merge personal facts."""

from __future__ import annotations

import re

from app.matching.skills import canonicalize

_SPECIAL = [
    ("Claude Code", r"\bclaude\s*code\b"),
    ("Claude AI", r"\bclaude\s+(?:ai|chat)\b"),
    ("Claude (unspecified)", r"\bclaude\b(?!\s*(?:code|ai|chat)\b)"),
    ("GitHub Copilot", r"\bgithub\s+copilot\b"),
    ("Copilot (unspecified)", r"(?<!github )\bcopilot\b"),
    ("ChatGPT", r"\bchatgpt\b"),
    ("Cursor", r"\bcursor(?:\s+ai)?\b"),
    ("Generative AI UI", r"\b(?:generative\s+ai|gen\s?ai|llm)[ -]*(?:ui|user\s+interfaces?|front[ -]?end)\b"),
    ("Full Stack Python", r"\bfull[ -]?stack\s+python\b|\bpython\s+full[ -]?stack\b"),
]
_VERSION = re.compile(
    r"\b(react(?:\.?js)?|angular|next(?:\.?js)?|vue(?:\.?js)?)\s*(?:v(?:ersion)?\s*)?(\d+(?:\.\d+)*)\b", re.IGNORECASE
)


def precise_topics(text: str) -> list[str]:
    out = [name for name, rx in _SPECIAL if re.search(rx, text, re.IGNORECASE)]
    for m in _VERSION.finditer(text):
        base = {
            "reactjs": "React",
            "react.js": "React",
            "next": "Next.js",
            "nextjs": "Next.js",
            "next.js": "Next.js",
            "vue": "Vue",
            "vue.js": "Vue",
        }.get(m[1].lower(), m[1].title())
        out.append(f"{base} {m[2]}")
    return list(dict.fromkeys(out))


def fact_skill(text: str) -> str:
    topics = precise_topics(text)
    return topics[0] if len(topics) == 1 else canonicalize(text)


def explicit_only(topic: str) -> bool:
    return bool(precise_topics(topic))
