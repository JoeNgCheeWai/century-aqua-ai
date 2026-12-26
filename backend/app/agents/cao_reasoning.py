"""
Structured output of the AI_CAO (Phase 1: Enhanced Reasoning & Prediction).

The CAO prompt (app/prompts/cao_prompt.py, CAO_REASONING_PROMPT) asks the model for ONE
JSON object:

    {"response": str,
     "reasoning_chain": [str, ...],
     "scenarios": {"optimistic": {...}, "baseline": {...}, "pessimistic": {...}} | null,
     "pre_consultation_requests": {"coo_query": str | null, "cto_query": str | null}}

``parse_cao_output`` turns the model's raw text into a validated ``ParsedAnswer``.

Design rules (all enforced here in code, not left to the model):
  * Never raise, never invent. If the text is not the structured format (for example a
    reviewer's JSON verdict during cross-validation, or a truncated reply), the whole
    text becomes ``response`` and everything else stays empty. The caller still gets an
    answer and a finding that says what went wrong.
  * Scenarios are all-or-nothing. A set is kept only if optimistic, baseline and
    pessimistic are ALL complete and well-formed; otherwise it is dropped (None) with a
    finding. A half-filled scenario set would look more certain than it is. NOTHING IS
    INVENTED: a missing field is never filled with a default. Two harmless variations of
    EXPRESSION are read, because the model is no longer shown this format (the output-format
    prompts were removed on 11 Dec 2026): the usual names for the three scenarios
    (SCENARIO_ALIASES: "best-case", "upside", "base case", "worst case", ...) and a
    confidence written as a fraction (0.7 is read as 70). The finding for a dropped set
    names WHICH scenario and WHICH fields failed (names only, never the model's text).
  * ``pre_consultation_requests`` is forced to nulls while PRE_CONSULTATION_ENABLED is
    False (Phase 1: no COO or CTO exists). The Council Protocol flips that one flag.

This module is agent-neutral on purpose, so a future COO or CTO can reuse it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

SCENARIO_NAMES = ("optimistic", "baseline", "pessimistic")
# The names a model may use for the three scenarios, mapped to the canonical ones. A name is compared in lower case with hyphens, underscores and runs of spaces read as one
# space, so "Best-Case", "best_case" and "best case" are the same name. Only these are read: an unknown name is NOT guessed at (the set is then incomplete and dropped).
SCENARIO_ALIASES = {
    "optimistic": "optimistic", "best case": "optimistic", "upside": "optimistic",
    "baseline": "baseline", "base case": "baseline", "expected": "baseline",
    "pessimistic": "pessimistic", "worst case": "pessimistic", "downside": "pessimistic",
}
SCENARIO_FIELDS = ("description", "timeline", "resource_requirements", "confidence_percentage", "key_assumptions", "risks")
MAX_PROBLEM_CHARS = 300  # the detail added to the "scenarios were dropped" finding

MAX_TEXT_CHARS = 2000  # one description / resources string
MAX_ITEM_CHARS = 500  # one reasoning step, timeline, assumption or risk
MAX_LIST_ITEMS = 10  # assumptions or risks per scenario
MAX_CHAIN_ENTRIES = 12  # reasoning_chain length (3-5 steps + data/assumptions/limitations)
MAX_QUERY_CHARS = 1000  # a future COO/CTO question
MAX_CHAT_REPLY_CHARS = 1200  # the 2-4 sentence conversational answer (Phase 6.5). The default, and the cap of any caller that passes none.
STRUCTURED_CHAT_REPLY_CHARS = 5000  # the structured reply (headings, numbered steps, bold) that all four executives now write (communication parity)


# Phase 1: no COO or CTO exists, so nothing may be requested from them. The Council Protocol
# phase sets this to True; until then both queries are forced to None whatever the model says.
PRE_CONSULTATION_ENABLED = False


def empty_pre_consultation() -> dict[str, str | None]:
    return {"coo_query": None, "cto_query": None}


@dataclass
class ParsedAnswer:
    response: str
    reasoning_chain: list[str] = field(default_factory=list)
    scenarios: dict[str, dict[str, Any]] | None = None
    pre_consultation_requests: dict[str, str | None] = field(default_factory=empty_pre_consultation)
    structured: bool = False  # True only when the model's JSON was understood
    findings: list[str] = field(default_factory=list)
    chat_reply: str | None = None  # the short conversational answer (Phase 6.5); None if the model did not give one


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


_CLOSER_FOR = {"{": "}", "[": "]"}


def fix_closers(text: str) -> str:
    """
    Repair WRONG or EXTRA closing brackets outside strings, and nothing else (Phase 6.6).

    A model writing a deeply nested object (authorization_request > execution_plan > files_to_update > file) sometimes closes
    it with one ``}`` too many, or a ``]`` where a ``}`` belongs. The data inside is intact; only the punctuation is off, and
    a strict parse then throws the whole answer away, including the plan. This walks the text outside strings with a stack:
    a closer that does not match the open bracket is replaced by the right one, and a closer with nothing open is dropped.

    What it NEVER does: add a missing closer (so a reply cut off at the token limit stays unparseable and is still refused,
    never completed), or touch anything inside a string. Text that already parses is not changed by it.
    """
    out: list[str] = []
    stack: list[str] = []
    in_string = escaped = False
    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in _CLOSER_FOR:
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                continue  # nothing is open: an extra closer, dropped
            ch = _CLOSER_FOR[stack.pop()]  # the one that matches what is actually open
        out.append(ch)
    return "".join(out)


def _load_json_object(raw: str) -> dict[str, Any] | None:
    """
    The JSON object in ``raw`` (tolerates a code fence, stray prose, trailing junk after the object, and wrong or extra
    closing brackets), or None. A truncated object is NOT completed: it returns None.
    """
    text = _FENCE.sub("", raw or "")
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    body = text[start : end + 1]
    decoder = json.JSONDecoder(strict=False)  # strict=False allows raw line breaks inside strings, which models often emit
    for candidate in (body, fix_closers(body)):
        try:
            # raw_decode takes the FIRST complete object and ignores whatever follows it.
            data, _ = decoder.raw_decode(candidate)
        except ValueError:
            continue
        return data if isinstance(data, dict) else None
    return None


def _text(value: Any, limit: int = MAX_TEXT_CHARS) -> str:
    """A clean string from a string, or (leniently) from a list or dict the model used instead."""
    if isinstance(value, str):
        out = value
    elif isinstance(value, (list, tuple)):
        out = "; ".join(str(item).strip() for item in value if str(item).strip())
    elif isinstance(value, dict):
        out = "; ".join(f"{key}: {item}" for key, item in value.items() if str(item).strip())
    else:
        return ""
    out = out.strip()
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


def _string_list(value: Any, *, max_items: int, limit: int = MAX_ITEM_CHARS) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    items = [_text(item, limit) for item in value if isinstance(item, (str, int, float))]
    return [item for item in items if item][:max_items]


def _from_fraction(fraction: float) -> int:
    """0.7 -> 70, rounded to the nearest whole percent (half up)."""
    return int(fraction * 100 + 0.5)


_FRACTION_TEXT = re.compile(r"(0?\.\d+)")


def _percentage(value: Any) -> int | None:
    """
    A whole number 0-100 from 70, 70.0, '70' or '70%'. A FRACTION strictly between 0 and 1 (0.7, 0.70, '0.7', '.7') is read as a fraction and becomes 70: models
    write confidence both ways and the intent is not in doubt. Left rejected on purpose, because they are ambiguous or wrong: the TEXT '1.0' (1% or 100%?), '0.7%' (0.7 percent),
    a value above 100, a negative, a bool, and any word ('high'). UNCHANGED, and a known quirk: the NUMBER 1 or 1.0 is still read as 1 (a whole number is a percentage, as 70.0 is 70),
    so a model that means 100% by writing 1.0 is recorded as 1%. It was that way before this change and is left alone; it is logged as an open point (B-100).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, float) and 0.0 < value < 1.0:
        value = _from_fraction(value)
    if isinstance(value, str):
        text = value.strip()
        if _FRACTION_TEXT.fullmatch(text):
            value = _from_fraction(float(text))
        else:
            match = re.fullmatch(r"\s*(\d{1,3})\s*%?\s*", value)
            value = int(match.group(1)) if match else None
    if isinstance(value, int) and 0 <= value <= 100:
        return value
    return None


def normalize_scenario(raw: Any) -> dict[str, Any] | None:
    """One complete scenario, or None if any required part is missing or malformed."""
    if not isinstance(raw, dict):
        return None
    description = _text(raw.get("description"))
    timeline = _text(raw.get("timeline"), MAX_ITEM_CHARS)
    resources = _text(raw.get("resource_requirements"))
    confidence = _percentage(raw.get("confidence_percentage"))
    assumptions = _string_list(raw.get("key_assumptions"), max_items=MAX_LIST_ITEMS)
    risks = _string_list(raw.get("risks"), max_items=MAX_LIST_ITEMS)
    if not (description and timeline and resources and assumptions and risks) or confidence is None:
        return None
    return {
        "description": description,
        "timeline": timeline,
        "resource_requirements": resources,
        "confidence_percentage": confidence,
        "key_assumptions": assumptions,
        "risks": risks,
    }


def _alias_key(name: Any) -> str:
    """A scenario name as the alias table reads it: lower case, hyphens and underscores as spaces, runs of spaces as one."""
    return " ".join(re.sub(r"[-_]+", " ", str(name)).lower().split())


def _resolve_scenarios(raw: dict) -> tuple[dict[str, Any], set[str], int]:
    """
    (the raw scenario for each canonical name, the canonical names given MORE THAN ONCE, how many keys were not a known name). A name given twice ("best-case" next to "optimistic")
    is ambiguous: neither is chosen, so the set is dropped rather than a scenario picked by guesswork. An unknown name is ignored, exactly as an extra key always was.
    """
    found: dict[str, Any] = {}
    twice: set[str] = set()
    unknown = 0
    for key, value in raw.items():
        name = SCENARIO_ALIASES.get(_alias_key(key))
        if name is None:
            unknown += 1
        elif name in found or name in twice:
            twice.add(name)
            found.pop(name, None)
        else:
            found[name] = value
    return found, twice, unknown


def normalize_scenarios(raw: Any) -> dict[str, dict[str, Any]] | None:
    """All three scenarios, complete, or None. Never a partial set. The names in SCENARIO_ALIASES are read as the canonical ones; the result always uses the canonical names."""
    if not isinstance(raw, dict):
        return None
    found, _, _ = _resolve_scenarios(raw)
    result: dict[str, dict[str, Any]] = {}
    for name in SCENARIO_NAMES:
        scenario = normalize_scenario(found.get(name))
        if scenario is None:
            return None
        result[name] = scenario
    return result


def _bad_fields(raw: Any) -> list[str]:
    """The names of the six required fields of ONE scenario that are missing or malformed (the same tests normalize_scenario applies). Field NAMES only."""
    if not isinstance(raw, dict):
        return list(SCENARIO_FIELDS)
    checks = {
        "description": bool(_text(raw.get("description"))),
        "timeline": bool(_text(raw.get("timeline"), MAX_ITEM_CHARS)),
        "resource_requirements": bool(_text(raw.get("resource_requirements"))),
        "confidence_percentage": _percentage(raw.get("confidence_percentage")) is not None,
        "key_assumptions": bool(_string_list(raw.get("key_assumptions"), max_items=MAX_LIST_ITEMS)),
        "risks": bool(_string_list(raw.get("risks"), max_items=MAX_LIST_ITEMS)),
    }
    return [field_name for field_name in SCENARIO_FIELDS if not checks[field_name]]


def scenario_problems(raw: Any) -> list[str]:
    """
    WHY a scenario set was dropped, for the log: e.g. ["pessimistic: risks, confidence_percentage", "baseline: missing", "2 unrecognised scenario name(s)"]. It names scenarios (the three
    canonical names) and fields (the six required ones) and counts what it did not recognise. It NEVER repeats anything the model wrote, so a log line cannot carry its text.
    """
    if not isinstance(raw, dict):
        return ["scenarios is not an object"]
    found, twice, unknown = _resolve_scenarios(raw)
    problems: list[str] = []
    for name in SCENARIO_NAMES:
        if name in twice:
            problems.append(f"{name}: given more than once")
        elif name not in found:
            problems.append(f"{name}: missing")
        else:
            bad = _bad_fields(found[name])
            if bad:
                problems.append(f"{name}: {', '.join(bad)}")
    if unknown:
        problems.append(f"{unknown} unrecognised scenario name(s)")
    return problems


def normalize_pre_consultation(raw: Any) -> dict[str, str | None]:
    """{'coo_query': ..., 'cto_query': ...}. Always nulls in Phase 1 (see PRE_CONSULTATION_ENABLED)."""
    if not PRE_CONSULTATION_ENABLED or not isinstance(raw, dict):
        return empty_pre_consultation()
    return {key: (_text(raw.get(key), MAX_QUERY_CHARS) or None) for key in ("coo_query", "cto_query")}


_RESPONSE_FIELD = re.compile(r'"response"\s*:\s*"((?:[^"\\]|\\.)*)', re.DOTALL)


def _salvage_response(raw: str) -> str | None:
    """
    The text of the "response" field from JSON that does not parse as a whole (typically a
    reply cut off at the token limit), or None. Lets the human read the recommendation
    instead of a JSON fragment. Reasoning and scenarios are NOT recovered from broken JSON.
    """
    match = _RESPONSE_FIELD.search(raw or "")
    if not match:
        return None
    body = match.group(1)
    if body.endswith("\\") and not body.endswith("\\\\"):
        body = body[:-1]  # cut in the middle of an escape sequence
    try:
        text = json.loads('"' + body + '"', strict=False)
    except ValueError:
        return None
    return text.strip() or None


def parse_cao_output(raw: str, chat_reply_chars: int = MAX_CHAT_REPLY_CHARS) -> ParsedAnswer:
    """Validate the model's raw text. Never raises; see the module docstring for the fallback rules."""
    data = _load_json_object(raw)
    response = data.get("response") if data else None
    if not isinstance(response, str) or not response.strip():
        salvaged = _salvage_response(raw) if data is None else None
        if salvaged:
            return ParsedAnswer(
                response=salvaged,
                findings=["structured JSON was incomplete or invalid; only the response text was recovered"],
            )
        return ParsedAnswer(
            response=raw or "",
            findings=["output was not the structured JSON format; returned as plain text"],
        )

    findings: list[str] = []
    chain = _string_list(data.get("reasoning_chain"), max_items=MAX_CHAIN_ENTRIES)
    if not chain:
        findings.append("reasoning_chain missing or empty")

    scenarios = None
    if data.get("scenarios") is not None:
        scenarios = normalize_scenarios(data["scenarios"])
        if scenarios is None:
            why = "; ".join(scenario_problems(data["scenarios"]))[:MAX_PROBLEM_CHARS]
            findings.append("scenarios were present but incomplete or malformed; dropped" + (f" ({why})" if why else ""))

    return ParsedAnswer(
        response=response.strip(),
        reasoning_chain=chain,
        scenarios=scenarios,
        pre_consultation_requests=normalize_pre_consultation(data.get("pre_consultation_requests")),
        structured=True,
        # Optional and never a format problem when absent: older prompts and cross-validation verdicts have none.
        chat_reply=_text(data.get("chat_reply"), chat_reply_chars) or None,
        findings=findings,
    )



# Public name for agents that add their own fields to the shared JSON object (the CTO's authorization_request).
load_json_object = _load_json_object
