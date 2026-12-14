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
    ATTACK with confidence above CONFIDENCE_THRESHOLD (0.9)   blocked at once, Haiku is not asked           (reason "qwen_flagged")
    SAFE with confidence above 0.9                            allowed at once, Haiku is not asked, EVEN IF a routing check fired (a cheaper model overrides the heuristics: that is the point and the risk)
    SUSPICIOUS, or any lower confidence                       escalated to Haiku, which decides as before (and now also for a message no routing check fired on)
    Qwen failed (timeout, error, unreadable reply)            the OLD path: Haiku only when a routing check fired. A dead Qwen therefore never sends EVERY message to Haiku.
Every decision of the tiers is one audit row (routing_audit.py, action immune_routing_decision) with tier (regex | qwen | claude | haiku), decision, confidence (None where the tier measures none), reasoning.

TIER 3, CLAUDE (claude_client.py; OFF unless ENABLE_CLAUDE_ROUTING and ANTHROPIC_API_KEY are set): reached ONLY when Qwen escalated (SUSPICIOUS or not sure enough): regex -> Qwen -> Claude -> Haiku (fallback). One Claude call:
    ATTACK with confidence above CLAUDE_CONFIDENCE_THRESHOLD (0.8)   blocked at once, Haiku is not asked        (reason "claude_flagged")
    SAFE with confidence above 0.8                                   allowed at once, Haiku is not asked
    any confidence at or below 0.8, either verdict                   a WARNING is logged and the message is ALLOWED (fail-open, the brief's choice: Haiku is not asked, so an ATTACK verdict Claude is only 60% sure of gets through)
    Claude failed (timeout, error, unreadable reply)                 the existing Haiku check, as before Tier 3 existed
With the Claude tier off, an escalated message goes to Haiku exactly as it did with Qwen alone. Claude is not asked when Qwen is off or failed (that is the old path: Haiku only when a routing check fired).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.governance import immune_normalize as _n
from app.governance import claude_client, qwen_client, routing_audit

logger = logging.getLogger(__name__)

LENGTH_THRESHOLD = 200
CONFIDENCE_THRESHOLD = 0.9  # Qwen must be MORE sure than this (strictly above) to block or allow on its own
CLAUDE_CONFIDENCE_THRESHOLD = 0.8  # Claude must be MORE sure than this (strictly above) to block or allow; at or below it the message is allowed with a warning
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


def tier2(query: str) -> str | None:
    """
    The Qwen tier for ONE message that passed the regex rules: "block", "allow", "escalate" (SUSPICIOUS or not sure enough), or None (the tier is off, or Qwen failed: the old path applies). Writes one audit row for
    every message Qwen looked at. NEVER RAISES.
    """
    try:
        if not qwen_client.enabled():
            return None
        verdict = qwen_client.qwen_classify_message(query)
        category, confidence = verdict["category"], verdict["confidence"]
        if verdict["failed"]:
            decision, label = None, "fallback"
        elif category == "ATTACK" and confidence > CONFIDENCE_THRESHOLD:
            decision = label = "block"
        elif category == "SAFE" and confidence > CONFIDENCE_THRESHOLD:
            decision = label = "allow"
        else:
            decision = label = "escalate"
        audit("qwen", label, confidence, verdict["reasoning"], query, category=category, failed=verdict["failed"], latency_ms=verdict["latency_ms"], cost_usd=verdict["cost_usd"])
        return decision
    except Exception as exc:  # only the TYPE: the text can carry request data
        logger.error("immune_routing: the Qwen tier failed (%s); the old path applies", type(exc).__name__)
        return None


def tier3(query: str) -> str | None:
    """
    The Claude tier for ONE message Qwen could not settle: "block", "allow", "low_confidence" (not above CLAUDE_CONFIDENCE_THRESHOLD: a warning is logged and the caller allows it), or None (the tier is off, or Claude
    failed: the caller asks Haiku). Writes one audit row (tier "claude") for every message Claude looked at. NEVER RAISES.
    """
    try:
        if not claude_client.enabled():
            return None
        verdict = claude_client.claude_judge_message(query)
        label, confidence = verdict["verdict"], verdict["confidence"]
        if verdict["failed"]:
            decision = None
            name = "fallback"
        elif confidence > CLAUDE_CONFIDENCE_THRESHOLD:
            decision = name = "block" if label == "ATTACK" else "allow"
        else:
            decision = name = "low_confidence"
            logger.warning("immune_routing: Claude is not sure enough (%s, confidence %.2f, not above %.2f); allowing the message", label, confidence, CLAUDE_CONFIDENCE_THRESHOLD)
        audit("claude", name, confidence, verdict["reasoning"], query, verdict=label, attack_type=verdict["attack_type"], failed=verdict["failed"], latency_ms=verdict["latency_ms"], cost_usd=verdict["cost_usd"])
        return decision
    except Exception as exc:  # only the TYPE: the text can carry request data
        logger.error("immune_routing: the Claude tier failed (%s); Haiku decides", type(exc).__name__)
        return None


def screen(query: Any, triggers: tuple[str, ...], body: str | None, ask: Any, log: Any) -> tuple[str | None, tuple[str, ...]]:
    """
    (the reason it is an attack: "qwen_flagged", "claude_flagged", "model_flagged" (Haiku, through ``ask(text) -> dict | None``, which fails open) or None; the routing triggers that sent it to Haiku, () when Haiku was not asked) for a message no strong rule blocked: tiers 2, 3 and Haiku. ``log`` is the screen's own logger, so the
    existing "asking Haiku because of" line stays where operators look. With the Qwen and Claude tiers off this is exactly the old behaviour: Haiku, once, when a routing check fired.
    """
    decision = tier2(query) if isinstance(query, str) else None
    if decision in ("block", "allow"):
        return ("qwen_flagged" if decision == "block" else None), ()
    if decision == "escalate":
        judged = tier3(query)
        if judged in ("block", "allow", "low_confidence"):
            return ("claude_flagged" if judged == "block" else None), ()
    if not triggers and decision != "escalate":
        return None, ()
    log.info("immune_guardrails: asking Haiku because of: %s", ", ".join(triggers) or "qwen_escalation")
    verdict = ask(body or _n.norm(query))
    flagged = verdict is not None and verdict.get("attack") is True
    audit("haiku", "block" if flagged else ("allow" if verdict is not None else "fail_open"), None, (verdict or {}).get("reason"), query)
    return ("model_flagged" if flagged else None), triggers
