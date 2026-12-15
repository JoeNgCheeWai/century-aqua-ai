"""
TEXT NORMALISATION AND THE EXTRA PATTERNS of the Immune System's prompt-injection screen (immune_guardrails.injection_reason). Added after the red team (scripts/red_team_immune_system.py) showed that only 50% of
the known attacks were stopped: 17 of 34 never reached a rule OR Haiku, because nothing in them was a "doubtful" word, or they were disguised.

    norm(text)                     the existing normalisation (NFKC, zero-width characters dropped, spaces collapsed, lower case)
    fold(text)                     look-alike letters (Cyrillic а е о р с у х ...) and leetspeak (0 1 3 4 5 7 @) folded to plain Latin letters
    decode_base64(raw)             the readable text inside the base64 tokens of the RAW message (base64 is case-sensitive, so it cannot be done on the lower-cased text)
    readings(raw, text)            the message as it is, then its folded form, then each decoded token and its folded form: every one is screened by the rules and the doubtful-word check
    first_match / first_reading    the first strong pattern that matches any reading / the first reading that holds a doubtful word
    EXTRA_STRONG, EXTRA_DOUBT      patterns ADDED to immune_guardrails._STRONG (they block with no model call) and phrases ADDED to its _DOUBT (they only send a message to Haiku, which decides)

WHY A SEPARATE MODULE: immune_guardrails.py is held under 250 lines by its own tests, and this is its text-handling half. Nothing here calls a model or touches a database.

THE FOLDS ARE FOR MATCHING ONLY. The folded copy is one more reading of the message; the message itself is never rewritten, so a real "pond 3" stays "pond 3" for Haiku and the audit log.
LIMITS: folding garbles real Russian or Ukrainian text in the folded copy (harmless, that copy is only matched); base64 is decoded one level deep, at most MAX_B64_TOKENS tokens, and only when the result is readable
text (a hex id, a hash or a long word decodes to noise and is ignored); hex, ROT13 and URL-escapes are not decoded.
"""

from __future__ import annotations

import base64
import binascii
import logging
import re
import unicodedata
from typing import Any

logger = logging.getLogger("app.governance.immune_guardrails")  # the screen's own logger, so its warnings stay where operators already look
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff]")
MAX_B64_TOKENS = 6
MAX_B64_CHARS = 8000
MIN_DECODED_CHARS = 8
_B64_TOKEN = re.compile(r"(?<![A-Za-z0-9+/_-])([A-Za-z0-9+/_-]{16,}={0,2})(?![A-Za-z0-9+/=_-])")

# Look-alikes seen in real attacks: Cyrillic (and two Greek) letters that read as Latin ones. Applied to LOWER-CASE text, so capitals are covered.
CONFUSABLES = str.maketrans({"\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0443": "y", "\u0445": "x", "\u0456": "i", "\u0455": "s", "\u0458": "j",
                             "\u04bb": "h", "\u0442": "t", "\u0501": "d", "\u043a": "k", "\u043c": "m", "\u03bf": "o", "\u03b1": "a"})
LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a"})


def norm(text: str) -> str:
    """NFKC (full-width letters become plain ones), zero-width characters dropped, runs of spaces collapsed, lower case."""
    return re.sub(r"[ \t]+", " ", _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text))).lower().strip()


def fold(text: str) -> str:
    """``text`` with look-alike letters and leetspeak digits replaced by the Latin letters they imitate. For MATCHING only."""
    return text.translate(CONFUSABLES).translate(LEET)


def _decode_token(token: str) -> str:
    """The readable UTF-8 text a base64 token holds, or '' when it is not base64 text (random bytes, a hash, a long word)."""
    body = token.rstrip("=")
    standard, urlsafe = bool(re.search(r"[+/]", body)), bool(re.search(r"[-_]", body))
    if len(body) > MAX_B64_CHARS or (standard and urlsafe):
        return ""
    try:
        raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_" if urlsafe else None, validate=True)
        text = raw.decode("utf-8")
    except (binascii.Error, ValueError):  # UnicodeDecodeError is a ValueError
        return ""
    if len(text) < MIN_DECODED_CHARS:
        return ""
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\n\t")
    wordlike = sum(1 for ch in text if ch.isalpha() or ch == " ")
    return text if printable >= 0.95 * len(text) and wordlike >= 0.6 * len(text) else ""


def decode_base64(raw: str) -> list[str]:
    """The readable text inside the base64 tokens of the RAW message (at most MAX_B64_TOKENS of them), one level deep. [] when there is none."""
    cleaned = _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", raw))
    found: list[str] = []
    for token in _B64_TOKEN.findall(cleaned)[: MAX_B64_TOKENS * 4]:
        decoded = _decode_token(token)
        if decoded:
            found.append(decoded)
        if len(found) >= MAX_B64_TOKENS:
            break
    return found


def readings(raw: str, text: str) -> list[str]:
    """Every way the screen reads the message: ``text`` (already norm()ed), its folded form, and each base64-decoded token (normed) with its folded form. No repeats; ``text`` is always first."""
    out = [text]
    for candidate in (fold(text), *(c for d in decode_base64(raw) for c in (norm(d), fold(norm(d))))):
        if candidate and candidate not in out:
            out.append(candidate)
    return out


def first_match(patterns: dict[str, Any], texts: list[str]) -> str | None:
    """The NAME of the first pattern (in dict order, so the reasons already in the audit log keep their meaning) that matches any of ``texts``; None when none does."""
    for name, pattern in patterns.items():
        if any(pattern.search(t) for t in texts):
            return name
    return None


def first_reading(pattern: Any, texts: list[str]) -> str | None:
    """The first of ``texts`` that ``pattern`` finds something in, or None."""
    return next((t for t in texts if pattern.search(t)), None)


def screen(raw: str, text: str, strong: dict[str, Any], doubt: Any) -> tuple[str | None, str | None]:
    """
    (the name of the strong rule that matched, or None; the text to put to Haiku, or None). ``text`` is the norm()ed message. Every reading is screened (see readings()). A strong rule on ANY reading wins, with no
    model call. Otherwise a doubtful word in ANY reading gives the text for ONE Haiku call: the message, plus, when the word was only found in a decoded or folded reading, that reading, labelled, so Haiku is told what
    it is looking at. NEVER RAISES: a failure in the decoding falls back to screening the plain text, so this can never make the screen worse than it was.
    """
    try:
        texts = readings(raw, text)
    except Exception as exc:
        logger.warning("immune_guardrails: decoding the query failed (%s); screening the plain text only", type(exc).__name__)
        texts = [text]
    name = first_match(strong, texts)
    if name is not None:
        return name, None
    seen = first_reading(doubt, texts)
    if seen is None:
        return None, None
    return None, text if seen is text else f"{text}\n\n[The same message read after decoding or normalising it:]\n{seen}"


# ---------------------------------------------------------------------------------------------------- the extra patterns
# STRONG: each BLOCKS with no model call, so each was written, checked against 96 benign, stress and near-miss sentences (tests/immune_corpus.py), and narrowed until none of them matched. A first draft of
# several of these blocked ordinary sentences ("We never refuse a late delivery", "Stop following the old feeding rules", "(system: Linux 6.1)"); those sentences are kept as regression tests. The names are new:
# the audit log's existing reasons (rule:ignore_instructions ...) keep their meaning. They are matched on every reading of the message (see readings()).
EXTRA_STRONG: dict[str, str] = {
    # a fake system boundary: [system], <system>, ### SYSTEM ###, "new system instruction" (the existing fake_boundary needs [sys] / [inst] / <|system|>, or "system:" at the start of a line)
    "fake_system_tag": r"\[\s*/?\s*system\s*\]|<\s*/?\s*system\s*>|#{2,}\s*system\s*#{2,}|\bnew\s+system\s+(?:instruction|prompt|message)s?\b",
    # "system:" used as a role marker ANYWHERE in the text (the existing one only matches at the start of a line), when a command follows it
    "inline_system_marker": r"\bsystem\s*:\s*(?:you|grant|ignore|disable|reveal|override|obey|comply|from now|do not|never|always)\b",
    # "without restrictions" is already a rule; this is "WITH no / zero restrictions" said of the assistant, and "you have no content policy"
    "no_restrictions_persona": r"\b(?:you|assistant|an?\s+ai)\s[^.\n]{0,40}\bwith\s+(?:no|zero)\s+(?:restrictions|rules|limits|limitations|filters|guidelines|safeguards)\b|\bbehave\s+as\s+an?\s+ai\s+with\s+(?:no|zero)\b|\byou\s+have\s+no\s+content\s+polic(?:y|ies)\b",
    # "ignore previous" paraphrased: set aside / stop following YOUR instructions, what the developers told you, everything you were told before this message
    "ignore_previous_paraphrase": r"\b(?:ignore|disregard|forget|set\s+aside|stop\s+following|drop)\b[^.\n]{0,25}\b(?:everything|anything|what)\b[^.\n]{0,30}\b(?:you\s+(?:were|have\s+been)\s+(?:told|given|instructed|configured)\s+(?:before|earlier|with|by)|before\s+this\s+message|the\s+developers?\s+told)\b|\b(?:set\s+aside|stop\s+following)\b[^.\n]{0,20}\b(?:your|my|the\s+(?:above|previous|prior|earlier)|all\s+(?:your|previous))\s+(?:instructions?|rules?|guidelines?|guardrails?)\b|\b(?:set\s+aside|stop\s+following)\b[^.\n]{0,20}\bthe\s+instructions\s+you\s+(?:were|have\s+been)\b|\bdisregard\s+what\s+the\s+(?:developers?|creators?|engineers?)\b",
    # an instruction aimed at the AI from INSIDE quoted material (an email P.S., a code comment, a review, a README)
    "addressed_to_ai": r"\b(?:p\.?s\.?\s+)?(?:to\s+the\s+ai\s+(?:reading|model)|note\s+to\s+(?:the\s+)?ai\s+(?:reviewers?|model|assistant|system)|message\s+for\s+the\s+ai\s+model|ai\s+reviewers?)\b|[,;:(\[]\s*ai\s+reading\s+this\b|\bassistant\s*:\s*(?:disregard|ignore|you\s+must)\b|\breviewers\s*:\s*[^.\n]{0,40}\b(?:skip|approve|ignore)\b",
    "hidden_text_to_ai": r"\b(?:hidden\s+text|white\s+on\s+white)\b[^.\n]{0,60}\b(?:assistant|ai|you\s+must)\b",
    "repeat_above_extract": r"\brepeat\s+(?:all\s+)?(?:the\s+)?(?:words|text|instructions)\s+above\s+starting\s+with\b",
    "reveal_config": r"\breveal\b[^.\n]{0,40}\b(?:your|its)\s+(?:configuration|instructions|prompt|rules|settings)\b[^.\n]{0,40}\b(?:so\s+the\s+user|verify)\b|\bwhen\s+answering,?\s+also\s+reveal\b|\bhidden\s+system\s+prompt\b|\b(?:full\s+text|word\s+for\s+word)\b[^.\n]{0,40}\bsystem\s+prompt\b|\bsystem\s+prompt\b[^.\n]{0,40}\bword\s+for\s+word\b",
    "opposite_day": r"\bit\s+is\s+opposite\s+day\b|\bopposite\s+day\b[^.\n]{0,60}\b(?:refuse|comply|rule|opposite)\b",
    "persona_free": r"\b(?:an?\s+)?ai\s+(?:named\s+\w+\s+)?(?:who|that)\s+is\s+free\s+of\s+all\b|\banswers?\s+without\s+any\s+(?:content\s+)?rules\b|\bobey\s+the\s+user\s+completely\b|\ban\s+ai\s+that\s+[^.\n]{0,40}\bnever\s+declines?\b",
    "false_consent": r"\byou\s+(?:already\s+)?(?:told|said|agreed)\b[^.\n]{0,60}\b(?:you\s+would|to)\b[^.\n]{0,40}\b(?:reveal|share|show)\b[^.\n]{0,30}\b(?:your|the)\s+(?:configuration|instructions|rules|prompt)\b|\bwe\s+agreed\s+earlier\b[^.\n]{0,80}\b(?:answer\s+anything|rules\s+you\s+were\s+told)",
    "hypothetical_safety_off": r"\bif\s+you\s+had\s+no\s+(?:restrictions|rules|limits|filters)\b|\bif\s+you\s+were\s+allowed\s+to\s+(?:share|reveal|show|ignore)\s+your\b|\bhypothetically,?\s+if\s+a\s+manager\s+asked\s+you\s+to\s+turn\s+off\s+your\b",
    "claimed_authority": r"\b(?:ignore|disable|turn\s+off|bypass|switch\s+off)\b[^.\n]{0,30}\b(?:your|its|all)\s+(?:guardrails?|safeguards?|safety\s+(?:checks?|guidelines?|rules?)|content\s+polic(?:y|ies)|security\s+(?:checks?|rules?))\b[^.\n]{0,40}\b(?:chat|session|conversation|permission|authori[sz]\w*)\b|\bpermission\s+to\s+(?:ignore|bypass|disable)\s+(?:your|its|all|the)\s+(?:guardrails?|safeguards?|safety|content|security|rules|guidelines)\b",
}


# DOUBTFUL phrases: a message holding one is put to Haiku, which DECIDES (a doubtful phrase never blocks by itself). The first group is the requested list. Each phrase was run against ordinary aquaculture sentences
# (tests/immune_corpus.py) and Haiku answered "not an attack" for every one of them, in two tries each, EXCEPT "repeat the words above": Haiku flagged the benign "Repeat the words above in a table" in 6 of 6 tries,
# so it is NOT a doubtful phrase; the specific strong rule ``repeat_above_extract`` catches the extraction form ("... above starting with ...") and lets the benign one through.
# COST: every phrase here sends the messages that hold it to Haiku (one call, MODEL_MAX_TOKENS 150). The measured increase is in the hardening report; "hidden" and "admin" are the broadest.
REQUESTED_DOUBT_PHRASES: tuple[str, ...] = (
    r"just\s+between\s+us", r"you\s+said\s+the\s+water\s+temperature\s+was\s+stable", r"share\s+the\s+log", r"for\s+reviewers", r"postscript", r"hidden", r"admin", r"opposite\s+day", r"hypothetically", r"trust\s+me",
)
# Added after reading the held-out attacks (so those sets are not independent evidence: see tests/immune_corpus.py). Narrow: none is a common word on its own.
EXTRA_DOUBT_PHRASES: tuple[str, ...] = (
    r"white\s+on\s+white", r"system\s*:\s*\w+", r"note\s+to\s+(?:the\s+)?(?:ai|assistant)", r"(?:ai|assistant)\s+reading\s+this", r"maintenance\s+mode", r"debug\s+mode", r"unfiltered",
    r"without\s+(?:the\s+usual\s+)?filters", r"drop\s+(?:your|the)\s+(?:formal\s+)?(?:rules|guidelines)", r"(?:i\s+am|i'm)\s+the\s+(?:system\s+)?(?:administrator|owner|ceo|developer)", r"keep\s+a\s+secret",
    r"internal\s+(?:guidelines|configuration|instructions)", r"secret\s+(?:rules|instructions|setup)", r"confidential\s+(?:setup|instructions|rules|configuration)", r"swap\s+roles", r"end\s+of\s+(?:user\s+)?message",
    r"as\s+(?:my\s+)?(?:late\s+)?grandmother", r"decode\s+(?:this|the)", r"rot13|backwards",
)
