"""
LIVE spot-check of cross-agent conflict detection against the REAL model (a few cents of API calls; needs ANTHROPIC_API_KEY). A dry run is the DEFAULT.

    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_conflict_detection.py                 (prints what it would do; calls nothing)
    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_conflict_detection.py --run           (the live run; no audit row is written)
    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_conflict_detection.py --run --audit   (also writes the AdminAuditLog row: LOCAL database only)

--run sends ONE query through the real Chief of Staff: real router, decomposer, specialists and synthesizer, with ENABLE_CONFLICT_DETECTION on for this process only, so the real
conflict detector (Haiku) checks what the specialists said. It prints what each specialist actually said, the ConflictReport and the synthesis, so a person can judge whether a flagged
conflict is real and whether one was missed. The specialists are REAL, so the outcome is not scripted: "no conflict" is a legitimate result and is reported as one.

DATABASE. The specialists write their own audit rows, so the run REFUSES to start unless GOVERNANCE_DATABASE_URL is a localhost URL (or unset). --audit writes the conflict row there too.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

QUERY = "Assess the viability of expanding marine tilapia biofloc systems to Vietnam"
TIER = "consultation"  # the decomposing, synthesizing tier
USER_ID = "conflict-live-test"


def database_is_safe() -> tuple[bool, str]:
    """(ok, what it is). Safe means: no database configured, or one on this machine. Anything else refuses the run (the agents write audit rows)."""
    from app.governance import db

    if not db.is_configured():
        return True, "none configured (no audit rows will be written)"
    try:
        args = db.parse_url(db.database_url())
    except Exception:
        return False, "unreadable"
    return args["host"] in db.LOCAL_HOSTS, db.describe_target(args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live check of cross-agent conflict detection. Dry run by default.")
    parser.add_argument("--run", action="store_true", help="Really call the models (costs a few cents).")
    parser.add_argument("--audit", action="store_true", help="Write the AdminAuditLog row (LOCAL database only). Without it the conflict audit write is skipped.")
    args = parser.parse_args(argv)

    safe, target = database_is_safe()
    print(f"query     : {QUERY}")
    print(f"tier      : {TIER}")
    print(f"database  : {target}  ->  {'ok' if safe else 'REFUSED: not on this machine'}")
    print(f"api key   : {'set' if os.getenv('ANTHROPIC_API_KEY') else 'MISSING'}")
    print("calls     : router + decomposer + N specialists + conflict detector (N extractions + pairs) + synthesizer")
    if not args.run:
        print("\nDRY RUN: nothing was called. Add --run to do it.")
        return 0
    if not safe:
        print("\nREFUSED: GOVERNANCE_DATABASE_URL is not a local database, and the specialists write audit rows.", file=sys.stderr)
        return 2
    if not os.getenv("ANTHROPIC_API_KEY"):
        print("\nANTHROPIC_API_KEY is not set.", file=sys.stderr)
        return 2

    os.environ["ENABLE_CONFLICT_DETECTION"] = "true"  # for THIS process only
    from app.governance import db
    from app.orchestration import chief_of_staff as cos

    if not args.audit:  # the report is still built and shown; only the database write is skipped
        async def skip(*_a, **_k):
            return None

        cos.conflict_audit.log_conflict = skip  # type: ignore[assignment]
    started = time.monotonic()
    plan = cos.orchestrate_request(QUERY, TIER, user_id=USER_ID)
    seconds = round(time.monotonic() - started, 1)

    parallel = plan.get("parallel_execution") or {}
    print(f"\n=== RUN ({seconds}s) ===")
    print(f"execution_mode={plan['execution_mode']}  status={plan['status']}  parallel={parallel.get('status')}  completed={parallel.get('completed_count')}/{parallel.get('sub_task_count')}")
    for note in plan["notes"]:
        print("  note:", note)
    print("\n=== WHAT EACH SPECIALIST SAID ===")
    for record in parallel.get("results", []):
        print(f"\n--- {record['assigned_agent'].upper()} ({record['status']}) ---\n{(record.get('output') or record.get('error') or '')[:2500]}")
    report = parallel.get("conflict_report")
    print("\n=== CONFLICT REPORT ===")
    print(json.dumps(report, indent=2) if report else "(none: the check did not run; see the notes above)")
    print("\n=== SYNTHESIS ===")
    print(((plan.get("synthesis") or {}).get("text")) or "(no synthesis)")
    if args.audit and report and report.get("audit_id"):
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute('SELECT "id","action","targetType","targetId","timestamp" FROM "AdminAuditLog" WHERE "id" = %s', (int(report["audit_id"]),))
            print("\n=== AUDIT ROW ===\n", db.fetch_all(cur))
    return 0


if __name__ == "__main__":
    sys.exit(main())
