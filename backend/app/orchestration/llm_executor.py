"""
The Orchestrator's LLM execution loop: turns a PLAN (orchestrator_agent.plan_orchestration) into real model calls.

    result = await execute_plan(plan, query)

* A plan whose status is ``refused`` or ``blocked`` (or that has no agents, e.g. a data donation) returns at once: ZERO API calls, ZERO cost.
* Every agent in ``agents_in_order`` is called INDEPENDENTLY (no chaining, no synthesis call), concurrently, so one slow or failing agent
  never holds up or breaks the others. Each agent gets its own system prompt, its own ``max_output_tokens`` from the registry (never the
  plan's global cap), and its own retries.
* Model: Haiku for factual / chitchat / routing queries, Sonnet for analytical / strategic / code_edit (by the plan's query type).
* Per-agent auto-retry (up to ``max_retries`` from the plan's constraints, default 2, never more than MAX_RETRIES_CEILING): retried when
  ``stop_reason == "max_tokens"``, when the answer is empty, or (with ``enforce_json_schema``) when it is not one JSON object. Each retry
  appends RETRY_NOTE to the prompt and takes 20% off that agent's ``max_output_tokens``. An agent that still fails is marked
  ``status="failed"`` and the others carry on.
* Actual spend: input/output tokens are read from every response and the CostTracker is updated (CostTracker.record_actual), so
  get_total_spend() counts what was really used, not the estimate.

COST. The registry has one flat ``cost_per_query_usd`` per agent and no per-token prices, so an agent's cost_usd is that flat price for EACH
API call it made (a retry is another billable call). Tokens are the real counts; the dollar figure is only as good as the registry's price.

JSON ENFORCEMENT. The installed Anthropic SDK has NO ``response_format`` parameter (passing it is a TypeError). Its structured-output
parameter is ``output_config={"format": {"type": "json_schema", "schema": ...}}``, which needs a real schema, and only the CTO has one
(CTOProposalSchema). So the CTO is sent that schema; every other agent is told to answer with one JSON object and is checked by parsing.

GOVERNANCE (this path is held to the same two controls as POST /api/cao and friends):
* KILL SWITCH. Before ANY API call, governance.kill_switch.killed_agents() is asked which of the plan's agents are switched off
  (AgentState.killedAt set). Each killed agent is skipped with ``status="blocked_by_kill_switch"``, zero tokens and zero cost; the rest run.
  If every agent is blocked the result is ``status="failed"`` with zero cost. FAIL CLOSED: if the kill state cannot be read, every agent is
  blocked (a safety control that cannot be read is not assumed off).
* AUDIT. After each agent finishes (success, failure or blocked) one AgentAuditLog row is written by governance.audit.record_execution, with
  the run's facts in its executionMeta column. Auditing is NON-BLOCKING: if it fails the error is logged and the execution carries on.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
from typing import Any

from anthropic import AsyncAnthropic, transform_schema

from app.agents import llm_cache
from app.agents.base_constitution import build_system_prompt
from app.agents.cto_schemas import CTOProposalSchema
from app.agents.model_tiers import tier_model
from app.agents.registry import AGENTS, is_known, spec
from app.governance import audit, kill_switch

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = 2
MAX_RETRIES_CEILING = 5  # a plan can ask for fewer retries, never for an open-ended spend
MIN_OUTPUT_TOKENS = 64  # the floor the 20% reductions stop at
HAIKU_QUERY_TYPES = frozenset({"factual", "chitchat", "routing"})
FAILED_RESPONSE = "Agent failed after retries"

# Appended to the prompt on every retry when JSON is required (the wording is fixed by the spec) ...
RETRY_NOTE = (
    "ERROR: Previous output was truncated or invalid JSON. Output ONLY valid JSON matching the schema. "
    "No markdown, no explanations. Reduce length."
)
# ... and this one when it is not: telling a prose answer to "output ONLY valid JSON" would change its format, and it is never parsed.
RETRY_NOTE_PROSE = "ERROR: Previous output was truncated. Finish the answer within the length limit. Reduce length."

JSON_INSTRUCTION = (
    "OUTPUT FORMAT (this overrides any instruction above about how to lay out the answer): reply with ONE JSON object and nothing "
    "else. No markdown code fence, no text before or after it. Write valid JSON: escape double quotes and use \\n inside strings."
)

# Agents with a real JSON schema the API can enforce. Everyone else is instructed, then checked by parsing.
_API_SCHEMAS = {"cto": CTOProposalSchema}
# Prompts live at app/prompts/{agent}_prompt.py as {AGENT}_SYSTEM_PROMPT. The public agent has none: its prompt is in its agent module.
_PROMPT_FALLBACKS = {"dr_aqua": ("app.agents.dr_aqua", "SYSTEM_PROMPT")}

# THINKING. Hidden thinking counts AGAINST max_tokens. On the first real smoke run Haiku spent 676 of its 1000 output tokens thinking and was cut
# off in the middle of a correct answer, three times in a row (each retry LOWERS the cap, which leaves even less room after thinking). The agents'
# own endpoints avoid this with big caps (CAO 8192, COO 16384); the executor's registry caps are small on purpose, so it turns thinking OFF instead.
# What each model ACCEPTS differs, and was measured with real calls, not assumed:
#   claude-haiku-5-5   {"type": "disabled"}      accepted: 0 thinking tokens, the answer completed (459 of 1000 tokens).
#                      {"type": "between_tools"} REJECTED (HTTP 400: not supported for this model).
#                      "adaptive" and effort "low" were accepted but did NOT stop it thinking (758 and 550 thinking tokens; both cut off).
#   claude-sonnet-5-5  {"type": "between_tools"} is the council's value (app/agents/council.py: this model rejects "disabled"). NOT re-probed here.
# A tier whose model is not listed gets NO thinking parameter at all, never a guess: a wrong value is a 400 on every call.
THINKING_BY_TIER: dict[str, dict[str, str]] = {
    "haiku": {"type": "disabled"},
    "sonnet": {"type": os.getenv("COUNCIL_THINKING", "between_tools").strip() or "between_tools"},
}


def thinking_for(model_tier: str) -> dict[str, str] | None:
    """The ``thinking`` parameter for this model tier, or None to send none (unknown tier, or Sonnet with COUNCIL_THINKING=omit)."""
    setting = THINKING_BY_TIER.get(model_tier)
    if setting is None or setting.get("type") == "omit":
        return None
    return dict(setting)


# THE SPECIALISTS (CAO, COO, CMO, CSO). Their own endpoints and the parallel executor called the model with NO ``thinking`` parameter, and claude-sonnet-5-5 thinks by default, so hidden thinking
# was spending the answer's token cap. Measured on 2026-12-12 with the decomposer's real sub-tasks through the real executor: the CSO (cap 4000) spent 100% of it thinking in 2 of 2 runs and wrote
# ZERO visible characters; the CAO (cap 8192) spent 85% and 100% and was cut off or empty; the COO and CMO (cap 16384) usually finished. A probe of one CSO prompt at cap 4000: no parameter ->
# 4000/4000 thinking, 0 visible; "between_tools" -> 0 thinking, 10112 visible; "adaptive" -> still 4000/4000 thinking; "enabled" -> HTTP 400; "disabled" -> HTTP 400 (the API says to send
# between_tools instead). The council, the Chief of Staff and this executor already send between_tools for Sonnet; the specialists now do the same, from the same table.
# SPECIALIST_THINKING=default (or omit) puts the old behaviour back (no parameter) without a redeploy of code; anything else, or unset, applies THINKING_BY_TIER.
SPECIALIST_THINKING_ENV = "SPECIALIST_THINKING"
_SPECIALIST_THINKING_OFF_VALUES = frozenset({"default", "omit"})


def thinking_for_model(model_id: str | None) -> dict[str, str] | None:
    """The ``thinking`` parameter for a model ID: the setting of the tier whose model it is (HAIKU_MODEL / SONNET_MODEL included). An ID that is not one of those tiers' models gets None, never
    a guess: a wrong value is an HTTP 400 on every call (this is how a CAO_MODEL pointed at some other model keeps working)."""
    for tier in THINKING_BY_TIER:
        if model_id and model_id == tier_model(tier):
            return thinking_for(tier)
    return None


def specialist_thinking_kwargs(model_id: str | None) -> dict[str, dict[str, str]]:
    """``{"thinking": {...}}`` to splat into a specialist's ``messages.create`` call, or ``{}`` (send nothing) when the switch says default or the model has no measured setting."""
    if os.getenv(SPECIALIST_THINKING_ENV, "").strip().lower() in _SPECIALIST_THINKING_OFF_VALUES:
        return {}
    setting = thinking_for_model(model_id)
    return {"thinking": setting} if setting else {}


_client: AsyncAnthropic | None = None


def _get_client() -> AsyncAnthropic:
    global _client
    if _client is None:
        _client = AsyncAnthropic()  # reads ANTHROPIC_API_KEY
    return _client


def select_model_tier(query_type: str) -> str:
    """Haiku for factual / routing, Sonnet for analytical / strategic / code_edit (and for anything unrecognised: never the cheap model by accident)."""
    return "haiku" if query_type in HAIKU_QUERY_TYPES else "sonnet"


def reduce_tokens(max_output_tokens: int) -> int:
    """20% fewer output tokens, in integer arithmetic (4000 -> 3200, 800 -> 640 -> 512), never below MIN_OUTPUT_TOKENS."""
    return max(MIN_OUTPUT_TOKENS, max_output_tokens * 4 // 5)


def agent_label(agent_id: str) -> str:
    return "Dr. Aqua" if agent_id == "dr_aqua" else agent_id.upper()


def system_prompt_for(agent_id: str, enforce_json: bool = False) -> str:
    """The agent's own system prompt. Executives get the Executive Constitution first (Clause 0 binds them); the public agent does not."""
    module_name = f"app.prompts.{agent_id}_prompt"
    try:
        text = getattr(importlib.import_module(module_name), f"{agent_id.upper()}_SYSTEM_PROMPT")
    except ModuleNotFoundError as exc:
        if exc.name != module_name or agent_id not in _PROMPT_FALLBACKS:
            raise
        fallback_module, attribute = _PROMPT_FALLBACKS[agent_id]
        text = getattr(importlib.import_module(fallback_module), attribute)
    if agent_id in AGENTS:
        text = build_system_prompt(text)
    if enforce_json:
        text += "\n\n" + JSON_INSTRUCTION
        schema_model = _API_SCHEMAS.get(agent_id)
        if schema_model is not None:
            text += "\nThe object must match this JSON schema exactly:\n" + json.dumps(schema_model.model_json_schema())
    return text


def _text_of(response: Any) -> str:
    return "".join(getattr(block, "text", "") or "" for block in getattr(response, "content", []) or [] if getattr(block, "type", None) == "text")


def _usage_of(response: Any) -> tuple[int, int]:
    """(input, output) tokens. ``input`` is the TOTAL input (uncached + cache writes + cache reads, see llm_cache): with no caching it is exactly the
    API's input_tokens, as before. The cache breakdown is ``llm_cache.cache_usage_of``."""
    usage = getattr(response, "usage", None)
    write, read = llm_cache.cache_usage_of(response)
    return llm_cache.total_input(int(getattr(usage, "input_tokens", 0) or 0), write, read), int(getattr(usage, "output_tokens", 0) or 0)


def _thinking_tokens_of(response: Any) -> int:
    """
    The hidden thinking tokens in this response (usage.output_tokens_details.thinking_tokens), 0 when the model reports none. Thinking counts
    AGAINST max_tokens, so this is the number that explains an answer cut off by a cap it never reached in visible text. Never raises: a
    response without the field (an older model, a test double) counts as no thinking.
    """
    details = getattr(getattr(response, "usage", None), "output_tokens_details", None)
    value = getattr(details, "thinking_tokens", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _json_problem(agent_id: str, text: str) -> str | None:
    """None when ``text`` is exactly one JSON object (valid against the agent's schema, if it has one); otherwise why not."""
    try:
        data = json.loads(text.strip())
    except (ValueError, TypeError):
        return "invalid_json"
    if not isinstance(data, dict):
        return "invalid_json"
    schema_model = _API_SCHEMAS.get(agent_id)
    if schema_model is not None:
        try:
            schema_model.model_validate(data)
        except Exception:
            return "schema_mismatch"
    return None


def _constraints(plan: dict) -> dict:
    execution = plan.get("execution_plan") if isinstance(plan.get("execution_plan"), dict) else {}
    found = execution.get("constraints") or plan.get("execution_constraints")
    return found if isinstance(found, dict) else {}


def _max_retries(constraints: dict) -> int:
    value = constraints.get("max_retries", DEFAULT_MAX_RETRIES)
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_MAX_RETRIES
    return max(0, min(value, MAX_RETRIES_CEILING))


async def run_agent(agent_id: str, query: str, *, model: str, enforce_json: bool, max_retries: int, client: Any = None,
                    model_tier: str | None = None) -> dict:
    """
    One agent, one independent conversation, with its own retries. NEVER raises (except cancellation): any failure is a
    ``status="failed"`` entry, so the other agents are unaffected. See the module docstring for the retry and cost rules.
    ``model_tier`` ("haiku" or "sonnet") picks the ``thinking`` setting (see THINKING_BY_TIER); without it no thinking parameter is sent.
    """
    agent_spec = spec(agent_id)
    max_tokens = agent_spec.max_output_tokens  # the AGENT's registry cap, never the plan's global cap
    entry: dict[str, Any] = {
        "name": agent_id, "status": "failed", "response": FAILED_RESPONSE, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
        "model": model, "attempts": [], "error": None, "max_output_tokens": max_tokens, "thinking_tokens": 0,
        "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,  # the breakdown of input_tokens (written to / read from Anthropic's prompt cache)
    }
    try:
        system = system_prompt_for(agent_id, enforce_json)
    except Exception as exc:
        logger.error("llm_executor: no system prompt for %s (%s)", agent_id, type(exc).__name__)
        entry["error"] = "no_system_prompt"
        return entry

    api_calls = 0
    for attempt in range(max_retries + 1):
        prompt = query
        if attempt:  # a retry: say what went wrong, and ask for less
            prompt = f"{query}\n\n{RETRY_NOTE if enforce_json else RETRY_NOTE_PROSE}"
            max_tokens = reduce_tokens(max_tokens)
        # The whole executor prompt (constitution + role prompt [+ JSON note]) is the same on every call and every retry, so it is all one cached block.
        params: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "system": llm_cache.cacheable(system), "messages": [{"role": "user", "content": prompt}]}
        schema_model = _API_SCHEMAS.get(agent_id) if enforce_json else None
        if schema_model is not None:
            params["output_config"] = {"format": {"type": "json_schema", "schema": transform_schema(schema_model.model_json_schema())}}
        thinking_setting = thinking_for(model_tier) if model_tier else None
        if thinking_setting is not None:
            params["thinking"] = thinking_setting  # keeps hidden thinking from eating the cap; see THINKING_BY_TIER
        try:
            response = await llm_cache.create(client or _get_client(), **params)
        except Exception as exc:  # an API error is not a truncation: no retry, and nothing was billed
            logger.error("llm_executor: %s call failed (%s)", agent_id, type(exc).__name__)
            entry["error"] = f"api_error:{type(exc).__name__}"
            break
        api_calls += 1
        tokens_in, tokens_out = _usage_of(response)
        cache_write, cache_read = llm_cache.cache_usage_of(response)
        thinking = _thinking_tokens_of(response)
        entry["input_tokens"] += tokens_in
        entry["cache_creation_input_tokens"] += cache_write
        entry["cache_read_input_tokens"] += cache_read
        entry["output_tokens"] += tokens_out
        entry["thinking_tokens"] += thinking
        stop = getattr(response, "stop_reason", None)
        text = _text_of(response)
        problem = "max_tokens" if stop == "max_tokens" else None
        if problem is None and not text.strip():
            problem = "empty_response"
        if problem is None and enforce_json:
            problem = _json_problem(agent_id, text)
        entry["attempts"].append({"attempt": attempt + 1, "max_tokens": max_tokens, "stop_reason": stop, "input_tokens": tokens_in,
                                  "output_tokens": tokens_out, "thinking_tokens": thinking, "problem": problem,
                                  "cache_creation_input_tokens": cache_write, "cache_read_input_tokens": cache_read})
        if problem == "max_tokens" and thinking:
            # The cause that used to hide: the cap was spent on thinking the reader never sees. Say so in the log.
            logger.warning("llm_executor: %s hit max_tokens=%s with %s of its %s output tokens spent on hidden thinking",
                           agent_id, max_tokens, thinking, tokens_out)
        entry["max_output_tokens"] = max_tokens
        if problem is None:
            entry.update(status="completed", response=text, error=None)
            break
        entry["error"] = problem
        logger.warning("llm_executor: %s attempt %s/%s unusable (%s)", agent_id, attempt + 1, max_retries + 1, problem)
    entry["cost_usd"] = round(api_calls * agent_spec.cost_per_query_usd, 6)  # the registry's flat price, per billable call
    return entry


AUDIT_TIMEOUT_SECONDS = 5.0  # auditing is non-blocking: a slow database must not hold an answer back (db.py's own connect timeout is 10s)
KILL_SWITCH_TIMEOUT_SECONDS = 8.0  # the kill check runs before every execution; past this it fails CLOSED (every agent blocked)
BLOCKED_STATUS = "blocked_by_kill_switch"
BLOCKED_RESPONSE = "Agent blocked by the kill switch"
# An agent's status in the result -> its status in the audit row's executionMeta.
_AUDIT_STATUS = {"completed": "success", "failed": "failed", BLOCKED_STATUS: BLOCKED_STATUS}


def _blocked_entry(agent_id: str, model: str, reason: str, killed_at: str | None) -> dict:
    """An agent that was NOT run: no API call, no tokens, no cost."""
    return {
        "name": agent_id, "status": BLOCKED_STATUS, "response": BLOCKED_RESPONSE, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
        "model": model, "attempts": [], "error": reason, "max_output_tokens": spec(agent_id).max_output_tokens, "killed_at": killed_at,
    }


async def _killed_among(agents: list[str]) -> dict[str, dict]:
    """
    {agent: {killed_at, reason}} for every agent that must NOT run. Asked ONCE, before any API call. FAIL CLOSED: if the kill state cannot be
    read, every agent is treated as killed.
    """
    try:
        found = await asyncio.wait_for(kill_switch.killed_agents(agents), timeout=KILL_SWITCH_TIMEOUT_SECONDS)
    except Exception as exc:  # includes a timeout: a kill switch that cannot be read in time is treated as ON
        logger.error("llm_executor: the kill switch could not be read (%s); blocking every agent", type(exc).__name__)
        return {a: {"killed_at": None, "reason": "kill_switch_unreadable"} for a in agents}
    return {a: {"killed_at": v.get("killed_at"), "reason": BLOCKED_STATUS} for a, v in found.items() if a in agents}


# The same function under a public name, so another governed pipeline (the Council) reads the kill state with the SAME fail-closed rule instead of a copy.
killed_among = _killed_among


async def _audit(entry: dict, *, plan: dict, query: str, user_tier: str, user_id: str | None) -> None:
    """One AgentAuditLog row for this agent's run. NON-BLOCKING: anything that goes wrong is logged and the execution carries on."""
    try:
        meta = audit.execution_meta(
            orchestration_id=plan.get("orchestration_id"),
            status=_AUDIT_STATUS[entry["status"]],
            input_tokens=entry["input_tokens"],
            output_tokens=entry["output_tokens"],
            thinking_tokens=entry.get("thinking_tokens", 0),  # the share of output_tokens spent on hidden thinking
            cache_creation_input_tokens=entry.get("cache_creation_input_tokens", 0),  # the share of input_tokens written to the prompt cache
            cache_read_input_tokens=entry.get("cache_read_input_tokens", 0),  # the share of input_tokens read from it (the hits)
            cost_usd=entry["cost_usd"],
            attempts=len(entry["attempts"]),  # API calls actually made
            error=None if entry["status"] == "completed" else entry["error"],
            user_tier=user_tier,
            query_preview=query[: audit.PREVIEW_CHARS],
            model=entry["model"],
            attempt_log=entry["attempts"],  # every attempt, so a retry is visible even when the agent finally succeeded
        )
        entry["audit_id"] = await asyncio.wait_for(
            audit.record_execution(entry["name"], user_id or "unknown", query, entry["response"], meta), timeout=AUDIT_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        logger.error("llm_executor: the audit of %s timed out after %ss; the execution continues", entry.get("name"), AUDIT_TIMEOUT_SECONDS)
        entry["audit_id"] = None
    except Exception as exc:
        logger.error("llm_executor: the audit of %s failed (%s); the execution continues", entry.get("name"), type(exc).__name__)
        entry["audit_id"] = None


async def _run_governed(agent_id: str, query: str, *, killed: dict, plan: dict, user_tier: str, user_id: str | None, model: str,
                        enforce_json: bool, max_retries: int, client: Any, model_tier: str | None = None) -> dict:
    """One agent, start to finish: skipped if its kill switch is on, otherwise run with retries; then audited either way."""
    if agent_id in killed:
        entry = _blocked_entry(agent_id, model, killed[agent_id]["reason"], killed[agent_id]["killed_at"])
    else:
        entry = await run_agent(agent_id, query, model=model, enforce_json=enforce_json, max_retries=max_retries, client=client,
                                model_tier=model_tier)
    await _audit(entry, plan=plan, query=query, user_tier=user_tier, user_id=user_id)
    return entry


def _empty_result(plan: dict, status: str, reason: str) -> dict:
    return {"orchestration_id": plan.get("orchestration_id"), "status": status, "reason": reason, "response": "", "agents": [],
            "total_input_tokens": 0, "total_output_tokens": 0, "total_cost_usd": 0.0, "api_calls": 0, "cost_tracked": False}


async def execute_plan(plan: dict, query: str, *, client: Any = None, cost_tracker: Any = None, user_id: str | None = None) -> dict:
    """
    Run a plan. Returns {response, agents: [{name, status, response, input_tokens, output_tokens, cost_usd, ...}], total_input_tokens,
    total_output_tokens, total_cost_usd, status, api_calls, ...}. An agent's status is "completed", "failed" or "blocked_by_kill_switch".
    ``client`` and ``cost_tracker`` exist for tests; by default the real Anthropic client and the orchestrator's own CostTracker are used.
    ``user_id`` is who asked (recorded in the audit row; "unknown" when not given).
    """
    plan_status = plan.get("status")
    if plan_status in ("refused", "blocked") or plan.get("refused"):
        status = plan_status if plan_status in ("refused", "blocked") else "refused"
        return _empty_result(plan, status, plan.get("reason") or "The plan was not approved to run.")
    execution = plan.get("execution_plan") if isinstance(plan.get("execution_plan"), dict) else {}
    agents = [a for a in (execution.get("agents_in_order") or []) if is_known(a)]
    if not agents:
        return _empty_result(plan, "skipped", "The plan has no agent to run (no LLM inference is planned).")

    constraints = _constraints(plan)
    enforce_json = bool(constraints.get("enforce_json_schema"))
    max_retries = _max_retries(constraints)
    query_type = (plan.get("classification") or {}).get("query_type", "")
    model_tier = select_model_tier(query_type)
    model = tier_model(model_tier)

    user_tier = (plan.get("classification") or {}).get("user_tier") or "unknown"

    # THE KILL SWITCH, once, BEFORE any API call. Killed agents are skipped below; the rest still run.
    killed = await _killed_among(agents)

    # Independent calls, run together: none sees another's answer, and one failing cannot stop the rest. Each agent is audited as it finishes.
    entries = await asyncio.gather(
        *(
            _run_governed(a, query, killed=killed, plan=plan, user_tier=user_tier, user_id=user_id, model=model,
                          enforce_json=enforce_json, max_retries=max_retries, client=client, model_tier=model_tier)
            for a in agents
        )
    )

    total_in = sum(e["input_tokens"] for e in entries)
    total_out = sum(e["output_tokens"] for e in entries)
    total_cost = round(sum(e["cost_usd"] for e in entries), 4)
    ok = [e for e in entries if e["status"] == "completed"]
    # Every agent blocked (or failed) is "failed"; some of each is "partial". Blocked agents never ran, so they cost nothing.
    status = "completed" if len(ok) == len(entries) else "partial" if ok else "failed"
    response = "\n\n".join(f"## {agent_label(e['name'])} Analysis\n{e['response']}" for e in entries)  # labelled, NOT synthesised

    from app.orchestration import orchestrator_agent as oa  # here, not at import time: keeps this module importable on its own

    tracker = cost_tracker if cost_tracker is not None else oa.orchestrator.cost_tracker
    recorded = tracker.record_actual(
        plan.get("orchestration_id") or "",
        input_tokens=total_in,
        output_tokens=total_out,
        cost_usd=total_cost,
        status=status,
        by_agent={e["name"]: {"status": e["status"], "input_tokens": e["input_tokens"], "output_tokens": e["output_tokens"],
                              "cost_usd": e["cost_usd"]} for e in entries},
    )
    logger.info("llm_executor: %s, %s agent(s): %s in / %s out tokens, $%s", status, len(entries), total_in, total_out, total_cost)
    return {
        "orchestration_id": plan.get("orchestration_id"), "status": status, "response": response, "agents": list(entries),
        "total_input_tokens": total_in, "total_output_tokens": total_out, "total_cost_usd": total_cost,
        "api_calls": sum(len(e["attempts"]) for e in entries), "cost_tracked": recorded is not None,
        "blocked_by_kill_switch": [e["name"] for e in entries if e["status"] == BLOCKED_STATUS],
    }
