r"""
Summarises what the memory controller has decided (shadow mode's evidence), from the AdminAuditLog rows whose action is ``memory_decision``.

    backend\venv\Scripts\python.exe backend\scripts\memory_decision_report.py
    backend\venv\Scripts\python.exe backend\scripts\memory_decision_report.py --days 7
    backend\venv\Scripts\python.exe backend\scripts\memory_decision_report.py --days 30 --output memory_report.txt

THE DATABASE. The same one the backend uses: GOVERNANCE_DATABASE_URL (or DATABASE_URL) from the environment, else from backend/.env, read with the existing
helpers in app/governance/db.py (pg8000). The report's first lines say WHICH database it read (host, port and name only, never the password), because this
script is meant to be pointed at the live database once real traffic exists. It is READ-ONLY: it runs SELECT statements and nothing else.

WHAT A "DECISION" IS HERE. One persisted row per memory-controller verdict (app/memory/controller.py). The controller prints every verdict to the console, but it
writes to the table only: the memory tools' saves and searches (every one), a CEO approval's memory write, a learning-loop read that WOULD be blocked, and a
kill-switch refusal. An ALLOWED learning-loop read happens on every answer and is console-only, so it is not counted here.

VERDICT GROUPS (what the gate decided, not what happened):
    allowed    decision accept (a write) or allow (a read)
    probation  decision probation (a write that enforce mode would save but hold back)
    blocked    decision reject (a write) or block (a read). In SHADOW mode nothing is actually blocked, so every blocked verdict is a WOULD-block: the row
               says whether it was enforced. The "blocked" count is therefore the number the gate WOULD refuse, which is what shadow mode exists to measure.

SALIENCE exists only on writes, and only when a score was computed (a refusal for an unknown role or a tier has none). It is the controller's word-pattern
heuristic, not a judgement of truth; its thresholds are provisional. The histogram uses five fixed buckets of 0.2 over 0.0 to 1.0.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.governance import db  # noqa: E402

DECISION_ACTION = "memory_decision"
STATUS_ACTION = "memory_status_change"  # archive / promote (controller.set_status): the lifecycle, not a gate verdict
TOP_N = 10
BUCKETS = ((0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0))  # the last one includes 1.0
BAR_WIDTH = 30
ALLOWED_DECISIONS = ("accept", "allow")
BLOCKED_DECISIONS = ("reject", "block")


# ------------------------------------------------------------------------------------------------ reading (SELECT only)
def _fetch_sync(action: str, since: datetime | None) -> list[dict[str, Any]]:
    sql = 'SELECT "id","actorId","targetType","targetId","details","timestamp" FROM "AdminAuditLog" WHERE "action" = %s'
    params: list[Any] = [action]
    if since is not None:
        sql += ' AND "timestamp" >= %s'
        params.append(db.naive_utc(since))  # the column is a naive UTC timestamp (see db.naive_utc)
    sql += ' ORDER BY "id"'
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        return db.fetch_all(cur)


def fetch_rows(action: str, since: datetime | None = None) -> list[dict[str, Any]]:
    """The audit rows for one action, oldest first, from ``since`` (UTC) on. Raises db.GovernanceDBError when the database is not configured."""
    if not db.is_configured():
        raise db.GovernanceDBError("GOVERNANCE_DATABASE_URL / DATABASE_URL is not configured.")
    return _fetch_sync(action, since)


def _details(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value) if isinstance(value, (str, bytes)) else None
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def decode(row: dict[str, Any]) -> dict[str, Any]:
    """One audit row as a flat decision. Never raises: a row with missing or odd details still counts, as 'unknown'."""
    d = _details(row.get("details"))
    reasons = d.get("reasons")
    actor = str(row.get("actorId") or "")
    return {
        "id": row.get("id"), "at": row.get("timestamp"), "target": str(row.get("targetId") or ""),
        "role": actor[3:] if actor.startswith("ai_") else actor or "unknown",
        "mode": str(d.get("mode") or "unknown"), "op": str(d.get("op") or "unknown"), "store": str(d.get("store") or row.get("targetType") or "unknown"),
        "decision": str(d.get("decision") or "unknown"), "reasons": [str(r) for r in reasons] if isinstance(reasons, list) else [],
        "would_block": bool(d.get("would_block")), "enforced": bool(d.get("enforced")), "blocked": bool(d.get("blocked")),
        "salience": _number(d.get("salience")), "band": d.get("band"),
    }


def verdict(decision: str) -> str:
    if decision in ALLOWED_DECISIONS:
        return "allowed"
    if decision == "probation":
        return "probation"
    return "blocked" if decision in BLOCKED_DECISIONS else "other"


# ------------------------------------------------------------------------------------------------ summarising (pure: no database)
def histogram(scores: list[float]) -> list[int]:
    """Counts per bucket in BUCKETS. A score of exactly 1.0 falls in the last bucket."""
    counts = [0] * len(BUCKETS)
    for s in scores:
        for i, (low, high) in enumerate(BUCKETS):
            if low <= s < high or (i == len(BUCKETS) - 1 and s == high):
                counts[i] += 1
                break
    return counts


def summarise(decisions: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [x for x in decisions if x["salience"] is not None]
    scores = [x["salience"] for x in scored]
    allowed = sorted((x for x in scored if verdict(x["decision"]) == "allowed"), key=lambda x: (x["salience"], x["id"] or 0))
    blocked = sorted((x for x in scored if verdict(x["decision"]) == "blocked"), key=lambda x: (-x["salience"], x["id"] or 0))
    return {
        "total": len(decisions),
        "by_mode": Counter(x["mode"] for x in decisions),
        "by_decision": Counter(x["decision"] for x in decisions),
        "by_verdict": Counter(verdict(x["decision"]) for x in decisions),
        "by_kind": Counter(f"{x['op']} / {x['store']}" for x in decisions),
        "by_reason": Counter(r for x in decisions if verdict(x["decision"]) in ("blocked", "probation") for r in x["reasons"]),
        "enforced_blocks": sum(1 for x in decisions if x["blocked"]),
        "would_block_not_enforced": sum(1 for x in decisions if verdict(x["decision"]) == "blocked" and not x["blocked"]),
        "blocked_without_score": sum(1 for x in decisions if verdict(x["decision"]) == "blocked" and x["salience"] is None),
        "salience": ({"n": len(scores), "min": min(scores), "max": max(scores), "mean": statistics.fmean(scores), "median": statistics.median(scores)}
                     if scores else None),
        "histogram": histogram(scores),
        "lowest_allowed": allowed[:TOP_N],
        "highest_blocked": blocked[:TOP_N],
    }


# ------------------------------------------------------------------------------------------------ the text (plain ASCII, so any console prints it)
def _table(counter: Counter, total: int, order: tuple[str, ...] = ()) -> list[str]:
    keys = [k for k in order if k in counter] + sorted((k for k in counter if k not in order), key=lambda k: (-counter[k], k))
    width = max((len(k) for k in keys), default=0)
    return [f"  {k:<{width}}  {counter[k]:>6}  {100 * counter[k] / max(1, total):5.1f}%" for k in keys] or ["  (none)"]


def _when(value: Any) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if hasattr(value, "strftime") else "-"


def _top(rows: list[dict[str, Any]], empty: str) -> list[str]:
    if not rows:
        return [f"  ({empty})"]
    out = [f"  {'audit id':>8}  {'when (UTC)':<16}  {'role':<5} {'salience':>8}  {'band':<9} {'mode':<7} {'enforced':<8} reasons"]
    for x in rows:
        out.append(f"  {x['id']!s:>8}  {_when(x['at']):<16}  {x['role']:<5} {x['salience']:>8.2f}  {str(x['band'] or '-'):<9} {x['mode']:<7} "
                   f"{'yes' if x['blocked'] else 'no':<8} {','.join(x['reasons']) or '-'}")
    return out


EMPTY_NOTE = [
    "No memory decisions found in this window.", "",
    "That is expected until the memory controller has handled real traffic. It writes a row for each memory-tool save or search, each CEO approval's",
    "memory write, each learning-loop read it would block and each kill-switch refusal (an allowed learning-loop read is console-only).",
    "If real traffic has run, check that the backend is on the build with app/memory/controller.py and that MEMORY_CONTROLLER_MODE is not 'off'.",
]


def _counts_section(s: dict[str, Any]) -> list[str]:
    total = s["total"]
    return [f"TOTAL DECISIONS: {total}", "",
            "By mode (shadow = logged only, enforce = acted on, off = never logged):", *_table(s["by_mode"], total, ("shadow", "enforce", "off")), "",
            "By decision:", *_table(s["by_decision"], total, ("accept", "allow", "probation", "reject", "block")), "",
            "By verdict group (what the gate decided):", *_table(s["by_verdict"], total, ("allowed", "probation", "blocked", "other")),
            f"  of the blocked: {s['enforced_blocks']} actually blocked (enforced), {s['would_block_not_enforced']} would have been (shadow: saved or served anyway), "
            f"{s['blocked_without_score']} have no salience score (tier, unknown role, empty query, kill switch)", "",
            "By kind of operation:", *_table(s["by_kind"], total), "",
            "Why verdicts were blocked or held on probation:", *_table(s["by_reason"], sum(s["by_reason"].values()))]


def _salience_section(s: dict[str, Any]) -> list[str]:
    sal = s["salience"]
    lines = ["", "SALIENCE (writes that were scored)", "-" * 34]
    if sal is None:
        return lines + ["  No scored writes in this window."]
    lines += [f"  scored writes: {sal['n']}   min {sal['min']:.2f}   max {sal['max']:.2f}   mean {sal['mean']:.2f}   median {sal['median']:.2f}", "",
              "  Histogram (5 buckets over 0.0 to 1.0; the controller rejects below 0.30 and holds 0.30 to 0.50 on probation):"]
    top = max(s["histogram"]) or 1
    for (low, high), n in zip(BUCKETS, s["histogram"]):
        lines.append(f"  {low:.1f} - {high:.1f}{']' if high == 1.0 else ')'} {n:>5}  {'#' * round(BAR_WIDTH * n / top)}")
    return lines


def _lists_section(s: dict[str, Any]) -> list[str]:
    return ["", f"LOWEST-SCORING ALLOWED (up to {TOP_N}): what gets through, weakest first", "-" * 60, *_top(s["lowest_allowed"], "no scored allowed writes"),
            "", f"HIGHEST-SCORING BLOCKED (up to {TOP_N}): what is refused, strongest first", "-" * 60, *_top(s["highest_blocked"], "no scored blocked writes"),
            "", "How to read the two lists: compare the blocked rows whose reason is low_salience with the allowed ones. A lowest-allowed score above them is a clean split;",
            "a rule that reads as genuine near the top of the low_salience rows means the thresholds are too strict. A blocked row with another reason (near_duplicate, tier,",
            "unknown_role) can score high and is not a threshold problem. The score is a word-pattern heuristic, not understanding: judge by reading what was saved."]


def render(summary: dict[str, Any], *, source: str, days: int | None, generated: datetime, lifecycle: Counter | None = None) -> str:
    window = "all time" if days is None else f"the last {days} day(s)"
    lines = ["MEMORY DECISION REPORT", "=" * 22, f"Generated : {generated.strftime('%Y-%m-%d %H:%M:%S')} UTC", f"Database  : {source}",
             f"Window    : {window}", f"Source    : AdminAuditLog rows with action '{DECISION_ACTION}' (read-only)", ""]
    lines += EMPTY_NOTE if summary["total"] == 0 else _counts_section(summary) + _salience_section(summary) + _lists_section(summary)
    if lifecycle:
        lines += ["", f"LIFECYCLE CHANGES (archive and promote, action '{STATUS_ACTION}', same window)", "-" * 60,
                  *_table(lifecycle, sum(lifecycle.values()), ("archived", "probation", "active"))]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------------ command line
def describe_database() -> str:
    """Host, port and database name only. Never the user or the password."""
    try:
        parts = db.parse_url(db.database_url())
        return f"{parts['host']}:{parts['port']}/{parts['database']}"
    except Exception:
        return "unknown"


def lifecycle_counts(rows: list[dict[str, Any]]) -> Counter:
    return Counter(str(_details(r.get("details")).get("to") or "unknown") for r in rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Summarise the memory controller's decisions (AdminAuditLog action 'memory_decision'). Read-only.")
    parser.add_argument("--days", type=int, metavar="N", help="only decisions from the last N days (default: all time)")
    parser.add_argument("--output", metavar="FILE", help="write the report to FILE instead of the screen")
    return parser


def build_report(days: int | None, now: datetime | None = None) -> str:
    """The whole report as text. Raises db.GovernanceDBError (no secrets in it) when the database cannot be read."""
    now = now or datetime.now(timezone.utc)
    since = None if days is None else now - timedelta(days=days)
    rows = fetch_rows(DECISION_ACTION, since)
    try:
        lifecycle = lifecycle_counts(fetch_rows(STATUS_ACTION, since))
    except Exception:  # an extra, never a reason to lose the main report
        lifecycle = None
    return render(summarise([decode(r) for r in rows]), source=describe_database(), days=days, generated=now, lifecycle=lifecycle)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.days is not None and args.days < 1:
        print("error: --days must be 1 or more.", file=sys.stderr)
        return 2
    if not db.is_configured():  # same sources the backend uses: the environment first, then backend/.env
        try:
            from dotenv import load_dotenv

            load_dotenv(BACKEND_DIR / ".env")
        except Exception:
            pass
    try:
        report = build_report(args.days)
    except db.GovernanceDBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: could not read the database ({type(exc).__name__}).", file=sys.stderr)
        return 1
    if args.output:
        try:
            Path(args.output).write_text(report, encoding="utf-8")
        except OSError as exc:
            print(f"error: could not write {args.output} ({type(exc).__name__}).", file=sys.stderr)
            return 1
        print(f"Report written to {args.output}")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
