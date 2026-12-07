"""Rules-only matching replay over retained audit records; no production writes or AI/browser calls."""

import argparse
import collections
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.profile import Profile


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    p.add_argument("--sample", default="reports/phase-1-audit/_evidence/sample.json")
    args = p.parse_args()
    profile = Profile.model_validate_json(Path("config/profile.json").read_text())
    matcher = JobMatcher(profile, None)
    rows = []
    for j in json.loads(Path(args.sample).read_text()):
        result = matcher.evaluate_rules_only(
            JobInput(
                title=j["title"],
                description=j["description"],
                company=j["company"],
                location=j["location"],
                experience_text=j["experience_text"] or "",
                salary_text=j.get("salary_text") or "",
                skills=json.loads(j["skills"] or "[]")
                if isinstance(j["skills"], str)
                else j["skills"],
            )
        )
        rows.append(
            {
                "job_id": j["id"],
                "portal": j["portal"],
                "company": j["company"],
                "title": j["title"],
                "stored_decision": j["decision"],
                "stored_status": j["status"],
                "result": result.to_dict(),
            }
        )
    counts = {
        p: dict(
            collections.Counter(
                r["result"]["decision"] for r in rows if r["portal"] == p
            )
        )
        for p in ["naukri", "linkedin", "instahyre"]
    }
    out = Path(args.output)
    out.write_text(
        json.dumps(
            {
                "counts": counts,
                "profile_sha256": hashlib.sha256(
                    Path("config/profile.json").read_bytes()
                ).hexdigest(),
                "rows": rows,
            },
            indent=2,
        )
    )
    out.chmod(0o600)
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
