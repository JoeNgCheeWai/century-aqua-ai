r"""
Finds the CTO's recent memories that look like routine-edit or placeholder notes, and (only with --apply) ARCHIVES them. A dry run is the default.

    backend\venv\Scripts\python.exe backend\scripts\cleanup_stray_cto_memory.py                (look only: lists what it would archive)
    backend\venv\Scripts\python.exe backend\scripts\cleanup_stray_cto_memory.py --apply        (archive them and write the audit rows)
    backend\venv\Scripts\python.exe backend\scripts\cleanup_stray_cto_memory.py --hours 48

WHY THIS EXISTS. A live CTO run saved a memory for a routine comment edit, which cto_rules.md forbids (the code guard is in cto_agent.py). This removes what slipped through.

THE DATABASE. The one the backend uses: GOVERNANCE_DATABASE_URL (or DATABASE_URL) from the environment, else backend/.env. The first line printed says WHICH database it is
(host, port and name only, never the password). WATCH THAT LINE: a DATABASE_URL left in the shell wins over backend/.env, so the script can reach production without being told
to. A stray memory made by a live run is in the LIVE database, so point it there on purpose (set GOVERNANCE_DATABASE_URL for one command). ANY run, a dry run included, against
a database that is not on this machine needs --allow-remote, or it stops before it connects (exit 2). This is the D4 boot-guard (app/governance/db.py): a process that is not
on Render refuses a remote host unless ALLOW_REMOTE_GOVERNANCE_DB=1 is set, and --allow-remote sets that variable for THIS process only (it is put back when the script ends).
Never export ALLOW_REMOTE_GOVERNANCE_DB in your shell: that would re-open the leak the guard closes.

WHAT COUNTS AS STRAY. A memory of the CTO, created in the last --hours hours (default 24), that is not already archived, and either contains the word "placeholder" (or a close
relative) or is scored "reject" by the memory controller's own salience heuristic (app/memory/controller.py: a routine-edit word such as comment, docstring or typo, or vague
wording, with nothing durable in it). That is a heuristic, not a judgement: the dry run lists every candidate so a person can look before --apply.

WHAT --apply DOES. The script first CHECKS whether ExecutiveMemory has a ``status`` column (a database where the add_executive_memory_status migration was not applied does
not) and prints which way it will go:
  * status column PRESENT (the normal schema): ARCHIVES each one (status 'archived', the row is kept, AdminAuditLog row ``memory_status_change``, the same row the memory
    controller writes), then writes one AdminAuditLog row, action ``memory_cleanup``, naming the row (id, vector id, title, role, previous status) and why. No DELETE.
    ExecutiveMemory.status is active | probation | archived, and 'archived' is the soft delete the schema and the controller provide (there is no 'inactive').
  * status column MISSING (older schema): there is nothing to archive into, so it runs DELETE FROM "ExecutiveMemory" for each one, PERMANENTLY, and writes the same
    ``memory_cleanup`` row (soft_delete false, with the insight and context cut short) so the AdminAuditLog still says what was removed and why.
Each row's change and its audit row(s) are ONE transaction: both happen or neither does. A dry run (no --apply) never writes in either schema.
COLUMN NAMES are Prisma's camelCase quoted identifiers ("createdAt", "vectorId", "sourceChatId"), never snake_case.
THE DRIVER. The backend's driver is pg8000 (app.governance.db). It can fail against Neon with a ScramException (SCRAM-SHA-256). When pg8000 cannot connect, the script logs a
warning and tries psycopg2 (``pip install psycopg2-binary`` in the venv; it is NOT in requirements.txt because only this script needs it) with the same URL.
LIMIT: the memory's vector stays in Pinecone, in both modes (after a DELETE it is an orphan: nothing in Postgres points at it). In shadow mode (the production default,
MEMORY_CONTROLLER_MODE) the read gate only logs, so an archived memory can still be served to a search until enforce mode is on.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.memory import controller  # noqa: E402

logger = logging.getLogger("cleanup_stray_cto_memory")

ROLE = "CTO"
ACTION = "memory_cleanup"
STATUS_ACTION = "memory_status_change"  # the row the memory controller writes for a status change; written here too, in the same transaction
ACTOR = "cli"  # AdminAuditLog.actorId: 'cli' for scripts (frontend/prisma/schema.prisma)
ARCHIVED = "archived"
MODE_ARCHIVE = "archive"  # the schema has ExecutiveMemory.status: soft delete
MODE_DELETE = "delete"  # the schema has no status column: DELETE FROM
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
KEPT_TEXT = 300  # a hard DELETE keeps this much of the insight and context in the audit row, since the row itself is gone
DEFAULT_HOURS = 24
# State of the driver choice, shared by every connection of one run: after pg8000 fails once, the rest of the run goes straight to psycopg2 (one warning, not one per query).
_DRIVER: dict[str, Any] = {"pg8000_error": None}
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


# ------------------------------------------------------------------------------------------------ the connection: pg8000 first, psycopg2 when pg8000 cannot connect
class DriverError(RuntimeError):
    """Neither pg8000 nor psycopg2 could connect. The message carries both error texts, with the password removed."""


# Prisma-only URL parameters: libpq (psycopg2) rejects them as invalid, pg8000 never sees them (db.parse_url ignores them).
_PRISMA_ONLY_PARAMS = {"schema", "pgbouncer", "connection_limit", "pool_timeout", "socket_timeout"}


def psycopg2_dsn(url: str) -> str:
    """The URL for psycopg2: the Prisma-only parameters removed, and sslmode=require added for a database that is not on this machine (db.parse_url also uses TLS there)."""
    parts = urlsplit(url)
    pairs = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key.lower() not in _PRISMA_ONLY_PARAMS]
    if parts.hostname not in LOCAL_HOSTS and not any(key.lower() == "sslmode" for key, _ in pairs):
        pairs.append(("sslmode", "require"))
    return urlunsplit(parts._replace(query=urlencode(pairs)))


def _scrub(text: str) -> str:
    """The text with the database password replaced, in case a driver error repeated the connection string."""
    try:
        password = db.parse_url(db.database_url())["password"]
    except Exception:
        return text
    return text.replace(password, "***") if password else text


def open_connection() -> Any:
    """
    A new connection: pg8000 through app.governance.db first. When pg8000 cannot connect (it raises ScramException against Neon's SCRAM-SHA-256 login) the failure is
    logged as a warning and psycopg2 is tried with the same URL. After one pg8000 failure the rest of the run goes straight to psycopg2. When both fail, DriverError
    carries both messages. An unset database URL is not retried: that error is raised as it is.
    """
    if _DRIVER["pg8000_error"] is None:
        try:
            return db.connect()
        except db.BootGuardError:
            raise  # a refusal, not a failed connection: psycopg2 must NOT be tried with the same URL
        except Exception as exc:
            if not db.is_configured():
                raise
            _DRIVER["pg8000_error"] = exc
            logger.warning(f"pg8000 connection failed: {exc}. Trying psycopg2-binary...")
    first = _DRIVER["pg8000_error"]
    try:
        import psycopg2
        from psycopg2.extras import RealDictCursor

        return psycopg2.connect(psycopg2_dsn(db.database_url()), cursor_factory=RealDictCursor)
    except Exception as second:
        hint = " (install it with: backend\\venv\\Scripts\\python.exe -m pip install psycopg2-binary)" if isinstance(second, ImportError) else ""
        raise DriverError(_scrub(f"Both pg8000 and psycopg2 failed: {first}, {type(second).__name__}: {second}{hint}")) from second


def _rows(cursor: Any) -> list[dict[str, Any]]:
    """The rows of the last query as dicts, for both drivers: pg8000 gives tuples, psycopg2 with RealDictCursor gives dicts."""
    names = [column[0] for column in cursor.description or []]
    return [dict(row) if isinstance(row, Mapping) else dict(zip(names, row)) for row in cursor.fetchall()]


# ------------------------------------------------------------------------------------------------ the schema: with or without ExecutiveMemory.status
def _status_column_sync() -> bool:
    with db.transaction(open_connection) as conn:
        cur = conn.cursor()
        cur.execute('SELECT 1 AS "found" FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s',
                    ("ExecutiveMemory", "status"))
        return bool(_rows(cur))


async def detect_mode() -> str:
    """MODE_ARCHIVE when ExecutiveMemory has a ``status`` column (soft delete), MODE_DELETE when it does not (the status migration was not applied). Read-only."""
    return MODE_ARCHIVE if await db.run(_status_column_sync) else MODE_DELETE


def describe_mode(mode: str, apply: bool) -> str:
    """The line that says which way the script goes, and why."""
    if mode == MODE_ARCHIVE:
        return "Schema: ExecutiveMemory has a status column -> strays are ARCHIVED (UPDATE status = 'archived'; the rows are kept)."
    return ("Schema: ExecutiveMemory has NO status column (the add_executive_memory_status migration is not applied) -> cannot archive, so strays are removed with "
            "DELETE FROM \"ExecutiveMemory\" (permanent)" + ("." if apply else "; this is a dry run, nothing is deleted."))


# ------------------------------------------------------------------------------------------------ find and remove
def _recent_sync(since: datetime, mode: str = MODE_ARCHIVE) -> list[dict[str, Any]]:
    with db.transaction(open_connection) as conn:
        cur = conn.cursor()
        if mode == MODE_ARCHIVE:
            cur.execute('SELECT "id","vectorId","role","title","insight","context","status","createdAt" FROM "ExecutiveMemory" '
                        'WHERE "role" = %s AND "status" <> %s AND "createdAt" >= %s ORDER BY "createdAt"', (ROLE, ARCHIVED, db.naive_utc(since)))
        else:  # no status column: there is no archived state to exclude
            cur.execute('SELECT "id","vectorId","role","title","insight","context","createdAt" FROM "ExecutiveMemory" '
                        'WHERE "role" = %s AND "createdAt" >= %s ORDER BY "createdAt"', (ROLE, db.naive_utc(since)))
        return _rows(cur)


def _insert_log(cur: Any, action: str, target_id: str, details: dict[str, Any]) -> None:
    cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                (ACTOR, action, "ExecutiveMemory", target_id[:60], db.json_param(details)))


def _apply_sync(row: dict[str, Any], mode: str, note: str) -> bool:
    """Archive (MODE_ARCHIVE) or DELETE (MODE_DELETE) one memory and write its audit row(s), all in ONE transaction. False when the row was already gone or archived."""
    memory_id, vector_id = str(row["id"]), str(row["vectorId"])
    entry = {"removed": memory_id, "vector_id": vector_id, "role": row["role"], "title": str(row["title"])[:120], "reason": row["why"], "mode": mode}
    with db.transaction(open_connection) as conn:
        cur = conn.cursor()
        if mode == MODE_ARCHIVE:
            cur.execute('SELECT "id","status" FROM "ExecutiveMemory" WHERE "id" = %s FOR UPDATE', (memory_id,))
            found = _rows(cur)
            if not found or found[0]["status"] == ARCHIVED:
                return False
            previous = found[0]["status"]
            cur.execute('UPDATE "ExecutiveMemory" SET "status" = %s WHERE "id" = %s', (ARCHIVED, memory_id))
            _insert_log(cur, STATUS_ACTION, vector_id, {"from": previous, "to": ARCHIVED, "reason": note[:200]})
            entry.update(previous_status=previous, now_status=ARCHIVED, soft_delete=True)
        else:
            cur.execute('DELETE FROM "ExecutiveMemory" WHERE "id" = %s AND "role" = %s', (memory_id, ROLE))
            if cur.rowcount != 1:
                return False
            # The row is gone for good, so the audit row keeps what it said (cut short).
            entry.update(previous_status=None, now_status="deleted", soft_delete=False,
                         insight=str(row.get("insight") or "")[:KEPT_TEXT], context=str(row.get("context") or "")[:KEPT_TEXT])
        _insert_log(cur, ACTION, vector_id, entry)
    return True


async def find_strays(hours: int = DEFAULT_HOURS, now: datetime | None = None, mode: str | None = None) -> list[dict[str, Any]]:
    """The CTO's non-archived memories from the last ``hours`` hours that look stray, each with a ``why``. Read-only. ``mode`` is detected when not given."""
    mode = mode or await detect_mode()
    since = (now or datetime.now(timezone.utc)) - timedelta(hours=hours)
    found = []
    for row in await db.run(_recent_sync, since, mode):
        why = why_stray(row.get("title"), row.get("insight"), row.get("context"))
        if why:
            found.append({"status": None, **row, "why": why})
    return found


async def cleanup(hours: int = DEFAULT_HOURS, apply: bool = False, now: datetime | None = None, say: Callable[[str], Any] | None = None) -> list[dict[str, Any]]:
    """
    Find the strays and, when ``apply`` is true, remove each and log it: ARCHIVED when the table has a status column, DELETEd when it has none. ``say`` receives the line
    that names that decision (the log when not given). One dict per stray: the row, ``why``, ``mode`` and ``archived`` (True when removed, False when that failed or the
    row had already changed, None for a dry run).
    """
    mode = await detect_mode()
    (say or logger.info)(describe_mode(mode, apply))
    strays = await find_strays(hours, now, mode)
    for row in strays:
        row["mode"], row["archived"] = mode, None
        if not apply:
            continue
        try:
            row["archived"] = await db.run(_apply_sync, row, mode, f"stray CTO memory: {row['why']}")
        except Exception as exc:  # one bad row must not stop the others; the message may carry the URL, so only the type is shown
            logger.error("cleanup: could not remove memory %s (%s)", row["id"], type(exc).__name__)
            row["archived"] = False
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
        return db.parse_url(db.database_url())["host"] in db.LOCAL_HOSTS
    except Exception:
        return False


@contextlib.contextmanager
def remote_allowed(allowed: bool) -> Iterator[None]:
    """With ``allowed``, sets the boot-guard override (ALLOW_REMOTE_GOVERNANCE_DB=1) for this process only, and puts the variable back as it was afterwards."""
    if not allowed:
        yield
        return
    previous = os.environ.get(db.ALLOW_REMOTE_ENV)
    os.environ[db.ALLOW_REMOTE_ENV] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(db.ALLOW_REMOTE_ENV, None)
        else:
            os.environ[db.ALLOW_REMOTE_ENV] = previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List (and with --apply, archive or, without a status column, delete) the CTO's recent routine-edit or placeholder memories.")
    parser.add_argument("--hours", type=int, default=DEFAULT_HOURS, metavar="N", help=f"look back N hours (default {DEFAULT_HOURS})")
    parser.add_argument("--apply", action="store_true", help="archive (or, when the table has no status column, DELETE) what is found and write the audit rows (default: look only)")
    parser.add_argument("--allow-remote", action="store_true", help="needed for ANY run, a dry run too, on a database that is not on this machine (for example production)")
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
    if not args.allow_remote and db.is_configured() and not is_local_database():
        print("error: that database is not on this machine. Check the host above, then add --allow-remote to look at it or change it.", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        with remote_allowed(args.allow_remote):
            strays = asyncio.run(cleanup(args.hours, args.apply, say=print))
    except DriverError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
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
        deleting = row["mode"] == MODE_DELETE
        if row["archived"] is None:
            state = "would DELETE" if deleting else "would archive"
        elif row["archived"]:
            state = "DELETED" if deleting else "ARCHIVED"
        else:
            state = "FAILED to delete" if deleting else "FAILED to archive"
        print(f"- {state}: id {row['id']} | {row['createdAt']} | {str(row['title'])[:80]!r} | {row['why']}")
    verb = "DELETE (permanently)" if strays[0]["mode"] == MODE_DELETE else "archive"
    print(f"{len(strays)} found." + ("" if args.apply else f" Run again with --apply to {verb} them."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
