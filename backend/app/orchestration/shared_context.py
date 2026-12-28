"""
THE SHARED CONTEXT STORE (Phase 3 of the AI Orchestration Layer): the "whiteboard" one orchestration run's agents write their findings on and read each other's from.

    context = SharedContext(user_id, run_id)
    await context.write("cao", "disease_risk_factors", {...})     an agent stores a finding under a key
    await context.read("disease_risk_factors")                      any agent reads what another stored
    await context.get_all_findings()                                everything, structured, for the synthesizer

PRIVACY FIRST. One SharedContext is ONE tenant's ONE run: it is built with a ``user_id`` and an ``orchestration_run_id`` and keeps its data in the instance. There is no module-level
store, no registry and no singleton, so two runs (or two users) can never see each other's data: they hold different objects. The scope is checkable (``belongs_to``) and
the synthesizer refuses a context whose scope is not the one it was asked for. Reads return COPIES, so a reader cannot change what another agent wrote. ``clear()`` drops the data
when the run is done. The scope ids are never put in ``get_all_findings`` beyond the run id, and ``repr`` shows no values.

INTEGRITY. A key belongs to the agent that first wrote it: another agent writing the same key is refused (ContextWriteError), so one agent cannot overwrite another's finding. The
owner may update its own key. Values must be JSON data (they are stored as a JSON round trip), at most MAX_VALUE_CHARS each, and a run holds at most MAX_KEYS keys.

CONCURRENCY. Every method takes one ``asyncio.Lock``, so the coroutines of a run (the parallel sub-tasks) are serialised against each other and a write is never seen half done.
LIMIT: an asyncio.Lock protects coroutines on ONE event loop; it is not a lock between OS threads. The executor runs a whole plan on one loop, which is what it is for.

EPISTEMIC TAGS. ``epistemic_tags(text)`` reads what an agent's answer says about its own certainty, using only signals the repo already defines: the stated "Confidence: NN%"
(``stated_confidence`` below: a threshold such as "below 60%" is not a figure), the evidence it cites ([n] knowledge-base documents, [M#] memory notes, "general knowledge") and a "Recommendation for CEO review" flag. They are
TEXT-DERIVED: they say what the agent claimed, not whether the claim is true. The bands (High >= 75, Medium 50 to 74, Low < 50) are the memory controller's; a test pins that they agree.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import json
import re
import uuid
from typing import Any

MAX_KEYS = 64
MAX_VALUE_CHARS = 40_000
MAX_ID_CHARS = 200
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
BAND_HIGH, BAND_MEDIUM = 75, 50  # the memory controller's POLICY["epistemic"]["bands"] (pinned by a test)
GAPS_KEY = "plan.gaps"  # written by the executor (agent id EXECUTOR) when a sub-task did not complete, so the synthesizer can say what is missing
EXECUTOR = "executor"
RESERVED_PREFIX = "plan."  # keys an agent or a plan may not use: they belong to the executor


class ContextError(ValueError):
    """Base class: a bad use of the shared context."""


class ContextWriteError(ContextError):
    """A write that was refused: a bad key or value, a key owned by another agent, or the context is full."""


class ScopeError(ContextError):
    """A context used for a user or run it does not belong to."""


def valid_key(key: Any) -> bool:
    return isinstance(key, str) and _KEY.fullmatch(key) is not None


def confidence_band(pct: int | None) -> str:
    """High, Medium or Low from a whole-number confidence; 'unknown' when none was stated."""
    if pct is None:
        return "unknown"
    return "High" if pct >= BAND_HIGH else "Medium" if pct >= BAND_MEDIUM else "Low"


# ----------------------------------------------------------------------------------------------------------- epistemic tags
_DOCUMENT_CITE = re.compile(r"\[\d{1,3}\]")
_MEMORY_CITE = re.compile(r"\[M\d{1,3}\]")
_GENERAL_KNOWLEDGE = re.compile(r"(?i)\bgeneral knowledge\b")
_CEO_REVIEW = re.compile(r"(?i)recommendation for ceo review")

# A stated confidence is a figure the answer gives for ITSELF. governance.scoring.extract_confidence (the constitutional score's reader, left as it is) takes the first "confidence ... NN%" it sees, so an answer that opens
# "confidence is below 60% on the Vietnam numbers" and later says "overall confidence is about 65%" was recorded as 60: a threshold, not a figure, and a number that contradicted the answer's own text.
_CONFIDENCE_MENTION = re.compile(r"(?i)\bconfidence\b(?P<gap>[^.\n]{0,40}?)(?P<a>\d{1,3})\s*%|(?P<b>\d{1,3})\s*%\s*confiden")
_BOUND_BEFORE = re.compile(r"(?i)(?:\b(?:below|under|beneath|less than|lower than|above|over|exceeds?|exceeding|at least|at most|no more than|no less than|more than|beyond|up to)\s+(?:the\s+|a\s+|an\s+)?|[<>\u2264\u2265]=?\s*)$")
_BOUND_AFTER = re.compile(r"(?i)^\s*%\s*(?:line|threshold|bar|mark|cut-?off|floor|ceiling|minimum|maximum|limit)\b")
_OVERALL = re.compile(r"(?i)\b(?:overall|in total|headline|net)\b")
_SENTENCE_BREAK = re.compile(r"[.!?;\n]")


def stated_confidence(text: Any) -> int | None:
    """
    The confidence an answer states for itself, as a whole percentage, or None. A figure that is only a BOUND ("below 60%", "at least 70%", "the 60% line") is skipped. Of the figures left, one the
    answer calls OVERALL wins; otherwise the first. So "confidence is below 60% on X ... overall confidence is about 65%" is 65, and "Confidence: 60% for structure, but only 35% for figures" is 60 (the headline,
    as before). Pure; never raises.
    """
    body = text if isinstance(text, str) else ""
    first: int | None = None
    for found in _CONFIDENCE_MENTION.finditer(body):
        name = "a" if found.group("a") is not None else "b"
        value = int(found.group(name))
        if not 0 <= value <= 100:
            continue
        at, end = found.start(name), found.end(name)
        if _BOUND_BEFORE.search(body[max(0, at - 30):at]) or _BOUND_AFTER.match(body[end:end + 40]):
            continue
        lead = _SENTENCE_BREAK.split(body[max(0, found.start() - 25):found.start()])[-1]
        if _OVERALL.search(lead + (found.group("gap") or "")):
            return value
        if first is None:
            first = value
    return first


# A source the answer NAMES without a [n] marker: a link, "et al", an author-year (Boyd 2017), a "Source:" line, or an acronym with a publication (the SRAC biofloc publication). Narrow on purpose: a false
# "it cites a source" is as unfaithful as a false "it cites none". The knowledge-base footer is NOT one: it lists what was RETRIEVED, not what the answer relied on.
_NOT_A_YEAR_LABEL = "January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec|FY|Q[1-4]|H[12]"
_NAMED_SOURCE = re.compile(
    r"https?://\S+|\bwww\.\S+|\bet al\b"
    r"|\((?!(?:" + _NOT_A_YEAR_LABEL + r"|CAO|CMO|COO|CTO|CSO|CEO)\b)[A-Z][A-Za-z.'\-]{2,}(?:\s+(?:and|&)\s+[A-Z][A-Za-z.'\-]{2,})?(?:\s+et al\.?)?,?\s+(?:19|20)\d{2}[a-z]?\)"
    r"|^\W*[Ss]ources?\s*:\s*(?!(?:general knowledge|none|n/?a|no sources?)\b)\S"
    r"|\b(?!(?:CAO|CMO|COO|CTO|CSO|CEO|CFO)\b)[A-Z]{2,8}\b(?:\s+[A-Za-z\-]+){0,3}?\s+(?:[Pp]ublication|[Bb]ulletin|[Ff]act ?[Ss]heet|[Jj]ournal)\b",
    re.MULTILINE)


_FOOTER_CUT = re.compile(r"(?im)^\s*(?:-{3,}\s*)?knowledge base documents retrieved for this answer:.*\Z", re.DOTALL)  # what was RETRIEVED, not what the answer relied on


# Publications the knowledge base holds and the specialists name in their prose. A bare title cannot be told from any other capitalised phrase, so these are NAMED, not guessed at: add a journal here when a
# specialist cites one the check does not know. A DOI is a citation by itself. Both are in addition to _NAMED_SOURCE, which is unchanged.
KNOWN_PUBLICATIONS = ("Aquaculture Asia Pacific", "Responsible Seafood Advocate", "Global Seafood Alliance", "Global Aquaculture Advocate", "Reviews in Aquaculture", "Aquaculture International",
                      "Aquacultural Engineering", "Journal of the World Aquaculture Society", "World Aquaculture Society", "Frontiers in Marine Science")
_EXTRA_SOURCE = re.compile(r"\bdoi\s*:?\s*10\.\d{4,9}/\S+|\b10\.\d{4,9}/[^\s)\]]+|\b[\w\-]+\.(?:pdf|docx?)\b|\b(?:" + "|".join(re.escape(name) for name in KNOWN_PUBLICATIONS) + r")\b", re.IGNORECASE)

# "Boyd 2020", "Boyd (2020)", "per Boyd 2020", "Smith and Jones 2019": an author and a year. A capitalised word beside a year is NOT enough on its own ("Singapore 2024 trials", "March 2027", "Q3 2025",
# "Revenue 2025" are not citations) and a lone year never is, so the name must not be a month, a role label, a place or a business word, and the year must be from 1950 to this year (not "Demand 2030").
# A bracket round the year, a citing word before the name or a verb of reporting after the year is the evidence a plain "Boyd 2020" does not give, and it is what is asked for first; the bare form still counts,
# with the known risk that an unlisted capitalised word before a past year (for example "Overall 2024") reads as an author. The switch that matters is on the SYNTHESIZER side: a false "cites sources" is rewritten
# only for a specialist whose finding passes this check.
_CITE_CUE = r"(?i:per|see|from|after|via|following|according to|cf\.?|ref\.?|based on|citing|cited|reported by|reviewed by|in|by)\s+"
_CITE_VERB = r"(?i:reports?|reported|found|finds|shows?|showed|gives?|gave|states?|stated|estimates?|estimated|notes?|noted|measured|observed|says|said|puts?|suggests?|suggested|reviews?|reviewed|documents?|documented)"
_AUTHOR_YEAR = re.compile(r"\b(?P<cue>" + _CITE_CUE + r")?(?P<name>[A-Z][a-z]{2,}(?:-[A-Z][a-z]+)?)(?:\s+(?:and|&)\s+[A-Z][a-z]{2,})?(?:\s+et al\.?)?(?P<join>\s*\(\s*|\s*,\s*|\s+)"
                          r"(?P<year>(?:19[5-9]\d|20\d\d))[a-z]?(?P<close>\)?)(?P<verb>\s+" + _CITE_VERB + r"\b)?")
_NOT_AN_AUTHOR = frozenset(word.lower() for word in (
    "January February March April May June July August September October November December Jan Feb Mar Apr Jun Jul Aug Sep Sept Oct Nov Dec CAO CMO COO CTO CSO CEO CFO "
    "Vietnam Singapore Mekong Asia Asian China Chinese Thailand Indonesia Malaysia Philippines India Bangladesh Japan Korea Taiwan Africa Europe America Brazil Egypt Norway Chile Australia Delta Pacific "
    "Phase Year Tier Round Stage Cycle Version Fiscal Season Batch Budget Plan Quarter Revision Draft Revenue Demand Growth Costs Cost Sales Profit Prices Price Forecast Target Targets Capex Opex Margin Margins "
    "Expected Estimated Projected Planned Current Baseline Scenario Total Annual Average Peak Base Best Worst Overall Summer Winter Spring Autumn Monsoon Harvest Cohort Production Capacity Output").split())


def _author_year(body: str) -> bool:
    this_year = datetime.date.today().year
    for found in _AUTHOR_YEAR.finditer(body):
        if found.group("name").lower() in _NOT_AN_AUTHOR or int(found.group("year")) > this_year:
            continue
        return True
    return False


def named_source(text: Any) -> bool:
    """True when the text names a source without a [n] marker (see _NAMED_SOURCE, _EXTRA_SOURCE and _author_year). Pure; never raises."""
    body = _FOOTER_CUT.sub("", text if isinstance(text, str) else "")
    return bool(_NAMED_SOURCE.search(body) or _EXTRA_SOURCE.search(body)) or _author_year(body)


def cites_sources(text: Any) -> bool:
    """True when an answer cites at least one source: a [n] knowledge-base marker, a [M#] memory marker or a named source. \"general knowledge\" is not a source. Pure; never raises."""
    body = text if isinstance(text, str) else ""
    return bool(_DOCUMENT_CITE.search(body) or _MEMORY_CITE.search(body) or named_source(body))


_LENGTH_NOTICE = re.compile(r"(?im)^\s*\[response reached the length limit[^\]]*\]\s*$")
_REVIEW_TAIL = re.compile(r"(?mi)^[ \t>*_-]*recommendation for (?:human|ceo) review\s*:.*$")
_STRUCTURE_LINE = re.compile(r"^\s*(?:[-*\u2022]\s|\d{1,2}[.)]\s|#{1,6}\s|\|)")


def prose_body(text: Any) -> str:
    """An answer's own prose: without the retrieved-documents footer, the length-limit notice and the review lines the specialist's code appends AFTER the model's text. Pure; never raises."""
    body = _FOOTER_CUT.sub("", text if isinstance(text, str) else "")
    return _REVIEW_TAIL.sub("", _LENGTH_NOTICE.sub("", body)).rstrip()


def ends_abruptly(text: Any) -> bool:
    """
    True when an answer's own prose stops mid-sentence: it ends in an ellipsis, a comma, a dash, a slash or an ampersand, or its last line is running prose (not a list item, heading or table row) whose last
    character is a letter or a digit. A closing full stop, bracket, quote, colon, percent sign or markdown mark is an ending. CONSERVATIVE ON PURPOSE: a last bullet with no full stop is not called abrupt, because a
    false "cut off" is the very mistake the synthesizer is told never to make. A heuristic: the executor also asks that the answer be near its size limit. Pure; never raises.
    """
    body = prose_body(text)
    if not body:
        return False
    if body.endswith(("...", "\u2026")):
        return True
    last_line = body.splitlines()[-1]
    if body[-1] in ",-\u2013\u2014/&+":
        return len(last_line.strip()) > 1
    return body[-1].isalnum() and not _STRUCTURE_LINE.match(last_line) and len(last_line.strip()) >= 25


def epistemic_tags(text: Any) -> dict[str, Any]:
    """
    What an answer says about its own certainty (see the module note). Keys: confidence_pct (int 0-100 or None), confidence_band, evidence (a list drawn from
    "knowledge-base documents ([n])", "memory notes ([M#])", "general knowledge", "named publications or links", or ["no sources cited"]) and flagged_for_ceo_review (bool). Never raises.
    """
    body = text if isinstance(text, str) else ""
    pct = stated_confidence(body)
    evidence = []
    if _DOCUMENT_CITE.search(body):
        evidence.append("knowledge-base documents ([n])")
    if _MEMORY_CITE.search(body):
        evidence.append("memory notes ([M#])")
    if _GENERAL_KNOWLEDGE.search(body):
        evidence.append("general knowledge")
    if named_source(body):
        evidence.append("named publications or links")
    return {"confidence_pct": pct, "confidence_band": confidence_band(pct), "evidence": evidence or ["no sources cited"],
            "flagged_for_ceo_review": bool(_CEO_REVIEW.search(body))}


# ----------------------------------------------------------------------------------------------------------- the store
def new_run_id() -> str:
    return f"run-{uuid.uuid4().hex}"


def _clean_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_ID_CHARS:
        raise ScopeError(f"{what} must be a non-empty string of at most {MAX_ID_CHARS} characters")
    return value.strip()


def _as_json(value: Any) -> Any:
    """The value as plain JSON data (a round trip, so nothing live and nothing shared with the writer is kept). Raises ContextWriteError for what JSON cannot hold or is too big."""
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ContextWriteError(f"the value is not JSON data ({type(exc).__name__})") from None
    if len(text) > MAX_VALUE_CHARS:
        raise ContextWriteError(f"the value is {len(text)} characters; the limit is {MAX_VALUE_CHARS}")
    return json.loads(text)


class SharedContext:
    """One tenant's one orchestration run's whiteboard. See the module note for the privacy, integrity and concurrency rules."""

    def __init__(self, user_id: str, orchestration_run_id: str | None = None) -> None:
        self._user_id = _clean_id(user_id, "user_id")
        self._run_id = _clean_id(orchestration_run_id, "orchestration_run_id") if orchestration_run_id is not None else new_run_id()
        self._lock = asyncio.Lock()
        self._entries: dict[str, dict[str, Any]] = {}  # key -> {"agent_id", "value", "version", "seq"}
        self._seq = 0  # the order writes happened in (under the lock)

    # --- identity
    @property
    def orchestration_run_id(self) -> str:
        return self._run_id

    def belongs_to(self, user_id: Any, orchestration_run_id: Any) -> bool:
        """True only for the exact user AND run this context was made for."""
        return user_id == self._user_id and orchestration_run_id == self._run_id

    def __repr__(self) -> str:  # no id of the user and no values: a log line must not leak either
        return f"<SharedContext run={self._run_id} keys={len(self._entries)}>"

    # --- write
    async def write(self, agent_id: str, key: str, value: Any) -> None:
        """Store ``value`` under ``key`` for ``agent_id``. Raises ContextWriteError for a bad agent id, key or value, a key another agent owns, or a full context."""
        if not isinstance(agent_id, str) or not agent_id.strip() or len(agent_id) > MAX_ID_CHARS:
            raise ContextWriteError("agent_id must be a non-empty string")
        if not valid_key(key):
            raise ContextWriteError("the key must be 1 to 64 characters: letters, digits, and _ . : -, starting with a letter or digit")
        stored = _as_json(value)
        async with self._lock:
            current = self._entries.get(key)
            if current is not None and current["agent_id"] != agent_id:
                raise ContextWriteError(f"the key {key!r} was written by another agent; an agent cannot overwrite another's finding")
            if current is None and len(self._entries) >= MAX_KEYS:
                raise ContextWriteError(f"the context already holds {MAX_KEYS} keys")
            self._seq += 1
            self._entries[key] = {"agent_id": agent_id, "value": stored, "version": (current["version"] + 1) if current else 1, "seq": self._seq}

    def view_for(self, agent_id: str) -> "AgentContext":
        """The handle an AGENT is given: it can read anything on this run's whiteboard but can only write AS ITSELF (see AgentContext)."""
        return AgentContext(self, agent_id)

    # --- read
    async def read(self, key: str, default: Any = None) -> Any:
        """The value stored under ``key`` (a copy), or ``default`` when nothing is stored there."""
        async with self._lock:
            entry = self._entries.get(key) if isinstance(key, str) else None
            return copy.deepcopy(entry["value"]) if entry is not None else default

    async def read_entry(self, key: str) -> dict[str, Any] | None:
        """Like read, but with who wrote it: {"key", "agent_id", "value", "version"} (a copy), or None."""
        async with self._lock:
            entry = self._entries.get(key) if isinstance(key, str) else None
            return None if entry is None else {"key": key, "agent_id": entry["agent_id"], "value": copy.deepcopy(entry["value"]), "version": entry["version"]}

    async def read_from(self, agent_id: str) -> dict[str, Any]:
        """Every finding ``agent_id`` wrote, as {key: value} (copies), in the order first written."""
        async with self._lock:
            ordered = sorted(self._entries.items(), key=lambda kv: kv[1]["seq"])
            return {k: copy.deepcopy(e["value"]) for k, e in ordered if e["agent_id"] == agent_id}

    async def get_all_findings(self) -> dict[str, Any]:
        """
        Everything on the whiteboard, structured for the synthesizer (copies, plain JSON):
          orchestration_run_id  the run
          agents                the agents that wrote anything, in the order they first wrote
          findings              {agent_id: {key: value}}
          entries               [{key, agent_id, value, version}] in write order
          key_count
        """
        async with self._lock:
            ordered = sorted(self._entries.items(), key=lambda kv: kv[1]["seq"])
            findings: dict[str, dict[str, Any]] = {}
            for key, entry in ordered:
                findings.setdefault(entry["agent_id"], {})[key] = copy.deepcopy(entry["value"])
            return {
                "orchestration_run_id": self._run_id,
                "agents": list(findings),
                "findings": findings,
                "entries": [{"key": k, "agent_id": e["agent_id"], "value": copy.deepcopy(e["value"]), "version": e["version"]} for k, e in ordered],
                "key_count": len(ordered),
            }

    async def keys(self) -> list[str]:
        async with self._lock:
            return [k for k, _ in sorted(self._entries.items(), key=lambda kv: kv[1]["seq"])]

    async def clear(self) -> None:
        """Drop everything (the run is over). The context can be reused empty."""
        async with self._lock:
            self._entries.clear()


class AgentContext:
    """
    What ONE agent is handed: the run's whiteboard, with ``write`` fixed to that agent's own id. It can read everything on the board (that is the point) but cannot write as
    anybody else, so a finding's author is a fact the executor set, never something an agent (or a model's text) chose. It holds no data of its own.
    """

    def __init__(self, context: SharedContext, agent_id: str) -> None:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ContextWriteError("agent_id must be a non-empty string")
        self._context, self.agent_id = context, agent_id

    @property
    def orchestration_run_id(self) -> str:
        return self._context.orchestration_run_id

    async def write(self, key: str, value: Any) -> None:
        """Store ``value`` under ``key`` AS THIS AGENT. Refused if another agent already owns the key."""
        await self._context.write(self.agent_id, key, value)

    async def read(self, key: str, default: Any = None) -> Any:
        return await self._context.read(key, default)

    async def read_entry(self, key: str) -> dict[str, Any] | None:
        return await self._context.read_entry(key)

    async def read_from(self, agent_id: str) -> dict[str, Any]:
        return await self._context.read_from(agent_id)

    async def get_all_findings(self) -> dict[str, Any]:
        return await self._context.get_all_findings()

