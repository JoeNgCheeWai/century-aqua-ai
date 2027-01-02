"""
The MEMORY CONTROLLER (shadow mode): the one place every memory read and write passes through. It decides, logs, and (only when switched to enforce) refuses.

WHAT IT SITS IN FRONT OF (nothing is replaced; each is called through, so every existing rule, bound and message still holds):
  * memory_tools     the executives' episodic memory (save_memory / search_memory: ExecutiveMemory + the Pinecone namespace "executive_memory").
  * strategy_store   the learning loop (ApprovedStrategies): what the CEO approved, recalled into the proposing agent's prompt, saved on approval.

THE SEVEN CALL SITES route here with unchanged signatures:
  with_memory(system, agent_role, query)   <- cao_agent, coo_agent, cmo_agent, cto_agent                     (read: past approvals into the prompt)
  handle(role, name, args, outcome)        <- exec_tools.handle_block (CAO, COO, CMO), cto_agent's loop and cso_agent's loop   (the two memory tools)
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

CONSOLIDATION AND CALIBRATION (the end of this file): consolidate() merges similar PROBATION memories into one active memory and archives the raw episodes (never a
delete); calibrate() / calibrate_for_audit() count a person's approvals and rejections on the memories they bear on (ExecutiveMemory.calibrationScore). Neither runs
on a timer: consolidation runs when the COO generates its audit report or calls consolidate_memories; calibration runs when a person decides a request.

NOT HERE, on purpose: arbitration between executives' conflicting memories (waits for the NovaCode conflict-detection review), a scheduler (nothing decays, and
nothing runs on a timer), multi-tenant keys, and any change to the CEO's CONTINUOUS LEARNING directive in the prompts.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.agents import memory_tools, registry
from app.governance import db, strategy_store
from app.memory import handles
from app.shared.constants import TIER_HIERARCHY
from app.shared.utils import naive_utc

logger = logging.getLogger(__name__)

MODE_ENV = "MEMORY_CONTROLLER_MODE"
MODES = ("off", "shadow", "enforce")
DEFAULT_MODE = "shadow"
STATUSES = ("active", "probation", "archived")
SERVED_STATUS = "active"

# The tier ladder: ONE definition, app/shared/constants.TIER_HIERARCHY, kept here under its old name (a test pins that it agrees with orchestrator_agent.TIER_HIERARCHY).
TIER_LEVELS = TIER_HIERARCHY

# ------------------------------------------------------------------------------------------------ THE POLICY TABLE
# Every number a gate uses is here: change a threshold in one place. PROVISIONAL until shadow mode has measured real traffic.
POLICY: dict[str, Any] = {
    # The lowest subscription tier that may use each kind of memory (docs: Tier 1 semantic only; Tier 2 adds episodic; Tier 3 adds epistemic and predictive).
    # The gate compares it with the END USER's tier when the call carries one (outcome.user_tier, or the tier the agent set for this request), and otherwise with the AGENT's
    # own min_tier in app/agents/registry (see _tier_ok). Only "episodic" is wired today.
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
    # CALIBRATION: a decision moves a memory's counter by +/- step, kept within min..max. An approved or rejected request is tied to the ACTIVE memories of the same role
    # whose words it covers: at least min_shared of the memory's words AND at least min_coverage of them appear in the request (at most max_memories, best first).
    "calibration": {"step": 1, "min": -10, "max": 10, "min_shared": 3, "min_coverage": 0.5, "max_memories": 3, "candidates": 200},
    # CONSOLIDATION: probation memories of one role whose title+insight word sets overlap (Jaccard) by at least min_jaccard are one cluster (a chain counts);
    # a cluster of at least min_cluster is merged into one active memory. At most max_clusters per run (each merge embeds and stores one new memory, so it costs a call).
    "consolidate": {"min_jaccard": 0.50, "min_cluster": 2, "max_clusters": 5},
    # EPISTEMIC MEMORY (confidence(), below): how far to trust a note. confidence = source weight x recency x verification x usage, held between 0.0 and cap.
    # recency halves every half_life_days of the source type (counted from the later of the note's creation and its last verification) and never falls below recency_floor.
    # usage moves with the human calibration counter and is clamped, so approvals nudge confidence and can never dominate it. A source type that is missing or
    # unknown counts as default_source. bands are on the 0-100 figure. PROVISIONAL, like every number here: shadow data should set them.
    "epistemic": {
        "sources": {
            "peer_reviewed": {"weight": 0.95, "half_life_days": 1080},
            "industry_report": {"weight": 0.75, "half_life_days": 540},
            "document": {"weight": 0.65, "half_life_days": 360},
            "blog": {"weight": 0.40, "half_life_days": 180},
            "system_observation": {"weight": 0.80, "half_life_days": 120},
            "user_interaction": {"weight": 0.60, "half_life_days": 90},
            "external_api": {"weight": 0.50, "half_life_days": 180},
        },
        "default_source": "user_interaction",
        "recency_floor": 0.30,
        "verification": {"unverified": 0.8, "verified": 1.0, "disputed": 0.4},
        "usage": {"per_point": 0.03, "min": 0.7, "max": 1.3},
        "cap": 0.99,
        "bands": {"high": 75, "medium": 50},
    },
    # Who may write, and who reviews what lands on probation. The COO's own memories go to the CEO (the COO never reviews itself, as elsewhere).
    # The CEO is a person: no salience floor, never held back.
    # ``escalate_to`` (B-079, the CSO): the COO reviews first but may NOT promote or merge the note itself. It records an escalation (AdminAuditLog action
    # cso_note_escalated_to_ceo) and the CEO decides, because a CSO note can shape a scientific answer. It adds a key; no gate reads it (decide_write reads ``review`` only).
    "roles": {
        "CAO": {"review": "coo", "bypass_salience": False},
        "CTO": {"review": "coo", "bypass_salience": False},
        "CMO": {"review": "coo", "bypass_salience": False},
        "CSO": {"review": "coo", "escalate_to": "ceo", "bypass_salience": False},
        "COO": {"review": "ceo", "bypass_salience": False},
        "CEO": {"review": "none", "bypass_salience": True},
    },
}


# ------------------------------------------------------------------------------------------------ salience
_RULE_WORDS = re.compile(
    r"\b(must|never|always|do not|don't|should not|shouldn't|only when|whenever|means|because|requires?|rule|threshold|limit|incident|caused|"
    r"root cause|resolved|fixed by|lesson|stop|avoid|before|unless)\b", re.I)
_QUANTITY = re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:mg/l|mg|ppm|ppt|ppb|Â°c|Â°f|%|kg|g|ml|l|usd|days?|hours?|hrs?|weeks?|months?|ms|seconds?|minutes?|mins?)(?![a-z])", re.I)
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
    scope: str = ""  # whose notes an ALLOWED read may see (B-054): "user+pool" (the caller's own and the shared pool) or "pool" (the shared pool only); "" when blocked

    @property
    def would_block(self) -> bool:
        return self.action == "block"


_PLAIN = {
    "low_salience": "it reads as routine or too vague to be a lasting lesson (no clear rule, quantity or reason)",
    "near_duplicate": "a near-identical lesson is already in memory",
    "unknown_role": "that role may not write memory",
    "tier": "this agent's tier does not include that memory",
    "no_query_words": "the question has too little to search on",
    "no_user": "there is no signed-in user, and on this tier memory is kept per user (a lesson saved now would be shared with every user)",
}


def user_tier_level(user_tier: Any) -> int | None:
    """
    The rank of the END USER's subscription tier, or None when no tier was given at all (None, or blank text): the caller then falls back to the agent's own min_tier.
    A tier that WAS given but is not one we know (a typo, 'platinum', a number) is 'free' (rank 0): it fails closed and can never unlock a memory.
    """
    if user_tier is None or (isinstance(user_tier, str) and not user_tier.strip()):
        return None
    name = user_tier.strip().lower() if isinstance(user_tier, str) else ""
    return TIER_LEVELS.get(name, TIER_LEVELS["free"])


def _tier_ok(role: str, kind: str = "episodic", user_tier: Any = None) -> tuple[bool, str]:
    """
    (allowed, reason). The tier the END USER pays for must reach the tier this kind of memory needs (POLICY["tiers"]). Unknown agent, kind or tier: no (fail closed).
    With NO user tier given (a caller that carries none: the CTO and CMO endpoints pass one only for the internal tier, cross-checks and consultations pass none) the
    check falls back to what it always was: the agent's own registry min_tier. The agent must be a known executive either way.
    """
    needed = TIER_LEVELS.get(POLICY["tiers"].get(kind, ""))
    role = str(role or "").lower()
    if needed is None or not registry.is_known(role):
        return False, "tier"
    have = user_tier_level(user_tier)
    if have is None:
        have = TIER_LEVELS.get(registry.spec(role).min_tier)
    return (have is not None and have >= needed), "tier"


def decide_read(role: str, query: Any, kind: str = "episodic", *, user_tier: Any = None, user_id: str | None = None) -> ReadDecision:
    """
    The pre-search read gate: tier (the user's, else the agent's), then relevance (enough meaningful words to search on). Pure, no IO.
    ``user_id`` (B-054) decides the SCOPE of an allowed read, it never blocks one: a known user reads their own notes plus the shared pool ("user+pool"); no user (None, blank,
    'unknown', 'pool') reads the pool only ("pool"). Refusing such a caller would take the shared executive memory away from every anonymous call, so the safe default is the pool.
    """
    ok, reason = _tier_ok(role, kind, user_tier)
    if not ok:
        return ReadDecision("block", [reason])
    if len(strategy_store.words(query if isinstance(query, str) else "")) < POLICY["read"]["min_query_words"]:
        return ReadDecision("block", ["no_query_words"])
    return ReadDecision("allow", [], "user+pool" if memory_tools.owner_for(user_id, user_tier) else "pool")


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


def _recent_sync(limit: int, owner_id: str | None = None) -> list[dict[str, Any]]:
    """
    The most recent memories that are not archived, any role, of ONE owner (B-054): ``owner_id`` is a user's id, or None for the shared pool (ownerId NULL). The duplicate check reads
    only the rows its own save could collide with, so one user's lesson is never a 'near-duplicate' of another user's (a false positive that would also tell the second user
    that a lesson they cannot see exists). Works before the status migration is applied (then every row counts as live). Before the ownerId migration every row is the pool's, so
    a pool read falls back to the unscoped queries; a USER read cannot be scoped there and raises (the caller treats that as 'duplicate check unavailable' and the save itself
    fails on the missing column).
    """
    scope, scope_args = ('AND "ownerId" = %s', (owner_id,)) if owner_id else ('AND "ownerId" IS NULL', ())
    live = f'SELECT "id","vectorId","title","insight" FROM "ExecutiveMemory" WHERE "status" <> \'archived\' {scope} ORDER BY "createdAt" DESC LIMIT %s'
    plain = 'SELECT "id","vectorId","title","insight" FROM "ExecutiveMemory" WHERE "status" <> \'archived\' ORDER BY "createdAt" DESC LIMIT %s'
    old = 'SELECT "id","vectorId","title","insight" FROM "ExecutiveMemory" ORDER BY "createdAt" DESC LIMIT %s'
    attempts = [(live, (*scope_args, limit))]
    if not owner_id:
        attempts += [(plain, (limit,)), (old, (limit,))]
    missing: Exception | None = None
    for sql, params in attempts:
        try:
            with db.transaction() as conn:
                cur = conn.cursor()
                cur.execute(sql, params)
                return db.fetch_all(cur)
        except Exception as exc:
            if not _undefined_column(exc):
                raise
            missing = exc
    raise missing  # type: ignore[misc]  # attempts is never empty, so a column error was seen


async def decide_write(role: str, title: Any, insight: Any, context: Any = "", *, check_duplicates: bool = True, user_tier: Any = None, user_id: str | None = None) -> WriteDecision:
    """
    The write gate: who may write, the tier (the end user's, else the agent's), whose memory it is, the salience score, then near-duplicates. NEVER raises (a gate that fails is
    logged and the write is accepted: a memory is never lost to the gate's own fault). An EXACT repeat is not a rejection here: memory_tools already answers it 'duplicate' by its
    unique vector id.
    ``user_id`` (B-054): the user the memory would belong to. On a tier that keeps memory per user (memory_tools.isolates) a write with no signed-in user is refused ('no_user'):
    it would land in the shared pool and be read by every user. The near-duplicate check looks only at this owner's own rows (the pool's, with no user).
    """
    who = str(role or "").strip().upper()
    policy = POLICY["roles"].get(who)
    if policy is None:
        return WriteDecision("reject", None, ["unknown_role"])
    owner = memory_tools.owner_for(user_id, user_tier)
    if who != "CEO":
        ok, reason = _tier_ok(who.lower(), "episodic", user_tier)
        if not ok:
            return WriteDecision("reject", None, [reason])
        if owner is None and memory_tools.isolates(user_tier):
            return WriteDecision("reject", None, ["no_user"])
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
            own_id = memory_tools.vector_id(who, title_text, insight_text, owner)
            candidate = f"{title_text} {insight_text}"
            for row in await asyncio.wait_for(db.run(_recent_sync, POLICY["write"]["dedup_window"], owner), timeout=3.0):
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


# ------------------------------------------------------------------------------------------------ EPISTEMIC MEMORY: how far to trust a note
# confidence = source weight x recency x verification x usage, held between 0.0 and POLICY["epistemic"]["cap"] (0.99: nothing a model remembers is certain).
#   source weight   how reliable that KIND of source is (peer reviewed beats a chat remark).
#   recency         0.5 ** (age / half-life of the source type), never below the floor. Age counts from the later of the note's creation and its last verification by a
#                   person. Computed when a note is READ, never stored: nothing runs on a timer here, so a stored figure would go stale. An unknown date gets the floor.
#   verification    ExecutiveMemory.reliability: unverified 0.8, verified 1.0, disputed 0.4. This is NOT the lifecycle (status: active / probation / archived).
#   usage           1 + 0.03 x calibrationScore, clamped to 0.7..1.3: how often a person agreed with strategies this note bore on. A nudge, never the main term.
# A source type that is missing or unknown counts as POLICY["epistemic"]["default_source"] (user_interaction): never trusted more than a chat remark.
def source_rules(source_type: Any) -> dict[str, float]:
    """{weight, half_life_days} for a source type; an unknown or missing one gets the default source's."""
    cfg = POLICY["epistemic"]
    return cfg["sources"].get(str(source_type or ""), cfg["sources"][cfg["default_source"]])


def recency(source_type: Any, created_at: Any, last_verified_at: Any = None, now: Any = None) -> float:
    """The recency factor, floor..1.0: halves every half-life of the source type, counted from the later of created_at and last_verified_at."""
    floor = POLICY["epistemic"]["recency_floor"]
    dates = [d for d in (naive_utc(created_at), naive_utc(last_verified_at)) if d is not None]
    if not dates:
        return floor  # an age nobody can read is not rewarded
    present = naive_utc(now) if now is not None else datetime.now(timezone.utc).replace(tzinfo=None)
    age_days = max(0.0, (present - max(dates)).total_seconds() / 86400.0) if present is not None else 0.0
    return max(floor, 0.5 ** (age_days / source_rules(source_type)["half_life_days"]))


def usage_factor(calibration_score: Any) -> float:
    """The usage factor: 1 + per_point x calibrationScore, clamped to the configured min..max (0.7..1.3). A missing or unreadable score counts as 0."""
    cfg = POLICY["epistemic"]["usage"]
    try:
        score = int(calibration_score or 0)
    except (TypeError, ValueError):
        score = 0
    return max(cfg["min"], min(cfg["max"], 1 + cfg["per_point"] * score))


def confidence(row: dict[str, Any], now: Any = None) -> float:
    """
    How far to trust ONE memory, 0.0 to the cap (0.99). PURE: no database, no model. ``row`` is an ExecutiveMemory row (or any dict with the same keys: sourceType, reliability,
    createdAt, lastVerifiedAt, calibrationScore); a missing key takes its default (user_interaction, unverified, no calibration). It says how far to TRUST the note, not that it is true.
    """
    cfg = POLICY["epistemic"]
    verification = cfg["verification"].get(str(row.get("reliability") or "unverified"), cfg["verification"]["unverified"])
    value = (source_rules(row.get("sourceType"))["weight"] * recency(row.get("sourceType"), row.get("createdAt"), row.get("lastVerifiedAt"), now)
             * verification * usage_factor(row.get("calibrationScore")))
    return round(max(0.0, min(cfg["cap"], value)), 4)


def confidence_pct(value: float | None) -> int | None:
    """The whole-number 0-100 figure shown to people and models (half rounds up), or None when there is no confidence. The bands are cut from THIS number."""
    return None if value is None else int(math.floor(value * 100 + 0.5))


def confidence_band(pct: int | None) -> str:
    """High, Medium or Low from the whole-number figure (POLICY bands: High at 75 and above, Medium at 50 and above); 'unknown' when there is none."""
    if pct is None:
        return "unknown"
    bands = POLICY["epistemic"]["bands"]
    return "High" if pct >= bands["high"] else "Medium" if pct >= bands["medium"] else "Low"


# What a search reads about the notes it found. The first form needs the add_epistemic_memory_fields migration; without it (Postgres 42703) the second form reads what always
# existed and the missing fields take their defaults, so a search never fails on a missing migration. Recall and citation counts are written by their own statements below.
_EPISTEMIC_COLUMNS = '"id","vectorId","createdAt","calibrationScore","sourceType","reliability","lastVerifiedAt","recallCount","citationCount"'


def _epistemic_sync(vector_ids: list[str]) -> dict[str, dict[str, Any]]:
    marks = ",".join(["%s"] * len(vector_ids))
    try:
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute(f'SELECT {_EPISTEMIC_COLUMNS} FROM "ExecutiveMemory" WHERE "vectorId" IN ({marks})', tuple(vector_ids))
            return {r["vectorId"]: r for r in db.fetch_all(cur)}
    except Exception as exc:
        if not _undefined_column(exc):
            raise
    try:
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute(f'SELECT "id","vectorId","createdAt","calibrationScore" FROM "ExecutiveMemory" WHERE "vectorId" IN ({marks})', tuple(vector_ids))
            return {r["vectorId"]: r for r in db.fetch_all(cur)}
    except Exception as exc:
        if not _undefined_column(exc):
            raise
    with db.transaction() as conn:  # not even calibrationScore exists yet
        cur = conn.cursor()
        cur.execute(f'SELECT "id","vectorId","createdAt" FROM "ExecutiveMemory" WHERE "vectorId" IN ({marks})', tuple(vector_ids))
        return {r["vectorId"]: r for r in db.fetch_all(cur)}


def _recall_sync(vector_ids: list[str]) -> None:
    marks = ",".join(["%s"] * len(vector_ids))
    with db.transaction() as conn:
        conn.cursor().execute(f'UPDATE "ExecutiveMemory" SET "recallCount" = "recallCount" + 1 WHERE "vectorId" IN ({marks})', tuple(vector_ids))


def _citation_sync(memory_ids: list[str]) -> None:
    marks = ",".join(["%s"] * len(memory_ids))
    with db.transaction() as conn:
        conn.cursor().execute(f'UPDATE "ExecutiveMemory" SET "citationCount" = "citationCount" + 1 WHERE "id" IN ({marks})', tuple(memory_ids))


def _handle_map(outcome: Any) -> dict[str, dict[str, Any]]:
    """The citation handles issued during ONE answer ({"M1": {memory_id, vector_id, ...}}), kept on the answer's outcome object. Code writes it; the model never does."""
    current = getattr(outcome, "memory_handles", None)
    if isinstance(current, dict):
        return current
    fresh: dict[str, dict[str, Any]] = {}
    try:
        setattr(outcome, "memory_handles", fresh)
    except Exception:  # an outcome that cannot hold it: the handles still work for this call, they are just not remembered for the end of the answer
        pass
    return fresh


class _Hooks(memory_tools.Hooks):
    """The hooks the controller installs on memory_tools for ONE call (a ContextVar, so another task never sees them). They record; only enforce drops notes."""

    def __init__(self, enforce: bool, outcome: Any = None):
        self.outcome = outcome
        self.confidences: list[int | None] = []  # the whole-number confidence of each note served (None when it has no Postgres row)
        self.epistemic_known = True
        self.recall_timeout = 3.0  # seconds the recall COUNT may take (a best-effort write); a caller that must fail fast (boardroom_memory) lowers it
        self.enforce = enforce
        self.hit_reasons: list[list[str]] = []
        self.scores: list[float] = []
        self.dropped = 0
        self.status_known = True
        self.save_status = ""
        self.save_vector_id = ""

    def _annotate(self, hit: dict[str, Any], notes: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """A served note with its citation handle (M1, M2, ...: one per memory per answer, so a second search continues the numbering) and its confidence."""
        out = dict(hit)
        vector_id = str(hit.get("id", ""))
        issued = _handle_map(self.outcome)
        handle = next((h for h, entry in issued.items() if entry.get("vector_id") == vector_id), None) or handles.handle_for(len(issued) + 1)
        row = notes.get(vector_id)
        value = confidence(row) if row is not None else None  # no Postgres row (an orphan vector) or no database: nothing to weigh, so no number, never an invented one
        pct = confidence_pct(value)
        source = str(row.get("sourceType") or memory_tools.DEFAULT_SOURCE_TYPE) if row is not None else None
        out.update(handle=handle, signature=vector_id, memory_id=row.get("id") if row is not None else None, confidence=value, confidence_pct=pct,
                   confidence_band=confidence_band(pct), source_type=source)
        issued[handle] = {"memory_id": out["memory_id"], "vector_id": vector_id, "confidence_pct": pct, "source_type": source}
        self.confidences.append(pct)
        return out

    async def on_hits(self, role: str, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        statuses: dict[str, str] | None = None
        notes: dict[str, dict[str, Any]] = {}
        if hits and db.is_configured():
            ids = [str(h.get("id", "")) for h in hits]

            async def read_statuses() -> dict[str, str] | None:
                try:
                    return await asyncio.wait_for(db.run(_statuses_sync, ids), timeout=3.0)
                except Exception as exc:
                    self.status_known = False
                    logger.warning("memory controller: could not read the notes' statuses (%s); judging without that check", type(exc).__name__)
                    return None

            async def read_notes() -> dict[str, dict[str, Any]]:
                try:
                    return await asyncio.wait_for(db.run(_epistemic_sync, ids), timeout=3.0)
                except Exception as exc:
                    self.epistemic_known = False
                    logger.warning("memory controller: could not read the notes' source and verification (%s); no confidence will be shown", type(exc).__name__)
                    return {}

            statuses, notes = await asyncio.gather(read_statuses(), read_notes())  # two short reads at once: the answer waits for the slower one, not both
        kept = []
        for hit in hits:
            reasons = judge_hit(hit, statuses)
            self.hit_reasons.append(reasons)
            self.scores.append(round(float(hit.get("score", 0.0) or 0.0), 3))
            if reasons and self.enforce:
                self.dropped += 1
                continue
            kept.append(self._annotate(hit, notes))
        # RECALL: every note actually served counts once. Best effort, and only where the column exists (a row read back without it has no recallCount).
        counted = [h["id"] for h in kept if (notes.get(str(h.get("id", ""))) or {}).get("recallCount") is not None]
        if counted:
            try:
                await asyncio.wait_for(db.run(_recall_sync, counted), timeout=self.recall_timeout)
            except Exception as exc:
                logger.warning("memory controller: could not count the recall (%s); the answer is unaffected", type(exc).__name__)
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


# ------------------------------------------------------------------------------------------------ the END USER's tier, carried to the gates
# with_memory and handle must keep the signatures of the functions they stand in front of (a test pins that), so the user's tier cannot be a parameter of theirs. It travels
# two ways instead. handle reads ``outcome.user_tier`` (the tool loops' outcome object already carries it, set by code, never by the model). with_memory reads this ContextVar,
# which an agent sets just before it calls with_memory: it belongs to the one request's task, so another request never sees it. Nothing set = no tier = the agent's own min_tier.
_user_tier: contextvars.ContextVar[Any] = contextvars.ContextVar("memory_controller_user_tier", default=None)


def set_user_tier(user_tier: Any) -> contextvars.Token:
    """Record the caller's subscription tier for the read gate of this request (see above). Returns a token for reset_user_tier; an agent that never resets it is fine, the value ends with the request."""
    return _user_tier.set(user_tier)


def reset_user_tier(token: contextvars.Token) -> None:
    _user_tier.reset(token)


def _tier_of(outcome: Any = None) -> Any:
    """The end user's tier for this call: the outcome's own ``user_tier`` when it has one, else the one the agent set for this request, else None (the agent's min_tier then decides)."""
    own = getattr(outcome, "user_tier", None) if outcome is not None else None
    return own if own is not None else _user_tier.get()


def _user_of(outcome: Any = None) -> str | None:
    """The end user's id for this call (B-054): the outcome's own ``user_id`` (set by code from the request, never by the model), else None (the shared pool). Like the tier, it
    is read from the outcome the tool loop already carries, so ``handle`` and ``with_memory`` keep the signatures they stand in front of."""
    own = getattr(outcome, "user_id", None) if outcome is not None else None
    return own if isinstance(own, str) else None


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
        decision = decide_read(role, query, user_tier=_tier_of())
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
def _read_gate(role: str, args: dict[str, Any], user_tier: Any = None, user_id: str | None = None) -> tuple[dict[str, Any], str]:
    """The pure part of the read gate for the search tool: (entry fields, the message an enforced block would give). ``scope`` (B-054) says whose notes the search may see."""
    read = decide_read(role, args.get("query"), user_tier=user_tier, user_id=user_id)
    return ({"decision": read.action, "reasons": read.reasons, "would_block": read.would_block, "scope": read.scope or None},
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
            write = await decide_write(role, args.get("title"), args.get("insight"), args.get("context") or "", user_tier=_tier_of(outcome), user_id=_user_of(outcome))
            entry.update(decision=write.action, reasons=write.reasons, would_block=write.would_block, review_by=write.review_by,
                         salience=write.salience.score if write.salience else None, band=write.salience.band if write.salience else None,
                         duplicate_of=write.duplicate_of)
            gate_message = "Memory not saved: " + "; ".join(_PLAIN.get(r, r) for r in write.reasons) + ". Only a lasting rule, lesson or insight is kept."
        else:
            fields, gate_message = _read_gate(role, args, _tier_of(outcome), _user_of(outcome))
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
    hooks = _Hooks(enforce, outcome)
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
                     hit_drops=[r for r in hooks.hit_reasons if r], status_known=hooks.status_known, confidences=hooks.confidences,
                     epistemic_known=hooks.epistemic_known)
    await _log(role, "executive_memory", hooks.save_vector_id if saving else "", entry)
    return result


# ------------------------------------------------------------------------------------------------ epistemic memory: citations, counted after the answer
async def record_citations(outcome: Any, text: Any, role: str = "") -> dict[str, Any]:
    """
    Count the memory notes an ANSWER cited. Called by each executive once its answer text exists. NEVER RAISES and never blocks the answer.

    A note counts only if (1) its handle ([M1], [M2], ...) was issued by code during THIS answer (the outcome's handle map), so a model cannot cite a note it was not given or invent
    a handle; (2) the text really contains that handle; and (3) it was not already counted for this answer (calling this twice counts once). Each such note's citationCount
    goes up by one. "Cited" means the answer referenced it, not that it proved right or decided anything. Returns {"cited": [handles], "counted": notes updated}.
    """
    result: dict[str, Any] = {"cited": [], "counted": 0}
    try:
        issued = getattr(outcome, "memory_handles", None)
        if not isinstance(issued, dict) or not issued:
            return result
        already = getattr(outcome, "cited_handles", None)
        if not isinstance(already, set):
            already = set()
            try:
                setattr(outcome, "cited_handles", already)
            except Exception:
                pass
        wanted = [h for h in handles.find_handles(text) if h in issued and h not in already]
        if not wanted:
            return result
        result["cited"] = wanted
        ids = [str(issued[h]["memory_id"]) for h in wanted if issued[h].get("memory_id")]
        if ids and db.is_configured():
            try:
                await asyncio.wait_for(db.run(_citation_sync, ids), timeout=3.0)
                result["counted"] = len(ids)
            except Exception as exc:
                logger.warning("memory controller: could not count the citations (%s); the answer is unaffected", "missing column" if _undefined_column(exc) else type(exc).__name__)
        already.update(wanted)
        await _log(role or "unknown", "executive_memory", "", {"mode": mode(), "op": "cite", "store": "executive_memory", "decision": "cited", "reasons": wanted}, persist=False)
    except Exception as exc:  # counting citations must never cost an answer
        logger.error("memory controller: could not record the citations (%s)", type(exc).__name__)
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
        policy = POLICY["roles"].get(role, {})
        items.append({"signature": row["vectorId"], "agent_name": role.lower(), "title": row["title"], "created_at": row["createdAt"],
                      "salience_score": score.score, "salience_band": score.band, "review_by": policy.get("review", "unknown"),
                      **({"escalate_to": policy["escalate_to"]} if policy.get("escalate_to") else {})})  # only the CSO's: the COO reviews it, then this person decides
    return items, total


# ------------------------------------------------------------------------------------------------ the human review: promote ONE held memory (POST /api/memory/{signature}/promote)
# Unlike promote() above (which also restores an ARCHIVED memory, a deliberate soft delete that is the CEO's to undo), this moves a memory from probation to active and nothing else:
# an active one is a no-op that says so, an archived one is refused. The status check, the change and the audit row are ONE transaction on a locked row, so two reviewers cannot both
# promote it and a memory archived a moment ago is never brought back by a stale list. The audit row is the same ``memory_status_change`` set_status writes (who, from, to, why; no text).
def _review_promote_sync(signature: str, actor: str, reason: str) -> dict[str, Any]:
    with db.transaction() as conn:
        cur = conn.cursor()
        try:
            cur.execute('SELECT "id","vectorId","status" FROM "ExecutiveMemory" WHERE "vectorId"=%s FOR UPDATE', (signature,))
        except Exception as exc:
            if _undefined_column(exc):
                raise StatusColumnMissing() from exc
            raise
        rows = db.fetch_all(cur)
        if not rows:
            return {"ok": False, "reason": "not_found"}
        row = rows[0]
        if row["status"] == SERVED_STATUS:
            return {"ok": True, "changed": False, "previous": row["status"], "status": SERVED_STATUS}
        if row["status"] != HELD_STATUS:
            return {"ok": False, "reason": "not_on_probation", "status": row["status"]}
        cur.execute('UPDATE "ExecutiveMemory" SET "status"=%s WHERE "id"=%s', (SERVED_STATUS, row["id"]))
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                    (actor, "memory_status_change", "ExecutiveMemory", str(row["vectorId"])[:60],
                     db.json_param({"from": row["status"], "to": SERVED_STATUS, "reason": reason[:200]})))
        return {"ok": True, "changed": True, "previous": HELD_STATUS, "status": SERVED_STATUS}


async def review_promote(signature: Any, actor: Any, reason: str = "ceo_review") -> dict[str, Any]:
    """
    A person's decision to release ONE memory from probation. Returns {ok, changed, previous, status} or {ok: False, reason} where reason is bad_signature, actor_required,
    database_not_configured, not_found or not_on_probation (with the memory's ``status``). Raises StatusColumnMissing, or whatever the database raises: the caller (the endpoint)
    turns those into a 503 and never shows the error text. The signature must be exactly ``mem-`` plus 32 lower-case hex characters, checked BEFORE the database is touched.
    """
    if not isinstance(signature, str) or not _SIGNATURE.fullmatch(signature):  # fullmatch: the pattern's ``$`` alone would let a trailing newline through
        return {"ok": False, "reason": "bad_signature"}
    if not isinstance(actor, str) or not actor.strip():
        return {"ok": False, "reason": "actor_required"}
    if not db.is_configured():
        return {"ok": False, "reason": "database_not_configured"}
    return await db.run(_review_promote_sync, signature, actor.strip()[:100], str(reason or ""))


# ------------------------------------------------------------------------------------------------ CONSOLIDATION: similar probation memories become one active memory
# WHAT IT DOES. Probation memories of ONE role whose title+insight word sets overlap (jaccard >= POLICY["consolidate"]["min_jaccard"]; a chain A~B, B~C is one cluster)
# are merged: the most salient one (ties: the oldest) becomes the single ACTIVE memory, and the others are ARCHIVED (status only: never a DELETE, the rows and their
# text stay). One ``memory_consolidation`` AdminAuditLog row per merge, in the same transaction as the status changes.
# DETERMINISTIC. No model, no embedding, no randomness: the rows are put in a fixed order (role, createdAt, vectorId), the clusters follow from that order, and the head
# is chosen by salience() then age. The same rows always give the same merge, whatever order the database returned them in.
# WHAT "DISTILLED" MEANS HERE, honestly: the merged memory's rule is the head's own title and insight, the best-worded of the cluster. Nothing is rewritten or combined,
# because a rule a model rewrote could say something no one wrote. Its context says how many episodes it stands for. The head keeps its own vector (so no new embedding
# is paid for); that vector's stored copy of the context is not updated, only the Postgres row is.
# WHO MAY BE MERGED: only the roles the COO reviews in POLICY["roles"] (the CAO, CTO and CMO). The COO's own memories are the CEO's to review, as with promote().
# A role with ``escalate_to`` (the CSO) is left out: the COO reviews it first, but the CEO decides, so a merge must never make its notes active on the COO's say-so.
def _coo_roles() -> list[str]:
    return sorted(role for role, policy in POLICY["roles"].items() if policy["review"] == "coo" and not policy.get("escalate_to"))


def _episodes_sync(roles: list[str], limit: int) -> list[dict[str, Any]]:
    marks = ",".join(["%s"] * len(roles))
    with db.transaction() as conn:
        cur = conn.cursor()
        try:
            cur.execute('SELECT "vectorId","role","title","insight","context","createdAt" FROM "ExecutiveMemory" '
                        f'WHERE "status" = %s AND "role" IN ({marks}) ORDER BY "createdAt","vectorId" LIMIT %s', (HELD_STATUS, *roles, limit))
        except Exception as exc:
            if _undefined_column(exc):
                raise StatusColumnMissing() from exc
            raise
        return db.fetch_all(cur)


def cluster_episodes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Group probation memories into merge candidates. PURE and deterministic. Each result is {role, head, members}: ``members`` are the rows of one cluster (at least
    min_cluster), ``head`` is the one that stays (highest salience, then the oldest). Rows of different roles never share a cluster. Input order does not matter.
    """
    cfg = POLICY["consolidate"]
    ordered = sorted(rows, key=lambda r: (str(r["role"]), str(r["createdAt"]), str(r["vectorId"])))
    texts = [f"{r['title']} {r['insight']}" for r in ordered]
    parent = list(range(len(ordered)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            if ordered[i]["role"] == ordered[j]["role"] and jaccard(texts[i], texts[j]) >= cfg["min_jaccard"]:
                low, high = sorted((find(i), find(j)))
                parent[high] = low  # the smaller index is always the root: the same input always gives the same groups
    groups: dict[int, list[int]] = {}
    for i in range(len(ordered)):
        groups.setdefault(find(i), []).append(i)
    clusters = []
    for root in sorted(groups):
        members = groups[root]
        if len(members) < cfg["min_cluster"]:
            continue
        head = max(members, key=lambda k: (salience(ordered[k]["title"], ordered[k]["insight"], ordered[k]["context"] or "").score, -k))
        clusters.append({"role": str(ordered[head]["role"]), "head": ordered[head], "members": [ordered[k] for k in members]})
    return clusters


def _merged_context(original: Any, archived: list[str], episodes: int) -> str:
    shown = ", ".join(archived[:5]) + (f" and {len(archived) - 5} more" if len(archived) > 5 else "")
    note = f"Consolidated from {episodes} similar episodes (the others, archived and kept: {shown})."
    text = f"{note} Original context: {str(original).strip()}" if original and str(original).strip() else note
    return text[: memory_tools.MAX_CONTEXT]


def _merge_sync(role: str, head: str, archived: list[str], actor: str) -> dict[str, Any]:
    """One cluster, one transaction: the head becomes active with its context noted, the rest archived, one audit row. Refuses if any row changed since it was read."""
    sigs = [head, *archived]
    marks = ",".join(["%s"] * len(sigs))
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT "vectorId","status","context" FROM "ExecutiveMemory" WHERE "vectorId" IN ({marks}) FOR UPDATE', tuple(sigs))
        rows = {r["vectorId"]: r for r in db.fetch_all(cur)}
        if len(rows) != len(sigs) or any(r["status"] != HELD_STATUS for r in rows.values()):
            return {"ok": False, "reason": "changed_meanwhile"}  # someone promoted, archived or removed one of them first: nothing is touched
        cur.execute('UPDATE "ExecutiveMemory" SET "status" = %s, "context" = %s WHERE "vectorId" = %s', (SERVED_STATUS, _merged_context(rows[head]["context"], archived, len(sigs)), head))
        cur.execute(f'UPDATE "ExecutiveMemory" SET "status" = %s WHERE "vectorId" IN ({",".join(["%s"] * len(archived))})', ("archived", *archived))
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                    (actor, "memory_consolidation", "ExecutiveMemory", head[:60],
                     db.json_param({"role": role, "merged": head, "archived": archived, "episodes": len(sigs), "clusters": 1, "applied": True})))
        return {"ok": True}


async def consolidate(role: str | None = None, *, actor: str = "ai_coo", apply: bool = True) -> dict[str, Any]:
    """
    Merge similar PROBATION memories (see the note above). ``role`` narrows it to one of the COO's roles (CAO, CTO, CMO). ``apply=False`` is a PREVIEW: it reads and
    reports the merges it would make and changes nothing. NEVER RAISES. Returns {ok, applied, considered, clusters: [{role, merged, title, episodes, archive, done, reason}],
    more_clusters, reason}. At most POLICY["consolidate"]["max_clusters"] merges per call; the rest wait for the next. In SHADOW mode nothing is ever on probation, so
    this finds nothing.
    """
    if not isinstance(actor, str) or not actor.strip():
        return {"ok": False, "applied": False, "reason": "actor_required"}
    if not db.is_configured():
        return {"ok": False, "applied": False, "reason": "database_not_configured"}
    roles = _coo_roles()
    if role is not None:
        wanted = str(role).strip().upper()
        if wanted not in roles:
            return {"ok": False, "applied": False, "reason": "role_not_reviewed_by_coo"}
        roles = [wanted]
    try:
        rows = await db.run(_episodes_sync, roles, HELD_LIMIT)
    except StatusColumnMissing:
        return {"ok": False, "applied": False, "reason": "status_column_missing"}
    except Exception as exc:
        logger.error("memory controller: could not read the probation memories to consolidate (%s)", type(exc).__name__)
        return {"ok": False, "applied": False, "reason": "database_error"}
    found = cluster_episodes(rows)
    cap = POLICY["consolidate"]["max_clusters"]
    plan = [{"role": c["role"], "merged": str(c["head"]["vectorId"]), "title": str(c["head"]["title"])[:120], "episodes": len(c["members"]),
             "archive": [str(m["vectorId"]) for m in c["members"] if m is not c["head"]]} for c in found[:cap]]
    result: dict[str, Any] = {"ok": True, "applied": False, "considered": len(rows), "clusters": plan, "more_clusters": max(0, len(found) - cap), "reason": None}
    if not apply or not plan:
        return result
    result["applied"] = True
    for item in plan:
        try:
            done = await db.run(_merge_sync, item["role"], item["merged"], item["archive"], actor.strip())
        except Exception as exc:
            logger.error("memory controller: could not merge a cluster of %s memories (%s)", item["role"], type(exc).__name__)
            done = {"ok": False, "reason": "database_error"}
        item["done"], item["reason"] = bool(done.get("ok")), done.get("reason")
    logger.warning("memory controller: consolidation merged %d of %d cluster(s)", sum(1 for i in plan if i["done"]), len(plan))
    return result


def render_consolidation(result: dict[str, Any]) -> str:
    """The result of consolidate() as plain text for the COO. Ids and titles of what was merged, never the memory texts."""
    if not result.get("ok"):
        return f"Memory consolidation did not run ({result.get('reason')}). Nothing was changed."
    clusters = result.get("clusters") or []
    if not clusters:
        return f"Memory consolidation: nothing to merge ({result.get('considered', 0)} memories on probation were compared; none are similar enough). Nothing was changed."
    verb = "merged" if result.get("applied") else "WOULD merge (preview, nothing changed)"
    lines = [f"Memory consolidation {verb} {len(clusters)} cluster(s) from {result.get('considered', 0)} probation memories:"]
    for c in clusters:
        state = "" if not result.get("applied") else (" [done]" if c.get("done") else f" [NOT done: {c.get('reason')}]")
        lines.append(f"- {c['role']}: kept {c['merged']} ('{c['title']}') as the one active memory; archived {len(c['archive'])} similar episode(s) "
                     f"({', '.join(c['archive'][:3])}{', ...' if len(c['archive']) > 3 else ''}){state}")
    if result.get("more_clusters"):
        lines.append(f"{result['more_clusters']} more cluster(s) are waiting for the next run.")
    lines.append("The archived episodes are kept (status 'archived'); each merge is on the audit record as memory_consolidation.")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ CALIBRATION: a person's approvals and rejections, counted on the memories they bear on
# WHAT IT IS. ExecutiveMemory.calibrationScore is a plain integer counter: +step when a person APPROVES a request a memory plainly bears on, -step when one is REJECTED,
# kept within POLICY["calibration"]["min"]..["max"]. It records how often a human agreed. It is NOT a probability, it does not say a memory is true, and NO gate reads it
# yet (that is the point of a calibration hook: the number has to exist before anything can use it).
# WHICH MEMORIES A DECISION TOUCHES. An approval has no link to a memory (the learning loop stores strategies, memories are a separate table). So the link is made by
# words, deterministically: the ACTIVE memories of the same role as the agent that made the request, whose words are covered by the request's own text (action summary,
# question, purpose, impact): at least min_shared words AND at least min_coverage of the memory's words. Best coverage first, at most max_memories. This is word overlap,
# not meaning, so it can miss a memory that bears on a request in other words and can touch one that only shares vocabulary. The audit row lists which memory moved.
# WHO CALIBRATES. A person's decision only: api/authorization.apply_decision calls it when ``remember`` is true (a delegated COO approval is not the CEO's own, the same
# rule as the learning loop). It never raises and never blocks the decision.
class CalibrationColumnMissing(Exception):
    """ExecutiveMemory.calibrationScore does not exist on this database yet (the add_executive_memory_calibration_score migration is not applied)."""


OUTCOMES = {"approved": 1, "rejected": -1}
_OUTCOME_FOR_DECISION = {"approved": "Approved", "rejected": "Rejected"}
_SIGNATURE = re.compile(r"^mem-[0-9a-f]{32}$")  # memory_tools.vector_id


def _clamp_score(value: int) -> int:
    cfg = POLICY["calibration"]
    return max(cfg["min"], min(cfg["max"], value))


def _calibrate_sync(signature: str, outcome: str, actor: str, audit_id: int | None) -> dict[str, Any]:
    with db.transaction() as conn:
        cur = conn.cursor()
        try:
            cur.execute('SELECT "vectorId","status","calibrationScore" FROM "ExecutiveMemory" WHERE "vectorId" = %s FOR UPDATE', (signature,))
        except Exception as exc:
            if _undefined_column(exc):
                raise CalibrationColumnMissing() from exc
            raise
        rows = db.fetch_all(cur)
        if not rows:
            return {"ok": False, "reason": "not_found"}
        if rows[0]["status"] == "archived":
            return {"ok": False, "reason": "archived"}
        before = int(rows[0]["calibrationScore"] or 0)
        after = _clamp_score(before + OUTCOMES[outcome] * POLICY["calibration"]["step"])
        cur.execute('UPDATE "ExecutiveMemory" SET "calibrationScore" = %s WHERE "vectorId" = %s', (after, signature))
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
                    (actor, "memory_calibration", "ExecutiveMemory", signature[:60],
                     db.json_param({"outcome": outcome, "from": before, "to": after, "audit_id": audit_id})))
        return {"ok": True, "from": before, "to": after, "changed": after != before}


async def calibrate(signature: str, outcome: str, actor: str = "ai_calibration", *, audit_id: int | None = None) -> dict[str, Any]:
    """
    Move ONE memory's calibrationScore: outcome 'approved' adds the step, 'rejected' subtracts it (clamped). Writes one ``memory_calibration`` AdminAuditLog row in the same
    transaction (the signature, the outcome, the score before and after, the audit id; never any text). NEVER RAISES: returns {ok, ...} with a short ``reason`` when
    nothing changed (bad_outcome, bad_signature, actor_required, database_not_configured, not_found, archived, calibration_column_missing, database_error).
    """
    if outcome not in OUTCOMES:
        return {"ok": False, "reason": "bad_outcome"}
    if not isinstance(signature, str) or not _SIGNATURE.match(signature.strip()):
        return {"ok": False, "reason": "bad_signature"}
    if not isinstance(actor, str) or not actor.strip():
        return {"ok": False, "reason": "actor_required"}
    if not db.is_configured():
        return {"ok": False, "reason": "database_not_configured"}
    keep_id = audit_id if isinstance(audit_id, int) and not isinstance(audit_id, bool) else None
    try:
        return await db.run(_calibrate_sync, signature.strip(), outcome, actor.strip()[:100], keep_id)
    except CalibrationColumnMissing:
        return {"ok": False, "reason": "calibration_column_missing"}
    except Exception as exc:
        logger.error("memory controller: could not calibrate a memory (%s)", type(exc).__name__)
        return {"ok": False, "reason": "database_error"}


def bears_on(memory: dict[str, Any], request_words: set[str]) -> tuple[int, float] | None:
    """(shared words, coverage) if the request's words cover this memory by the calibration rule, else None. PURE: the whole link between a decision and a memory."""
    cfg = POLICY["calibration"]
    own = strategy_store.words(f"{memory.get('title') or ''} {memory.get('insight') or ''}")
    shared = len(own & request_words)
    if not own or shared < cfg["min_shared"] or shared / len(own) < cfg["min_coverage"]:
        return None
    return shared, round(shared / len(own), 3)


def _calibration_rows_sync(audit_id: int, candidates: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "agentId","query","authorizationRequest","humanAction" FROM "AgentAuditLog" WHERE "id" = %s', (audit_id,))
        found = db.fetch_all(cur)
        if not found:
            return None, []
        cur.execute('SELECT "vectorId","title","insight" FROM "ExecutiveMemory" WHERE "role" = %s AND "status" = %s ORDER BY "createdAt" DESC,"vectorId" LIMIT %s',
                    (str(found[0]["agentId"]).upper(), SERVED_STATUS, candidates))
        return found[0], db.fetch_all(cur)


def _nothing(reason: str, outcome: str | None = None) -> dict[str, Any]:
    return {"ok": False, "outcome": outcome, "reason": reason, "matched": [], "moved": []}


async def calibrate_for_audit(audit_id: int, outcome: str, actor: str | None = None) -> dict[str, Any]:
    """
    A person decided audit entry ``audit_id``: calibrate the active memories of that agent's role that the request bears on (see the note above). NEVER RAISES.
    Returns {ok, outcome, matched: [signatures], moved: [{signature, from, to}], reason}. It refuses (reason decision_mismatch) when the STORED decision is not the one
    reported, so a caller cannot move a score for a decision that was not made. No memory bears on most requests: ok with an empty ``matched`` is the common answer.
    """
    if outcome not in OUTCOMES:
        return _nothing("bad_outcome")
    if not db.is_configured():
        return _nothing("database_not_configured", outcome)
    try:
        row, memories = await asyncio.wait_for(db.run(_calibration_rows_sync, int(audit_id), POLICY["calibration"]["candidates"]), timeout=4.0)
        if row is None:
            return _nothing("not_found", outcome)
        if str(row["humanAction"]) != _OUTCOME_FOR_DECISION[outcome]:
            return _nothing("decision_mismatch", outcome)
        kept = strategy_store._summarise(row)
        if kept is None:
            return _nothing("no_request", outcome)
        wanted = strategy_store.words(f"{kept[0]} {kept[1]}")
        scored = [(found, m) for m in memories if (found := bears_on(m, wanted)) is not None]
        scored.sort(key=lambda pair: (-pair[0][1], -pair[0][0], str(pair[1]["vectorId"])))
        chosen = [str(m["vectorId"]) for _, m in scored[: POLICY["calibration"]["max_memories"]]]
        who = f"ai_calibration:{actor}"[:100] if actor else "ai_calibration"
        moved: list[dict[str, Any]] = []
        for signature in chosen:
            done = await calibrate(signature, outcome, who, audit_id=int(audit_id))
            if done.get("ok"):
                moved.append({"signature": signature, "from": done["from"], "to": done["to"]})
            elif done.get("reason") == "calibration_column_missing":
                return {"ok": False, "outcome": outcome, "reason": "calibration_column_missing", "matched": chosen, "moved": []}
        return {"ok": True, "outcome": outcome, "matched": chosen, "moved": moved, "reason": None}
    except asyncio.TimeoutError:
        logger.error("memory controller: calibrating for audit #%s timed out; the decision is unaffected", audit_id)
        return _nothing("timeout", outcome)
    except Exception as exc:
        logger.error("memory controller: could not calibrate for audit #%s (%s)", audit_id, type(exc).__name__)
        return _nothing("database_error", outcome)






# ------------------------------------------------------------------------------------------------ CALIBRATION FROM AN END USER'S FEEDBACK (POST /api/feedback, Law 7)
# WHAT IT IS. The same counter as above (ExecutiveMemory.calibrationScore), moved by the PERSON AN ANSWER WAS GIVEN TO instead of by the CEO's approval: a thumbs up is +step, a thumbs down is
# -step, clamped to the same min..max, through the same ``calibrate`` (so one ``memory_calibration`` AdminAuditLog row per memory moved, with the audit id). Nothing about the CEO path changes.
# WHICH MEMORIES. A chat answer has no authorization request, so calibrate_for_audit cannot be used (it refuses unless the stored decision matches, and links by the request's words). Here the
# link is the QUESTION the user asked (AgentAuditLog.query), by the same deterministic word rule (bears_on): the ACTIVE memories of the answering agent's role whose words the question covers.
# That is word overlap, not meaning: it misses a memory that bore on the answer in other words, and it can touch one that only shares vocabulary. ``matched`` and ``moved`` say which.
# WHOSE MEMORIES. The shared pool (ownerId NULL) and THIS USER'S OWN (ownerId = the user). Never another user's: one user's opinion cannot move a score inside someone else's private memory.
# The pool is shared, so a user's feedback can move a shared score; the limits are the clamp, one feedback per answer, and the answer having to be the user's own.
# THE COMMENT. If the user wrote one it is saved as a memory of THAT USER'S OWN (ownerId = the user, so only they, and the agent answering them, ever read it back): role = the answering agent,
# sourceType user_interaction, sourceId feedback-<audit id>. It skips the write gate (it is not model-written) but not the kill switch. The comment is always kept in UserFeedback either way.
# NOT DONE HERE: no retry. This runs once, after the 201; if the database is down then, the feedback row exists and the scores did not move. The result says why.
FEEDBACK_ACTOR = "user_feedback"  # who is on the memory_calibration audit rows: the CEO's are ai_calibration, so the two can be told apart and counted apart
FEEDBACK_OUTCOME = {"up": "approved", "down": "rejected"}  # a thumbs up counts as an approval, a thumbs down as a rejection
FEEDBACK_SOURCE_TYPE = "user_interaction"
FEEDBACK_QUESTION_CHARS = 300  # how much of the question goes into the comment's memory, so the note says what it was about


def _feedback_rows_sync(audit_id: int, owner: str, candidates: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "agentId","userId","query" FROM "AgentAuditLog" WHERE "id" = %s', (audit_id,))
        found = db.fetch_all(cur)
        if not found:
            return None, []
        cur.execute('SELECT "vectorId","title","insight" FROM "ExecutiveMemory" WHERE "role" = %s AND "status" = %s AND ("ownerId" IS NULL OR "ownerId" = %s) ORDER BY "createdAt" DESC,"vectorId" LIMIT %s',
                    (str(found[0]["agentId"]).upper(), SERVED_STATUS, owner, candidates))
        return found[0], db.fetch_all(cur)


def _feedback_nothing(reason: str, rating: str | None = None) -> dict[str, Any]:
    return {"ok": False, "rating": rating, "reason": reason, "matched": [], "moved": [], "comment_memory": None}


async def _save_feedback_comment(role: str, rating: str, comment: str | None, question: str, audit_id: int, owner: str) -> str:
    """Keep the user's comment as a memory of their own. Returns one word: saved | duplicate | no_comment | too_short | role_not_supported | switched_off | rejected | failed. NEVER RAISES."""
    if not isinstance(comment, str) or not comment.strip():
        return "no_comment"
    if role not in memory_tools.MEMORY_ROLES:
        return "role_not_supported"  # an answer from an agent that has no memory role (the Chief of Staff, Dr. Aqua): the comment stays in UserFeedback only
    insight = memory_tools._clean(comment)[: memory_tools.MAX_INSIGHT]
    if len(insight) < memory_tools.MIN_INSIGHT:
        return "too_short"  # a memory needs a few words to mean anything ("bad" is not a lesson); the comment is still in UserFeedback
    try:
        if await memory_tools.switched_off(role.lower()):
            return "switched_off"  # a switched-off agent has no memory, read or write
        asked = memory_tools._clean(question)[:FEEDBACK_QUESTION_CHARS]
        result = await memory_tools.save(role, f"User thumbs {rating} on a {role} answer", insight, f"Said about the answer to: {asked}" if asked else "",
                                         source_chat_id=f"audit-{audit_id}", source_type=FEEDBACK_SOURCE_TYPE, source_id=f"feedback-{audit_id}", user_id=owner)
        return str(result.status)
    except Exception as exc:
        logger.error("memory controller: could not keep a feedback comment for audit #%s (%s)", audit_id, type(exc).__name__)
        return "failed"


async def calibrate_for_user_feedback(audit_id: int, rating: str, user_id: str, comment: str | None = None) -> dict[str, Any]:
    """
    A user rated answer ``audit_id`` ("up" or "down"): move the calibrationScore of the memories that bear on their question by +step or -step, and keep their comment (if any) as a memory
    of their own (see the note above). NEVER RAISES. Returns {ok, rating, reason, matched: [signatures], moved: [{signature, from, to}], comment_memory}. It refuses (reason not_owner) when
    the audit row is not this user's, so a caller cannot move a score by rating an answer that was given to somebody else. No memory bears on most questions: ok with an empty ``matched``
    is the common answer.
    """
    outcome = FEEDBACK_OUTCOME.get(rating) if isinstance(rating, str) else None
    if outcome is None:
        return _feedback_nothing("bad_rating")
    owner = memory_tools.owner_of(user_id)
    if owner is None:
        return _feedback_nothing("no_user", rating)  # 'unknown' and 'pool' are nobody: they would mean the shared pool
    if not db.is_configured():
        return _feedback_nothing("database_not_configured", rating)
    try:
        row, memories = await asyncio.wait_for(db.run(_feedback_rows_sync, int(audit_id), owner, POLICY["calibration"]["candidates"]), timeout=4.0)
        if row is None:
            return _feedback_nothing("not_found", rating)
        if str(row["userId"]) != owner:
            return _feedback_nothing("not_owner", rating)
        role = str(row["agentId"]).upper()
        wanted = strategy_store.words(str(row["query"] or ""))
        scored = [(found, m) for m in memories if (found := bears_on(m, wanted)) is not None]
        scored.sort(key=lambda pair: (-pair[0][1], -pair[0][0], str(pair[1]["vectorId"])))
        chosen = [str(m["vectorId"]) for _, m in scored[: POLICY["calibration"]["max_memories"]]]
        moved: list[dict[str, Any]] = []
        reason: str | None = None
        for signature in chosen:
            done = await calibrate(signature, outcome, FEEDBACK_ACTOR, audit_id=int(audit_id))
            if done.get("ok"):
                moved.append({"signature": signature, "from": done["from"], "to": done["to"]})
            elif done.get("reason") == "calibration_column_missing":
                reason = "calibration_column_missing"
                break
        kept = await _save_feedback_comment(role, rating, comment, str(row["query"] or ""), int(audit_id), owner)
        return {"ok": reason is None, "rating": rating, "reason": reason, "matched": chosen, "moved": moved, "comment_memory": kept}
    except asyncio.TimeoutError:
        logger.error("memory controller: calibrating for the feedback on audit #%s timed out; the feedback itself is kept", audit_id)
        return _feedback_nothing("timeout", rating)
    except Exception as exc:
        logger.error("memory controller: could not calibrate for the feedback on audit #%s (%s)", audit_id, type(exc).__name__)
        return _feedback_nothing("database_error", rating)
