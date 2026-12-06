"""Replay retained Phase 1 questions without SQL, AI calls, cache writes or portal access."""

import argparse
import asyncio
import collections
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.answers.answerer import Answerer, MemoryHit
from app.answers.question_bank import QuestionContext
from app.matching.analyzer import JobInput
from app.profile import Profile


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    args = p.parse_args()
    e = Path("reports/phase-1-audit/_evidence")
    jobs = {j["id"]: j for j in json.loads((e / "jobs.json").read_text())}
    memory = json.loads((e / "memory.json").read_text())
    questions = json.loads((e / "questions.json").read_text())
    profile = Profile.model_validate_json(Path("config/profile.json").read_text())

    def lookup(nq):
        hits = []
        for m in memory:
            if m["normalized_question"] == nq:
                data = {
                    k: m[k]
                    for k in [
                        "answer",
                        "question",
                        "scope",
                        "company",
                        "portal",
                        "job_key",
                    ]
                }
                if "updated_at" in MemoryHit.__dataclass_fields__:
                    from datetime import datetime

                    data["updated_at"] = datetime.fromisoformat(m["updated_at"])
                hits.append(MemoryHit(**data))
        return hits

    a = Answerer(profile, allow_ai=False, memory_lookup=lookup)
    rows = []
    counts = {}
    for q in questions:
        j = jobs[q["job_id"]]
        ctx = QuestionContext(
            q["question"],
            field_type=q["field_type"],
            options=json.loads(q["options"] or "[]"),
            required=bool(q["required"]),
            portal=j["portal"],
            job=JobInput(
                title=j["title"],
                company=j["company"],
                description=j["description"],
                location=j["location"],
                skills=json.loads(j["skills"] or "[]"),
            ),
        )
        ans = await a.answer(ctx)
        rows.append(
            dict(
                question_id=q["id"],
                portal=j["portal"],
                question=q["question"],
                required=q["required"],
                historical_needs_review=q["needs_review"],
                **asdict(ans),
            )
        )
    for portal in ["naukri", "linkedin", "instahyre"]:
        rs = [r for r in rows if r["portal"] == portal]
        counts[portal] = {
            "total": len(rs),
            "answerable": sum(bool(r["value"]) and not r["needs_review"] for r in rs),
            "unresolved_required": sum(
                bool(r["required"]) and r["needs_review"] for r in rs
            ),
            "optional_blank": sum(
                not r["required"] and not r["value"] and not r["needs_review"]
                for r in rs
            ),
            "categories_unresolved": dict(
                collections.Counter(
                    r["category"] for r in rs if r["required"] and r["needs_review"]
                )
            ),
        }
    out = Path(args.output)
    out.write_text(json.dumps({"counts": counts, "rows": rows}, indent=2))
    out.chmod(0o600)
    print(json.dumps(counts))


asyncio.run(main())
