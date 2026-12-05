r"""
Finds the CTO's recent memories that look like routine-edit or placeholder notes, and (only with --apply) ARCHIVES them. A dry run is the default.

    backend\venv\Scripts\python.exe backend\scripts\cleanup_stray_cto_memory.py                (look only: lists what it would archive)
    backend\venv\Scripts\python.exe backend\scripts\cleanup_stray_cto_memory.py --apply        (archive them and write the audit rows)
    backend\venv\Scripts\python.exe backend\scripts\cleanup_stray_cto_memory.py --hours 48

WHY THIS EXISTS. A live CTO run saved a memory for a routine comment edit, which cto_rules.md forbids (the code guard is in cto_agent.py). This removes what slipped through.

THE DATABASE. The one the backend uses: GOVERNANCE_DATABASE_URL (or DATABASE_URL) from the environment, else backend/.env. The first line printed says WHICH database it is
(host, port and name only, never the password). WATCH THAT LINE: a DATABASE_URL left in the shell wins over backend/.env, so the script can reach production without being told
to. A stray memory made by a live run is in the LIVE database, so point it there on purpose (set GOVERNANCE_DATABASE_URL for one command). Looking is allowed anywhere;
--apply on a database that is not on this machine also needs --allow-remote.

WHAT COUNTS AS STRAY. A memory of the CTO, created in the last --hours hours (default 24), that is not already archived, and either contains the word "placeholder" (or a close
relative) or is scored "reject" by the memory controller's own salience heuristic (app/memory/controller.py: a routine-edit word such as comment, docstring or typo, or vague
wording, with nothing durable in it). That is a heuristic, not a judgement: the dry run lists every candidate so a person can look before --apply.

WHAT --apply DOES. ARCHIVES each one (controller.archive: status 'archived', the row is kept, the controller's own AdminAuditLog row ``memory_status_change`` is written), then
writes one AdminAuditLog row, action ``memory_cleanup``, naming the row (id, vector id, title, role, previous status) and why. It never issues a DELETE: ExecutiveMemory.status
is active | probation | archived, and 'archived' is the soft delete the schema and the controller provide (there is no 'inactive').
LIMIT: the memory's vector stays in Pinecone. In shadow mode (the production default, MEMORY_CONTROLLER_MODE) the read gate only logs, so an archived memory can still be
served to a search until enforce mode is on.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.memory import controller  # noqa: E402

ROLE = "CTO"
ACTION = "memory_cleanup"
ACTOR = "cli"  # AdminAuditLog.actorId: 'cli' for scripts (frontend/prisma/schema.prisma)
DEFAULT_HOURS = 24
PLACEHOLDER = re.compile(r"\b(?:placeholder|lorem ipsum|dummy|test entry)\b", re.IGNORECASE)
WHY_PLACEHOLDER = "placeholder wording"
WHY_ROUTINE = "scored 'reject' by the memory controller's salience heuristic (a routine edit or vague note, nothing durable)"


def why_stray(title: Any, insight: Any, context: Any) -> str | None:
    """Why a memory looks like a stray, or None when it does not. Pure."""
    text = f"{title or ''} {insight or ''}"
    if PLACEHOLDER.search(text):
        return WHY_PLACEHOLDER
    if controller.salience(str(title or ""), str(insight or ""), str(context or "")).band == "reject":
        return WHY_ROUTINE
    return None


def _recent_sync(since: datetime) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "id","vectorId","role","title","insight","context","status","createdAt" FROM "ExecutiveMemory" '
                    'WHERE "role" = %s AND "status" <> %s AND "createdAt" >= %s ORDER BY "createdAt"', (ROLE, "archived", db.naive_utc(since)))
        return db.fetch_all(cur)


def _log_sync(target_id: str, entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                              (ACTOR, ACTION, "ExecutiveMemory", target_id[:60], db.json_param(entry)))


async def find_strays(hours: int = DEFAULT_HOURS, now: datetime | None = None) -> list[dict[str, Any]]:
    """The CTO's non-archived memories from the last ``hours`` hours that look stray, each with a ``why``. Read-only."""
    since = (now or datetime.now(timezone.utc)) - timedelta(hours=hours)
    found = []
    for row in await db.run(_recent_sync, since):
        why = why_stray(row.get("title"), row.get("insight"), row.get("context"))
        if why:
            found.append({**row, "why": why})
    return found


async def cleanup(hours: int = DEFAULT_HOURS, apply: bool = False, now: datetime | None = None) -> list[dict[str, Any]]:
    """Find the strays and, when ``apply`` is true, archive each and log it. One dict per stray: the row, ``why`` and ``archived`` (True/False, None for a dry run)."""
    strays = await find_strays(hours, now)
    for row in strays:
        row["archived"] = None
        if not apply:
            continue
        result = await controller.archive(str(row["id"]), ACTOR, f"stray CTO memory: {row['why']}"[:200])
        row["archived"] = bool(result.get("ok"))
        if row["archived"]:
            entry = {"removed": str(row["id"]), "vector_id": str(row["vectorId"]), "role": row["role"], "title": str(row["title"])[:120],
                     "previous_status": row["status"], "now_status": "archived", "reason": row["why"], "soft_delete": True}
            await db.run(_log_sync, str(row["vectorId"]), entry)
    return strays


def describe_database() -> str:
    """Host, port and database name only. Never the user or the password."""
    try:
        parts = db.parse_url(db.database_url())
        return f"{parts['host']}:{parts['port']}/{parts['database']}"
    except Exception:
        return "unknown"


def is_local_database() -> bool:
    """True only for a database on this machine. Anything unreadable counts as NOT local."""
    try:
        return db.parse_url(db.database_url())["host"] in ("localhost", "127.0.0.1", "::1")
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List (and with --apply, archive) the CTO's recent routine-edit or placeholder memories.")
    parser.add_argument("--hours", type=int, default=DEFAULT_HOURS, metavar="N", help=f"look back N hours (default {DEFAULT_HOURS})")
    parser.add_argument("--apply", action="store_true", help="archive what is found and write the audit rows (default: look only)")
    parser.add_argument("--allow-remote", action="store_true", help="needed for --apply on any database that is not on this machine (for example production)")
    args = parser.parse_args(argv)
    if args.hours < 1:
        print("error: --hours must be 1 or more.", file=sys.stderr)
        return 2
    if not db.is_configured():
        try:
            from dotenv import load_dotenv

            load_dotenv(BACKEND_DIR / ".env")
        except Exception:
            pass
    print(f"Database: {describe_database()}  |  {'APPLY' if args.apply else 'DRY RUN (nothing changes)'}  |  CTO memories from the last {args.hours} hour(s)")
    if args.apply and not args.allow_remote and not is_local_database():
        print("error: that database is not on this machine. Check the host above, then add --allow-remote to change it.", file=sys.stderr)
        return 2
    try:
        strays = asyncio.run(cleanup(args.hours, args.apply))
    except db.GovernanceDBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: could not read or write the database ({type(exc).__name__}).", file=sys.stderr)
        return 1
    if not strays:
        print("Nothing found: no stray CTO memory in that window.")
        return 0
    for row in strays:
        state = "would archive" if row["archived"] is None else ("ARCHIVED" if row["archived"] else "FAILED to archive")
        print(f"- {state}: id {row['id']} | {row['createdAt']} | {str(row['title'])[:80]!r} | {row['why']}")
    print(f"{len(strays)} found." + ("" if args.apply else " Run again with --apply to archive them."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
