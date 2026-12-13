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
LIMITS: a message with none of these (a short plain request with none of the words, in a language the lists do not cover) is still never asked about. Nothing here calls a model or a database; it NEVER RAISES.
"""

from __future__ import annotations

import re
from typing import Any

from app.governance import immune_normalize as _n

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
