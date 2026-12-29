"""
THE CODE LAW OF THE CHIEF OF STAFF'S SYNTHESIS (opt-in: ENABLE_DETERMINISTIC_SYNTHESIS, default OFF, read on every call; SYSTEM_MANUAL 8.17).

WHY. Prompt rules (R1 to R5, Z1 to Z6, S1 to S4) have not stopped the writer from smoothing a duty over ("a qualified aquatic veterinarian and an accredited laboratory" became "testing panels set by
veterinarian"), and the COO gate rejects that. So faithfulness for the parts that must be exact is no longer asked of the model: the model writes the narrative, CODE guarantees the constraints.

WHAT IT DOES, in order, on the model's text (all in code, no model call):
  1. enforce_constraints: every constraint sentence the specialists stated (constraint_sentences, the same sentences as the prompt's ledger) must be in the report with its specialist named. Each one that
     is not is appended, word for word, under CONSTRAINT_HEADING, before the closing "Recommendation for human review:" line. Nothing the model wrote is edited or removed.
  2. remove_false_cut_off_claims: a sentence that says a specialist's ANSWER was truncated, cut off or stopped mid-sentence is removed when that specialist's finding is NOT flagged cut off (not INCOMPLETE).
     The code-written evidence section still reports a real cut-off. Table rows and headings are never touched.
  3. the Safety Review (the immune check's own reason, written by code in chief_of_staff) is held to the same rule: a reason that calls an answer cut off is dropped for an answer that was not.

WHAT IT CANNOT DO. It matches words; it does not understand meaning. A constraint worded in a way the patterns do not know is not in the ledger, so it is not enforced (the ledger finds legal, licensing,
notification, compliance and qualification duties). A false "carried" would be the failure this exists to stop, so the test for "carried" is strict (the words in order, or a sentence with 90% of the content
words and every legal or qualification word, AND the specialist named nearby); a false "missing" only repeats a sentence. It never makes the report read better: appended sentences are a list.
"""

from __future__ import annotations

import os
import re
from typing import Any

DETERMINISTIC_ENV = "ENABLE_DETERMINISTIC_SYNTHESIS"
CONSTRAINT_HEADING = "### Mandatory Regulatory & Biological Constraints (Verbatim)"
MAX_ENFORCED = 20  # how many constraints code enforces (the prompt's ledger shows the same ones)
MAX_ENFORCED_SENTENCE_CHARS = 1200  # a sentence longer than this is cut at a word and marked [...]: a runaway sentence must not bloat the report
SIMILAR_COVERAGE = 0.9  # a report sentence carries a constraint when it has this share of its content words AND every legal or qualification word of it
AGENT_WINDOW_CHARS = 300  # the specialist must be NAMED within this many characters of the constraint, or it counts as missing (the gate wants the domain named)

_LEGAL = re.compile(r"(?i)\b(?:legal(?:ly)?|licen[cs]\w*|permit\w*|notifiab\w*|notif(?:y|ication)\w*|regulat\w*|statut\w*|complian\w*|mandatory|prohibit\w*|obligation\w*)")
# A QUALIFICATION duty ("need a qualified aquatic veterinarian and an accredited laboratory") has none of the words above, so the first ledger could never find it. It counts only when the sentence ALSO
# holds a requirement word, so "the vet visits weekly" is not a constraint.
_QUALIFIED = re.compile(r"(?i)\b(?:qualified|accredited|certified|certification|veterinar\w*|laborator\w*|authorit(?:y|ies)|approval|prerequisite)\b")
_REQUIRED = re.compile(r"(?i)\b(?:need|needs|needed|require|requires|required|requirement|must|only|cannot|shall)\b")
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_MARKUP = re.compile(r"[*_#`>|]+")
_WORDS = re.compile(r"[a-z0-9]+")
_STOP = frozenset("the and for with that this from are was were been being has have had not but its their there which when than then also into onto over under per any all each only more most some such can may might will would should could".split())
_REVIEW_LINE = re.compile(r"(?mi)^[ \t>*_-]*recommendation for human review\s*:.*$")


def enabled() -> bool:
    """True only when ENABLE_DETERMINISTIC_SYNTHESIS is on/true/1/yes. Read on every call, so the Render dashboard switches it at once."""
    return os.getenv(DETERMINISTIC_ENV, "").strip().lower() in ("on", "true", "1", "yes")


def say(what: str, **numbers: Any) -> None:
    """Print ONE line of the Chief of Staff's cognitive synthesis (logger.info never reaches Render): ``cos cognitive synthesis: <what> k=v ...``, labels and counts only. A no-op with the switch off. Never raises."""
    try:
        if enabled():
            print("cos cognitive synthesis: %s%s" % (what, "".join(" %s=%s" % (key, value) for key, value in numbers.items())), flush=True)
    except Exception:
        pass


# ----------------------------------------------------------------------------------------------------------- finding the constraints
def candidates(items: Any) -> list[tuple[str, str]]:
    """(AGENT, whole sentence) for every sentence in the findings that states a legal, licensing, notification or compliance duty, or a qualification requirement. The ORDER is the order code serves them:
    each specialist's strongest first, taken in turns across specialists (so one long answer cannot crowd another out of the first MAX_ENFORCED), each sentence once. Deterministic text matching: it finds
    the sentence, it does not judge it. Pure; never raises."""
    per_agent: dict[str, list[tuple[int, int, str]]] = {}
    seen: set[str] = set()
    position = 0
    try:
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            agent = str(item.get("agent") or "").upper()
            for piece in _SENTENCE.split(str(item.get("answer") or "")):
                position += 1
                text = " ".join(_MARKUP.sub(" ", piece).split())
                key = text.lower()
                if len(text) < 25 or key in seen:
                    continue
                legal, qualified = bool(_LEGAL.search(text)), bool(_QUALIFIED.search(text) and _REQUIRED.search(text))
                if not (legal or qualified):
                    continue
                seen.add(key)
                per_agent.setdefault(agent, []).append((-(2 * legal + qualified), position, text))
    except Exception:
        return []
    names, queues = list(per_agent), [sorted(rows) for rows in per_agent.values()]
    ordered: list[tuple[str, str]] = []
    while any(queues):
        for name, queue in zip(names, queues):
            if queue:
                ordered.append((name, queue.pop(0)[2]))
    return ordered


def constraint_sentences(items: Any) -> list[dict[str, str]]:
    """The constraints code ENFORCES: {agent, sentence (as it will be printed), match (the words to look for)}. Pure; never raises."""
    out = []
    for agent, text in candidates(items)[:MAX_ENFORCED]:
        cut = text if len(text) <= MAX_ENFORCED_SENTENCE_CHARS else text[:MAX_ENFORCED_SENTENCE_CHARS].rsplit(" ", 1)[0]
        out.append({"agent": agent, "sentence": text if cut == text else cut + " [...]", "match": cut})
    return out


# ----------------------------------------------------------------------------------------------------------- is it in the report?
def _plain(text: Any) -> str:
    return str(text).lower().replace("'", "").replace("\u2019", "")


def _norm(text: Any) -> str:
    return " " + " ".join(_WORDS.findall(_plain(text))) + " "


def _tokens(text: Any) -> set[str]:
    return {w for w in _WORDS.findall(_plain(text)) if len(w) >= 3 and w not in _STOP}


def is_carried(agent: str, match: str, report_norm: str, report_sentences: list[tuple[str, set[str]]]) -> bool:
    """Does the report carry this constraint with its specialist named beside it? (1) its words appear in the report in order (case, punctuation and markdown ignored); or (2) ONE report sentence has at
    least SIMILAR_COVERAGE of its content words and every legal or qualification word it holds. Either way the label must be within AGENT_WINDOW_CHARS. Strict on purpose. Pure."""
    who = " " + agent.lower() + " "
    key = _norm(match)
    start = report_norm.find(key) if key.strip() else -1
    if start >= 0:
        return who in report_norm[max(0, start - AGENT_WINDOW_CHARS): start + len(key) + AGENT_WINDOW_CHARS]
    wanted = _tokens(match)
    if len(wanted) < 3:
        return False
    keys = {w for pattern in (_LEGAL, _QUALIFIED) for found in pattern.finditer(match) for w in _WORDS.findall(_plain(found.group(0)))} & wanted
    for i, (_, tokens) in enumerate(report_sentences):
        if len(wanted & tokens) / len(wanted) >= SIMILAR_COVERAGE and keys <= tokens:
            if who in " ".join(norm for norm, _ in report_sentences[max(0, i - 1): i + 1]):
                return True
    return False


def check_constraints(report: str, items: Any) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """(carried, missing): each enforced constraint, split by whether the report carries it. Pure; never raises."""
    wanted = constraint_sentences(items)
    text = report if isinstance(report, str) else ""
    norm = _norm(text)
    sentences = [(_norm(piece), _tokens(piece)) for piece in _SENTENCE.split(text) if piece.strip()]
    carried, missing = [], []
    for entry in wanted:
        (carried if is_carried(entry["agent"], entry["match"], norm, sentences) else missing).append(entry)
    return carried, missing


def _insert_before_review(report: str, section: str) -> str:
    """The section just before the closing "Recommendation for human review:" line, which stays LAST (Clause 0); at the end when there is none."""
    found = list(_REVIEW_LINE.finditer(report))
    if not found:
        return report.rstrip() + "\n\n" + section
    at = found[-1].start()
    return report[:at].rstrip() + "\n\n" + section + "\n\n" + report[at:]


def enforce_constraints(report: str, items: Any) -> tuple[str, dict[str, Any] | None]:
    """
    THE CODE LAW. Every constraint the specialists stated must be in the report with its specialist named. For each that is not, code appends, before the closing review line, the section CONSTRAINT_HEADING
    with that specialist's own sentence word for word. Returns (the report, facts {ledger, present, appended, agents}); facts is None when the switch is off, the report is empty or anything went wrong (the
    report is then returned as it was). With every constraint carried the report comes back UNCHANGED. Running it twice appends nothing the second time. NEVER RAISES.
    """
    if not enabled() or not isinstance(report, str) or not report.strip():
        return report, None
    try:
        carried, missing = check_constraints(report, items)
        facts = {"ledger": len(carried) + len(missing), "present": len(carried), "appended": len(missing), "agents": sorted({entry["agent"] for entry in missing})}
        if not missing:
            return report, facts
        lines = [CONSTRAINT_HEADING, "These sentences are copied word for word, by code, from the specialists' own answers, because the report above did not carry them in the specialists' own words. Each is that specialist's statement.", ""]
        lines += [f"- {entry['agent']}: {entry['sentence']}" for entry in missing]
        return _insert_before_review(report, "\n".join(lines)), facts
    except Exception:
        return report, None


# ----------------------------------------------------------------------------------------------------------- a false "cut off"
# The patterns are assembled from small pieces so that no quote character sits inside a pattern string.
_ANS = r"(?:answers?|findings?|responses?|repl(?:y|ies)|outputs?|analys[ie]s|text|assessments?)"
_CUT = r"(?:truncated|cut\s+off|cut\s+short|incomplete|unfinished|mid-?sentence)"
_APOS = chr(39) + chr(0x2019)
_POSS = "(?:[" + _APOS + "]s)?"
_AS_SHOWN = r"(?:\s+as\s+(?:shown|provided|given))?"
_IS = r"(?:is|was|were|are|appears?|seems?|looks?|got|been|being|remains?)"
_STOPS = r"(?:stops?|ends?|breaks?\s+off|trails?\s+off|cuts?\s+off)"
_WHERE = r"(?:mid\b|mid-|abruptly|partway|part\s+way|in\s+the\s+middle|during\b)"
# A claim that an ANSWER was cut off: "the CTO answer is truncated", "the CTO text as shown stops during ...", or the word mid-sentence. NOT "a truncated cold chain" or "incomplete data": the subject must be the answer.
_CUT_CLAIM = re.compile(
    r"\b" + _ANS + _POSS + r"\b" + _AS_SHOWN + r"(?:\s+\S+){0,3}?\s+" + _IS + r"\s+(?:\w+\s+){0,2}?" + _CUT
    + r"|\b" + _ANS + r"\b" + _AS_SHOWN + r"\s+" + _STOPS + r"\s+" + _WHERE
    + r"|\bmid-?sentence\b", re.IGNORECASE)
_CUT_REASON = re.compile(r"(?i)truncat|cut\s+off|cut\s+short|mid-?sentence|incomplete|unfinished")
_AGENT_NAME = re.compile(r"\b(CAO|CMO|COO|CTO|CSO)\b")  # CAPITALS only: the English word coo is never an agent


def claims_cut_off(sentence: str) -> bool:
    """True when a sentence says a specialist's ANSWER was cut off (see _CUT_CLAIM). Pure."""
    return isinstance(sentence, str) and bool(_CUT_CLAIM.search(sentence))


def reason_claims_cut_off(reason: str) -> bool:
    """True when a short reason (the immune check's, about ONE answer) describes a cut-off or incomplete answer. Looser than claims_cut_off: a reason is about the answer by definition. Pure."""
    return isinstance(reason, str) and bool(_CUT_REASON.search(reason))


def cut_off_agents(items: Any) -> set[str]:
    """The specialists whose finding IS flagged cut off (INCOMPLETE): the only ones a report may say that about. Pure; never raises."""
    try:
        return {str(i.get("agent") or "").upper() for i in items if isinstance(i, dict) and i.get("truncated")}
    except Exception:
        return set()


def remove_false_cut_off_claims(text: str, items: Any, drop_sentences: Any) -> tuple[str, int]:
    """(``text`` without each sentence that says a specialist's answer was cut off when its finding is NOT flagged, how many went). A sentence about a flagged specialist stays; so does one that names no
    specialist while some finding IS flagged. ``drop_sentences`` is synthesizer._drop_sentences (it never touches a table row or a heading). Never raises."""
    if not enabled() or not isinstance(text, str):
        return text, 0
    flagged = cut_off_agents(items)

    def false_claim(piece: str) -> bool:
        if not claims_cut_off(piece):
            return False
        named = set(_AGENT_NAME.findall(piece))
        return not (named & flagged) if named else not flagged

    try:
        return drop_sentences(text, false_claim, quotes_matter=False)
    except Exception:
        return text, 0
