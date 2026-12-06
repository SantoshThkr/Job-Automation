"""Read-only audit of a SQLite snapshot. Run with the backend Python and PYTHONPATH=backend.

Reports contain identifiers and aggregate metrics, never answers, descriptions, profile facts or credentials.
No portal is contacted and no application status is changed. Matching replay is not employer ground truth.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from app.answers.answerer import Answerer, MemoryHit
from app.answers.question_bank import QuestionContext
from app.matching.analyzer import JobInput
from app.matching.matcher import JobMatcher
from app.matching.posting import Window, listing_closed, posted_of, utcnow, verdict
from app.matching.rules import title_prescreen
from app.profile import Profile


def job_input(j):
    return JobInput(title=j.title, description=j.description or "", company=j.company or "",
                    location=j.location or "", experience_text=j.experience_text or "",
                    salary_text=j.salary_text or "", skills=json.loads(j.skills or "[]"))


async def audit(args):
    os.umask(0o077)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(Path(args.database).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    now = datetime.fromisoformat(args.at) if args.at else utcnow()
    profile = Profile.model_validate_json(Path(args.profile).read_text())
    matcher = JobMatcher(profile, None)
    rows = [SimpleNamespace(**dict(r)) for r in db.execute("SELECT * FROM jobs")]
    for row in rows:
        for field in ("posted_at", "valid_through", "discovered_at", "evaluated_at", "updated_at"):
            value = getattr(row, field, None)
            if isinstance(value, str):
                setattr(row, field, datetime.fromisoformat(value))
    jobs = {j.id: j for j in rows}
    apps = {r["job_id"]: dict(r) for r in db.execute("SELECT * FROM applications")}
    manual = {r[0] for r in db.execute("SELECT DISTINCT job_id FROM events WHERE type='user_skipped'")}
    totals = defaultdict(Counter)
    replay = []
    for j in rows:
        counts = totals[j.portal]
        counts["stored_unique_jobs"] += 1
        counts[f"status.{j.status}"] += 1
        for days in (1, 3, 7):
            state, _ = verdict(posted_of(j), Window(days=days), now=now)
            counts[f"recency.{days}d.{state}"] += 1
        if j.status != "SKIPPED":
            continue
        if j.id in manual or (j.status_reason or "").lower().startswith(("skipped by you", "rejected by you")):
            counts["skip.manual_preserved"] += 1
            continue
        if not (j.description or "").strip():
            disposition = "title_skip" if title_prescreen(profile, j.title) else "unread_needs_details"
        else:
            result = matcher.evaluate_rules_only(job_input(j))
            disposition = result.decision
        counts[f"skip.current_rules.{disposition}"] += 1
        state, _reason = verdict(posted_of(j), Window(days=7), now=now)
        app = apps.get(j.id, {})
        submitted = bool(app.get("submit_attempted") or app.get("confirmed"))
        eligible = disposition == "APPLY" and state == "in" and not submitted and not listing_closed(j, now=now)
        if eligible:
            counts["skip.candidate_for_reconsideration"] += 1
        replay.append({"job_id": j.id, "portal": j.portal, "external_id": j.external_id,
                       "current_rule_decision": disposition, "recency_7d": state,
                       "prior_submission": submitted, "candidate_for_reconsideration": eligible})
    for j_id, app in apps.items():
        j = jobs[j_id]
        counts = totals[j.portal]
        counts["history.application_records"] += 1
        counts["history.attempts"] += app["attempts"] or 0
        counts["history.external_records"] += app["apply_target"] == "external"
        counts["history.confirmed_flag"] += bool(app["confirmed"])
        counts["history.confirmed_with_verifier"] += app["verification_state"] == "confirmed"
        counts["history.uncertain_submit"] += bool(app["submit_attempted"] and not app["confirmed"])
        counts["history.job_application_status_mismatch"] += j.status != app["status"]
    memories = [dict(r) for r in db.execute("SELECT * FROM answer_memory")]

    def lookup(key):
        return [MemoryHit(r["answer"], r["question"], r["scope"], r["company"], r["portal"], r["job_key"])
                for r in memories if r["normalized_question"] == key] or None

    answerer = Answerer(profile, None, memory_lookup=lookup, allow_ai=False)
    answer_counts = Counter()
    for row in db.execute("SELECT q.*,a.job_id FROM question_answers q JOIN applications a ON a.id=q.application_id "
                          "WHERE q.needs_review=1 AND q.source='none'"):
        j = jobs[row["job_id"]]
        ctx = QuestionContext(row["question"], field_type=row["field_type"], options=json.loads(row["options"] or "[]"),
                              required=bool(row["required"]), job=job_input(j), portal=j.portal)
        answer = await answerer.answer(ctx)
        counts = totals[j.portal]
        counts["questions.historical_unresolved_checked"] += 1
        counts["questions.now_answerable"] += bool(answer.value and not answer.needs_review)
        answer_counts["checked"] += 1
        answer_counts["now_answerable"] += bool(answer.value and not answer.needs_review)
        answer_counts[f"mode.{answer.mode}"] += 1
    metrics = {"observed_at_utc": now.isoformat(), "source": str(Path(args.database).name),
               "integrity": db.execute("PRAGMA quick_check").fetchone()[0],
               "foreign_key_violations": len(db.execute("PRAGMA foreign_key_check").fetchall()),
               "portals": {p: dict(c) for p, c in totals.items()}, "question_replay": dict(answer_counts),
               "latest_runs": [dict(r) for r in db.execute("SELECT id,mode,status,stats,started_at,finished_at "
                                                           "FROM runs ORDER BY id DESC LIMIT 3")],
               "limitations": ["Historical stored flags are not new campaign confirmations.",
                               "Current-rule replay is not a labelled false-skip measurement.",
                               "No live submission or portal discovery is performed by this script."]}
    (out / "metrics.json").write_text(json.dumps(metrics, indent=2))
    if replay:
        with (out / "skip-replay.tsv").open("w") as f:
            writer = csv.DictWriter(f, fieldnames=list(replay[0]), delimiter="\t")
            writer.writeheader()
            writer.writerows(replay)
    db.close()
    print(json.dumps({"portals": metrics["portals"], "question_replay": dict(answer_counts)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--profile", default="config/profile.json")
    parser.add_argument("--output", required=True)
    parser.add_argument("--at", help="fixed naive UTC time, for reproducible rolling-window comparisons")
    asyncio.run(audit(parser.parse_args()))
