r"""
ONE-TIME migration: move any predictions still sitting in the "predictions" section of the orchestration parameters file
(backend/var/orchestration_params.json, or ORCHESTRATION_PARAMS_PATH) into Postgres (table ``Prediction``, app/governance/prediction_store.py).

WHY THIS EXISTS. Before Dec 11, 2026, every prediction record_prediction (app/agents/prediction_tools.py) logged was written to that JSON file,
which does NOT survive a Render redeploy. The fix (app/orchestration/memory_controller.py) now writes new predictions straight to Postgres, but
it never goes back and reads the old ones. This script does that, once: every entry under the file's "predictions" key becomes one Prediction
row, using the SAME mapping memory_controller._entry_to_row already uses for a prediction made today, so a migrated row looks exactly like one
record_prediction would have written directly to Postgres. AFTER a successful --apply run, the file's "predictions" section is left EMPTY
(never deleted: the Gaussian Optimizer's tuned rag_config/memory_config and the distilled rules stay in the same file, untouched); the schema
is unaffected if the section is already empty (the normal case on a fresh Render disk, or a developer machine that never ran a pre-fix version).

    backend\venv\Scripts\python.exe backend\scripts\migrate_json_predictions.py                (list what it would migrate; nothing changes)
    backend\venv\Scripts\python.exe backend\scripts\migrate_json_predictions.py --apply         (write the Postgres rows and clear the file section)

THE DATABASE. The one the backend uses: GOVERNANCE_DATABASE_URL (or DATABASE_URL) from the environment, else backend/.env. The first line printed
says WHICH database it is (host, port and name only, never the password). ANY run, a dry run too, against a database that is not on this
machine needs --allow-remote (the D4 boot-guard, app/governance/db.py), set for this process only.

IDEMPOTENT. A prediction already migrated (its id already exists in Prediction) is skipped, not duplicated, so running this twice is safe.
ONE prediction's failure (a malformed entry, say) is logged and skipped; it does not stop the rest, and it is NOT cleared from the JSON file
(so a retry, or a person's inspection, can still find it there). Only entries that were WRITTEN successfully are removed from the file, and only
after every one of them is written (the file is rewritten once, at the end, not per entry): a crash partway through a run leaves the file
exactly as it was, so nothing is ever cleared without having really reached Postgres first.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.governance import prediction_store  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration.optimization_engine import ParamStore  # noqa: E402
from app.shared.utils import naive_utc  # noqa: E402


def describe_database() -> str:
    try:
        args = db.parse_url(db.database_url())
        return db.describe_target(args)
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
    import os

    previous = os.environ.get(db.ALLOW_REMOTE_ENV)
    os.environ[db.ALLOW_REMOTE_ENV] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(db.ALLOW_REMOTE_ENV, None)
        else:
            os.environ[db.ALLOW_REMOTE_ENV] = previous


def migrate(apply: bool, say: Any = print) -> list[dict[str, Any]]:
    """
    Read backend/var/orchestration_params.json's "predictions" section and, with ``apply``, write each one not already in Postgres as a
    Prediction row, then clear the section. Without ``apply`` (the default) nothing is written or cleared: this only reports what it found.
    Returns one {id, status, reason} per entry seen, in the order they were read. Never raises for one bad entry; a database problem while
    checking for a duplicate or writing IS raised (the run stops: a partial, silently-swallowed migration is worse than a clear failure).
    """
    store = ParamStore()
    data = store.load()
    entries = {k: v for k, v in (data.get("predictions") or {}).items() if isinstance(v, dict)}
    results: list[dict[str, Any]] = []
    migrated_ids: list[str] = []
    for prediction_id, entry in entries.items():
        try:
            if prediction_store.get_prediction(prediction_id) is not None:
                results.append({"id": prediction_id, "status": "skipped", "reason": "already migrated"})
                continue
            due = naive_utc(entry.get("resolution_date"))
            if due is None:
                results.append({"id": prediction_id, "status": "skipped", "reason": "no readable resolution_date"})
                continue
            pct = entry.get("confidence_pct") if isinstance(entry.get("confidence_pct"), int) and not isinstance(entry.get("confidence_pct"), bool) else None
            row = mc._entry_to_row(prediction_id, entry, entry.get("condition"), entry.get("metric"), entry.get("predicted"), pct, due)
            # _entry_to_row always proposes status "open" (a freshly-recorded prediction); carry the JSON entry's REAL status and resolution
            # facts across too, so a prediction already resolved or expired before this migration ran lands in Postgres that way, not reopened.
            import dataclasses

            old_status = entry.get("status")
            if old_status == "resolved":
                row = dataclasses.replace(row, status="resolved_correct" if (entry.get("accuracy") or 0) >= mc.CONFIRMED_AT else "resolved_incorrect",
                                          actual_value=mc._number(entry.get("actual")), resolved_at=naive_utc(entry.get("resolved_at")))
            elif old_status == "expired":
                row = dataclasses.replace(row, status="expired")
            if apply:
                prediction_store.record_prediction(row)
                migrated_ids.append(prediction_id)
            results.append({"id": prediction_id, "status": "migrated" if apply else "would_migrate", "reason": ""})
            say(f"- {'migrated' if apply else 'would migrate'}: {prediction_id} ({entry.get('status', 'open')}, due {entry.get('resolution_date')})")
        except Exception as exc:  # one malformed entry must never stop the rest
            results.append({"id": prediction_id, "status": "failed", "reason": f"{type(exc).__name__}"})
            say(f"- FAILED: {prediction_id} ({type(exc).__name__}); left in the JSON file for inspection")
    if apply and migrated_ids:
        def clear(payload: dict[str, Any]) -> None:
            for pid in migrated_ids:
                payload["predictions"].pop(pid, None)
        store.update(clear)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-time migration of any predictions left in the JSON parameters file into Postgres (table Prediction).")
    parser.add_argument("--apply", action="store_true", help="write the Postgres rows and clear the migrated entries from the JSON file (default: list only, nothing changes)")
    parser.add_argument("--allow-remote", action="store_true", help="needed for ANY run, a dry run too, on a database that is not on this machine (for example production)")
    args = parser.parse_args(argv)
    if not db.is_configured():
        try:
            from dotenv import load_dotenv

            load_dotenv(BACKEND_DIR / ".env")
        except Exception:
            pass
    if not db.is_configured():
        print("error: no governance database is configured (GOVERNANCE_DATABASE_URL / DATABASE_URL). Nothing can be migrated.", file=sys.stderr)
        return 2
    print(f"Database: {describe_database()}  |  {'APPLY' if args.apply else 'DRY RUN (nothing changes)'}")
    if not args.allow_remote and not is_local_database():
        print("error: that database is not on this machine. Check the host above, then add --allow-remote to migrate it or change it.", file=sys.stderr)
        return 2
    try:
        with remote_allowed(args.allow_remote):
            results = migrate(args.apply, say=print)
    except db.GovernanceDBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: could not read or write the database ({type(exc).__name__}).", file=sys.stderr)
        return 1
    if not results:
        print("Nothing found: the JSON file's \"predictions\" section is already empty.")
        return 0
    counts: dict[str, int] = {}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    print(f"{len(results)} entries seen: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    if not args.apply:
        print("Run again with --apply to write them to Postgres and clear them from the JSON file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
