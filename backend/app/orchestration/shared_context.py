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
(governance.scoring.extract_confidence), the evidence it cites ([n] knowledge-base documents, [M#] memory notes, "general knowledge") and a "Recommendation for CEO review" flag. They are
TEXT-DERIVED: they say what the agent claimed, not whether the claim is true. The bands (High >= 75, Medium 50 to 74, Low < 50) are the memory controller's; a test pins that they agree.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import uuid
from typing import Any

from app.governance.scoring import extract_confidence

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


def epistemic_tags(text: Any) -> dict[str, Any]:
    """
    What an answer says about its own certainty (see the module note). Keys: confidence_pct (int 0-100 or None), confidence_band, evidence (a list drawn from
    "knowledge-base documents ([n])", "memory notes ([M#])", "general knowledge", or ["no sources cited"]) and flagged_for_ceo_review (bool). Never raises.
    """
    body = text if isinstance(text, str) else ""
    pct = extract_confidence(body)
    evidence = []
    if _DOCUMENT_CITE.search(body):
        evidence.append("knowledge-base documents ([n])")
    if _MEMORY_CITE.search(body):
        evidence.append("memory notes ([M#])")
    if _GENERAL_KNOWLEDGE.search(body):
        evidence.append("general knowledge")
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

