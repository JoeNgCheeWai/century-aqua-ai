r"""
ONE-TIME MIGRATION: re-tags the IngestionAudit rows the three manual PubMed fetchers wrote under their old private domain labels to the registered keys of
app/orchestration/domain_registry.py (Fetcher Sprint 2). A dry run is the DEFAULT: nothing is written unless --apply is given.

    backend\venv\Scripts\python.exe backend\scripts\retag_legacy_domains.py                                   (look only: counts the rows each rule would change)
    backend\venv\Scripts\python.exe backend\scripts\retag_legacy_domains.py --apply --expect-rows 209         (writes, only if exactly 209 rows match)
    backend\venv\Scripts\python.exe backend\scripts\retag_legacy_domains.py --allow-remote                    (look at a database that is not on this machine)

THE MAPPING (the same one the three scripts use for NEW papers):
    fish_microbiology       -> fish_health
    aquaculture_operations  -> aquaculture_technology
    sustainability_climate  -> climate_change        (LOSSY: that script held four topics, climate, sustainability, ESG and ASEAN trade, under one tag; climate_change fits two)

SAFETY.
  * A SELECT runs first and prints how many rows each old label holds, and how many rows already carry each new key.
  * --apply runs the UPDATEs in ONE transaction. Each UPDATE is limited to ``WHERE "domain" = <old label>`` and its row count must equal the count the SELECT saw inside the same
    transaction. --expect-rows N must equal the total, or nothing is written (exit 1). Any mismatch raises and the transaction rolls back (all or none).
  * Idempotent: once the old labels are gone a second run finds 0 rows and writes nothing.
  * Only the ``domain`` column of ``IngestionAudit`` is touched. Pinecone metadata is NOT changed here (see LIMIT).
  * Any run, a dry run included, against a database that is not on this machine needs --allow-remote. That sets the D4 boot-guard override (ALLOW_REMOTE_GOVERNANCE_DB=1) for THIS
    process only and puts it back when the script ends. Never export it in your shell. The first line printed names the database (host, port and name only, never the password).

LIMIT. The vectors already in Pinecone keep their old ``domain`` metadata, so a domain-filtered vector search (the CSO filters on fish_health and scholar_academic) still does not see them.
Re-tagging the vectors is a separate write and is not done here.

Exit codes: 0 done (or a dry run); 1 the count was not as expected or the update did not match the SELECT; 2 bad arguments, no database, or a remote database without --allow-remote.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402
from app.models.ingestion_audit import TABLE_NAME  # noqa: E402

MAPPING: dict[str, str] = {
    "fish_microbiology": "fish_health",
    "aquaculture_operations": "aquaculture_technology",
    "sustainability_climate": "climate_change",
}


class CountMismatch(Exception):
    """An UPDATE changed a different number of rows than the SELECT counted: the transaction is rolled back."""


def is_local_database() -> bool:
    """True only for a database on this machine. Anything unreadable counts as NOT local."""
    try:
        return db.parse_url(db.database_url())["host"] in db.LOCAL_HOSTS
    except Exception:
        return False


@contextlib.contextmanager
def remote_allowed(allowed: bool) -> Iterator[None]:
    """With ``allowed``, sets the boot-guard override for this process only, and puts the variable back as it was afterwards."""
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


def count_by_domain(cur: Any, domains: list[str]) -> dict[str, int]:
    """{domain: rows in IngestionAudit} for exactly these domain values (read-only)."""
    cur.execute(f'SELECT "domain", COUNT(*) AS n FROM "{TABLE_NAME}" WHERE "domain" = ANY(CAST(%s AS text[])) GROUP BY "domain"', (db.text_array_param(domains),))
    found = {row["domain"]: int(row["n"]) for row in db.fetch_all(cur)}
    return {domain: found.get(domain, 0) for domain in domains}



def survey(say: Callable[[str], None]) -> dict[str, int]:
    """The SELECT: rows per old label and per new key. Writes nothing."""
    with db.transaction() as conn:
        cur = conn.cursor()
        old = count_by_domain(cur, list(MAPPING))
        new = count_by_domain(cur, sorted(set(MAPPING.values())))
    for source, target in MAPPING.items():
        say(f"  {source:24s} {old[source]:5d} row(s)  ->  {target}   (rows already tagged {target}: {new[target]})")
    say(f"  total rows to re-tag: {sum(old.values())}")
    return old


def apply_updates(expected: dict[str, int], say: Callable[[str], None]) -> dict[str, int]:
    """ONE transaction: re-count, UPDATE each old label, and require every UPDATE to change exactly the counted rows. Raises CountMismatch (and rolls back) otherwise."""
    changed: dict[str, int] = {}
    with db.transaction() as conn:
        cur = conn.cursor()
        inside = count_by_domain(cur, list(MAPPING))
        if inside != expected:
            raise CountMismatch(f"the rows changed between the SELECT and the UPDATE (saw {expected}, now {inside})")
        for source, target in MAPPING.items():
            if not inside[source]:
                changed[source] = 0
                continue
            cur.execute(f'UPDATE "{TABLE_NAME}" SET "domain" = %s WHERE "domain" = %s', (target, source))
            changed[source] = int(cur.rowcount)
            if changed[source] != inside[source]:
                raise CountMismatch(f"{source}: the UPDATE changed {changed[source]} row(s), the SELECT counted {inside[source]}")
            say(f"  updated {changed[source]:5d} row(s): {source} -> {target}")
    return changed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="One-time re-tag of IngestionAudit.domain from the old private labels to the registered keys. Dry run by default.")
    parser.add_argument("--apply", action="store_true", help="really run the UPDATEs (default: look only)")
    parser.add_argument("--expect-rows", type=int, default=None, metavar="N", help="with --apply: write nothing unless exactly N rows match in all")
    parser.add_argument("--allow-remote", action="store_true", help="needed for ANY run, a dry run too, on a database that is not on this machine (for example production)")
    return parser


def main(argv: list[str] | None = None, say: Callable[[str], None] = print) -> int:
    args = build_parser().parse_args(argv)
    if not db.is_configured():
        try:
            from dotenv import load_dotenv

            load_dotenv(BACKEND_DIR / ".env")
        except Exception:
            pass
    if not db.is_configured():
        print("error: GOVERNANCE_DATABASE_URL / DATABASE_URL is not configured", file=sys.stderr)
        return 2
    try:
        target = db.describe_target(db.parse_url(db.database_url()))
    except Exception:
        print("error: the database URL could not be read", file=sys.stderr)
        return 2
    say(f"retag_legacy_domains: database={target}  |  {'APPLY' if args.apply else 'DRY RUN (nothing changes)'}")
    if not args.allow_remote and not is_local_database():
        print("error: that database is not on this machine. Check the host above, then add --allow-remote to look at it or change it.", file=sys.stderr)
        return 2
    if args.expect_rows is not None and not args.apply:
        print("error: --expect-rows only makes sense with --apply", file=sys.stderr)
        return 2

    with remote_allowed(args.allow_remote):
        say("SELECT (read-only):")
        before = survey(say)
        total = sum(before.values())
        if not args.apply:
            say("DRY RUN: nothing was written.")
            return 0
        if args.expect_rows is not None and total != args.expect_rows:
            say(f"STOP: expected exactly {args.expect_rows} row(s) but found {total}. Nothing was written.")
            return 1
        if total == 0:
            say("Nothing to re-tag (already done). Nothing was written.")
            return 0
        say("UPDATE (one transaction):")
        try:
            changed = apply_updates(before, say)
        except CountMismatch as exc:
            say(f"STOP: {exc}. The transaction was rolled back; nothing was written.")
            return 1
        say(f"WROTE {sum(changed.values())} row(s) (one transaction). Re-reading:")
        after = survey(say)
        if any(after.values()):
            say("CROSS-CHECK FAILED: rows with an old label remain.")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
