"""
The MEMORY CONTROLLER (shadow mode): the one place every memory read and write passes through. It decides, logs, and (only when switched to enforce) refuses.

WHAT IT SITS IN FRONT OF (nothing is replaced; each is called through, so every existing rule, bound and message still holds):
  * memory_tools     the executives' episodic memory (save_memory / search_memory: ExecutiveMemory + the Pinecone namespace "executive_memory").
  * strategy_store   the learning loop (ApprovedStrategies): what the CEO approved, recalled into the proposing agent's prompt, saved on approval.

THE SEVEN CALL SITES route here with unchanged signatures:
  with_memory(system, agent_role, query)   <- cao_agent, coo_agent, cmo_agent, cto_agent                     (read: past approvals into the prompt)
  handle(role, name, args, outcome)        <- exec_tools.handle_block (CAO, COO, CMO) and cto_agent's loop   (the two memory tools)
  save_approved_strategy(audit_id, actor)  <- api/authorization.py                                           (write: a CEO approval is remembered)

MODES (env MEMORY_CONTROLLER_MODE; anything unrecognised means shadow, never enforce):
  shadow   DEFAULT. Every gate is evaluated and the decision is LOGGED (AdminAuditLog action ``memory_decision``: the verdict, the reasons, the salience
           number; never the memory's text). Nothing is refused, filtered or held back because of a gate: behaviour is exactly as before.
  enforce  The gates act: a write below the salience floor or a near-duplicate is refused, a borderline write is saved on PROBATION (held back from readers),
           a read for an agent whose tier cannot use the store, or with nothing to search on, is not run, and archived, probation, orphaned, stale or
           low-score notes are not served.
  off      No gates and no decision log. Only the kill switch (below) still applies.

THE KILL SWITCH IS NOT SHADOWED (every mode, including off). A switched-off agent (AgentState.killedAt) neither reads nor writes memory, and if the kill state
cannot be read the answer is NO (fail closed, like the Orchestrator's executor). The check is memory_tools.switched_off, called inside memory_tools.handle, so it
holds even for a caller that skips the controller. One exception: save_approved_strategy records a CEO's decision, not the agent acting, so it is not switched off
(the approval and its record stand, as the learning loop has always done).

SOFT DELETE ONLY. ExecutiveMemory.status is active | probation | archived. archive() sets ``archived``; the controller issues no DELETE. (memory_tools still takes
back its own just-claimed row when a save fails halfway: that undoes a save that never completed, it does not remove a memory.) An archived memory's vector
stays in Pinecone (vector_db can only upsert and query); the read gate hides it by its Postgres status. Postgres is the source of truth.

WHAT SALIENCE IS: a transparent, deterministic heuristic over the text (rule words, a quantity with a unit, a stated reason, enough detail, minus routine-edit and
vague wording). It is NOT a model's judgement and cannot tell whether a lesson is TRUE. The thresholds are PROVISIONAL: shadow mode exists to measure them first.

NOT HERE, on purpose: arbitration between executives' conflicting memories (waits for the NovaCode conflict-detection review), a scheduler (nothing decays or is
consolidated), multi-tenant keys, and any change to the CEO's CONTINUOUS LEARNING directive in the prompts.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.agents import memory_tools, registry
from app.governance import db, strategy_store

logger = logging.getLogger(__name__)

MODE_ENV = "MEMORY_CONTROLLER_MODE"
MODES = ("off", "shadow", "enforce")
DEFAULT_MODE = "shadow"
STATUSES = ("active", "probation", "archived")
SERVED_STATUS = "active"

# The tier ladder, the same as app/orchestration/orchestrator_agent.TIER_HIERARCHY (a test pins that they agree).
TIER_LEVELS = {"free": 0, "pro": 1, "enterprise": 2, "consultation": 3, "internal": 4}

# ------------------------------------------------------------------------------------------------ THE POLICY TABLE
# Every number a gate uses is here: change a threshold in one place. PROVISIONAL until shadow mode has measured real traffic.
POLICY: dict[str, Any] = {
    # The lowest subscription tier that may use each kind of memory (docs: Tier 1 semantic only; Tier 2 adds episodic; Tier 3 adds epistemic and predictive).
    # The gate compares it with the AGENT's own min_tier in app/agents/registry (the call sites carry no end-user tier). Only "episodic" is wired today.
    "tiers": {"semantic": "free", "episodic": "pro", "epistemic": "enterprise", "predictive": "enterprise"},
    # WRITE gate. Salience below reject_below is not a durable memory; below probation_below it is saved but held back (status probation) until promoted.
    "write": {"reject_below": 0.30, "probation_below": 0.50, "near_duplicate_jaccard": 0.80, "dedup_window": 200},
    # READ gate. A question needs this many meaningful words to be worth a search; a hit below min_hit_score or older than max_age_days is not served
    # (max_age_days matches strategy_store.MAX_AGE_DAYS). Only an ACTIVE memory that has a Postgres row is served.
    "read": {"min_query_words": 2, "min_hit_score": 0.25, "max_age_days": 365},
    # SALIENCE content credit. The title's LENGTH is not scored. (It used to be: a title of 4+ words earned 0.10, so the same rule scored 0.55 under a 4-word title
    # and 0.45, probation, under a 2-word one.) The credit goes to what the INSIGHT says instead: nothing under min_word_count words, then specificity_weight scaled
    # by min(1, words / full_credit_words), so a 5-word rule and a 20-word rule earn the same. specificity_weight equals the old title bonus. The band thresholds
    # in "write" above are unchanged.
    "salience": {"min_word_count": 3, "full_credit_words": 5, "specificity_weight": 0.10},
    # Who may write, and who reviews what lands on probation. The COO's own memories go to the CEO (the COO never reviews itself, as elsewhere).
    # The CEO is a person: no salience floor, never held back.
    "roles": {
        "CAO": {"review": "coo", "bypass_salience": False},
        "CTO": {"review": "coo", "bypass_salience": False},
        "CMO": {"review": "coo", "bypass_salience": False},
        "COO": {"review": "ceo", "bypass_salience": False},
        "CEO": {"review": "none", "bypass_salience": True},
    },
}


# ------------------------------------------------------------------------------------------------ salience
_RULE_WORDS = re.compile(
    r"\b(must|never|always|do not|don't|should not|shouldn't|only when|whenever|means|because|requires?|rule|threshold|limit|incident|caused|"
    r"root cause|resolved|fixed by|lesson|stop|avoid|before|unless)\b", re.I)
_QUANTITY = re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:mg/l|mg|ppm|ppt|ppb|°c|°f|%|kg|g|ml|l|usd|days?|hours?|hrs?|weeks?|months?|ms|seconds?|minutes?|mins?)(?![a-z])", re.I)
_ROUTINE = re.compile(r"\b(typo|comment|whitespace|formatting|reformat|renamed?|indent(?:ation)?|spelling|lint|docstring|readme|trivial|routine|cosmetic|boilerplate)\b", re.I)
_VAGUE = re.compile(r"\b(something|stuff|things|maybe|might|perhaps|i think|probably|seems?|somehow)\b", re.I)
SALIENCE_BASE = 0.10


@dataclass
class Salience:
    score: float
    band: str  # reject | probation | active, against the policy thresholds
    features: dict[str, float] = field(default_factory=dict)


def _band(score: float) -> str:
    write = POLICY["write"]
    return "reject" if score < write["reject_below"] else "probation" if score < write["probation_below"] else "active"


def _specificity(insight: str) -> float:
    """Credit for how much the INSIGHT says, whatever the title: 0 under min_word_count words, then specificity_weight x min(1, words / full_credit_words)."""
    cfg = POLICY["salience"]
    words = len(insight.split())
    if words < cfg["min_word_count"]:
        return 0.0
    return round(cfg["specificity_weight"] * min(1.0, words / cfg["full_credit_words"]), 3)


def salience(title: str, insight: str, context: str = "") -> Salience:
    """A 0.0 to 1.0 score for 'is this a durable lesson?'. Pure: no database, no model. See the module note for what it is not."""
    title, insight, context = (str(x or "") for x in (title, insight, context))
    body = f"{title} {insight} {context}"
    n = len(insight.strip())
    rule_hits = len(_RULE_WORDS.findall(f"{title} {insight}"))
    features: dict[str, float] = {
        "base": SALIENCE_BASE,
        "detail": 0.20 if n >= 80 else 0.10 if n >= 30 else 0.0,
        "rule_language": 0.30 if rule_hits >= 2 else 0.25 if rule_hits == 1 else 0.0,
        "quantity": 0.20 if _QUANTITY.search(body) else 0.0,
        "reason_given": 0.15 if len(context.strip()) >= 20 else 0.0,
        "specific_content": _specificity(insight),  # was "specific_title" (title length): see POLICY["salience"]
        "routine_edit": -0.30 if _ROUTINE.search(f"{title} {insight}") else 0.0,
        "vague_wording": -0.15 if _VAGUE.search(f"{title} {insight}") else 0.0,
    }
    score = round(min(1.0, max(0.0, sum(features.values()))), 3)
    return Salience(score, _band(score), features)


def mode() -> str:
    """shadow (the default), enforce or off. Read at call time. Anything else is shadow: a typo can never switch enforcement ON."""
    value = os.getenv(MODE_ENV, "").strip().lower()
    return value if value in MODES else DEFAULT_MODE


# ------------------------------------------------------------------------------------------------ decisions
@dataclass
class WriteDecision:
    action: str  # accept | probation | reject
    salience: Salience | None = None
    reasons: list[str] = field(default_factory=list)
    review_by: str = "none"
    duplicate_of: str | None = None

    @property
    def would_block(self) -> bool:
        return self.action == "reject"


@dataclass
class ReadDecision:
    action: str  # allow | block
    reasons: list[str] = field(default_factory=list)

    @property
    def would_block(self) -> bool:
        return self.action == "block"


_PLAIN = {
    "low_salience": "it reads as routine or too vague to be a lasting lesson (no clear rule, quantity or reason)",
    "near_duplicate": "a near-identical lesson is already in memory",
    "unknown_role": "that role may not write memory",
    "tier": "this agent's tier does not include that memory",
    "no_query_words": "the question has too little to search on",
}


def _tier_ok(role: str, kind: str = "episodic") -> tuple[bool, str]:
    """(allowed, reason). The agent's own registry min_tier must reach the tier this kind of memory needs. Unknown agent or tier: no (fail closed)."""
    needed = TIER_LEVELS.get(POLICY["tiers"].get(kind, ""))
    role = str(role or "").lower()
    if needed is None or not registry.is_known(role):
        return False, "tier"
    have = TIER_LEVELS.get(registry.spec(role).min_tier)
    return (have is not None and have >= needed), "tier"


def decide_read(role: str, query: Any, kind: str = "episodic") -> ReadDecision:
    """The pre-search read gate: tier, then relevance (enough meaningful words to search on). Pure, no IO."""
    ok, reason = _tier_ok(role, kind)
    if not ok:
        return ReadDecision("block", [reason])
    if len(strategy_store.words(query if isinstance(query, str) else "")) < POLICY["read"]["min_query_words"]:
        return ReadDecision("block", ["no_query_words"])
    return ReadDecision("allow", [])


_TOKEN = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN.findall((text or "").lower()) if (t not in strategy_store._STOP and len(t) > 1) or t.isdigit()}


def jaccard(a: str, b: str) -> float:
    """Word-set overlap, 0.0 to 1.0: how alike two texts are. Explainable and free (no embedding is paid for)."""
    left, right = _tokens(a), _tokens(b)
    return (len(left & right) / len(left | right)) if (left or right) else 0.0


def _undefined_column(exc: BaseException) -> bool:
    first = exc.args[0] if exc.args else None
    return isinstance(first, dict) and first.get("C") == "42703"


def _recent_sync(limit: int) -> list[dict[str, Any]]:
    """The most recent memories that are not archived, any role. Works before the status migration is applied (then every row counts as live)."""
    live = 'SELECT "id","vectorId","title","insight" FROM "ExecutiveMemory" WHERE "status" <> \'archived\' ORDER BY "createdAt" DESC LIMIT %s'
    old = 'SELECT "id","vectorId","title","insight" FROM "ExecutiveMemory" ORDER BY "createdAt" DESC LIMIT %s'
    try:
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute(live, (limit,))
            return db.fetch_all(cur)
    except Exception as exc:
        if not _undefined_column(exc):
            raise
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(old, (limit,))
        return db.fetch_all(cur)


async def decide_write(role: str, title: Any, insight: Any, context: Any = "", *, check_duplicates: bool = True) -> WriteDecision:
    """
    The write gate: who may write, the tier, the salience score, then near-duplicates. NEVER raises (a gate that fails is logged and the write is accepted:
    a memory is never lost to the gate's own fault). An EXACT repeat is not a rejection here: memory_tools already answers it 'duplicate' by its unique vector id.
    """
    who = str(role or "").strip().upper()
    policy = POLICY["roles"].get(who)
    if policy is None:
        return WriteDecision("reject", None, ["unknown_role"])
    if who != "CEO":
        ok, reason = _tier_ok(who.lower())
        if not ok:
            return WriteDecision("reject", None, [reason])
    title_text, insight_text, context_text = (memory_tools._clean(x) for x in (title, insight, context))
    sal = salience(title_text, insight_text, context_text)
    action, reasons = "accept", []
    if not policy["bypass_salience"]:
        if sal.band == "reject":
            action, reasons = "reject", ["low_salience"]
        elif sal.band == "probation":
            action, reasons = "probation", ["moderate_salience"]
    duplicate_of = None
    if check_duplicates and db.is_configured():
        try:
            own_id = memory_tools.vector_id(who, title_text, insight_text)
            candidate = f"{title_text} {insight_text}"
            for row in await asyncio.wait_for(db.run(_recent_sync, POLICY["write"]["dedup_window"]), timeout=3.0):
                if row["vectorId"] == own_id:
                    reasons.append("exact_duplicate_handled_by_claim")  # memory_tools answers this one itself
                    continue
                if jaccard(candidate, f"{row['title']} {row['insight']}") >= POLICY["write"]["near_duplicate_jaccard"]:
                    duplicate_of = str(row["id"])
                    action, reasons = "reject", [r for r in reasons if r != "moderate_salience"] + ["near_duplicate"]
                    break
        except Exception as exc:
            reasons.append("dedup_unavailable")
            logger.warning("memory controller: the duplicate check is unavailable (%s); not blocking on it", type(exc).__name__)
    return WriteDecision(action, sal, reasons, policy["review"] if action == "probation" else "none", duplicate_of)


# ------------------------------------------------------------------------------------------------ judging the notes a search found (the read gate, after the search)
def _statuses_sync(vector_ids: list[str]) -> dict[str, str]:
    marks = ",".join(["%s"] * len(vector_ids))
    try:
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute(f'SELECT "vectorId","status" FROM "ExecutiveMemory" WHERE "vectorId" IN ({marks})', tuple(vector_ids))
            return {r["vectorId"]: r["status"] for r in db.fetch_all(cur)}
    except Exception as exc:
        if not _undefined_column(exc):
            raise
    with db.transaction() as conn:  # the status column is not there yet: every row that exists is live
        cur = conn.cursor()
        cur.execute(f'SELECT "vectorId" FROM "ExecutiveMemory" WHERE "vectorId" IN ({marks})', tuple(vector_ids))
        return {r["vectorId"]: SERVED_STATUS for r in db.fetch_all(cur)}


def _age_days(created_at: Any, now: datetime | None = None) -> float | None:
    try:
        when = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return ((now or datetime.now(timezone.utc).replace(tzinfo=None)) - when.replace(tzinfo=None)).total_seconds() / 86400.0


def judge_hit(hit: dict[str, Any], statuses: dict[str, str] | None, now: datetime | None = None) -> list[str]:
    """Why this note would NOT be served: orphan_vector (no Postgres row), archived or probation, low_score, stale. [] means serve it. statuses None = unknown."""
    reasons: list[str] = []
    if statuses is not None:
        status = statuses.get(str(hit.get("id", "")))
        if status is None:
            reasons.append("orphan_vector")
        elif status != SERVED_STATUS:
            reasons.append(status)
    if float(hit.get("score", 0.0) or 0.0) < POLICY["read"]["min_hit_score"]:
        reasons.append("low_score")
    age = _age_days(hit.get("created_at"), now)
    if age is not None and age > POLICY["read"]["max_age_days"]:
        reasons.append("stale")
    return reasons


class _Hooks(memory_tools.Hooks):
    """The hooks the controller installs on memory_tools for ONE call (a ContextVar, so another task never sees them). They record; only enforce drops notes."""

    def __init__(self, enforce: bool):
        self.enforce = enforce
        self.hit_reasons: list[list[str]] = []
        self.scores: list[float] = []
        self.dropped = 0
        self.status_known = True
        self.save_status = ""
        self.save_vector_id = ""

    async def on_hits(self, role: str, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        statuses: dict[str, str] | None = None
        if hits and db.is_configured():
            try:
                statuses = await asyncio.wait_for(db.run(_statuses_sync, [str(h.get("id", "")) for h in hits]), timeout=3.0)
            except Exception as exc:
                self.status_known = False
                logger.warning("memory controller: could not read the notes' statuses (%s); judging without that check", type(exc).__name__)
        kept = []
        for hit in hits:
            reasons = judge_hit(hit, statuses)
            self.hit_reasons.append(reasons)
            self.scores.append(round(float(hit.get("score", 0.0) or 0.0), 3))
            if reasons and self.enforce:
                self.dropped += 1
                continue
            kept.append(hit)
        return kept

    async def on_save(self, role: str, result: Any) -> None:
        self.save_status = str(getattr(result, "status", ""))
        self.save_vector_id = str(getattr(result, "vector_id", ""))


# ------------------------------------------------------------------------------------------------ the decision log (the memory_tools audit pattern: print, then best-effort AdminAuditLog behind a breaker)
LOG_TIMEOUT_SECONDS = 2.0
LOG_COOLDOWN_SECONDS = 60.0
LOG_ACTION = "memory_decision"
_log_skip_until = 0.0


def _reset_log_breaker() -> None:
    global _log_skip_until
    _log_skip_until = 0.0


def _log_sync(actor: str, target_type: str, target_id: str, entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
            (actor, LOG_ACTION, target_type, str(target_id or "")[:60], db.json_param(entry)))


async def _log(role: str, store: str, target_id: str, entry: dict[str, Any], persist: bool = True) -> None:
    """Print the decision and write it best-effort: the verdict and the reasons, never the text. A failed write opens a breaker so an answer never waits twice.
    ``persist=False`` keeps it to the console line (used for the learning-loop read that was allowed: one audit row per answer would be volume without information)."""
    global _log_skip_until
    flag = " BLOCKED" if entry.get("blocked") else " WOULD-BLOCK" if entry.get("would_block") else ""
    sal = f" salience={entry['salience']}" if entry.get("salience") is not None else ""
    # logger, not print: the "<ROLE> tools available" line must stay the FIRST console line of an answer (tests pin it, and Render's logs rely on it), and
    # with_memory runs before that line is written. strategy_store reports its recall the same way (logger.warning).
    logger.warning("memory controller [%s] %s/%s/%s: %s%s%s %s", entry.get("mode"), role, entry.get("op"), store, entry.get("decision"), flag, sal, ",".join(entry.get("reasons") or []))
    if not persist or not db.is_configured() or time.monotonic() < _log_skip_until:
        return
    target_type = "ExecutiveMemory" if store == "executive_memory" else "ApprovedStrategies"
    try:
        await asyncio.wait_for(db.run(_log_sync, f"ai_{role.lower()}", target_type, target_id, entry), timeout=LOG_TIMEOUT_SECONDS)
    except Exception as exc:
        _log_skip_until = time.monotonic() + LOG_COOLDOWN_SECONDS
        logger.error("memory controller: could not log a decision (%s); skipping the log for %.0f s", type(exc).__name__, LOG_COOLDOWN_SECONDS)


def _kill_entry(m: str, op: str, store: str, off: str) -> dict[str, Any]:
    reason = "kill_switch" if off == memory_tools.SWITCHED_OFF else "kill_state_unreadable"
    return {"mode": m, "op": op, "store": store, "decision": "block", "reasons": [reason], "would_block": True, "enforced": True, "blocked": True}


# ------------------------------------------------------------------------------------------------ call sites 1-4: the learning loop's read
async def with_memory(system: str, agent_role: str, query: str) -> tuple[str, int]:
    """strategy_store.with_memory, gated. Same signature and result, NEVER raises. The kill switch always applies; the other gates only act when enforcing."""
    m, role = mode(), str(agent_role or "").lower()
    off = await memory_tools.switched_off(role) if role else None
    if off:
        await _log(role, "approved_strategies", "", _kill_entry(m, "read", "approved_strategies", off))
        return system, 0
    if m == "off":
        return await strategy_store.with_memory(system, agent_role, query)
    decision = ReadDecision("allow")
    try:
        decision = decide_read(role, query)
    except Exception as exc:  # a broken gate never costs an answer its memory
        logger.error("memory controller: the read gate failed (%s); allowing", type(exc).__name__)
    entry: dict[str, Any] = {"mode": m, "op": "read", "store": "approved_strategies", "decision": decision.action, "reasons": decision.reasons,
                             "would_block": decision.would_block, "enforced": m == "enforce" and decision.would_block, "blocked": False}
    if entry["enforced"]:
        entry["blocked"] = True
        await _log(role, "approved_strategies", "", entry)
        return system, 0
    result = await strategy_store.with_memory(system, agent_role, query)
    entry["served"] = result[1]
    # Only a read that WOULD be blocked (for a real executive) is written to the audit table: that is the information. An allowed read happens on every answer
    # and is a console line only. (A role that is not an executive never reaches here in production, so it is not persisted either.)
    await _log(role, "approved_strategies", "", entry, persist=decision.would_block and registry.is_known(role))
    return result


# ------------------------------------------------------------------------------------------------ call site 7: the learning loop's write
def _audit_role_sync(audit_id: int) -> str | None:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "agentId" FROM "AgentAuditLog" WHERE "id"=%s', (audit_id,))
        rows = db.fetch_all(cur)
        return str(rows[0]["agentId"]) if rows else None


async def _audit_role(audit_id: int) -> str | None:
    if not db.is_configured():
        return None
    try:
        return await asyncio.wait_for(db.run(_audit_role_sync, audit_id), timeout=2.0)
    except Exception:
        return None


async def save_approved_strategy(audit_id: int, actor: str | None = None) -> str:
    """strategy_store.save_approved_strategy, logged. Same signature and result. A CEO approval is a human decision: the gates always accept it (module note)."""
    outcome = await strategy_store.save_approved_strategy(audit_id, actor)
    m = mode()
    if m != "off":
        try:
            role = await _audit_role(audit_id) or "unknown"
            await _log(role, "approved_strategies", str(audit_id), {"mode": m, "op": "write", "store": "approved_strategies", "decision": "accept",
                                                                    "reasons": ["human_approved"], "would_block": False, "enforced": False, "blocked": False,
                                                                    "outcome": outcome})
        except Exception as exc:
            logger.error("memory controller: could not log an approval's memory (%s)", type(exc).__name__)
    return outcome


# ------------------------------------------------------------------------------------------------ call sites 5-6: the two memory tools
def _read_gate(role: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The pure part of the read gate for the search tool: (entry fields, the message an enforced block would give)."""
    read = decide_read(role, args.get("query"))
    return ({"decision": read.action, "reasons": read.reasons, "would_block": read.would_block},
            "Memory was not searched: " + "; ".join(_PLAIN.get(r, r) for r in read.reasons) + ".")


async def handle(role: str, name: str, args: dict[str, Any], outcome: Any) -> tuple[str, bool, str, int | None]:
    """memory_tools.handle, gated. Same signature and result. An exception from memory_tools itself passes through untouched (the tool loop already handles it)."""
    m = mode()
    if role not in memory_tools.ROLES or name not in memory_tools.TOOL_NAMES or m == "off":
        return await memory_tools.handle(role, name, args, outcome)  # its own guards, and the kill switch, still apply
    saving = name == memory_tools.SAVE_TOOL
    op, target = ("write", "memory:save") if saving else ("read", "memory:search")
    off = await memory_tools.switched_off(role)
    if off:
        await _log(role, "executive_memory", "", _kill_entry(m, op, "executive_memory", off))
        return off, False, target, None
    enforce = m == "enforce"
    entry: dict[str, Any] = {"mode": m, "op": op, "store": "executive_memory", "blocked": False}
    write: WriteDecision | None = None
    gate_message = ""
    try:
        if saving:
            write = await decide_write(role, args.get("title"), args.get("insight"), args.get("context") or "")
            entry.update(decision=write.action, reasons=write.reasons, would_block=write.would_block, review_by=write.review_by,
                         salience=write.salience.score if write.salience else None, band=write.salience.band if write.salience else None,
                         duplicate_of=write.duplicate_of)
            gate_message = "Memory not saved: " + "; ".join(_PLAIN.get(r, r) for r in write.reasons) + ". Only a lasting rule, lesson or insight is kept."
        else:
            fields, gate_message = _read_gate(role, args)
            entry.update(fields)
    except Exception as exc:  # a broken gate never stops a memory tool
        logger.error("memory controller: the %s gate failed (%s); allowing", op, type(exc).__name__)
        entry.update(decision="accept" if saving else "allow", reasons=["gate_error"], would_block=False)
        write = None
    entry["enforced"] = enforce and bool(entry.get("would_block"))
    if entry["enforced"]:
        entry["blocked"] = True
        await _log(role, "executive_memory", "", entry)
        return gate_message, False, target, None
    hooks = _Hooks(enforce)
    token = memory_tools.set_hooks(hooks)
    try:
        result = await memory_tools.handle(role, name, args, outcome)
    finally:
        memory_tools.reset_hooks(token)
    entry["tool_ok"] = result[1]
    if saving:
        entry["outcome"] = hooks.save_status or None
        if enforce and write is not None and write.action == "probation" and hooks.save_status == "saved":
            held = await set_status(hooks.save_vector_id, "probation", f"ai_{role}", "held for review: moderate salience", by_vector_id=True)
            entry["held_on_probation"] = bool(held.get("ok"))
    else:
        entry.update(hits=len(hooks.scores), scores=hooks.scores, would_drop=sum(1 for r in hooks.hit_reasons if r), dropped=hooks.dropped,
                     hit_drops=[r for r in hooks.hit_reasons if r], status_known=hooks.status_known)
    await _log(role, "executive_memory", hooks.save_vector_id if saving else "", entry)
    return result


# ------------------------------------------------------------------------------------------------ the lifecycle: SOFT delete and promote (never a DELETE)
def _set_status_sync(key: str, by_vector_id: bool, status: str, actor: str, reason: str) -> dict[str, Any]:
    column = "vectorId" if by_vector_id else "id"
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT "id","vectorId","status" FROM "ExecutiveMemory" WHERE "{column}"=%s FOR UPDATE', (key,))
        rows = db.fetch_all(cur)
        if not rows:
            return {"ok": False, "reason": "not_found"}
        row = rows[0]
        if row["status"] == status:
            return {"ok": True, "changed": False, "previous": row["status"], "status": status}
        cur.execute('UPDATE "ExecutiveMemory" SET "status"=%s WHERE "id"=%s', (status, row["id"]))
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                    (actor, "memory_status_change", "ExecutiveMemory", str(row["vectorId"])[:60],
                     db.json_param({"from": row["status"], "to": status, "reason": reason[:200]})))
        return {"ok": True, "changed": True, "previous": row["status"], "status": status}


async def set_status(key: str, status: str, actor: str, reason: str = "", *, by_vector_id: bool = False) -> dict[str, Any]:
    """Move a memory between active, probation and archived. Never a DELETE. It needs an actor: the change goes on the audit record. Returns {ok, ...}; never raises."""
    if status not in STATUSES:
        return {"ok": False, "reason": "bad_status"}
    if not isinstance(actor, str) or not actor.strip():
        return {"ok": False, "reason": "actor_required"}
    if not db.is_configured():
        return {"ok": False, "reason": "database_not_configured"}
    try:
        return await db.run(_set_status_sync, str(key), by_vector_id, status, actor.strip(), str(reason or ""))
    except Exception as exc:
        logger.error("memory controller: could not set a memory's status (%s)", type(exc).__name__)
        return {"ok": False, "reason": "status_column_missing" if _undefined_column(exc) else "database_error"}


async def archive(key: str, actor: str, reason: str = "", *, by_vector_id: bool = False) -> dict[str, Any]:
    """SOFT delete: status becomes 'archived'. The row stays, the audit record says who and why, and (when enforcing) readers stop being served it."""
    return await set_status(key, "archived", actor, reason, by_vector_id=by_vector_id)


async def promote(key: str, actor: str, reason: str = "", *, by_vector_id: bool = False) -> dict[str, Any]:
    """Probation (or archived) back to 'active': the reviewer's decision (the COO, or the CEO for the COO's own memories: see POLICY['roles'])."""
    return await set_status(key, "active", actor, reason, by_vector_id=by_vector_id)


# ------------------------------------------------------------------------------------------------ the review queue: what is held on probation
HELD_STATUS = "probation"
HELD_LIMIT = 500  # the most rows one listing returns; ``total`` always says how many are held


class StatusColumnMissing(Exception):
    """ExecutiveMemory.status does not exist on this database yet (the add_executive_memory_status migration is not applied). That is NOT the same as 'nothing is held'."""


def _held_sync(limit: int) -> tuple[list[dict[str, Any]], int]:
    with db.transaction() as conn:
        cur = conn.cursor()
        try:
            cur.execute('SELECT COUNT(*) AS n FROM "ExecutiveMemory" WHERE "status" = %s', (HELD_STATUS,))
            total = int(db.fetch_all(cur)[0]["n"])
            cur.execute('SELECT "vectorId","role","title","insight","context","createdAt" FROM "ExecutiveMemory" WHERE "status" = %s '
                        'ORDER BY "createdAt","vectorId" LIMIT %s', (HELD_STATUS, limit))
        except Exception as exc:
            if _undefined_column(exc):
                raise StatusColumnMissing() from exc
            raise
        return db.fetch_all(cur), total


async def list_held(limit: int = HELD_LIMIT) -> tuple[list[dict[str, Any]], int]:
    """
    The memories on probation, oldest first (the review order), and how many are held in all. READ-ONLY: it runs SELECT statements and nothing else.

    ``salience_score`` is RECOMPUTED here from the stored text with the policy as it is NOW. The score the gate saw when it held the memory is in that
    memory's ``memory_decision`` audit row, and differs if the policy has changed since (the title-length fix did exactly that). ``review_by`` is who may promote
    it, from POLICY['roles']: the COO's promote_memory tool only accepts 'coo'. In SHADOW mode nothing is ever put on probation, so this is empty until
    MEMORY_CONTROLLER_MODE=enforce has held something. Raises StatusColumnMissing, or whatever the database raises.
    """
    rows, total = await db.run(_held_sync, max(1, min(int(limit), HELD_LIMIT)))
    items = []
    for row in rows:
        score = salience(row["title"], row["insight"], row["context"] or "")
        role = str(row["role"])
        items.append({"signature": row["vectorId"], "agent_name": role.lower(), "title": row["title"], "created_at": row["createdAt"],
                      "salience_score": score.score, "salience_band": score.band, "review_by": POLICY["roles"].get(role, {}).get("review", "unknown")})
    return items, total
