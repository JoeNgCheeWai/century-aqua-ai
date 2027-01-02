"""
TRAJECTORY CAPTURE: the host side of the engine's Trajectory Exporter (engine/governance/trajectory_exporter.py). It turns a FINISHED multi-agent run of the Chief of Staff into one training example, or into nothing.

    capture_synthesis(query=, tier=, user_id=, high_risk=, refused=, parallel=, synthesis=, run=) -> str   a finished MULTI-agent run (run_type "multi-agent"). NEVER RAISES.
    capture_single(agent_id=, query=, history=, tier=, user_id=, result=, run=) -> str                    a finished SINGLE-agent endpoint answer (CAO, COO, CMO, CSO; run_type "single-agent"). NEVER RAISES.
    usage_and_cost(run, system=, user=, answer=, reasoning=) -> (tokens, dollars, basis)                  never None: the ledger, else the measured usage, else a chars/4 estimate
    (both capture functions return the exporter's answer: "disabled", "queued", "rejected:<why>", "skipped:<why>" ...)
    status() -> dict                                                                                      the LIVE state: switch, sink, threshold, thinking effort, readiness, counters. No secret, no text. NEVER RAISES.
    startup_line() -> str                                                                                 the one line printed at boot ("Trajectory Exporter: ENABLED (...)" or "DISABLED"); app/main.py prints it
    peek_exporter() -> exporter | None                                                                    the process-wide exporter if one was built; never builds one (get_exporter() does)
    GET /api/internal/exporter_status (app/api/exporter_status.py, INTERNAL_ADMIN_KEY) returns status().
    redact_with_audit_secrets(text) -> str                                                              scripts/audit_secrets.py's patterns, applied as a redactor
    get_exporter() / set_exporter(x)                                                                    the process-wide exporter (set_exporter is for tests)

OFF by default: ENABLE_TRAJECTORY_EXPORT (see the engine module). With it off the only cost is one environment read. Called from chief_of_staff.orchestrate_request, after the synthesis is final.

WHAT A RECORD HOLDS, and what it does NOT (read this before training on it):
  * system     the synthesizer's system prompt (synthesizer.system_prompt()): the model that wrote the final text. NOT the specialists' prompts.
  * user       the question and the specialists' findings, laid out by THIS module (metadata ``input_kind``). It is not byte-for-byte the prompt the synthesizer saw (that one is clipped and tagged), and it holds no
               retrieved-library or JIT context of its own: those reached the specialists, not this layer.
  * assistant  the final answer as delivered, including the sections code appends. With reasoning it reads ``<thinking>...</thinking>`` + a blank line + ``Final answer: ...`` (engine compose_assistant).
               The reasoning is, in this order: the model's own thinking blocks, copied by trajectory_run while the answer was made (metadata ``reasoning_source`` "model_thinking"); for a single-agent answer,
               else the reasoning_chain steps the answer stated ("stated_reasoning_chain"); else none ("none", and the turn is the answer alone). For a multi-agent run only the SYNTHESIZER's own thinking is used:
               the specialists' thinking belongs to them, and their findings are already in the user turn. Sonnet is sent thinking "between_tools" (llm_executor.THINKING_BY_TIER), which measured 0 thinking tokens,
               so WITHOUT the capture setting expect "stated_reasoning_chain" or "none". While a collector is bound (the exporter is on) trajectory_run.for_capture swaps that setting for adaptive thinking with
               display "summarized", so ``model_thinking`` is the normal case there; it is a SUMMARY of the model's reasoning (the API does not return the raw chain), and a turn the model answers without
               thinking (or that goes straight to a tool) still has none. ``metadata.thinking_tokens`` is what the API billed for hidden thinking (already inside ``token_count``).
  * tokens/cost  token_count and cost_usd are never null: the run's cost ledger when ENABLE_ORCHESTRATION_COST_TRACKING bound one (``cost_basis`` "ledger"), else the usage measured from the responses
               (trajectory_run; "measured_usage": the router, decomposer, specialist and synthesizer calls, priced with the ledger's PRICING table), else chars/4 priced as Sonnet ("estimated_chars_div_4").
               All three are estimates of the CORE calls, not an invoice: the immune, tone, conflict and scenario model calls are not counted.
ONLY a complete run qualifies: every sub-task completed, no gap, a model synthesis (not the labelled-join fallback), a stated confidence from EVERY contributor (the record's confidence is the WEAKEST of them), the immune
review ran and raised nothing, not high-risk, and a constitutional surface score of at least the review threshold. ``approved_by_coo`` is left None: the COO's quality gate is in the boardroom, after this point, so no
approval is known here, and a high-risk request is therefore never exported from this hook.
SINGLE-AGENT answers (capture_single, called by the CAO, COO, CMO and CSO endpoints) must also have: a model call (a CSO redirect has none), no format findings, a constitutional score of at least the review
threshold, a stated confidence in the answer text, the immune screen switched on (the endpoint's prompt-injection screen passed: that is the only screen a single answer gets) and no authorization request (a recommendation
awaiting approval is high-stakes and nobody has approved it here, so it is never exported). ``system`` is the agent's STATIC prompt (BASE_SYSTEM_PROMPT); the retrieved library text, memory notes and JIT papers of that answer are
NOT exported (privacy: memory holds other people's notes; and size). ``user`` is the question, with up to HISTORY_TURNS earlier turns before it. The CTO, Dr. Aqua and the Chief of Staff's own endpoint are not captured.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

from app.agents import execution_plan as plan_rules
from app.governance import db
from app.governance.scoring import REVIEW_THRESHOLD, extract_confidence, score_response
from app.orchestration import orchestration_ledger as cost_ledger
from app.orchestration import synthesizer, trajectory_run
from engine.governance.trajectory_exporter import ENABLE_ENV, S3_BUCKET_ENV, SINK_ENV, SINKS, Trajectory, TrajectoryExporter, enabled, make_sink, min_confidence
from engine.plugin import DEFAULT_DOMAIN

logger = logging.getLogger(__name__)

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
AGENT_ID = "cos"  # the Chief of Staff wrote the final text
MIN_FINDINGS = 2
SINGLE_AGENTS = ("cao", "coo", "cmo", "cso")
HISTORY_TURNS = 6  # earlier turns kept in a single-agent user message, newest last
HISTORY_CHARS = 1500  # per earlier turn
PIECE_CHARS = 1000  # audit_secrets reads only the first 5000 characters of a line AND its patterns are quadratic on long unbroken text (4.6 s for 50k characters of "4-4-4-" at 4000; 1.3 s at 1000), so a long line is cut into
# pieces at a space. LIMIT: in text with NO space for 1000 characters a secret could straddle a cut and be missed by THIS redactor; the engine's own patterns (which run first, over the whole text) still catch every prefixed key.
_exporter: TrajectoryExporter | None = None
_lock = threading.Lock()


def _audit_secrets() -> Any:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    import audit_secrets

    return audit_secrets


def _pieces(line: str) -> list[str]:
    out = []
    while len(line) > PIECE_CHARS:
        cut = line.rfind(" ", 0, PIECE_CHARS)
        cut = PIECE_CHARS if cut <= 0 else cut + 1
        out.append(line[:cut])
        line = line[cut:]
    return [*out, line]


def _redact_piece(module: Any, piece: str) -> str:
    spans, last = [], -1
    for kind, _value, start, end in sorted(module._matches(piece), key=lambda m: (m[2], -m[3])):  # the auditor's own matcher (private by name, same repository)
        if start >= last:
            spans.append((kind, start, end))
            last = end
    for kind, start, end in reversed(spans):
        piece = piece[:start] + f"[REDACTED:{kind}]" + piece[end:]  # the WHOLE value goes: the auditor's mask() would leave its first and last four characters
    return piece


def redact_with_audit_secrets(text: Any) -> str:
    """``text`` with every secret scripts/audit_secrets.py recognises replaced by ``[REDACTED:<kind>]``. An allow-marker in the text does NOT exempt a line here."""
    if not isinstance(text, str):
        return ""
    module = _audit_secrets()
    return "\n".join("".join(_redact_piece(module, p) for p in _pieces(line)) for line in text.split("\n"))


def get_exporter() -> TrajectoryExporter:
    global _exporter
    with _lock:
        if _exporter is None:
            _exporter = TrajectoryExporter(sink=make_sink(transaction=db.transaction), redactors=(plan_rules.redact_secrets, redact_with_audit_secrets), min_quality=REVIEW_THRESHOLD / 100.0)  # TRAJECTORY_SINK picks file, s3 or postgres
        return _exporter


def set_exporter(exporter: TrajectoryExporter | None) -> None:
    """Replace the process-wide exporter (tests). The previous one is closed."""
    global _exporter
    with _lock:
        previous, _exporter = _exporter, exporter
    if previous is not None and previous is not exporter:
        previous.close()


# ------------------------------------------------------------------------------------------------------------------------------ assembling one example
def _eligible(parallel: Any, synthesis: Any, high_risk: bool, refused: bool) -> str | None:
    """None when the run is complete and clean enough to consider, else why not (a short code, counted by nobody: this is the cheap pre-check)."""
    if refused or high_risk:
        return "not_eligible"
    if not isinstance(parallel, dict) or not isinstance(synthesis, dict):
        return "no_synthesis"
    if parallel.get("status") != "completed" or (parallel.get("synthesis_payload") or {}).get("gaps"):
        return "incomplete_run"
    if synthesis.get("status") != "synthesized" or synthesis.get("gaps") or not isinstance(synthesis.get("text"), str):
        return "no_model_synthesis"
    return None


def _confidence(synthesis: dict[str, Any]) -> float | None:
    """The WEAKEST stated confidence among the contributors, as a fraction; None when anyone stated none (an unrated part is not a high-confidence part)."""
    found = [c.get("confidence_pct") for c in synthesis.get("contributions") or []]
    if len(found) < MIN_FINDINGS or any(isinstance(p, bool) or not isinstance(p, int) or not 0 <= p <= 100 for p in found):
        return None
    return min(found) / 100.0


def _user_message(query: str, parallel: dict[str, Any]) -> str:
    parts = [f"QUESTION\n{query.strip()}", "SPECIALIST FINDINGS"]
    for record in parallel.get("results") or []:
        if isinstance(record, dict) and record.get("status") == "completed" and isinstance(record.get("output"), str):
            parts.append(f"[{str(record.get('assigned_agent') or 'agent').upper()}]\n{record['output'].strip()}")
    return "\n\n".join(parts)


def usage_and_cost(run: Any, *, system: str, user: str, answer: str, reasoning: str) -> tuple[int, float, str]:
    """(token_count, cost_usd, basis), never None. The run's ledger when one was bound (ENABLE_ORCHESTRATION_COST_TRACKING); else the usage measured from the responses by trajectory_run, each call priced with the
    ledger's PRICING table (a model it does not know is priced as Sonnet); else chars/4 of what was written, priced as Sonnet. Estimates of the core calls, not an invoice. NEVER RAISES."""
    try:
        tokens, cost = _cost()
        if tokens and cost is not None:
            return tokens, round(cost, 8), "ledger"
        calls = run.usage() if run is not None else []
        if calls and sum(a + b for _, a, b in calls) > 0:
            dollars = sum(cost_ledger.price_call(cost_ledger.model_name_of(model) or cost_ledger.SONNET, a, b)[0] for model, a, b in calls)
            return sum(a + b for _, a, b in calls), round(dollars, 8), "measured_usage"
    except Exception as exc:  # fall through to the estimate
        logger.warning("trajectory_capture: the cost could not be measured (%s); estimating", type(exc).__name__)
    tokens_in, tokens_out = -(-(len(system) + len(user)) // 4), -(-(len(reasoning) + len(answer)) // 4)
    return tokens_in + tokens_out, round(cost_ledger.price_call(cost_ledger.SONNET, tokens_in, tokens_out)[0], 8), "estimated_chars_div_4"


def _cost() -> tuple[int | None, float | None]:
    ledger = cost_ledger.current_ledger()  # bound only while ENABLE_ORCHESTRATION_COST_TRACKING is on; None otherwise: cost and tokens are then unknown, not zero
    if ledger is None:
        return None, None
    try:
        calls = ledger.get_breakdown()
        return sum(int(m.get("tokens_in", 0)) + int(m.get("tokens_out", 0)) for m in calls["by_model"].values()), float(calls["total_cost_usd"])
    except Exception:
        return None, None


def capture_synthesis(*, query: Any, tier: Any, user_id: Any, high_risk: bool, refused: bool, parallel: Any, synthesis: Any, run: Any = None, domain: str = DEFAULT_DOMAIN,
                      exporter: TrajectoryExporter | None = None) -> str:
    """Offer one finished run to the exporter. Returns at once: the exporter's own answer, or ``skipped:<why>``. NEVER RAISES, and is a single environment read while the switch is off."""
    try:
        if not enabled():
            return "disabled"
        why = _eligible(parallel, synthesis, bool(high_risk), bool(refused))
        if why is not None or not isinstance(query, str) or not query.strip():
            return "skipped:" + (why or "no_query")
        immune = parallel.get("immune")
        if not isinstance(immune, dict):  # the review did not run (ENABLE_IMMUNE_SYSTEM off, or it failed): a run nobody screened is not exported
            return "skipped:immune_not_checked"
        confidence = _confidence(synthesis)
        text = synthesis["text"]
        system, user = synthesizer.system_prompt(), _user_message(query, parallel)
        reasoning = run.thinking(("synthesizer",)) if run is not None else ""  # the synthesizer's OWN thinking only (the specialists' belongs to them)
        tokens, cost, basis = usage_and_cost(run, system=system, user=user, answer=text, reasoning=reasoning)
        trajectory = Trajectory(
            system=system, user=user, assistant=text, domain=domain, agent_id=AGENT_ID, user_tier=str(tier or ""), epistemic_confidence=confidence, reasoning=reasoning, run_type="multi-agent",
            quality_score=score_response(text).score / 100.0, approved_by_coo=None, immune_checked=True, immune_flags=len(immune.get("flags") or []) + (1 if immune.get("tripped") else 0),
            high_risk=False, token_count=tokens, cost_usd=cost, user_id=user_id if isinstance(user_id, str) else None,
            extra={"input_kind": "question_plus_specialist_findings", "contributing_agents": list(synthesis.get("contributing_agents") or [])[:8], "source": "orchestrate_request",
                   "reasoning_source": "model_thinking" if reasoning else "none", "cost_basis": basis,
                   "thinking_tokens": run.thinking_tokens(("synthesizer",)) if run is not None else 0},
        )
        return (exporter or get_exporter()).submit(trajectory)
    except Exception as exc:  # only the TYPE: the message could carry request text
        logger.warning("trajectory_capture: capture failed (%s)", type(exc).__name__)
        return "error"


# ------------------------------------------------------------------------------------------------------------------------------ one single-agent answer
def _static_prompt(agent_id: str) -> str:
    """The agent's STATIC system prompt (constitution + role): what every answer of this agent starts with. Imported on demand so this module stays light."""
    module = importlib.import_module(f"app.agents.{agent_id}_agent")
    return str(module.BASE_SYSTEM_PROMPT)


def _single_user_message(query: str, history: Any) -> str:
    """The question, with the last HISTORY_TURNS earlier turns (each clipped) before it. The context the endpoint retrieved (library, memory, JIT) is NOT included."""
    turns = []
    for turn in (history if isinstance(history, list) else [])[-HISTORY_TURNS:]:
        if isinstance(turn, dict) and isinstance(turn.get("content"), str) and turn.get("role") in ("user", "assistant"):
            turns.append(f"[{turn['role'].upper()}]\n{turn['content'].strip()[:HISTORY_CHARS]}")
    return "\n\n".join([*(["EARLIER CONVERSATION", *turns] if turns else []), f"QUESTION\n{query.strip()}"])


def _stated_chain(result: Any) -> str:
    steps = [s.strip() for s in (getattr(result, "reasoning_chain", None) or []) if isinstance(s, str) and s.strip()]
    return "\n".join(f"{n}. {s}" for n, s in enumerate(steps, 1))


def capture_single(*, agent_id: Any, query: Any, history: Any = None, tier: Any = None, user_id: Any = None, result: Any = None, run: Any = None, domain: str = DEFAULT_DOMAIN,
                   exporter: TrajectoryExporter | None = None) -> str:
    """Offer one finished SINGLE-agent endpoint answer (``result`` is the agent's CAOResult, COOResult, CMOResult or CSOResult) to the exporter. Returns at once: the exporter's answer or
    ``skipped:<why>``. NEVER RAISES, and is a single environment read while the switch is off."""
    try:
        if not enabled():
            return "disabled"
        agent = agent_id.strip().lower() if isinstance(agent_id, str) else ""
        text = getattr(result, "reply", None)
        if agent not in SINGLE_AGENTS or not isinstance(query, str) or not query.strip() or not isinstance(text, str) or not text.strip():
            return "skipped:not_eligible"
        if getattr(result, "model", None) is None:  # no model call (a CSO redirect was answered from code): nothing to learn from
            return "skipped:no_model_call"
        if getattr(result, "format_findings", None) or getattr(result, "needs_review", True) is not False or getattr(result, "authorization_request", None) is not None:
            return "skipped:not_clean"  # a format problem, a score under the review threshold, or a recommendation awaiting a human's approval
        from app.governance import immune_guardrails

        if not immune_guardrails.enabled():  # the endpoint's prompt-injection screen is a no-op while this is off: nobody screened the question
            return "skipped:immune_not_checked"
        stated = extract_confidence(text)
        confidence = None if stated is None else stated / 100.0
        system, user = _static_prompt(agent), _single_user_message(query, history)
        reasoning, source = (run.thinking(("specialist",)) if run is not None else ""), "model_thinking"
        if not reasoning:
            reasoning, source = _stated_chain(result), "stated_reasoning_chain"
        if not reasoning:
            source = "none"
        tokens, cost, basis = usage_and_cost(run, system=system, user=user, answer=text, reasoning=reasoning)
        trajectory = Trajectory(
            system=system, user=user, assistant=text, domain=domain, agent_id=agent, user_tier=str(tier or ""), epistemic_confidence=confidence, quality_score=getattr(result, "constitutional_score", 0) / 100.0,
            approved_by_coo=None, immune_checked=True, immune_flags=0, high_risk=False, token_count=tokens, cost_usd=cost, user_id=user_id if isinstance(user_id, str) else None,
            reasoning=reasoning, run_type="single-agent", extra={"input_kind": "question_with_recent_history", "source": f"{agent}_endpoint", "reasoning_source": source, "cost_basis": basis,
                   "thinking_tokens": run.thinking_tokens(("specialist",)) if run is not None else 0},
        )
        return (exporter or get_exporter()).submit(trajectory)
    except Exception as exc:  # only the TYPE: the message could carry request text
        logger.warning("trajectory_capture: single capture failed (%s)", type(exc).__name__)
        return "error"


# ------------------------------------------------------------------------------------------------------------------------------ is it on? (the status and the startup line)
_SINK_NAMES = {"LocalJsonlSink": "file", "S3Sink": "s3", "PostgresSink": "postgres"}


def peek_exporter() -> TrajectoryExporter | None:
    """The process-wide exporter if one has been built, else None. Unlike get_exporter() it never builds one, so asking about the state has no side effect."""
    with _lock:
        return _exporter


def status() -> dict[str, Any]:
    """
    The LIVE state of the exporter, read from the environment NOW (the switch, the threshold and the thinking effort are read on every call by the code that uses them, so this is what the next request will see).

      enabled           ENABLE_TRAJECTORY_EXPORT is on/true/1/yes. Anything else ("enabled", a typo, unset) is False.
      enabled_setting   the raw ENABLE_TRAJECTORY_EXPORT value (cut to 30 characters), so a typo such as "enabled" is visible next to the False it produced
      sink              the store TRAJECTORY_SINK resolves to: file, s3 or postgres. An unknown or unset value is "file" (make_sink's own fallback), so a typo shows here.
      sink_setting      the raw TRAJECTORY_SINK value (cut to 30 characters), so a typo is visible next to what it fell back to
      sink_configured   file: always True. s3: S3_TRAJECTORY_BUCKET is set. postgres: a database URL is set. It does NOT prove the table exists or the credentials work.
      sink_in_use       the store the running exporter was BUILT with (None until the first capture attempt builds it). TRAJECTORY_SINK is read once, when the exporter is built
      restart_needed    True when the built exporter's sink differs from what the environment now says: the setting was changed after boot
      min_confidence    the threshold in force (0 to 1; 0.8 when the setting is unset or unusable)
      thinking_effort   medium, high, or "off" (TRAJECTORY_THINKING_EFFORT=off keeps the cheap between_tools setting while exporting)
      immune_system_on  ENABLE_IMMUNE_SYSTEM: a single-agent answer is exported only when it is on
      stats             the running exporter's counters (queued, exported, rejected:<why>, sink_errors ...), or None before the exporter is built. Counts only.

    Holds no secret (no bucket name, path, URL or key) and no conversation text. NEVER RAISES: a failure is reported as {"error": <exception type>}.
    """
    try:
        raw = os.getenv(SINK_ENV, "").strip().lower()
        sink = raw if raw in SINKS else "file"
        if sink == "s3":
            configured = bool(os.getenv(S3_BUCKET_ENV, "").strip())
        elif sink == "postgres":
            configured = bool(db.is_configured())
        else:
            configured = True
        built = peek_exporter()
        in_use = None if built is None else _SINK_NAMES.get(type(built.sink).__name__, type(built.sink).__name__)
        from app.governance import immune_guardrails

        return {
            "enabled": enabled(), "enabled_setting": os.getenv(ENABLE_ENV, "").strip()[:30], "sink": sink, "sink_setting": raw[:30], "sink_configured": configured, "sink_in_use": in_use, "restart_needed": in_use is not None and in_use != sink,
            "min_confidence": min_confidence(), "thinking_effort": trajectory_run.capture_effort() or "off", "immune_system_on": bool(immune_guardrails.enabled()),
            "stats": None if built is None else dict(built.stats()),
        }
    except Exception as exc:  # only the TYPE: nothing here may carry request data
        logger.warning("trajectory_capture: the status could not be read (%s)", type(exc).__name__)
        return {"error": type(exc).__name__}


def startup_line() -> str:
    """The one line printed at boot. A SNAPSHOT of the boot: the switch is read on every call, so GET /api/internal/exporter_status is the live answer."""
    state = status()
    if "error" in state:
        return f"Trajectory Exporter: UNKNOWN (the state could not be read: {state['error']})"
    if not state["enabled"]:
        seen = f"ENABLE_TRAJECTORY_EXPORT={state['enabled_setting']!r} is not on/true/1/yes" if state["enabled_setting"] else "ENABLE_TRAJECTORY_EXPORT is not set"
        return f"Trajectory Exporter: DISABLED ({seen}; calls keep their normal thinking setting)"
    notes = ("" if state["sink_configured"] else "; WARNING: the sink is not configured, every write will fail") + ("" if state["immune_system_on"] else "; WARNING: ENABLE_IMMUNE_SYSTEM is off, single-agent answers will not be exported")
    return f"Trajectory Exporter: ENABLED (sink={state['sink']}, min_confidence={state['min_confidence']}, thinking_effort={state['thinking_effort']}){notes}"
