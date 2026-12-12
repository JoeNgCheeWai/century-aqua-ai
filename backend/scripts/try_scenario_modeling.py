"""
LIVE spot-check of predictive scenario modeling against the REAL models (a few cents of API calls; needs ANTHROPIC_API_KEY). A dry run is the DEFAULT.

    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_scenario_modeling.py                          (prints what it would do; calls nothing)
    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_scenario_modeling.py --run                    (the modeler alone, on the default what-if: Haiku + Sonnet, no audit row)
    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_scenario_modeling.py --run --question "..."  (the modeler alone, on your own what-if)
    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_scenario_modeling.py --run --pipeline        (the WHOLE Chief of Staff path: router, decomposer, specialists, scenario model, synthesizer)
    ... add --audit to also write the AdminAuditLog row (LOCAL database only)

The modeler alone is the cheap check (two small calls). --pipeline sends the same question through the real Chief of Staff at the consultation tier with ENABLE_SCENARIO_MODELING on for THIS
process only, and prints what each specialist said, the ScenarioReport and the "## Scenario Analysis" section of the synthesis, so a person can judge whether the numbers are sensible.
The models are REAL, so the proposal is not scripted: a different run can propose different scenarios (the numbers for a given proposal are deterministic).

DATABASE. The specialists write their own audit rows, so --pipeline REFUSES to start unless GOVERNANCE_DATABASE_URL is a localhost URL (or unset). --audit writes the scenario row there too.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

QUESTION = "What if ammonia spikes to 2.0 mg/L in our tilapia nursery ponds for two days?"
TIER = "consultation"  # the decomposing, synthesizing tier
USER_ID = "scenario-live-test"


def database_is_safe() -> tuple[bool, str]:
    """(ok, what it is). Safe means: no database configured, or one on this machine. Anything else refuses a pipeline run (the agents write audit rows)."""
    from app.governance import db

    if not db.is_configured():
        return True, "none configured (no audit rows will be written)"
    try:
        args = db.parse_url(db.database_url())
    except Exception:
        return False, "unreadable"
    return args["host"] in db.LOCAL_HOSTS, db.describe_target(args)


def show_report(report: dict) -> None:
    print(f"status={report['status']}  samples={report['samples']}  seed={report['seed']}  llm_calls={report['llm_calls']}  audit_id={report.get('audit_id')}")
    print("summary:", report["summary"])
    print("\nVARIABLES (typical baselines proposed by a model):")
    for v in report["variables"]:
        print(f"  {v['name']}: baseline {v['baseline']:g} {v['unit']}")
    print("\nSCENARIOS (likelihood, then the share of simulations that cross each threshold):")
    for s in report["scenarios"]:
        moved = "; ".join(f"{k} {v['low']:g}..{v['high']:g} (mode {v['mode']:g})" for k, v in s["ranges"].items())
        events = "  ".join(f"{e['label']} {e['probability'] * 100:.1f}%" for e in s["events"])
        print(f"  [{s['likelihood'] * 100:4.1f}%] {s['name']}: {moved}\n          {events}")
    print("\nPROBABILITY-WEIGHTED OUTCOMES:")
    for e in report["weighted_outcomes"]:
        print(f"  {e['label']:<28} {e['probability'] * 100:5.1f}%  (+/- {e['margin_95'] * 100:.1f}% sampling error)   {e['variable']} {e['operator']} {e['threshold']:g}: {e['impact']}")
    print("\nASSUMPTIONS:")
    for a in report["assumptions"]:
        print("  -", a)
    print("\nRELATED OPEN PREDICTIONS:", report["related_predictions"] or "none", "| calibration:", report["calibration"])
    print("\nINTERPRETATION:", report["analysis"] or "(none)")


def run_modeler_alone(args: argparse.Namespace) -> int:
    from app.governance import scenario_audit
    from app.orchestration import scenario_modeler

    started = time.monotonic()
    report = scenario_modeler.run_scenarios(args.question, source="script")
    if args.audit:
        asyncio.run(scenario_audit.log_scenarios(report, args.question))
    print(f"\n=== RUN ({round(time.monotonic() - started, 1)}s) ===")
    show_report(report.as_dict())
    print("\n=== THE SECTION AS AN ANSWER WOULD CARRY IT ===\n" + (scenario_modeler.scenario_section(report) or "(nothing to show)"))
    return 0 if report.has_results else 1


def run_pipeline(args: argparse.Namespace) -> int:
    from app.governance import db
    from app.orchestration import chief_of_staff as cos

    if not args.audit:  # the report is still built and shown; only the database write is skipped
        async def skip(*_a, **_k):
            return None

        cos.scenario_audit.log_scenarios = skip  # type: ignore[assignment]
    started = time.monotonic()
    plan = cos.orchestrate_request(args.question, TIER, user_id=USER_ID)
    parallel = plan.get("parallel_execution") or {}
    print(f"\n=== RUN ({round(time.monotonic() - started, 1)}s) ===")
    print(f"execution_mode={plan['execution_mode']}  status={plan['status']}  parallel={parallel.get('status')}  completed={parallel.get('completed_count')}/{parallel.get('sub_task_count')}")
    decomposition = plan.get("decomposition") or {}
    print(f"decomposed={decomposition.get('decomposed')}  reason={decomposition.get('reason')}  sub_tasks={decomposition.get('sub_task_count')}  query_type={plan.get('query_type')}")
    for note in plan["notes"]:
        print("  note:", note)
    print("\n=== WHAT EACH SPECIALIST SAID (first 700 chars) ===")
    for record in parallel.get("results", []):
        print(f"\n--- {record['assigned_agent'].upper()} ({record['status']}) ---\n{(record.get('output') or record.get('error') or '')[:700]}")
    report = parallel.get("scenario_report")
    print("\n=== SCENARIO REPORT ===")
    if report:
        show_report(report)
    else:
        print("(none: the what-if was not modelled; see the notes and logs above)")
    print("\n=== FINAL RESPONSE ===")
    print(plan.get("final_response") or "(none)")
    if report and args.audit and report.get("audit_id"):
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute('SELECT "id","action","targetType","targetId","timestamp" FROM "AdminAuditLog" WHERE "id" = %s', (int(report["audit_id"]),))
            print("\n=== AUDIT ROW ===\n", db.fetch_all(cur))
    return 0 if report else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live check of predictive scenario modeling. Dry run by default.")
    parser.add_argument("--run", action="store_true", help="Really call the models (costs a few cents).")
    parser.add_argument("--pipeline", action="store_true", help="Run the whole Chief of Staff path instead of the modeler alone.")
    parser.add_argument("--audit", action="store_true", help="Write the AdminAuditLog row (LOCAL database only).")
    parser.add_argument("--question", default=QUESTION, help="The what-if to model.")
    args = parser.parse_args(argv)

    safe, target = database_is_safe()
    print(f"question  : {args.question}")
    print(f"mode      : {'whole Chief of Staff pipeline (' + TIER + ')' if args.pipeline else 'the modeler alone'}")
    print(f"database  : {target}  ->  {'ok' if safe else 'REFUSED: not on this machine'}")
    print(f"api key   : {'set' if os.getenv('ANTHROPIC_API_KEY') else 'MISSING'}")
    print("calls     : " + ("router + decomposer + N specialists + scenario (Haiku + Sonnet) + synthesizer" if args.pipeline else "scenario proposal (Haiku) + interpretation (Sonnet)"))
    if not args.run:
        print("\nDRY RUN: nothing was called. Add --run to do it.")
        return 0
    if (args.pipeline or args.audit) and not safe:
        print("\nREFUSED: GOVERNANCE_DATABASE_URL is not a local database, and this run writes audit rows.", file=sys.stderr)
        return 2
    if not os.getenv("ANTHROPIC_API_KEY"):
        print("\nANTHROPIC_API_KEY is not set.", file=sys.stderr)
        return 2
    os.environ["ENABLE_SCENARIO_MODELING"] = "true"  # for THIS process only
    return run_pipeline(args) if args.pipeline else run_modeler_alone(args)


if __name__ == "__main__":
    sys.exit(main())
