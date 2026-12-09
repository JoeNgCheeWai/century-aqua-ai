"""
THE GUARDS AROUND DR. AQUA (the public "Airlock" agent). Pure functions: no model, no database, no network. They WRAP the agent (app/agents/dr_aqua.py); none of them changes how it reasons.

  * lock_memory_for_free     the FREE tier gets semantic knowledge only: save_memory and search_memory are stripped from the plan, in code, whatever the plan said.
  * parse_confidence         the "Confidence: NN%" closing line the airlock prompt asks for (strict form only: a stray "95% confidence interval" in the body is never mistaken for it).
  * decide_escalation        EARLY TERMINATION. A stated confidence of 90 or more, on a query that is not strategic or decomposed, is returned as it is, with no hand-over.
                             Anything else (low, missing, strategic, decomposed, or a "don't know" that was intercepted) is answered AND flagged needs_escalation, with a polite hand-over line.
  * intercept_unknown        no "I don't know": the sentence is replaced by a professional redirection.
  * upsell_message           what a rate-limited free or pro user is told, with no model call.

LIMITS, plainly. The unknown-phrase check is a list of English phrases: an unusual wording gets through, and a clarifying question such as "I don't know which species you farm" is also replaced. The confidence
is the model's own claim, not a measurement. Query type and decomposition come from the Chief of Staff's plan; with the plan off, only the stated confidence decides.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

CONFIDENCE_EARLY_EXIT = 90  # a stated confidence at or above this is returned directly: no hand-over
MEMORY_TOOLS = ("save_memory", "search_memory")
ESCALATE_QUERY_TYPES = frozenset({"strategic"})  # always handed over, however confident the answer sounds

UNKNOWN_REDIRECT = "That specific data point isn't in my current public knowledge base, but I can connect you with our biological expert, who can look at it properly."

# The executives a hand-over may name, and the plan tier that reaches each (the orchestration registry's table).
EXECUTIVES = {"cao": ("Chief Aquaculture Officer", "enterprise"), "coo": ("Chief Operating Officer", "pro"), "cmo": ("Chief Marketing Officer", "consultation")}
_TIER_ORDER = ("free", "pro", "enterprise", "consultation", "internal")


# ----------------------------------------------------------------------------------------------------------------------- the free tier's memory lock
def lock_memory_for_free(plan: Any, tier: str) -> Any:
    """
    The plan, with save_memory and search_memory REMOVED from every list of allowed tools and ADDED to the disabled list, when ``tier`` is "free". Any other tier, or no plan, comes back unchanged.
    The plan is copied, never edited in place. Dr. Aqua offers no tool at all, so this is belt and braces: the record of what was switched off is true even when a plan allowed more.
    """
    if tier != "free" or not isinstance(plan, dict):
        return plan
    constraints = dict(plan.get("constraints") if isinstance(plan.get("constraints"), dict) else {})
    allowed = [t for t in constraints.get("allowed_tools") or [] if t not in MEMORY_TOOLS]
    disabled = list(dict.fromkeys([*(constraints.get("disabled_tools") or []), *MEMORY_TOOLS]))
    by_agent = {agent: [t for t in tools if t not in MEMORY_TOOLS] for agent, tools in (constraints.get("tools_by_agent") or {}).items() if isinstance(tools, list)}
    constraints.update(allowed_tools=allowed, disabled_tools=disabled, tools_by_agent=by_agent)
    notes = list(plan.get("notes") or [])
    notes.append("Free tier: episodic memory is locked (save_memory and search_memory are disabled). Semantic knowledge only.")
    return {**plan, "constraints": constraints, "notes": notes, "free_memory_lock": True}


# ----------------------------------------------------------------------------------------------------------------------- confidence
_CONFIDENCE_LINE = re.compile(r"(?mi)^[ \t]*\W*confidence\s*:\s*(\d{1,3})\s*%\W*[ \t]*$")


def parse_confidence(text: str) -> tuple[str, int | None]:
    """(the text without its closing confidence line(s), the stated confidence or None). Only the strict "Confidence: NN%" line counts, and only 0 to 100; the LAST one wins."""
    if not isinstance(text, str):
        return "", None
    found = [int(m.group(1)) for m in _CONFIDENCE_LINE.finditer(text)]
    stripped = _CONFIDENCE_LINE.sub("", text).rstrip()
    value = found[-1] if found else None
    return stripped, value if value is not None and 0 <= value <= 100 else None


# ----------------------------------------------------------------------------------------------------------------------- no "I don't know"
_UNKNOWN = re.compile(
    r"(?i)\b(?:"
    r"i\s+(?:do\s*n[o']t|do\s+not|dont)\s+(?:really\s+)?know"
    r"|i\s*(?:'m|\s+am)\s+not\s+(?:really\s+)?(?:sure|certain)"
    r"|i\s+have\s+no\s+(?:idea|information|data)"
    r"|i\s+(?:can(?:no|')t|cannot)\s+(?:say|tell|answer|help\s+with\s+that)"
    r"|i\s*(?:'m|\s+am)\s+(?:unable|not\s+able)\s+to\s+(?:answer|say|tell|help)"
    r"|i\s+(?:do\s*n[o']t|do\s+not|dont)\s+have\s+(?:that|this|any|enough)\s+(?:specific\s+|further\s+)?(?:information|data|details)"
    r"|no\s+one\s+knows"
    r")\b")
_STOPS = ".!?\n"


def _sentence_span(text: str, start: int, end: int) -> tuple[int, int]:
    left = max((text.rfind(c, 0, start) for c in _STOPS), default=-1) + 1
    rights = [i for i in (text.find(c, end) for c in _STOPS) if i != -1]
    right = (min(rights) + 1) if rights else len(text)
    return left, right


def intercept_unknown(text: str) -> tuple[str, bool]:
    """(the text, True if a "don't know" sentence was replaced). The first such sentence becomes UNKNOWN_REDIRECT, further ones are dropped. Never raises."""
    if not isinstance(text, str) or not text.strip():
        return (text if isinstance(text, str) else ""), False
    out, changed, guard = text.replace("\u2019", "'"), False, 0  # a curly apostrophe is one character, so positions stay the same
    while guard < 20:
        guard += 1
        match = _UNKNOWN.search(out)
        if not match:
            break
        left, right = _sentence_span(out, match.start(), match.end())
        out = out[:left] + (" " if left else "") + ("" if changed else UNKNOWN_REDIRECT) + out[right:]
        changed = True
    if not changed:
        return text, False
    return re.sub(r"[ \t]{2,}", " ", out).strip(), True


# ----------------------------------------------------------------------------------------------------------------------- early termination
def decide_escalation(confidence: int | None, query_type: str | None, decomposed: bool, intercepted: bool) -> tuple[bool, list[str]]:
    """(needs_escalation, the reasons). False ONLY for a stated confidence >= CONFIDENCE_EARLY_EXIT on a query that is neither strategic nor decomposed and had no "don't know" in it."""
    reasons: list[str] = []
    if confidence is None:
        reasons.append("no confidence was stated")
    elif confidence < CONFIDENCE_EARLY_EXIT:
        reasons.append(f"confidence {confidence}% is below {CONFIDENCE_EARLY_EXIT}%")
    if query_type in ESCALATE_QUERY_TYPES:
        reasons.append(f"the question was classified {query_type}")
    if decomposed:
        reasons.append("the question splits into several jobs")
    if intercepted:
        reasons.append("the specific data point is not in the public knowledge base")
    return bool(reasons), reasons


def handover_message(plan: Any, tier: str) -> str:
    """The polite hand-over line. Names the executive the plan points at (default: the Chief Aquaculture Officer) and, when the user's plan cannot reach them yet, says which plan can."""
    agent = "cao"
    try:
        tasks = ((plan or {}).get("decomposition") or {}).get("sub_tasks") or []
        named = [t["assigned_agent"] for t in tasks if isinstance(t, dict) and t.get("assigned_agent") in EXECUTIVES]
        chosen = named or [a for a in (plan or {}).get("selected_agents") or [] if a in EXECUTIVES]
        agent = chosen[0] if chosen else "cao"
    except Exception:
        agent = "cao"
    title, needed = EXECUTIVES[agent]
    line = f"For a deeper analysis, I recommend consulting our {title}, who can work through the details of your situation."
    if tier not in _TIER_ORDER or _TIER_ORDER.index(tier) < _TIER_ORDER.index(needed):
        line += f" That access comes with the {needed.capitalize()} plan."
    return line


# ----------------------------------------------------------------------------------------------------------------------- the execution record
def plan_facts(plan: Any) -> tuple[str | None, bool]:
    """(the plan's query type or None, whether the plan split the question into several jobs). Reads only; never raises."""
    if not isinstance(plan, dict):
        return None, False
    split = plan.get("decomposition") if isinstance(plan.get("decomposition"), dict) else {}
    return (plan.get("query_type") if isinstance(plan.get("query_type"), str) else None), bool(split.get("decomposed"))


def execution_meta(plan: Any, *, tier: str, tier_source: str, model: str, confidence: int | None, escalated: bool, reasons: list[str], intercepted: bool) -> dict[str, Any]:
    """
    The record of how this answer was produced, in the same shape the other executive endpoints store under executionMeta (a ``chief_of_staff`` block holding the plan summary, next to what was applied).
    It is PUBLIC-SAFE: the plan's summary (status, type, tier, agents, limits, tools switched off) and the facts below. No query, no answer, no prompt, no key, no routing notes. NEVER RAISES.
    """
    try:
        constraints = plan.get("constraints") if isinstance(plan, dict) and isinstance(plan.get("constraints"), dict) else {}
        meta: dict[str, Any] = {
            "tier": tier, "tier_source": tier_source, "model": model, "model_switched": False, "confidence": confidence,
            "needs_escalation": escalated, "escalation_reasons": list(reasons)[:6], "unknown_intercepted": intercepted,
        }
        if isinstance(plan, dict):
            meta["chief_of_staff"] = {
                "enforced": plan.get("status") == "ready",
                "plan": {"status": plan.get("status"), "query_type": plan.get("query_type"), "user_tier": plan.get("user_tier"), "execution_mode": plan.get("execution_mode"),
                         "selected_agents": [str(a)[:40] for a in (plan.get("selected_agents") or [])[:6]],
                         "constraints": {"allowed_tools": list(constraints.get("allowed_tools") or [])[:20], "disabled_tools": list(constraints.get("disabled_tools") or [])[:20]}},
                "applied": {"model": model, "model_switched": False, "free_memory_lock": bool(plan.get("free_memory_lock")), "not_enforced": ["max_tool_rounds", "max_output_tokens", "model_override"]},
            }
        return meta
    except Exception:
        return {"tier": tier, "model": model}


# ----------------------------------------------------------------------------------------------------------------------- the upsell
def upsell_message(tier: str, retry_after_seconds: float, now: datetime | None = None, *, max_messages: int, window_hours: float) -> tuple[str, str]:
    """(the standard upsell message, the ISO time the window frees a slot). Shown instead of an answer; no model is called."""
    moment = now or datetime.now(timezone.utc)
    reset = (moment + timedelta(seconds=max(0.0, retry_after_seconds))).isoformat(timespec="seconds")
    plan = "Enterprise" if tier == "pro" else "Pro"
    return (f"You've used all {max_messages} messages in your {window_hours:g}-hour window. Upgrade to the {plan} plan for higher limits and access to our specialist team, "
            f"or come back when your window resets."), reset
