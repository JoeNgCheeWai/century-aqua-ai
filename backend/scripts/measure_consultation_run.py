"""
Measure ONE real consultation-tier run through the Council: wall-clock time, calls, tokens and cost on the repo's own flat basis.

    cd backend; python scripts/measure_consultation_run.py [--json out.json]

Needs ANTHROPIC_API_KEY (environment or backend/.env). No database. It makes REAL model calls (the Council's COUNCIL_MODEL, Sonnet; never Opus),
bounded by the Council's own call and token ceilings, so one run costs what one Council session costs.

The seats come from the real planner (plan_orchestration at the consultation tier), not from a typed list, so if the tier caps ever change this
script follows them. COST: the repo has no per-token price, so the flat basis is the registry's cost_per_query_usd per model call of the seat's
agent, as llm_executor does. It is a labelled flat estimate, not a bill. Token counts are the API's own usage numbers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.chdir(BACKEND_DIR)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from app.agents import council, registry  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402

TIER = "consultation"
QUERY = "Evaluate 5-year market expansion viability for marine tilapia in high-salinity zones"
SESSION_ID = "measure-consultation-run"


def seats_for_tier(query: str, tier: str) -> list[str]:
    """The agents the REAL planner lets this tier reach for this question."""
    plan = oa.orchestrator.plan_orchestration(query, tier)
    if plan["classification"]["query_type"] != "strategic" or plan["refused"]:
        raise SystemExit(f"the planner did not produce a strategic plan for this tier: {plan['classification']['query_type']}")
    return list(plan["execution_plan"]["agents_in_order"])


async def main(json_path: str | None) -> None:
    if not os.getenv("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set.")
    seats = seats_for_tier(QUERY, TIER)
    calls: list[dict] = []
    real_call = council.call_model

    async def timed(system, user, **kwargs):
        started = time.perf_counter()
        record = {"phase": council.current_phase(SESSION_ID), "start_s": round(started - t0, 2), "input_chars": len(system) + len(user)}
        calls.append(record)
        try:
            reply = await real_call(system, user, **kwargs)
        except BaseException as exc:
            record.update(seconds=round(time.perf_counter() - started, 2), error=type(exc).__name__)
            raise
        record.update(seconds=round(time.perf_counter() - started, 2), input_tokens=reply.input_tokens, output_tokens=reply.output_tokens,
                      thinking_tokens=reply.thinking_tokens, stop_reason=reply.stop_reason, truncated=reply.truncated)
        return reply

    council.call_model = timed  # the Council's functions look call_model up at call time
    t0 = time.perf_counter()
    try:
        result = await council.run_council_session(QUERY, seats, session_id=SESSION_ID)
    finally:
        council.call_model = real_call
    elapsed = time.perf_counter() - t0

    # Flat cost: one registry price per model call. A call is charged to the agent that made it: logged turns name their agent; a call
    # whose turn was dropped (a cross-response that answered nobody) is not in `turns`, so it is charged to the COO and counted separately.
    per_agent: dict[str, int] = {}
    for turn in result["turns"]:
        per_agent[turn["agent_id"]] = per_agent.get(turn["agent_id"], 0) + 1
    unattributed = max(0, result["model_calls"] - sum(per_agent.values()))
    flat = sum(n * registry.spec(a).cost_per_query_usd for a, n in per_agent.items()) + unattributed * registry.spec("coo").cost_per_query_usd
    summary = {
        "tier": TIER, "query": QUERY, "seats": result["participating_agents"], "council_model": council.COUNCIL_MODEL,
        "status": result["status"], "escalation_reason": result["escalation_reason"], "total_seconds": round(elapsed, 1),
        "model_calls": result["model_calls"], "input_tokens": result["input_tokens"], "output_tokens": result["output_tokens"],
        "total_tokens": result["total_tokens"], "flat_cost_usd": round(flat, 4),
        "flat_cost_basis": "registry cost_per_query_usd per model call (not token pricing)", "unattributed_calls_charged_to_coo": unattributed,
        "ceilings": {"max_calls": council.MAX_CALLS, "max_input": council.MAX_INPUT_TOKENS, "max_output": council.MAX_OUTPUT_TOKENS,
                     "deadline_s": council.DEADLINE_SECONDS},
        "calls": calls,
    }
    print(f"STATUS {summary['status']} in {summary['total_seconds']}s | {summary['model_calls']} calls | {summary['total_tokens']:,} tokens "
          f"(in {summary['input_tokens']:,} / out {summary['output_tokens']:,}) | flat cost ${summary['flat_cost_usd']} | seats {summary['seats']}")
    if summary["escalation_reason"]:
        print("REASON:", summary["escalation_reason"])
    for c in calls:
        print(f"  {str(c.get('phase')):<18} start {c['start_s']:>6}s  took {c.get('seconds', '?'):>6}s  in {c.get('input_tokens', '?'):>6}  "
              f"out {c.get('output_tokens', '?'):>5}  think {c.get('thinking_tokens', '?'):>5}  stop {c.get('stop_reason')}  {c.get('error', '')}")
    if json_path:
        Path(json_path).write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print("written:", json_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default=None)
    asyncio.run(main(parser.parse_args().json))
