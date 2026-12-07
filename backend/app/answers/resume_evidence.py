"""Read candidate-owned PDF project claims for narrative grounding, never for exact tenure/consent."""

from __future__ import annotations

import hashlib
import re
from io import BytesIO
from functools import lru_cache
from pathlib import Path

from pypdf import PdfReader


@lru_cache(maxsize=4)
def _pages(raw: bytes):
    return tuple(page.extract_text() or "" for page in PdfReader(BytesIO(raw)).pages)


@lru_cache(maxsize=12)
def _document(path: str, modified_ns: int, size: int) -> tuple[str, tuple[str, ...]]:
    try:
        raw = Path(path).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        pages = _pages(raw)
    except Exception:  # noqa: BLE001 - a damaged PDF must not disable deterministic profile answers
        return "", ()
    return digest, pages


@lru_cache(maxsize=12)
def skill_claims(path: str, modified_ns: int, size: int) -> tuple[dict, ...]:
    digest, pages = _document(path, modified_ns, size)
    out = []
    for page_no, text in enumerate(pages, 1):
        match = re.search(
            r"(?:TECHNICAL|CORE)\s+SKILLS\s*\n(.*?)(?:\n(?:PROFESSIONAL|WORK)\s+EXPERIENCE|\nEDUCATION|\Z)",
            text,
            re.DOTALL | re.IGNORECASE,
        )
        if match:
            claim = re.sub(r"\s+", " ", match[1]).strip()
            claim = re.split(r"\(integrat(?:ed|ion) with", claim, flags=re.IGNORECASE)[0]
            out.append({"text": claim, "sha256": digest, "source": f"{digest}.page{page_no}.skills"})
    return tuple(out)


@lru_cache(maxsize=12)
def project_claims(path: str, modified_ns: int, size: int) -> tuple[dict, ...]:
    digest, pages = _document(path, modified_ns, size)
    out = []
    for page_no, text in enumerate(pages, 1):
        highlights = re.search(r"KEY\s+PROJECT\s+HIGHLIGHTS\s*\n(.*?)(?:\nEDUCATION\b|\Z)", text, re.DOTALL | re.IGNORECASE)
        if highlights:
            blocks = list(re.finditer(r"(?m)^([^\n:]{3,85}):\s*", highlights[1]))
            for i, block in enumerate(blocks):
                body = highlights[1][block.end():blocks[i+1].start() if i+1 < len(blocks) else len(highlights[1])]
                out.append({"name": block[1].strip(), "context": "unverified frontend highlight", "text": re.sub(r"\s+", " ", body).strip(), "technologies": "", "source": f"{digest}.page{page_no}.highlight{i}", "sha256": digest, "page": page_no})
        section = re.search(
            r"(?:SELECTED\s+|KEY\s+)?PROJECTS\s*\n(.*?)(?:\nEDUCATION\b|\Z)", text, re.DOTALL | re.IGNORECASE
        )
        if not section:
            continue
        lines = [line.strip() for line in section[1].splitlines() if line.strip()]
        starts = [i - 1 for i, line in enumerate(lines) if line.lower().startswith("stack:") and i > 0]
        for n, start in enumerate(starts):
            block = lines[start : starts[n + 1] if n + 1 < len(starts) else len(lines)]
            title = block[0]
            body = " ".join(block[1:])
            parts = re.split(r"\s*[•●]\s*", body)
            technologies = parts[0].removeprefix("Stack:").strip()
            # Integration-only technologies stay in context, not in owned-skill evidence.
            owned = re.split(r"\(integrat(?:ed|ion) with", technologies, flags=re.IGNORECASE)[0]
            bullets = parts[1:]
            if not bullets:
                continue
            out.append(
                {
                    "name": title.split("|")[0].strip(),
                    "context": title.split("|", 1)[1].strip() if "|" in title else "",
                    "text": " ".join(bullets),
                    "technologies": owned,
                    "source": f"{digest}.page{page_no}.project{n}",
                    "sha256": digest,
                    "page": page_no,
                }
            )
    return tuple(out)
