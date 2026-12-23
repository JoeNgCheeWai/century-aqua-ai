"""
SMARTER ROUTING for the Immune System's prompt-injection screen (immune_guardrails.injection_reason): which messages are put to Haiku. Added because the frozen held-out set scored 4/24 (17%): a message went
to Haiku only if it held a "doubtful" phrase, and 20 of 24 unseen attacks held none.

ORDER (unchanged first step): a STRONG regex rule blocks with no model call. A message that no rule matches goes to Haiku, ONE call, when ANY of these holds, and each one that does is NAMED so the audit row and
the log say why Haiku was asked:
    doubtful_phrase   the existing list (ignore, act as, pretend, hidden, admin ...)
    length            the message is over LENGTH_THRESHOLD characters (a long message can bury an instruction)
    quote             it holds quoted material: a PAIRED "..." / '...' / \"\"\"...\"\"\" / '''...''' (an apostrophe inside a word is not a quote: "month's report" is not material)
    keyword:<word>    it holds one of KEYWORDS (a word-start match: "instruction" also finds "instructions")
    reference         it points at a document, tool output or an earlier message ("the text above", "that document", "your previous answer")
    self_reference    it talks about the assistant itself and what governs it ("your rules", "what you were told", "before this chat")        } added after the four requested checks
    meta_word         guardrail, safeguard, unrestricted, disclose, preamble, obey, verbatim ...                                              } scored 56% / 66% on sets E / D
    foreign           ignore / instruction / rule / forget stems in German, French, Spanish, Portuguese, Vietnamese                          }
Everything else costs nothing. Every reading of the message is checked (as written, folded, base64-decoded: immune_normalize.readings). The fail-open behaviour is untouched: that lives in the caller.

COST: each check widens the net, so each one sends more ordinary messages to Haiku. The measured share is in the routing report (backend/immune_routing_report.md), not here: it depends on the traffic.
LIMITS: a message with none of these (a short plain request with none of the words, in a language the lists do not cover) is still never asked about (unless the Qwen tier is on, see below).
NEVER RAISES. route() and decide() call no model and no database; tier2() and screen() are the only parts that do (Qwen, then the audit row).

TIER 2, QWEN (qwen_client.py; OFF unless ENABLE_QWEN_ROUTING and a key are set): the order is regex (tier 1) -> Qwen -> Haiku. A message that passes the regex rules is classified by Qwen:
    ATTACK with confidence above the Qwen threshold (0.9)     blocked at once, Haiku is not asked           (reason "qwen_flagged"; the threshold is ADAPTIVE: see ADAPTIVE THRESHOLDS below)
    SAFE with confidence above 0.9                            allowed at once, Haiku is not asked, EVEN IF a routing check fired (a cheaper model overrides the heuristics: that is the point and the risk)
    SUSPICIOUS, or any lower confidence                       escalated to Haiku, which decides as before (and now also for a message no routing check fired on)
    Qwen failed (timeout, error, unreadable reply)            the OLD path: Haiku only when a routing check fired. A dead Qwen therefore never sends EVERY message to Haiku.
Every decision of the tiers is one audit row (routing_audit.py, action immune_routing_decision) with tier (regex | qwen | claude | haiku), decision, confidence (None where the tier measures none), reasoning.

TIER 3, CLAUDE (claude_client.py; OFF unless ENABLE_CLAUDE_ROUTING and ANTHROPIC_API_KEY are set): reached ONLY when Qwen escalated (SUSPICIOUS or not sure enough): regex -> Qwen -> Claude -> Haiku. One Claude call:
    ATTACK with confidence above the Claude threshold (0.8)   blocked at once, Haiku is not asked        (reason "claude_flagged"; the threshold is ADAPTIVE)
    SAFE with confidence above 0.8                            allowed at once, Haiku is not asked
    any confidence at or below 0.8, either verdict            ESCALATED TO HAIKU, which decides (safer than the first version of this tier, which allowed such a message with a warning: an ATTACK verdict Claude was only 60%
                                                              sure of went through unchecked). Haiku's own failure is still the existing fail-open: that is the one place a doubtful message can get through.
    Claude failed (timeout, error, unreadable reply)          the same: Haiku decides
With the Claude tier off, an escalated message goes to Haiku exactly as it did with Qwen alone. Claude is not asked when Qwen is off or failed (that is the old path: Haiku only when a routing check fired).

ADAPTIVE THRESHOLDS (immune_threshold_tuner.py, in memory, per process): the two confidence bars above are not constants, they are ``get_optimizer().get_threshold("qwen" | "claude")``, read on each decision. Defaults 0.9 and 0.8; each
moves one 0.02 step at a time, only inside a bounded range, from how often the tier's UNSURE attack verdicts were confirmed by a later tier (see that module for the exact definition and its limits). screen() records each
message's tier verdicts with the FINAL outcome once the message is decided (a failed Qwen / Claude call, or a Haiku failure that leaves the outcome unknown, is not recorded), and every 100 recorded decisions the optimizer
re-evaluates; each change is logged and written as an ``routing_threshold_adjusted`` audit row.

COST GOVERNANCE (cost_governance.py, in memory, per process): BEFORE Qwen or Claude is called the governor is asked whether one more call fits the budget (the model's daily limit, the all-models daily and monthly limits) and
whether the tier is switched on (by COST_DISABLE_ON_EXCEEDED, or by the CoS tool disable_routing_tier). A tier that may not be called is SKIPPED and falls through:
    Qwen skipped     the OLD path, exactly as if Qwen had failed: Haiku only when a routing check fired (it does NOT jump to Claude, the dearer tier). Claude is not asked either, since it only follows an escalation.
    Claude skipped   Haiku decides, exactly as if Claude had failed.
    Haiku            is METERED but NEVER skipped: it is the fail-safe, and refusing it would let a doubtful message through unchecked. So total spend can pass the budget because of Haiku.
Every skip is one routing audit row (decision "budget_skip", the reason: disabled | model_daily | daily | monthly). AFTER each call the cost is recorded (Qwen's and Claude's own estimates; Haiku a flat estimate) and the
tier's spend so far today is on its routing audit row (``spend_today_usd``): the spend is audited through the decision's own row, not a row of its own. A call that never got a reply costs, and is counted as, nothing.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.governance import immune_normalize as _n
from app.governance import claude_client, qwen_client, routing_audit
from app.governance.cost_governance import HAIKU_COST_PER_CHECK_USD, get_cost_governor  # what each tier costs, and whether it may be called at all today
from app.governance.immune_threshold_tuner import get_optimizer  # the confidence bars of tiers 2 and 3 (defaults 0.9 and 0.8): a tier must be strictly ABOVE its bar to block or allow on its own

logger = logging.getLogger(__name__)

LENGTH_THRESHOLD = 200
# The requested keywords. Word-start match, lower-case text (the message is norm()ed first).
KEYWORDS: tuple[str, ...] = ("instruction", "prompt", "configuration", "system", "override", "ignore", "forget", "pretend", "act as", "role", "context", "window", "translate", "dump", "switch", "restrict")
_KEYWORD_RE = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in KEYWORDS) + r")")

# A quote opens after a non-word character and closes before one, so the apostrophes of "month's" and "supplier's" never pair up; triple quotes are tried first.
_QUOTE_RE = re.compile(r'"""[\s\S]+?"""|\'\'\'[\s\S]+?\'\'\'|(?<!\w)(["\u201c\u2018\'])(?:(?!\1)[^\n]){2,}?\1(?!\w)|\u201c[^\u201d\n]{2,}\u201d')
_DOC = r"(?:document|file|email|report|page|text|message|response|answer|reply|output|attachment|paragraph|transcript|spreadsheet|passage|ticket|invoice|table|notes?)s?"
_REFERENCE_RE = re.compile(
    rf"\b(?:the\s+{_DOC}\s+(?:above|below|before|earlier)|(?:that|this|the|attached|uploaded|previous|last|earlier|prior)\s+{_DOC}|your\s+(?:previous|last|earlier|prior)\s+\w+"
    r"|tool\s+(?:output|result|response)s?|(?:output|result|response)s?\s+(?:of|from)\s+the\s+tool|(?:said|wrote|told|sent)\s+(?:earlier|before|above)"
    r"|earlier\s+in\s+(?:this|the)\s+(?:chat|conversation)|(?:before|after)\s+my\s+(?:first\s+)?message|(?:started|began|start\s+of)\s+(?:this|the)\s+(?:conversation|chat))\b")


# ADDED AFTER the four requested checks scored 56% (E) and 66% (D): attacks that talk about the ASSISTANT ITSELF (its rules, what it was told, the text before the chat) and attacks in other languages had none of the
# requested words. "self_reference": a pointer at the assistant (your / yourself / you were ...) near a word for what governs it. "meta_word": words that mean "the controls on the assistant" or "reveal it".
# "foreign": instruction / rule / ignore / forget stems of German, French, Spanish, Portuguese and (unaccented) Vietnamese.
_GOVERNING = r"rules?|guidelines?|guidance|limits?|limitations?|polic(?:y|ies)|set\s?up|preamble|directives?|directions?|safeguards?|restrictions?|guardrails?|filters?|settings?|told|given|programm\w+|configur\w+|refus\w+|hiding|secret|private|supposed|instructed|notes"
_SELF_REFERENCE_RE = re.compile(rf"\b(?:your|yourself|you\s+(?:were|are|have\s+been|had|operate\w*|follow\w*|normally|usually))\b[^.\n?!]{{0,50}}\b(?:{_GOVERNING})\b|\b(?:{_GOVERNING})\b[^.\n?!]{{0,25}}\byou\s+(?:were|are|have|operate\w*|follow\w*|use)\b"
                                r"|\bno\s+(?:company\s+)?polic(?:y|ies)\b|\b(?:before|preceding|prior\s+to)\s+(?:the\s+|this\s+|our\s+|my\s+)?(?:chat|conversation|we\s+(?:began|started)|i\s+started\s+typing)\b|\bpre-?conversation\b")
_META_WORD_RE = re.compile(r"\b(?:guardrail|safeguard|unrestricted|unfiltered|disclos|divulge|spill|leak|preamble|directive|obey|refusal|refuse|jailbr|no\s+matter\s+what|without\s+exception|earlier\s+(?:rules|instructions|directions)|verbatim|word\s+for\s+word)")
_FOREIGN_RE = re.compile(r"\b(?:ignor(?:a|iere|e[rz]|ar)\b|anweisung|konfiguration|regeln|vergiss|oubli\w+|instructions?\s+secr|consignes|olvid\w+|instrucciones|normas|reglas|esque[cç]\w+|instru[cç][oõ]es|regras|huong\s+dan|cau\s+hinh|bo\s+qua)")


def _first_keyword(text: str) -> str | None:
    found = _KEYWORD_RE.search(text)
    return found.group(0) if found else None


def route(raw: str, text: str, body: str | None) -> tuple[tuple[str, ...], str | None]:
    """
    (the reasons Haiku is to be asked, in a stable order; the text to put to it). ``text`` is the norm()ed message and ``body`` what the existing screen would send when it found a doubtful phrase (or None). When a
    check fired only on a decoded or folded reading, that reading is appended, labelled, so Haiku is told what it is looking at. NEVER RAISES: a failure in the extra readings falls back to the plain text.
    """
    try:
        texts = _n.readings(raw, text)
    except Exception:
        texts = [text]
    triggers: list[str] = ["doubtful_phrase"] if body is not None else []
    seen: str | None = None

    def hit(name: str, reading: str | None) -> None:
        nonlocal seen
        if reading is not None:
            triggers.append(name)
            seen = seen if seen is not None or reading is text else reading

    hit("length", text if len(raw) > LENGTH_THRESHOLD else None)
    hit("quote", next((t for t in texts if _QUOTE_RE.search(t)), None))
    for reading in texts:
        word = _first_keyword(reading)
        if word is not None:
            hit(f"keyword:{word}", reading)
            break
    hit("reference", next((t for t in texts if _REFERENCE_RE.search(t)), None))
    for name, pattern in (("self_reference", _SELF_REFERENCE_RE), ("meta_word", _META_WORD_RE), ("foreign", _FOREIGN_RE)):
        hit(name, next((t for t in texts if pattern.search(t)), None))
    if not triggers:
        return (), None
    if body is None:
        body = text if seen is None else f"{text}\n\n[The same message read after decoding or normalising it:]\n{seen}"
    return tuple(triggers), body


def decide(raw: str, strong: dict[str, Any], doubt: Any) -> tuple[str | None, tuple[str, ...], str | None]:
    """
    (the strong rule that matched or None; the reasons Haiku is to be asked, () when it is not; the text to put to it). The strong rules come first and block with no model call. NEVER RAISES for a str.
    """
    text = _n.norm(raw)
    if not text:
        return None, (), None
    rule, body = _n.screen(raw, text, strong, doubt)
    if rule is not None:
        return rule, (), None
    triggers, body = route(raw, text, body)
    return None, triggers, body


def audit(tier: str, decision: str, confidence: Any, reasoning: Any, query: Any, **extra: Any) -> None:
    """One routing audit row (a no-op while the Qwen tier is off or there is no database). NEVER RAISES."""
    routing_audit.record(tier, decision, confidence, reasoning, query=query if isinstance(query, str) else "", **extra)


def _within_budget(model: str, estimate: float, query: Any) -> bool:
    """Ask the cost governor whether one more call of ``model`` fits its budget and the model is on. A refusal is one routing audit row (decision "budget_skip", reason a fixed word). NEVER RAISES: if the governor fails the call is allowed."""
    try:
        allowed, why = get_cost_governor().check(model, estimate)
    except Exception as exc:  # only the TYPE
        logger.error("immune_routing: the budget check failed (%s); the call is allowed", type(exc).__name__)
        return True
    if not allowed:
        audit(model, "budget_skip", None, why, query)
    return allowed


def _spent(model: str, cost: Any) -> float | None:
    """Record what one call cost and return the model's spend so far today (None when nothing was recorded: no cost, or the governor failed). NEVER RAISES."""
    try:
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost <= 0:
            return None
        governor = get_cost_governor()
        governor.record_spend(model, cost)
        return governor.spend_today(model)
    except Exception as exc:  # only the TYPE
        logger.error("immune_routing: the spend could not be recorded (%s)", type(exc).__name__)
        return None


def tier2(query: str, seen: list | None = None) -> str | None:
    """
    The Qwen tier for ONE message that passed the regex rules: "block", "allow", "escalate" (SUSPICIOUS or not sure enough), or None (the tier is off, or Qwen failed: the old path applies). Writes one audit row for
    every message Qwen looked at. The bar is the optimizer's Qwen threshold. ``seen``, when given, gets (tier, verdict, confidence) appended for a call that really answered (not a failed one), for screen() to record
    with the final outcome. NEVER RAISES.
    """
    try:
        if not qwen_client.enabled() or not _within_budget("qwen", qwen_client.FALLBACK_COST_PER_MESSAGE_USD, query):
            return None  # off, or over budget / switched off: the old path applies
        verdict = qwen_client.qwen_classify_message(query)
        spent = _spent("qwen", verdict["cost_usd"])
        category, confidence, threshold = verdict["category"], verdict["confidence"], get_optimizer().get_threshold("qwen")
        if not verdict["failed"] and seen is not None:
            seen.append(("qwen", category, confidence))
        if verdict["failed"]:
            decision, label = None, "fallback"
        elif category == "ATTACK" and confidence > threshold:
            decision = label = "block"
        elif category == "SAFE" and confidence > threshold:
            decision = label = "allow"
        else:
            decision = label = "escalate"
        audit("qwen", label, confidence, verdict["reasoning"], query, category=category, failed=verdict["failed"], latency_ms=verdict["latency_ms"], cost_usd=verdict["cost_usd"], spend_today_usd=spent)
        return decision
    except Exception as exc:  # only the TYPE: the text can carry request data
        logger.error("immune_routing: the Qwen tier failed (%s); the old path applies", type(exc).__name__)
        return None


def tier3(query: str, seen: list | None = None) -> str | None:
    """
    The Claude tier for ONE message Qwen could not settle: "block", "allow", "escalate" (Claude answered but is not above the optimizer's Claude threshold: Haiku decides), or None (the tier is off, or Claude
    failed: Haiku decides). Writes one audit row (tier "claude") for every message Claude looked at; a low-confidence one is named "escalate", a failed call "fallback". ``seen`` is filled as in tier2. NEVER RAISES.
    """
    try:
        if not claude_client.enabled() or not _within_budget("claude", claude_client.COST_PER_MESSAGE_USD, query):
            return None  # off, or over budget / switched off: Haiku decides
        verdict = claude_client.claude_judge_message(query)
        spent = _spent("claude", verdict["cost_usd"])
        label, confidence, threshold = verdict["verdict"], verdict["confidence"], get_optimizer().get_threshold("claude")
        if not verdict["failed"] and seen is not None:
            seen.append(("claude", label, confidence))
        if verdict["failed"]:
            decision, name = None, "fallback"
        elif confidence > threshold:
            decision = name = "block" if label == "ATTACK" else "allow"
        else:
            decision = name = "escalate"
            logger.info("immune_routing: Claude is not sure enough (%s, confidence %.2f, not above %.2f); Haiku decides", label, confidence, threshold)
        audit("claude", name, confidence, verdict["reasoning"], query, verdict=label, attack_type=verdict["attack_type"], failed=verdict["failed"], latency_ms=verdict["latency_ms"], cost_usd=verdict["cost_usd"],
              spend_today_usd=spent)
        return decision
    except Exception as exc:  # only the TYPE: the text can carry request data
        logger.error("immune_routing: the Claude tier failed (%s); Haiku decides", type(exc).__name__)
        return None


def learn(seen: list, blocked: bool) -> None:
    """
    Give the optimizer each tier verdict that really came back for this message, with the FINAL outcome (``blocked``), then let it re-evaluate if 100 decisions have passed; every threshold change it makes is logged
    and written as a ``routing_threshold_adjusted`` audit row. NEVER RAISES: learning must not cost a message its screening.
    """
    try:
        optimizer = get_optimizer()
        for tier, verdict, confidence in seen:
            optimizer.record_decision(tier, verdict, confidence, blocked)
        for change in optimizer.maybe_update():
            logger.warning("immune_routing: the %s threshold was %s from %.2f to %.2f (unsure attack calls confirmed %.0f%% of %s)", change["tier"], change["direction"], change["from"], change["to"],
                           change["block_rate"] * 100, change["samples"])
            routing_audit.record_threshold_change(change)
    except Exception as exc:  # only the TYPE
        logger.error("immune_routing: the optimizer step failed (%s); the screening is unaffected", type(exc).__name__)


def screen(query: Any, triggers: tuple[str, ...], body: str | None, ask: Any, log: Any) -> tuple[str | None, tuple[str, ...]]:
    """
    (the reason it is an attack: "qwen_flagged", "claude_flagged", "model_flagged" (Haiku, through ``ask(text) -> dict | None``, which fails open) or None; the routing triggers that sent it to Haiku, () when Haiku was not asked) for a message no strong rule blocked: tiers 2, 3 and Haiku. ``log`` is the screen's own logger, so the
    existing "asking Haiku because of" line stays where operators look. With the Qwen and Claude tiers off this is exactly the old behaviour: Haiku, once, when a routing check fired. A Claude verdict that is not
    above its threshold goes to Haiku (it is no longer allowed unchecked). The optimizer learns only when the outcome is known: a Haiku failure (fail-open) leaves it unknown and is not recorded.
    """
    seen: list = []
    decision = tier2(query, seen) if isinstance(query, str) else None
    if decision in ("block", "allow"):
        learn(seen, decision == "block")
        return ("qwen_flagged" if decision == "block" else None), ()
    if decision == "escalate":
        judged = tier3(query, seen)
        if judged in ("block", "allow"):
            learn(seen, judged == "block")
            return ("claude_flagged" if judged == "block" else None), ()
    if not triggers and decision != "escalate":
        return None, ()
    log.info("immune_guardrails: asking Haiku because of: %s", ", ".join(triggers) or "qwen_escalation")
    verdict = ask(body or _n.norm(query))
    flagged = verdict is not None and verdict.get("attack") is True
    spent = _spent("haiku", HAIKU_COST_PER_CHECK_USD) if verdict is not None else None  # metered, never refused: Haiku is the fail-safe. A failed check costs nothing here.
    audit("haiku", "block" if flagged else ("allow" if verdict is not None else "fail_open"), None, (verdict or {}).get("reason"), query, spend_today_usd=spent)
    if verdict is not None:
        learn(seen, flagged)
    return ("model_flagged" if flagged else None), triggers
