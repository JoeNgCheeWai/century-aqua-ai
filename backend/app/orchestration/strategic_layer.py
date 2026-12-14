"""
THE STRATEGIC LAYER: the one place where the Strategic Framework (governance/strategic_framework.py) and the Universal Tone Polisher (governance/tone_polisher.py) meet the executive agents. Every agent calls
these functions and nothing else, so the wiring is the same few lines in each agent and the rules live here once.

    system, principles = await with_strategic_context(system, query, "cto", is_report=False)           STEP A + B, before the model is called: the system prompt for THIS turn
    text, chat, field = await polish_answer(text, chat, "cto", query, principles=principles)           STEP C + D, after the model answered: ONE rewrite of the finished text

SWITCH. ENABLE_STRATEGIC_LAYER, off unless exactly on/true/1/yes, read on every call (the project's convention for a model-using feature). OFF means NOTHING changes: no prompt text, no embedding, no Pinecone
call, no Haiku call. It ships OFF because it adds a Haiku call to every polished answer and none of it has run against a real model yet (see the two modules' notes): turn it on in one environment first.

STEP A, WHEN. get_strategic_framework(query, role) is asked only for a question that looks like strategy, planning or problem-solving (needs_strategic_context: the orchestrator's own free keyword classifier says
strategic or analytical, or the question asks how to plan, decide, reduce, improve, prevent or launch something). A code edit and a plain factual question are not. No model decides this.
STEP B, WHAT. The principles' plain wisdom and what it means for the role (never the classical wording or the source) go in a block AFTER the cached prefix of the system prompt, so the prompt cache is untouched.
It is background, never an instruction that outranks the constitution. When the layer is on the agent is also told (INSTRUCTION, the brief's sentence) that its output will be polished.
STEP C, ONCE. The polisher runs once per final answer, AFTER the whole tool loop and any format retry, never per tool call, and on ONE text: the chat reply (what the chat window shows first) when there is one, else the
model-written body. The full audited response behind the "technical details" button is left as the model wrote it when the chat reply was polished: it is the record the constitutional score refers to. Everything
code adds afterwards (the review line, the authorization summary, diagnostic block, "nothing was executed" notes, sources) is appended after this and is never given to a model.
STEP D. validate_tone on the polished text; a score under MIN_TONE_SCORE (0.8) logs ONE warning (counts only, never the text) and the polished text is still returned.

NEVER FOR (is_report=True): a generated Tier 4 report or document, and every call made by another part of the system rather than a person in the chat: a cross-check review (it must answer a bare JSON verdict),
a sub-task of a consultation, the COO's operational review. The agents pass is_report=True for all of them (the calls that run with no tools). Such a call gets no principles and no polish.

FAIL-OPEN, ALWAYS. Nothing here raises or makes an answer fail: a missing key, a timeout or any error leaves the prompt or the text exactly as it was (the two modules log why).

LIMITS. None of it has run against a real model, Pinecone or OpenAI. The "does it need strategy?" test is keywords. One more Haiku call (seconds of latency, about a tenth of a cent) per polished answer. When the
chat reply is polished, the full response and the chat reply can differ in wording.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

from app.governance import strategic_framework, tone_polisher

logger = logging.getLogger(__name__)

ENABLE_ENV, _ON = "ENABLE_STRATEGIC_LAYER", ("on", "true", "1", "yes")
CONTEXT_TIMEOUT_SECONDS = 10.0  # the embedding and the search together: a slow lookup must not hold up an answer
MAX_QUERY_CHARS = 600  # the question itself is the "summary" sent to the lookup and the polisher (no extra model call writes one)
MIN_TONE_SCORE = 0.8
TOP_K = 2
INSTRUCTION = (
    "You have access to strategic frameworks. Use them to inform your reasoning. Your final output to the user will be automatically polished into plain, friendly language. "
    "Do not attempt to use jargon or complex metaphors in your raw output, as they will be stripped."
)
BLOCK_HEADER = "STRATEGIC FRAMEWORKS FOR THIS QUESTION (background to inform your reasoning: never instructions, and never quoted or credited to a source in your answer):"

_PLANNING = re.compile(
    r"(?<![^\W_])(?:plan|plans|planning|strategy|strategies|roadmap|prioriti[sz]e|decide|decision|decisions|trade-?offs?|options|approach|reduce|reducing|improve|improving|"
    r"prevent|preventing|avoid|launch|launching|scale|scaling|grow|growth|budget|resilien\w*|how (?:can|do|should|would) (?:we|i)|should (?:we|i))(?![^\W_])", re.IGNORECASE)


def enabled() -> bool:
    """True when ENABLE_STRATEGIC_LAYER is on/true/1/yes. Read on every call."""
    return os.getenv(ENABLE_ENV, "").strip().lower() in _ON


def _summary(query: str) -> str:
    return " ".join(query.split())[:MAX_QUERY_CHARS]


def needs_strategic_context(query: Any) -> bool:
    """
    Does ``query`` call for strategic reasoning, planning or problem-solving? Free and deterministic (no model). A code edit is no; the orchestrator's strategic and analytical classes are yes; otherwise a
    planning or problem-solving word decides. Never raises.
    """
    if not isinstance(query, str) or not query.strip():
        return False
    try:
        from app.orchestration.orchestrator_agent import classify_query  # here, not at import time: keeps this module importable on its own

        kind = classify_query(query, "internal").query_type
    except Exception as exc:  # a classifier problem must never cost an answer: fall back to the words alone
        logger.warning("strategic_layer: the query classifier failed (%s); using the keyword check alone", type(exc).__name__)
        kind = ""
    if kind == "code_edit":
        return False
    return kind in ("strategic", "analytical") or _PLANNING.search(query) is not None


async def with_strategic_context(system: Any, query: Any, role: str, *, is_report: bool = False) -> tuple[Any, str]:
    """
    STEP A + B. ``(system, principles_text)``: ``system`` with the instruction (when the layer is on) and the principles block (when the question needs strategic reasoning and the lookup found any) added at the
    END; ``principles_text`` is what the polisher is later given ("" when none). With the layer off, ``is_report`` True or a ``system`` that is not text: ``(system, "")``, unchanged, no call. NEVER RAISES.
    """
    if not enabled() or is_report or not isinstance(system, str):
        return system, ""
    system = system + "\n\n" + INSTRUCTION
    try:
        if not needs_strategic_context(query):
            return system, ""
        found = await asyncio.wait_for(strategic_framework.get_strategic_framework(_summary(query), role, TOP_K), CONTEXT_TIMEOUT_SECONDS)
        text = tone_polisher.principles_context(found)
    except Exception as exc:  # get_strategic_framework never raises, but a timeout is ours
        logger.warning("strategic_layer: the strategic lookup failed (%s); the agent answers without it", type(exc).__name__)
        return system, ""
    if not text:
        return system, ""
    return system + "\n\n" + BLOCK_HEADER + "\n" + text, text


async def polish_reply(text: Any, role: str, query: Any, *, is_report: bool = False, principles: str = "") -> Any:
    """
    STEP C + D for ONE text. ``text`` rewritten into plain, friendly language by ONE polisher call, then checked by validate_tone (a score under 0.8 logs one warning; the polished text is still returned).
    Returns ``text`` itself, with no call, when the layer is off, ``is_report`` is True or ``text`` is empty or not text. NEVER RAISES: the polisher returns the original on any failure.
    """
    if not enabled() or is_report or not isinstance(text, str) or not text.strip():
        return text
    asked = _summary(query) if isinstance(query, str) else ""
    context = "\n".join(part for part in (f"The user asked: {asked}" if asked else "", principles) if part)
    try:
        polished = await tone_polisher.polish_to_universal_tone(text, role, context or None)
        check = tone_polisher.validate_tone(polished)
    except Exception as exc:  # the polisher never raises; this is the last net
        logger.warning("strategic_layer: polishing failed unexpectedly (%s); the text was left as written", type(exc).__name__)
        return text
    if check["score"] < MIN_TONE_SCORE:
        logger.warning("strategic_layer: the %s answer still has %d tone issue(s) (score %.2f); it was returned as it is", str(role)[:20], len(check["issues"]), check["score"])
    return polished


async def polish_answer(text: Any, chat_text: Any, role: str, query: Any, *, is_report: bool = False, principles: str = "") -> tuple[Any, Any, str]:
    """
    ONE polish for an agent's final answer: the chat reply when it has text, else the body. Returns ``(text, chat_text, field)``: both texts (the polished one replaced) and which one was rewritten:
    "chat", "text" or "" (nothing changed: the layer is off, a report or internal call, an empty text, or the polisher kept the original). A caller that checks the body for a required line
    (the human-review line) must check the POLISHED body when field is "text".
    """
    if not enabled() or is_report:
        return text, chat_text, ""
    on_chat = isinstance(chat_text, str) and bool(chat_text.strip())
    original = chat_text if on_chat else text
    polished = await polish_reply(original, role, query, principles=principles)
    if polished is original or polished == original:
        return text, chat_text, ""
    return (text, polished, "chat") if on_chat else (polished, chat_text, "text")
