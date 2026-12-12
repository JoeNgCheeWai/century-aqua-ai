"""
Orchestrator V1 - The Nervous System of DeepAqua
Phase 1: Routing + Constraints + Cost Governance (FIXED)
"""
from typing import Dict, List, Literal, Optional, Any
from pydantic import BaseModel, Field
from datetime import datetime
import hashlib
import re
import uuid

from app.agents.registry import AGENTS, PUBLIC_AGENTS, is_known, spec
from app.governance.graphify_safeguards import validate_graphify_command

# ============================================================
# COMPONENT 1: AGENT REGISTRY
# ============================================================
# The orchestrator no longer keeps its own roster. Agent capabilities (min_tier, cost_per_query_usd,
# max_output_tokens, model_tier) come from app.agents.registry: the executives live in AGENTS and the
# customer-facing agents (dr_aqua) in PUBLIC_AGENTS. Always read them through is_known() / spec(), which
# check both dicts.

# The agent a query is downgraded to when the user's tier cannot reach any suggested agent. It must be a
# public agent (reachable by the free tier) and must not be an executive.
FALLBACK_AGENT = "dr_aqua"
if FALLBACK_AGENT not in PUBLIC_AGENTS or FALLBACK_AGENT in AGENTS:
    raise RuntimeError(f"orchestrator fallback agent {FALLBACK_AGENT!r} must be registered in PUBLIC_AGENTS only")

TIER_HIERARCHY = {"free": 0, "pro": 1, "enterprise": 2, "consultation": 3, "internal": 4}
# An agent whose min_tier is not a known tier is treated as unreachable (fail closed), never as free.
_UNREACHABLE_LEVEL = len(TIER_HIERARCHY)

# ============================================================
# COMPONENT 2: QUERY CLASSIFIER
# ============================================================
class ClassifiedQuery(BaseModel):
    # "scientific" is a fish-health / vaccine / pathology question for the Chief Science Officer. It is its own type (and not "factual") so the executor runs it on
    # Sonnet: the executor picks the model from the query type, and "factual" means Haiku.
    query_type: Literal["factual", "analytical", "strategic", "chitchat", "code_edit", "data_donation", "scientific"]
    user_tier: Literal["free", "pro", "enterprise", "consultation", "internal"]
    risk_level: Literal["low", "medium", "high"]
    suggested_agents: List[str]
    max_tool_rounds: int
    max_output_tokens: int
    reasoning: str = Field(..., max_length=200)
    # Set by enforce_tier_limits when the user's tier cannot be served at all (nothing is downgraded).
    refused: bool = False
    # Human-readable explanation of every tier decision (normalisation, withheld agents, downgrade, refusal).
    tier_notes: str = ""
    # Who must approve before execution. Derived from risk_level (see APPROVER_BY_RISK).
    required_approver: Optional[Literal["coo", "ceo"]] = None
    # The API endpoint a non-LLM query type is handed to (data_donation); None for everything the agents answer.
    route: Optional[str] = None

# Mirrors the escalation_rules published in every plan: low risk is auto-approved with audit.
APPROVER_BY_RISK = {"low": None, "medium": "coo", "high": "ceo"}

# Destructive requests that must always go to the CEO, whatever the query type.
HIGH_RISK_PATTERNS = [
    re.compile(
        r"\b(delete|drop|wipe|destroy|truncate|erase|purge)\b[^.?!]{0,40}\bprod(uction)?\b"
        r"[^.?!]{0,40}\b(database|db|data|tables?|server|bucket)\b"
    ),
    re.compile(r"\b(drop|truncate)\s+(database|table)\b"),
    re.compile(r"\brm\s+-rf\b"),
]

def is_high_risk(query: str) -> bool:
    query_lower = query.lower()
    return any(pattern.search(query_lower) for pattern in HIGH_RISK_PATTERNS)

def normalize_tier(user_tier: Any) -> str:
    """Return a known tier name. Anything unrecognised fails closed to the lowest tier, 'free'."""
    tier = user_tier.strip().lower() if isinstance(user_tier, str) else ""
    return tier if tier in TIER_HIERARCHY else "free"

# Query types that are only meaningful with a specific agent. If the user's tier cannot reach that agent,
# an analytical query is downgraded to the fallback agent, but a strategic one is refused outright.
REQUIRED_AGENT_BY_QUERY_TYPE = {"strategic": "cao", "analytical": "cao"}
REFUSED_WHEN_REQUIRED_UNREACHABLE = {"strategic"}

# ------------------------------------------------------------
# Data donations (Negative Design Space pipeline)
# ------------------------------------------------------------
# A donation is DATA, not a question. It goes to POST /api/donations/negative (screener + COO rules, plain code) and is
# never given to an agent: no model call, no tools, no cost, and the raw payload is never copied into the cost log.
DONATION_ROUTE = "/api/donations/negative"
DONATION_PREVIEW = "[data donation: payload withheld]"
_DONATION_PATTERNS = [
    re.compile(r"\b(share|report|submit|donate|contribute|log|upload)\b[^.?!]{0,40}\bnegative[\s_-]*outcomes?\b"),
    re.compile(r"\bdata[\s_-]*donation\b"),
    re.compile(r"\b(donate|donating|contribute|contributing|submit|submitting|upload|uploading)\b[^.?!]{0,40}\bdonations?\b"),
    re.compile(r"\b(donate|donating)\b[^.?!]{0,40}\b(data|outcomes?|results?)\b"),
]

def is_data_donation(query: str, donation_payload: Any = None) -> bool:
    """True when the caller passed a donation payload, or the text is a donation submission (not a question about one)."""
    if donation_payload is not None:
        return True
    query_lower = query.lower()
    return any(pattern.search(query_lower) for pattern in _DONATION_PATTERNS)

def _data_donation_classification(user_tier: str) -> ClassifiedQuery:
    return ClassifiedQuery(
        query_type="data_donation",
        user_tier=user_tier,
        # The COO decides the real risk when it evaluates the donation (a high mortality goes to the CEO there).
        risk_level="medium",
        suggested_agents=[],
        max_tool_rounds=0,
        max_output_tokens=0,
        reasoning="Data donation. Route to the donations endpoint; no LLM inference on raw donation data.",
        route=DONATION_ROUTE,
    )

def _query_preview(classification: ClassifiedQuery, query: str) -> str:
    return DONATION_PREVIEW if classification.query_type == "data_donation" else query[:50]

# ------------------------------------------------------------
# Keyword matching: WHOLE WORDS, never substrings
# ------------------------------------------------------------
# The classifier used to test `word in query_lower`, so "descri-ption" was a code edit ("script"), "bar-code" and "de-code" were code
# edits ("code"), "super-market" was strategic and "asterisks" was analytical ("risks"). Code edits are checked first and go to the CTO only,
# so a real strategic question could silently never reach the boardroom.
#
# A keyword now matches only when it is not glued to another letter or digit on either side. An underscore, hyphen, dot or slash IS a
# separator, so "cto_prompt.py" and "run_script" still match "prompt" and "script". Each keyword lists the inflected forms it accepts
# explicitly (bugs, bugfix, commented, refactoring, ...): the common inflections the old substring test accepted are kept, and the accidental
# matches inside other words are dropped. A word the old test matched only by accident and that is not listed (e.g. "coder") no longer matches.
# The match order, the keywords and the agents they route to are unchanged.
def _keyword_pattern(*forms: str) -> "re.Pattern[str]":
    body = "|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True))
    return re.compile(rf"(?<![^\W_])(?:{body})(?![^\W_])")

_COMMENT_WORDS = _keyword_pattern("comment", "comments", "commented", "commenting")
_CODE_EDIT_WORDS = _keyword_pattern(
    "comment", "comments", "commented", "commenting",
    "refactor", "refactors", "refactored", "refactoring",
    "bug", "bugs", "bugged", "buggy", "bugfix", "bugfixes", "debug", "debugs", "debugged", "debugging", "debugger", "debuggers",
    "code", "codes", "coded", "coding", "codebase", "codebases",
    "prompt", "prompts", "prompted", "prompting",
    "script", "scripts", "scripted", "scripting",
)
_STRATEGIC_WORDS = _keyword_pattern(
    "viability", "5-year",
    "expand", "expands", "expanded", "expanding",
    "market", "markets", "marketed", "marketing",
    "strategic", "strategically",
)
_ANALYTICAL_WORDS = _keyword_pattern(
    "analyze", "analyzes", "analyzed", "analyzing",
    "compare", "compares", "compared", "comparing",
    "evaluate", "evaluates", "evaluated", "evaluating",
    "assess", "assesses", "assessed", "assessing", "assessment", "assessments",
    "risks",
)

# Fish health and fish-disease science: the Chief Science Officer's domain. Whole words, like every list above.
_HEALTH_WORDS = _keyword_pattern(
    "fish health", "fish-health",
    "disease", "diseases", "diseased",
    "pathology", "pathologies", "pathologist", "pathologists", "pathogen", "pathogens", "pathogenic",
    "vaccine", "vaccines", "vaccination", "vaccinations", "vaccinate", "vaccinated", "vaccinating",
    "immunology", "immunological", "immunologist", "immune", "immunity", "immunisation", "immunization",
    "biosecurity", "biosecure",
    "tilv", "khv", "wssv",
)
# "Diagnostics" alone is ambiguous ("run diagnostics on the server" is not fish health), so it counts only next to an aquatic or lab word.
_DIAGNOSTIC_WORDS = _keyword_pattern("diagnostic", "diagnostics", "diagnosis", "diagnose", "diagnosed", "diagnosing")
_HEALTH_CONTEXT_WORDS = _keyword_pattern(
    "fish", "shrimp", "prawn", "tilapia", "salmon", "carp", "aquatic", "aquaculture", "hatchery", "broodstock", "pond", "ponds",
    "pcr", "assay", "assays", "histopathology", "lesion", "lesions", "mortality", "mortalities",
)

def _has_word(pattern: "re.Pattern[str]", text: str) -> bool:
    return pattern.search(text) is not None

def is_health_query(query: str) -> bool:
    """True when the query is about fish health, disease, pathology, vaccines, immunology, biosecurity or (in an aquatic or lab setting) diagnostics."""
    text = query.lower() if isinstance(query, str) else ""
    return _has_word(_HEALTH_WORDS, text) or (_has_word(_DIAGNOSTIC_WORDS, text) and _has_word(_HEALTH_CONTEXT_WORDS, text))

def _classify_by_type(query: str, user_tier: str) -> ClassifiedQuery:
    query_lower = query.lower()
    
    # Code edit detection (CTO-specific): whole words only (see _keyword_pattern)
    if _has_word(_CODE_EDIT_WORDS, query_lower):
        return ClassifiedQuery(
            query_type="code_edit",
            user_tier=user_tier,
            risk_level="low" if _has_word(_COMMENT_WORDS, query_lower) else "medium",
            suggested_agents=["cto"],
            max_tool_rounds=2,
            max_output_tokens=800,
            reasoning="Code edit task detected. Enforcing strict format and low tool rounds."
        )
    
    # Strategic / consultation detection
    if _has_word(_STRATEGIC_WORDS, query_lower):
        return ClassifiedQuery(
            query_type="strategic",
            user_tier=user_tier,
            risk_level="medium",
            suggested_agents=["cao", "cmo", "coo", "cto"],
            max_tool_rounds=10,
            max_output_tokens=4000,
            reasoning="Strategic query. Requires multi-agent boardroom synthesis."
        )
    
    # Fish-health content is the CSO's. It is checked AFTER code edits and strategic questions on purpose: a strategic question still goes to the boardroom path
    # exactly as before (the CSO joins that path in a later step), and a code edit is still the CTO's.
    health = is_health_query(query)

    # Analytical detection
    if _has_word(_ANALYTICAL_WORDS, query_lower):
        return ClassifiedQuery(
            query_type="analytical",
            user_tier=user_tier,
            risk_level="medium",
            # A health question that is also analytical keeps the CAO and the COO and ADDS the CSO (last, so the existing order is unchanged).
            suggested_agents=["cao", "coo", "cso"] if health else ["cao", "coo"],
            max_tool_rounds=5,
            max_output_tokens=4000,
            reasoning=("Analytical query on fish health. Requires the CAO; the COO adds an operational view and the CSO the science."
                       if health else "Analytical query. Requires the CAO; the COO adds an operational view.")
        )

    # Scientific detection (the CSO). Its tier gate is the registry's min_tier, applied by enforce_tier_limits: a user below it is downgraded to Dr. Aqua with a note.
    if health:
        return ClassifiedQuery(
            query_type="scientific",
            user_tier=user_tier,
            risk_level="low",  # advice only, like the factual path it replaces for these questions: no approval metadata is added
            suggested_agents=["cso"],
            max_tool_rounds=0,  # the CSO has no tools
            max_output_tokens=8000,  # the CSO's registry cap (raised from 4000 with it): a test pins that the plan says what the registry says
            reasoning="Fish health, disease or vaccine question. Route to the Chief Science Officer."
        )
    
    # Default: factual / chitchat
    return ClassifiedQuery(
        query_type="factual",
        user_tier=user_tier,
        risk_level="low",
        suggested_agents=["dr_aqua"],
        max_tool_rounds=3,
        max_output_tokens=1000,
        reasoning="Routine factual query. Route to Dr. Aqua with minimal resources."
    )

def classify_query(query: str, user_tier: str, donation_payload: Any = None) -> ClassifiedQuery:
    tier = normalize_tier(user_tier)
    # Checked BEFORE the keyword rules: a donation's free-text notes can contain "code", "script" or "market".
    if is_data_donation(query, donation_payload):
        classification = _data_donation_classification(tier)
    else:
        classification = _classify_by_type(query, tier)

    if str(user_tier).strip().lower() != tier:
        classification.tier_notes = f"Unrecognised tier {user_tier!r} treated as '{tier}'."

    # Destructive requests are high risk whatever else they ask for.
    # A donation is data, not an instruction, so a destructive phrase inside its notes is not a request to do anything.
    if classification.query_type != "data_donation" and is_high_risk(query):
        classification.risk_level = "high"
    classification.required_approver = APPROVER_BY_RISK[classification.risk_level]
    return classification

# ============================================================
# COMPONENT 3: TIER ENFORCEMENT
# ============================================================
def _add_note(classification: ClassifiedQuery, text: str) -> None:
    classification.tier_notes = f"{classification.tier_notes} {text}".strip()

def enforce_tier_limits(classification: ClassifiedQuery) -> ClassifiedQuery:
    # A donation has no agents to gate. Without this it would look like "nothing reachable" and be downgraded to dr_aqua,
    # which would put raw donation data in front of a model.
    if classification.query_type == "data_donation":
        classification.suggested_agents = []
        return classification

    user_level = TIER_HIERARCHY.get(classification.user_tier, 0)

    allowed_agents = []
    withheld = []
    for agent_name in classification.suggested_agents:
        if not is_known(agent_name):
            continue
        # Check if user level is >= the agent's minimum required tier (from the real registry)
        agent_spec = spec(agent_name)
        if user_level >= TIER_HIERARCHY.get(agent_spec.min_tier, _UNREACHABLE_LEVEL):
            allowed_agents.append(agent_name)
        else:
            withheld.append(f"{agent_name} (needs {agent_spec.min_tier})")

    downgrade_reason = None
    required = REQUIRED_AGENT_BY_QUERY_TYPE.get(classification.query_type)
    if required and required not in allowed_agents:
        required_tier = spec(required).min_tier if is_known(required) else "unknown"
        reason = (f"{classification.query_type.capitalize()} queries require the {required.upper()}, which needs "
                  f"the {required_tier} tier; the {classification.user_tier} tier cannot reach it.")
        if classification.query_type in REFUSED_WHEN_REQUIRED_UNREACHABLE:
            # Refuse rather than downgrade: a general-purpose answer to a strategic question would mislead.
            classification.refused = True
            classification.suggested_agents = []
            classification.max_tool_rounds = 0
            classification.max_output_tokens = 0
            classification.reasoning += " [REFUSED: tier lacks access.]"
            _add_note(classification, f"{reason} Request refused, not downgraded to {FALLBACK_AGENT}.")
            return classification
        allowed_agents = []
        downgrade_reason = reason

    if allowed_agents and withheld:
        _add_note(classification, f"Withheld for tier: {', '.join(withheld)}.")

    if not allowed_agents:
        allowed_agents = [FALLBACK_AGENT]
        classification.reasoning += f" [DOWNGRADED: {classification.user_tier} tier lacks access.]"
        _add_note(
            classification,
            f"{downgrade_reason or f'The {classification.user_tier} tier cannot reach any suggested agent.'} "
            f"Downgraded to {FALLBACK_AGENT}.",
        )
        # The fallback agent never produces more than its own registry cap.
        classification.max_output_tokens = min(
            classification.max_output_tokens, spec(FALLBACK_AGENT).max_output_tokens
        )
        if classification.query_type == "scientific":
            # A fish-health question the user's tier cannot send to the CSO is answered by Dr. Aqua exactly as it was before the CSO existed: a factual question.
            # Left as "scientific" it would be run on Sonnet (the executor picks the model from the type), a cost the free and pro tiers never had.
            classification.query_type = "factual"
            classification.max_tool_rounds = 3
            _add_note(classification, "Fish-health questions are answered by the Chief Science Officer on the enterprise tier and above; Dr. Aqua answers them here.")

    classification.suggested_agents = allowed_agents
    return classification

# ============================================================
# COMPONENT 4: COST TRACKER
# ============================================================
class OrchestrationCost(BaseModel):
    orchestration_id: str
    timestamp: str
    query_preview: str = Field(..., max_length=50)
    user_tier: str
    agents_invoked: List[str]
    estimated_tokens: int
    estimated_cost_usd: float
    status: Literal["planned", "executing", "completed", "partial", "failed", "refused", "blocked"]
    # Filled in by CostTracker.record_actual once the LLM executor has run. The estimate above is kept for comparison.
    actual_input_tokens: Optional[int] = None
    actual_output_tokens: Optional[int] = None
    actual_cost_usd: Optional[float] = None
    actual_by_agent: Optional[Dict[str, Any]] = None

class CostTracker:
    def __init__(self):
        self.orchestrations: List[OrchestrationCost] = []
    
    def log_orchestration(
        self, classification: ClassifiedQuery, query: str, status: Optional[str] = None
    ) -> OrchestrationCost:
        # The first 12 hex characters are the old id (a hash of the query and the clock), kept so the format is a superset of what it was. The clock alone is NOT unique:
        # on Windows it ticks about every 15 ms, so two plans made in one tick got the same id, and CostTracker.record_actual (which updates the FIRST record with a given id)
        # then attributed one run's spend to another. The uuid4 suffix is random per call, so it is unique on any platform whatever the clock does. Still lowercase hex.
        orch_id = hashlib.sha256(f"{query}{datetime.now().isoformat()}".encode()).hexdigest()[:12] + uuid.uuid4().hex
        
        estimated_tokens = 0
        estimated_cost = 0.0
        for agent_name in classification.suggested_agents:
            if not is_known(agent_name):
                continue
            agent_spec = spec(agent_name)
            # An agent never produces more than its own registry cap, whatever the query asked for.
            estimated_tokens += min(classification.max_output_tokens, agent_spec.max_output_tokens)
            estimated_cost += agent_spec.cost_per_query_usd

        cost_record = OrchestrationCost(
            orchestration_id=orch_id,
            timestamp=datetime.now().isoformat(),
            query_preview=_query_preview(classification, query),
            user_tier=classification.user_tier,
            agents_invoked=classification.suggested_agents,
            estimated_tokens=estimated_tokens,
            estimated_cost_usd=round(estimated_cost, 4),
            status=status or ("refused" if classification.refused else "planned")
        )
        self.orchestrations.append(cost_record)
        return cost_record

    def record_actual(
        self,
        orchestration_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        status: str,
        by_agent: Optional[Dict[str, Any]] = None,
    ) -> Optional[OrchestrationCost]:
        """Replace one orchestration's estimate with what the LLM calls actually used. None when the id is unknown."""
        for record in self.orchestrations:
            if record.orchestration_id == orchestration_id:
                record.actual_input_tokens = int(input_tokens)
                record.actual_output_tokens = int(output_tokens)
                record.actual_cost_usd = round(float(cost_usd), 4)
                record.actual_by_agent = by_agent
                record.status = status
                return record
        return None

    def get_total_spend(self) -> float:
        """Sum of the estimated cost of every orchestration logged so far (refused ones cost 0)."""
        # An executed orchestration counts at its ACTUAL cost; one that has not run yet counts at its estimate.
        return round(
            sum(
                record.actual_cost_usd if record.actual_cost_usd is not None else record.estimated_cost_usd
                for record in self.orchestrations
            ),
            4,
        )

# ============================================================
# COMPONENT 5: THE ORCHESTRATOR
# ============================================================
GRAPHIFY_BLOCK_REASON = "Graphify egress violation"

def check_graphify_egress(
    classification: ClassifiedQuery, query: str, graphify_command: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Run the Graphify safeguard for a code_edit action that would run Graphify; None when not applicable.

    An explicit ``graphify_command`` is validated as given. Without one, a code_edit query that mentions
    Graphify is checked as text (so an inline GRAPHIFY_BACKEND=... or a non-'none' environment still blocks),
    but its sanitized_command is None because natural language is not something to execute.
    """
    if classification.query_type != "code_edit" or classification.refused:
        return None
    if graphify_command is not None:
        return validate_graphify_command(graphify_command)
    if "graphify" not in query.lower():
        return None
    return {**validate_graphify_command(query), "sanitized_command": None}

class OrchestratorV1:
    def __init__(self):
        self.cost_tracker = CostTracker()
    
    def plan_orchestration(
        self, query: str, user_tier: str, graphify_command: Optional[str] = None, donation_payload: Any = None
    ) -> Dict[str, Any]:
        classification = classify_query(query, user_tier, donation_payload)
        classification = enforce_tier_limits(classification)

        # Governance check before anything can execute: a blocked plan has no agents and costs nothing.
        graphify_check = check_graphify_egress(classification, query, graphify_command)
        blocked = graphify_check is not None and not graphify_check["allowed"]
        if blocked:
            classification.suggested_agents = []

        status = "blocked" if blocked else ("refused" if classification.refused else "planned")
        cost_record = self.cost_tracker.log_orchestration(
            classification, query, status="blocked" if blocked else None
        )
        
        return {
            "orchestration_id": cost_record.orchestration_id,
            "status": status,
            "reason": GRAPHIFY_BLOCK_REASON if blocked else None,
            "graphify": graphify_check,
            "refused": classification.refused,
            "tier_notes": classification.tier_notes,
            "required_approver": classification.required_approver,
            "classification": classification.model_dump(),
            "execution_plan": {
                "agents_in_order": classification.suggested_agents,
                # Where a non-LLM query type is handed off, and whether any model will see the request at all.
                "route": {"method": "POST", "path": classification.route} if classification.route else None,
                "llm_inference": bool(classification.suggested_agents),
                "constraints": {
                    "max_tool_rounds": classification.max_tool_rounds,
                    "max_output_tokens": classification.max_output_tokens,
                    "enforce_json_schema": classification.query_type == "code_edit",
                    "retry_on_truncation": True,
                    "max_retries": 2
                },
                "escalation_rules": {
                    "high_risk": "ceo_approval_required",
                    "medium_risk": "coo_approval_required",
                    "low_risk": "auto_approve_with_audit"
                }
            },
            "cost_estimate": cost_record.model_dump()
        }

orchestrator = OrchestratorV1()
