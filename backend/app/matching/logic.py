"""Small AND/OR parser for recognized JD skill spans, retaining compound alternatives."""

from __future__ import annotations

import re
from itertools import product

UNRESOLVED = "Unresolved compound alternatives (parser limitation)"
MAX_PATHS = 64
_FAMILIES = [
    {"AWS", "Azure", "GCP"},
    {"React", "Angular", "Vue", "Next.js", "Svelte", "Remix"},
    {"Python", "Java", "JavaScript", "TypeScript", ".NET", "Go", "Rust", "C++", "Scala", "PHP"},
    {"FastAPI", "Flask", "Django", "Express", "NestJS"},
    {"PostgreSQL", "MySQL", "MongoDB", "SQL Server"},
]


def paths_for_chain(
    names: list[str], gaps: list[str], opening="", closing="", *, standard_precedence=False
) -> list[list[str]]:
    """AND inside a path, OR between paths. Explicit parentheses take precedence.

    In ordinary capability lists, 'React or Angular and GenAI' means a framework
    choice plus AI, while '(Python and Django) or (Node and Express)' retains two stacks.
    """
    pieces = [opening, "S0"]
    for i, gap in enumerate(gaps, 1):
        pieces += [gap, f"S{i}"]
    pieces.append(closing)
    expr = " ".join(pieces)
    expr = re.sub(r",\s*(and|or)\b", r" \1 ", expr, flags=re.IGNORECASE)
    tokens = re.findall(r"S\d+|\(|\)|and/or|\band\b|\bor\b|/|,|&|\+", expr, re.IGNORECASE)
    # Oxford comma alternatives within one capability family.
    same_family = any(set(names) <= family for family in _FAMILIES)
    has_or = any(t.lower() in {"or", "/", "and/or"} for t in tokens)
    tokens = [
        "or"
        if t == "," and same_family and has_or
        else "and"
        if t in {",", "&", "+"}
        else "choice"
        if t in {"/", "and/or"}
        else t.lower()
        for t in tokens
    ]
    # Adjacent parentheses denote an implicit conjunction: Python (Django or Flask).
    expanded = []
    for token in tokens:
        if (
            expanded
            and (expanded[-1].startswith("s") or expanded[-1] == ")")
            and (token.startswith("s") or token == "(")
        ):
            expanded.append("and")
        expanded.append(token)
    tokens = expanded
    # Qualified alternative stacks get normal logical precedence. Capability lists
    # group OR choices before a conjunction to a different required capability.
    paired = bool(re.search(r"and[^()]*\bor\b[^()]*and", " ".join(tokens)))
    explicit = "(" in tokens and not (
        tokens[0] == "(" and tokens[-1] == ")" and tokens.count("(") == 1 and tokens.count(")") == 1
    )
    precedence = {"or": 1, "and": 2} if explicit or paired or standard_precedence else {"and": 1, "or": 2}
    precedence["choice"] = 3  # local slash choices bind inside conjunctions, including explicit stack lists
    values = []
    operators = []

    def apply():
        op = operators.pop()
        right = values.pop()
        left = values.pop()
        if (len(left) + len(right) if op in {"or", "choice"} else len(left) * len(right)) > MAX_PATHS:
            raise OverflowError("too many alternative paths")
        values.append(left + right if op in {"or", "choice"} else [list(dict.fromkeys(a + b)) for a, b in product(left, right)])

    try:
        for t in tokens:
            if t.startswith("s"):
                values.append([[names[int(t[1:])]]])
            elif t == "(":
                operators.append(t)
            elif t == ")":
                while operators and operators[-1] != "(":
                    apply()
                if not operators:
                    raise ValueError("unbalanced group")
                operators.pop()
            else:
                while operators and operators[-1] != "(" and precedence[operators[-1]] >= precedence[t]:
                    apply()
                operators.append(t)
        while operators:
            if operators[-1] == "(":
                raise ValueError("unbalanced group")
            apply()
        if len(values) != 1:
            raise ValueError("invalid group")
        return values[0]
    except OverflowError:
        return [[UNRESOLVED]]
    except (IndexError, KeyError, ValueError):
        # A malformed group must remain unresolved rather than inventing AND/OR semantics.
        return [[UNRESOLVED]]
