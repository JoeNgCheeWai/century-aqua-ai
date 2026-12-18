r"""
ONE-TIME import: move the distilled rules and the source reliability factors still sitting in the orchestration parameters file
(backend/var/orchestration_params.json, or ORCHESTRATION_PARAMS_PATH) into Postgres (tables ``MemoryRule`` and ``SourceReliability``,
app/governance/learned_state_store.py).

WHY THIS EXISTS. Until the add_memory_rule_and_source_reliability migration, every distilled rule and every learned source weight lived in that JSON file, which does NOT
survive a Render redeploy. The store now reads and writes Postgres (optimization_engine.PgParamStore) but never goes back to read the old file. On a developer machine, or a
Render disk that has not been redeployed yet, the file may still hold something worth keeping. This script imports it, once.

    backend\venv\Scripts\python.exe backend\scripts\migrate_json_learned_state.py                (list what it would import; nothing changes)
    backend\venv\Scripts\python.exe backend\scripts\migrate_json_learned_state.py --apply         (write the Postgres rows)

NOTHING IS EVER REMOVED FROM THE FILE, and nothing already in Postgres is overwritten: an entry whose id (a rule) or label (a source) is already there is SKIPPED, because
Postgres is the authority and a newer value may be in it. So running it twice is safe, and it can be run before or after the first deploy of the new code.

THE DATABASE. The one the backend uses: GOVERNANCE_DATABASE_URL (or DATABASE_URL) from the environment, else backend/.env. The first line printed says WHICH database it is
(host, port and name only, never the password). ANY run, a dry run too, against a database that is not on this machine needs --allow-remote (the D4 boot-guard,
app/governance/db.py), set for this process only.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.governance import learned_state_store as lss  # noqa: E402
from app.orchestration.optimization_engine import ParamStore  # noqa: E402


def describe_database() -> str:
    try:
        return db.describe_target(db.parse_url(db.database_url()))
    except Exception:
        return "(not configured)"


def is_local_database() -> bool:
    try:
        return db.parse_url(db.database_url())["host"] in db.LOCAL_HOSTS
    except Exception:
        return False


@contextlib.contextmanager
def remote_allowed(allowed: bool) -> Iterator[None]:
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


def read_file_sections(path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The file's own rules and sources. ParamStore.load (the plain file reader, NOT PgParamStore) so the file is what is read, never Postgres. {} {} when it is missing or corrupt."""
    store = ParamStore(path) if path is not None else ParamStore()
    data = store.load()
    return dict(data.get("rules") or {}), dict(data.get("sources") or {})


def migrate(apply: bool, say: Any = print, path: Path | None = None, state: Any = None) -> list[dict[str, Any]]:
    """
    Import the file's rules and sources. Returns one {kind, id, status, reason} per entry seen: status is migrated, would_migrate, skipped or failed. A database problem while
    reading what Postgres already holds IS raised (the run stops: importing blind could overwrite newer values); one malformed entry is reported and does not stop the rest.
    """
    state = state or lss
    rules, sources = read_file_sections(path)
    have_rules, have_sources = state.load_all()
    results: list[dict[str, Any]] = []
    todo_rules: dict[str, Any] = {}
    todo_sources: dict[str, Any] = {}
    for kind, entries, have, todo in (("rule", rules, have_rules, todo_rules), ("source", sources, have_sources, todo_sources)):
        for key, entry in entries.items():
            if not isinstance(entry, dict) or not str(key).strip():
                results.append({"kind": kind, "id": str(key), "status": "failed", "reason": "not a usable entry"})
                say(f"- FAILED: {kind} {str(key)[:60]!r} is not a usable entry; left in the file")
            elif key in have:
                results.append({"kind": kind, "id": key, "status": "skipped", "reason": "already in Postgres"})
            else:
                todo[key] = entry
                results.append({"kind": kind, "id": key, "status": "migrated" if apply else "would_migrate", "reason": ""})
                say(f"- {'importing' if apply else 'would import'}: {kind} {str(key)[:60]!r}")
    if apply and (todo_rules or todo_sources):
        state.save_changes(todo_rules, todo_sources)  # ONE transaction: all of them or none
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-time import of the distilled rules and source weights in the JSON parameters file into Postgres.")
    parser.add_argument("--apply", action="store_true", help="write the Postgres rows (default: list only, nothing changes)")
    parser.add_argument("--allow-remote", action="store_true", help="needed for ANY run, a dry run too, on a database that is not on this machine (for example production)")
    args = parser.parse_args(argv)
    if not db.is_configured():
        try:
            from dotenv import load_dotenv

            load_dotenv(BACKEND_DIR / ".env")
        except Exception:
            pass
    if not db.is_configured():
        print("error: no governance database is configured (GOVERNANCE_DATABASE_URL / DATABASE_URL). Nothing can be imported.", file=sys.stderr)
        return 2
    print(f"Database: {describe_database()}  |  {'APPLY' if args.apply else 'DRY RUN (nothing changes)'}")
    if not args.allow_remote and not is_local_database():
        print("error: that database is not on this machine. Check the host above, then add --allow-remote to import into it.", file=sys.stderr)
        return 2
    try:
        with remote_allowed(args.allow_remote):
            results = migrate(args.apply, say=print)
    except db.GovernanceDBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if lss.is_missing_table(exc):
            print("error: the MemoryRule / SourceReliability tables do not exist on this database. Apply the add_memory_rule_and_source_reliability migration first.", file=sys.stderr)
        else:
            print(f"error: could not read or write the database ({type(exc).__name__}).", file=sys.stderr)
        return 1
    if not results:
        print("Nothing found: the JSON file holds no rules and no sources.")
        return 0
    counts: dict[str, int] = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    print(f"{len(results)} entries seen: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    if not args.apply and counts.get("would_migrate"):
        print("Run again with --apply to write them to Postgres. The file is left as it is.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
