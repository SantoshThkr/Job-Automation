"""Preview or quarantine invalid user memory; retain originals, revisions and a pre-change SQLite backup.

Only answer_memory metadata and answer_memory_revisions are changed. No application/job/QA rows are repaired.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.answers.answerer import canonical_key
from app.answers.memory_policy import consent_question, invalid_reason


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = args.database.resolve()
    source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    rows = [dict(r) for r in source.execute("SELECT * FROM answer_memory")]
    bad = []
    for row in rows:
        reason = invalid_reason(row["question"], row["answer"])
        if (
            row.get("scope") == "category"
            and canonical_key(row["question"]) != row["normalized_question"]
        ):
            reason = reason or "legacy fact key conflicts with question identity"
        if consent_question(row["question"]) and (
            row.get("scope") not in {"company", "job"} or not row.get("company")
        ):
            reason = reason or "consent requires an explicit employer/job scope"
        if reason and row.get("status") != "quarantined":
            bad.append({"id": row["id"], "reason": reason})
    result = {
        "database": str(path),
        "mode": "apply" if args.apply else "preview",
        "quarantine": bad,
        "original_rows": len(rows),
    }
    if args.apply and bad:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.stem}.before-step1-memory-{stamp}.db")
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        with sqlite3.connect(backup) as target:
            source.backup(target)
        from app.db import _apply_lightweight_migrations
        from app.engine.recorder import quarantine_invalid_memory
        from app.models import AnswerMemoryRevision
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        engine = create_engine("sqlite:///" + str(path), connect_args={"timeout": 15})
        _apply_lightweight_migrations(engine, tables={"answer_memory"})
        AnswerMemoryRevision.__table__.create(engine, checkfirst=True)
        with Session(engine) as session:
            result["quarantined_ids"] = quarantine_invalid_memory(session)
            session.commit()
        engine.dispose()
        result["backup"] = str(backup)
    source.close()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
