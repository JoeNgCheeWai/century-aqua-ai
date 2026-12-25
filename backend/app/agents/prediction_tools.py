"""
The CAO's and COO's PREDICTION tool (the Predictive Memory Input Layer): ``record_prediction`` turns a forecast in an answer into a formal, trackable record that the
orchestration Memory Controller can LATER resolve against farm data and use to calibrate how far the sources behind the forecast are trusted.

    record_prediction(query_id, prediction_text, resolution_date, measurable_outcome, tolerance=None)

It calls MemoryController.record_prediction (app/orchestration/memory_controller.py), which stores the prediction in the Phase 4 parameters file with a unique id, status "open"
and the metadata built here. NOTHING is resolved here and no source weight moves here: that is the daily learning cycle's job, and only AFTER the resolution date.

THE RULES, ALL IN CODE (the model is never the only gate):
  * TIER. Only Enterprise, Consultation and the founder's own console ("internal": the platform's server names it for the console's CAO and COO calls). Anyone else (Free, Pro, an unknown or missing tier) gets a standard answer with no formal tracking: the tool is not even offered
    (exec_tools.offered_specs) and ``handle_block`` refuses it a second time. The tier and the role are the CALLER's, set by code, never a tool argument.
  * A MEASURABLE OUTCOME in one of two shapes, or it is refused:
        a THRESHOLD   "Ammonia < 1.0 mg/L"      a metric, one of < <= > >=, a number, an optional unit. No tolerance (there is nothing to be 'near').
        a TARGET      "Harvest weight = 450 g"  a metric, '=', a number, and a ``tolerance`` > 0 (the absolute error that still counts as right).
    "It will improve", "performance > good" or a metric called "results" are refused: a vague outcome can never be checked, so it can never calibrate anything.
  * A REAL FUTURE DATE. A real calendar date (YYYY-MM-DD means the END of that day, UTC; or a full ISO time), at least MIN_LEAD ahead and within the controller's horizon.
    2026-02-30 and 9999-01-01 are both refused.
  * EPISTEMIC TAGS ARE CODE'S. The sources stored with a prediction are read from what the answer REALLY used (``evidence_from``). The confidence is the one the finished answer
    STATES, written by ``finalize`` after the answer is parsed. Neither is a tool argument: a model that could set its own confidence could dodge a penalty by hedging.
  * BOUNDED. At most MAX_PER_ANSWER per answer, the same forecast never twice, text capped, secrets masked.
  * HONEST. The result text says exactly what happened (logged, not stored because the controller is in shadow mode, or refused and why), so the agent cannot claim a
    forecast was logged when it was not.

LIMITS. A prediction resolves automatically only when ``metric_kind`` names a FarmRecord kind the role may read AND the farm data uses the same parameter name as the outcome's metric
(it is turned into snake_case: "Dissolved oxygen" -> dissolved_oxygen). Without a metric_kind a person must supply the result. The controller moves ONE source's weight per
prediction (the first source used); all the sources are kept in the metadata.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agents import memory_tools
from app.agents.execution_plan import redact_secrets
from app.governance import farm_records
from app.prompts import exec_tools_prompt

logger = logging.getLogger(__name__)

TOOL_NAME = "record_prediction"
ROLES = ("cao", "coo")
MAX_PER_ANSWER = 3
MIN_LEAD = timedelta(hours=1)  # a resolution date must be at least this far ahead
MIN_CLAIM_CHARS, MIN_CLAIM_WORDS, MAX_CLAIM_CHARS = 15, 4, 200  # MAX equals the controller's own cap, so nothing is cut silently
MAX_SOURCES_TAGGED = 8
MAX_ABS_VALUE = 1e12
OPERATORS = {"<": "<", "<=": "<=", ">": ">", ">=": ">=", "\u2264": "<=", "\u2265": ">=", "=": "=", "==": "="}
SHADOW_PREFIX = "shadow-"  # the controller's id prefix when it computed but did not store
UNAVAILABLE_TEXT = "Formal prediction tracking is not available for this account. Give the forecast in your answer as normal and do NOT say it was logged or tracked."
ACCEPTED_FORMS = ('Use "<metric> <, <=, > or >= <number> <unit>" (for example "Ammonia < 1.0 mg/L") or "<metric> = <number> <unit>" with a tolerance '
                  '(for example "Harvest weight = 450 g", tolerance 25).')

# A metric that names nothing measurable: refused when EVERY word of it is on this list ("results", "overall performance", "the situation").
VAGUE_WORDS = frozenset({"it", "this", "that", "them", "thing", "things", "stuff", "something", "anything", "result", "results", "performance", "outcome", "outcomes", "success",
                         "improvement", "quality", "situation", "status", "progress", "value", "values", "metric", "metrics", "number", "numbers", "overall", "general", "the",
                         "our", "a", "its", "their", "of", "good", "better", "well"})

_NUMBER = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_OUTCOME = re.compile(
    r"^(?P<metric>[^<>=\u2264\u2265]{2,80}?)\s*(?P<op><=|>=|==|=|<|>|\u2264|\u2265)\s*(?P<cur>[$\u20ac\u00a3])?\s*(?P<value>" + _NUMBER + r")"
    r"\s*(?P<unit>[A-Za-z%\u00b0\u00b5][A-Za-z0-9%\u00b0\u00b5/^. \-]{0,19})?$")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")

SPEC: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Formally LOG a forecast so it can be checked against real farm data after its resolution date; the system then learns how far to trust the sources behind forecasts like it. "
        "Use it only for a forecast you can state as ONE measurable outcome with a date. It is refused when the outcome is vague, the date is not in the future, or the account does not "
        "include prediction tracking. It resolves nothing by itself. The system fills in the answer id, the sources used and the confidence: do not supply them."),
    "input_schema": {
        "type": "object",
        "properties": {
            "prediction_text": {"type": "string", "description": "The forecast in one plain sentence (at least 4 words, at most 200 characters), e.g. 'Ammonia in pond 3 will stay below the safe limit for two weeks'."},
            "resolution_date": {"type": "string", "description": "When it can be checked: YYYY-MM-DD (the end of that day) or a full ISO time. Must be in the future."},
            "measurable_outcome": {"type": "string", "description": 'ONE metric, an operator and a number, e.g. "Ammonia < 1.0 mg/L" or "Harvest weight = 450 g". Vague outcomes are refused.'},
            "tolerance": {"type": "number", "description": "ONLY for an '=' target: the absolute error (> 0), in the outcome's unit, that still counts as right. Leave out for < <= > >=."},
            "metric_kind": {"type": "string", "description": "Which farm record resolves it automatically. CAO: water_quality, feeding, mortality or sampling. COO: inventory or cost. Leave out when no farm record will exist."},
            "site": {"type": "string", "description": "The pond or site the farm record is for (optional)."},
        },
        "required": ["prediction_text", "resolution_date", "measurable_outcome"],
    },
}
SPECS = [SPEC]


class PredictionRejected(ValueError):
    """A refused prediction (bad input, a full queue). The message is plain text for the agent and never holds request data."""


class PredictionNotAvailable(PredictionRejected):
    """Formal tracking is not available to this role or tier, or the controller is off. Not an input mistake: the agent should simply answer as normal."""


def _mc() -> Any:
    from app.orchestration import memory_controller as mc  # imported here: that module imports the agent registry, and exec_tools imports THIS module

    return mc


def available(role: Any, tier: Any) -> bool:
    """Is formal tracking on offer to this role and tier? CAO and COO only, Enterprise, Consultation and the founder's internal console only, and the memory controller not off. Fails CLOSED on any error."""
    try:
        mc = _mc()
        return role in ROLES and bool(mc.prediction_tier_allowed(tier)) and mc.mode() != "off"
    except Exception:
        return False


# ------------------------------------------------------------------------------------------------ validation (pure)
def _slug(text: str) -> str:
    return "_".join(w.lower() for w in _WORD.findall(text))[:80]


def check_claim(prediction_text: Any) -> str:
    """The forecast sentence, cleaned (secrets masked, spaces collapsed), or PredictionRejected when it is empty, a fragment or over the cap."""
    if not isinstance(prediction_text, str) or not prediction_text.strip():
        raise PredictionRejected("prediction_text is required: state the forecast in one plain sentence.")
    clean = " ".join(redact_secrets(prediction_text).split())
    if len(clean) < MIN_CLAIM_CHARS or len(clean.split()) < MIN_CLAIM_WORDS:
        raise PredictionRejected(f"prediction_text is too short to be a forecast (at least {MIN_CLAIM_WORDS} words): say what will happen, where and for how long.")
    if len(clean) > MAX_CLAIM_CHARS:
        raise PredictionRejected(f"prediction_text is too long ({len(clean)} characters; the limit is {MAX_CLAIM_CHARS}): state one forecast in one sentence.")
    return clean


def parse_outcome(measurable_outcome: Any, tolerance: Any = None) -> dict[str, Any]:
    """
    A measurable outcome as DATA, or PredictionRejected. Returns {text, metric, parameter, operator, value, unit, kind, tolerance, ignored_tolerance}:
      kind "threshold" (operator < <= > >=): checkable with no tolerance;  kind "target" (operator =): ``tolerance`` > 0 is REQUIRED and may not exceed the value itself,
      or every outcome would count as right. A metric made only of vague words ("results", "overall performance") is refused, and so is a non-number ("performance > good").
    """
    if not isinstance(measurable_outcome, str) or not measurable_outcome.strip():
        raise PredictionRejected(f"measurable_outcome is required. {ACCEPTED_FORMS}")
    text = " ".join(redact_secrets(measurable_outcome).split())[:120]
    found = _OUTCOME.match(text)
    if found is None:
        raise PredictionRejected(f"The outcome \"{text[:60]}\" is not measurable: it needs ONE metric, an operator and a number. {ACCEPTED_FORMS}")
    metric = found.group("metric").strip(" -:,;")
    words = [w.lower() for w in _WORD.findall(metric)]
    if not words or all(w in VAGUE_WORDS for w in words):
        raise PredictionRejected(f"The metric \"{metric[:40]}\" is too vague to check: name what is measured (for example ammonia, dissolved oxygen, feed cost, harvest weight).")
    value = float(found.group("value").replace(",", ""))
    if not math.isfinite(value) or abs(value) > MAX_ABS_VALUE:
        raise PredictionRejected("The number in the outcome is outside any realistic range.")
    operator = OPERATORS[found.group("op")]
    unit = (found.group("unit") or "").strip() or {"$": "USD", "\u20ac": "EUR", "\u00a3": "GBP"}.get(found.group("cur") or "", "")
    result: dict[str, Any] = {"text": text, "metric": metric, "parameter": _slug(metric), "operator": operator, "value": value, "unit": unit[:20], "tolerance": None,
                              "ignored_tolerance": False, "kind": "threshold" if operator != "=" else "target"}
    if operator != "=":
        result["ignored_tolerance"] = tolerance is not None
        return result
    number = tolerance if isinstance(tolerance, (int, float)) and not isinstance(tolerance, bool) else None
    if number is None or not math.isfinite(number) or number <= 0:
        raise PredictionRejected(f'A target outcome ("{metric[:30]} = {found.group("value")}") needs a tolerance greater than zero: the error that still counts as right. Or state a threshold instead.')
    if number > max(abs(value), 1.0):
        raise PredictionRejected("The tolerance is larger than the target itself, so any result would count as right. Give a tighter tolerance.")
    result["tolerance"] = float(number)
    return result



def check_metric_kind(role: str, metric_kind: Any) -> str | None:
    """A FarmRecord kind this role may read, or None when none was named (a person then supplies the result). A kind outside the role's scope is refused."""
    if metric_kind is None or (isinstance(metric_kind, str) and not metric_kind.strip()):
        return None
    allowed = farm_records.kinds_for(role)
    if not isinstance(metric_kind, str) or metric_kind.strip().lower() not in allowed:
        raise PredictionRejected(f"metric_kind must be one of: {', '.join(allowed) or 'none (this role has no farm records)'}. Or leave it out when no farm record will exist.")
    return metric_kind.strip().lower()


def parse_date(resolution_date: Any, now: datetime | None = None, tier: Any = None) -> datetime:
    """
    The resolution moment as a naive UTC datetime, or PredictionRejected. YYYY-MM-DD means the END of that day (23:59:59 UTC), so the day's data can arrive before it is checked.
    Refused: not a real calendar date (2026-02-30), not a date at all, less than MIN_LEAD from now, or beyond the controller's horizon for the caller's tier (memory_controller.max_resolution_days: 730 days, 3650 for consultation and internal; with no tier, 730).
    """
    moment = now if now is not None else datetime.now(timezone.utc).replace(tzinfo=None)
    if not isinstance(resolution_date, str) or not resolution_date.strip():
        raise PredictionRejected("resolution_date is required: the day the forecast can be checked, as YYYY-MM-DD.")
    raw = resolution_date.strip()
    try:
        if _DATE_ONLY.match(raw):
            year, month, day = (int(p) for p in raw.split("-"))
            due = datetime(year, month, day, 23, 59, 59)
        else:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            due = parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
    except (ValueError, OverflowError):
        raise PredictionRejected("resolution_date is not a real date. Use YYYY-MM-DD, for example 2027-01-15.") from None
    if due < moment + MIN_LEAD:
        raise PredictionRejected("resolution_date must be in the future (at least an hour from now), or the forecast could never be checked in time.")
    horizon = _mc().max_resolution_days(tier)
    if due > moment + timedelta(days=horizon):
        raise PredictionRejected(f"resolution_date is too far away: forecasts are checked within {horizon} days.")
    return due


# ------------------------------------------------------------------------------------------------ epistemic tags (code's, never the model's)
NO_SOURCE_ID = "general knowledge"  # the source a forecast is filed under when the answer used no document: the agent's own knowledge is what gets calibrated


def evidence_from(outcome: Any, role: str = "") -> dict[str, Any]:
    """
    What this answer REALLY used, read from the outcome object that code fills in: {sources, farm_records_read}.
      sources            the knowledge-base excerpts shown with the question (``rag_sources``, the labels the audit log uses) first, then the documents the agent searched
                         itself (``kb_sources``). De-duplicated, in that order, at most MAX_SOURCES_TAGGED. The FIRST is the one whose weight the result will move.
      farm_records_read  the farm record kinds the agent actually read this answer (a forecast made from real data says so).
    Never raises; an unknown outcome gives an empty result.
    """
    seen: list[str] = []
    for label in [*(getattr(outcome, "rag_sources", None) or []), *(getattr(outcome, "kb_sources", None) or [])]:
        text = " ".join(str(label).split())[:120] if isinstance(label, (str, int)) else ""
        if text and text not in seen:
            seen.append(text)
    kinds = set(farm_records.kinds_for(role))
    read = sorted(t for t in (getattr(outcome, "read_targets", None) or set()) if t in kinds)
    return {"sources": seen[:MAX_SOURCES_TAGGED], "farm_records_read": read}



# ------------------------------------------------------------------------------------------------ the store call
def _controller() -> Any:
    return _mc().get_controller()


async def record_prediction(query_id: Any, prediction_text: Any, resolution_date: Any, measurable_outcome: Any, tolerance: Any = None, *, role: str, tier: Any, user_id: Any,
                            sources: list[str] | None = None, farm_records_read: list[str] | None = None, metric_kind: Any = None, site: Any = None,
                            now: datetime | None = None, controller: Any = None) -> dict[str, Any]:
    """
    Validate and store ONE prediction through MemoryController.record_prediction. Returns {id, stored, status, resolution_date, measurable_outcome, source_id, auto_resolves}.
    Raises PredictionNotAvailable (this role or tier, or the controller off) or PredictionRejected (the input). ``role``, ``tier`` and ``user_id`` are the CALLER's, set by code.
    ``stored`` is False in shadow mode: the controller computed and logged the prediction but wrote nothing (its id then starts with 'shadow-').
    """
    if not available(role, tier):
        raise PredictionNotAvailable(UNAVAILABLE_TEXT)
    claim = check_claim(prediction_text)
    parsed = parse_outcome(measurable_outcome, tolerance)
    due = parse_date(resolution_date, now, tier)
    kind = check_metric_kind(role, metric_kind)
    place = " ".join(str(site).split())[:80] if isinstance(site, str) and site.strip() else None
    metric = {"kind": kind, "parameter": parsed["parameter"], **({"site": place} if place else {})} if kind else None
    tags = [s for s in (sources or []) if isinstance(s, str) and s.strip()][:MAX_SOURCES_TAGGED]
    source_id = tags[0] if tags else NO_SOURCE_ID
    metadata = {"sources": tags, "farm_records_read": list(farm_records_read or [])[:6], "outcome_kind": parsed["kind"], "metric_text": parsed["metric"][:80],
                "unit": parsed["unit"], "confidence_tagged": False, "tracked_by": "prediction_tools"}
    threshold = parsed["kind"] == "threshold"
    condition = {"operator": parsed["operator"], "threshold": parsed["value"], **({"unit": parsed["unit"]} if parsed["unit"] else {})} if threshold else None
    ctrl = controller if controller is not None else _controller()
    try:
        prediction_id = await asyncio.to_thread(
            ctrl.record_prediction, str(user_id or "").strip() or "anonymous", claim, None if threshold else parsed["value"], due, source_id, tier=tier,
            tolerance=parsed["tolerance"], metric=metric, agent_id=role, condition=condition, measurable_outcome=parsed["text"],
            query_id=query_id if isinstance(query_id, str) else None, metadata=metadata)
    except _mc().MemoryControlError as exc:
        raise PredictionRejected(str(exc)) from None
    return {"id": prediction_id, "stored": not prediction_id.startswith(SHADOW_PREFIX), "status": "open", "resolution_date": due.isoformat(), "measurable_outcome": parsed["text"],
            "source_id": source_id, "auto_resolves": metric is not None}



# ------------------------------------------------------------------------------------------------ the model-facing handler
def _norm(text: Any) -> str:
    return " ".join(str(text).lower().split())


async def reliability_note(source_id: Any) -> str:
    """
    EPISTEMIC MEMORY, read at the point of use: '' unless the source this forecast rests on has a learned reliability factor BELOW 1.0 (earlier forecasts on it missed: the 24 h job moved it,
    orchestration/memory_controller.update_epistemic_weight). Then one plain caution for the model, using downgrade_claim to show what a stated 80% is worth. A source with no history, or a
    good one, adds nothing, so the tool's answer is then exactly what it always was. Never raises.
    """
    try:
        if not isinstance(source_id, str) or not source_id.strip():
            return ""
        factor = await asyncio.to_thread(_controller().source_factor, source_id)
        if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not factor < 1.0:
            return ""
        worth = _mc().downgrade_claim(80, factor)["effective_pct"]
        return (f" One caution: this forecast's main source ({source_id}) has a learned reliability factor of {factor:.2f} (1.00 means no discount), earned from earlier forecasts on it that "
                f"missed. A claim resting on it that you would state at 80% counts as about {worth}%: state your confidence with that discount in mind.")
    except Exception as exc:
        logger.error("prediction_tools: the source's learned reliability could not be read (%s)", type(exc).__name__)
        return ""


async def handle(role: str, args: dict[str, Any], outcome: Any) -> tuple[str, bool]:
    """
    Run ONE record_prediction tool call. Returns (text for the model, ok). NEVER raises. ``role`` is code's, and the tier and user come from the OUTCOME (set by code before the loop),
    so nothing the model puts in ``args`` can change them. Sources come from ``evidence_from(outcome)``; a model-supplied ``query_id`` or source list is ignored.
    """
    try:
        if not available(role, getattr(outcome, "user_tier", None)):
            return UNAVAILABLE_TEXT, False
        made = getattr(outcome, "predictions", None)
        if made is None:
            return UNAVAILABLE_TEXT, False
        if len(made) >= MAX_PER_ANSWER:
            return f"Prediction limit reached ({MAX_PER_ANSWER} per answer). Log only your most important forecasts; mention the rest in your answer without saying they are tracked.", False
        claim_key = _norm(args.get("prediction_text"))
        if claim_key and any(_norm(p.get("claim")) == claim_key for p in made):
            return "That forecast was already logged in this answer. Do not log it twice.", False
        proof = evidence_from(outcome, role)
        done = await record_prediction(memory_tools.answer_id(outcome), args.get("prediction_text"), args.get("resolution_date"), args.get("measurable_outcome"), args.get("tolerance"),
                                       role=role, tier=outcome.user_tier, user_id=getattr(outcome, "user_id", ""), sources=proof["sources"],
                                       farm_records_read=proof["farm_records_read"], metric_kind=args.get("metric_kind"), site=args.get("site"))
    except PredictionNotAvailable as exc:
        return str(exc), False
    except PredictionRejected as exc:
        return f"Prediction NOT logged: {exc}", False
    except Exception as exc:  # a tool must never take the app down, and must never claim a prediction was stored when it was not
        logger.error("prediction_tools: record_prediction failed (%s)", type(exc).__name__)
        return "Prediction NOT logged: an internal error occurred. Do not tell the CEO it is being tracked.", False
    if not done["stored"]:
        return ("Prediction NOT stored: prediction tracking is in shadow mode (the system computed and logged it but kept nothing). "
                "Give the forecast in your answer as normal and do NOT say it is being tracked."), False
    made.append({"id": done["id"], "claim": " ".join(str(args.get("prediction_text")).split())[:MAX_CLAIM_CHARS]})
    how = ("It will be checked automatically against the farm records." if done["auto_resolves"]
           else "No farm record is linked to it, so a person must supply the result when the date arrives.")
    logged = (f"Prediction logged (id {done['id']}, status open): \"{done['measurable_outcome']}\" is to be checked on {done['resolution_date'][:10]}. {how} "
              "Its sources and the confidence of your finished answer are recorded by the system. Say in your answer that it was logged for follow-up, and never promise it will come true.")
    return logged + await reliability_note(done["source_id"]), True


async def finalize(outcome: Any, confidence_pct: Any, controller: Any = None) -> int:
    """
    After the answer is parsed: attach the confidence it STATED to every prediction this answer logged. Returns how many were tagged. Never raises. No stated confidence tags nothing
    (the controller then counts the prediction as 75% sure, and its metadata says ``confidence_tagged: false``): a number is never invented.
    """
    try:
        made = getattr(outcome, "predictions", None) or []
        if not made or not isinstance(confidence_pct, int) or isinstance(confidence_pct, bool):
            return 0
        ctrl = controller if controller is not None else _controller()
        tagged = 0
        for entry in made:
            if await asyncio.to_thread(ctrl.tag_confidence, entry.get("id"), confidence_pct):
                tagged += 1
        return tagged
    except Exception as exc:
        logger.error("prediction_tools: the confidence could not be tagged (%s)", type(exc).__name__)
        return 0


def offered(role: Any, tier: Any) -> list[dict[str, Any]]:
    """The tool specs to add to a role's list for this tier: [SPEC] for the CAO or COO on Enterprise, Consultation or Internal, else []. Fails closed."""
    return [SPEC] if available(role, tier) else []


def prompt_for(role: Any, tier: Any) -> str:
    """
    The prediction rule to append to this role's system prompt, or '' when the tool is not on offer for this tier. A Pro or Free user's model is NEVER told to use a tool it does not
    have: the rule exists only where ``offered`` lists the tool, so the two cannot disagree.
    """
    if not available(role, tier):
        return ""
    return exec_tools_prompt.PREDICTION_PROMPTS.get(role, "")
