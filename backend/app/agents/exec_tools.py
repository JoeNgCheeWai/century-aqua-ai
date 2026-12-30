"""
The CAO's, COO's and CMO's READ-ONLY tools (executive capability parity with the CTO's github_read_file).

  CAO: read_farm_records (water_quality, feeding, mortality, sampling), read_knowledge_base (the RAG library), diagnose_recommendation
  COO: read_farm_records (inventory, cost), read_audit_log, read_operations_summary, diagnose_operational_routing
  CMO: read_brand_file (brand docs, past copy, public assets), diagnose_asset_request   (plus its existing generate_image)

THE RULES, ALL IN CODE:
  * READ-ONLY, with TWO exceptions. (1) The COO's manage_fetch_queue (knowledge_queue.py) writes the fetch queue and the knowledge base. It is COO-only,
    switched off by default (KNOWLEDGE_INGEST), bounded and logged. (2) EVERY executive's save_memory (memory_tools.py) writes one lesson to the shared
    episodic memory (the ExecutiveMemory table and its own Pinecone namespace), under the caller's own role, bounded and logged; search_memory reads it.
    Nothing here writes to a repository. The CAO and COO have no GitHub tool at all.
  * SCOPED ON THE SERVER. The role is passed by code, never taken from a tool argument. A record kind or file outside the role's scope is refused.
  * NO SECRETS, NO OTHER ROLE'S PRIVATE DATA. Secret files are refused by name and secret-looking text is masked. The COO's audit read returns
    decision metadata only (never a question or an answer's text). The CMO reads brand and public files only, not Mission Control or staff code.
  * BOUNDED. At most MAX_READS_PER_TURN reads, MAX_DIAGNOSTICS_PER_TURN diagnostic, MAX_TOOL_ROUNDS rounds, then a last call with tools off.
  * LOGGED. Every read is kept in ExecOutcome.reads, printed, and written best-effort to AdminAuditLog.
  * READ-BEFORE-WRITE. A proposal names the things it changes (``targets``); code drops it if any target was not read this turn (exec_checks).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agents import execution_plan as plan_rules
from app.agents import specialist_debug  # the [CAO/COO/CMO DEBUG] diagnostic lines: logging only, see that module
from app.agents import coo_emergency_tools, coo_tools, cto_tools, doc_review_tools, internal_rag_tools, knowledge_queue, llm_cache, memory_tools, prediction_tools
from app.governance import admin_store, cost_governance, db, farm_records, operations_log
from app.memory import controller as memory_controller
from app.orchestration import jit_fetcher, scenario_modeler
from app.orchestration.llm_executor import specialist_thinking_kwargs  # the measured per-model ``thinking`` setting (see the SPECIALISTS note there)

logger = logging.getLogger(__name__)

MAX_READS_PER_TURN = 6
MAX_DIAGNOSTICS_PER_TURN = 1
MAX_TOOL_ROUNDS = 6
MAX_TEXT_CHARS = 6000
MAX_AUDIT_ROWS = 25
KB_TARGET, AUDIT_TARGET, SUMMARY_TARGET = "knowledge_base", "audit_log", "operations_summary"
ROLES = ("cao", "coo", "cmo")

# What the CMO may read (a prefix match on the lower-case path): brand documents, the site's public copy and components, public assets.
BRAND_PREFIXES = (
    "frontend/src/components/", "frontend/src/app/page.tsx", "frontend/src/app/layout.tsx", "frontend/src/app/globals.css",
    "frontend/public/", "backend/app/prompts/cmo_prompt.py", "backend/app/prompts/persona.py", "system_manual.md", "readme.md", "frontend/readme.md",
)
# ...and never these: Mission Control and the staff area belong to other roles.
BRAND_REFUSED = ("frontend/src/components/mc/", "frontend/src/components/staff/")
BRAND_RULE_FILES = ("backend/app/prompts/cmo_prompt.py", "system_manual.md")  # reading one counts as "brand rules read"


@dataclass
class ExecOutcome:
    """What a role's tools did during ONE answer: facts for code to use afterwards. Nothing here is model-written."""

    role: str
    reads: list[dict[str, Any]] = field(default_factory=list)  # every read attempt: {tool, target, ok, rows}
    read_targets: set[str] = field(default_factory=set)  # targets read successfully (an empty result still counts: it was looked at)
    texts: dict[str, str] = field(default_factory=dict)  # text of each file read, by target
    kb_sources: list[str] = field(default_factory=list)  # knowledge-base documents actually retrieved this turn
    # The COO's knowledge queue (knowledge_queue.py): what it did this answer, so code can bound it and complete only what was really fetched.
    queue_actions: int = 0
    started: set[int] = field(default_factory=set)
    fetched: dict[int, dict[str, Any]] = field(default_factory=dict)
    completed: set[int] = field(default_factory=set)
    ingested_urls: list[str] = field(default_factory=list)
    # The executives' episodic memory (memory_tools.py): how many saves and searches this answer made, so code can bound them.
    memory_saves: int = 0
    memory_searches: int = 0
    # EPISTEMIC MEMORY (app/memory/controller.py): the citation handles issued for THIS answer ({"M1": {memory_id, vector_id, ...}}), the ones already counted as cited, and
    # the id code gives the answer (what a memory saved during it records as sourceChatId). All written by code, never by the model.
    memory_handles: dict[str, dict[str, Any]] = field(default_factory=dict)
    cited_handles: set[str] = field(default_factory=set)
    answer_id: str = ""
    # The COO's approval authority (coo_tools.py): how many task decisions, CEO notifications and audit reads or reports this answer made, so code can bound them.
    coo_decisions: int = 0
    ceo_notifications: int = 0
    audit_queries: int = 0
    hotfix_decisions: int = 0  # coo_approve_hotfix (coo_emergency_tools.py): how many hotfix decisions the COO made this answer, so code can bound it
    doc_decisions: int = 0  # review_documentation_draft (doc_review_tools.py): how many documentation-draft decisions the COO made this answer, so code can bound it
    memory_promotions: int = 0  # promote_memory (coo_tools.py): how many memories the COO promoted from probation this answer, so code can bound it
    memory_consolidations: int = 0  # consolidate_memories (coo_tools.py): how many consolidation runs the COO made this answer, so code can bound it
    # submit_plan_for_approval (cto_tools.py) for the CAO and the CMO: the validated request it STAGED. The agent stores it with the answer, because the
    # audit row it belongs to does not exist until the answer is recorded.
    plan_request: dict[str, Any] | None = None
    plan_attempts: int = 0
    # PREDICTION TRACKING (prediction_tools.py), the CAO and COO on the Enterprise and Consultation tiers. ``user_tier`` and ``user_id`` are the CALLER's, set by code before the loop and never by a
    # tool argument; ``rag_sources`` are the knowledge-base excerpts shown with the question (a forecast's sources); ``predictions`` is what this answer logged ({id, claim}), so code can bound it
    # and tag the finished answer's confidence onto it afterwards.
    user_tier: str | None = None
    user_id: str = ""
    rag_sources: list[str] = field(default_factory=list)
    predictions: list[dict[str, Any]] = field(default_factory=list)
    immune_tunings: int = 0  # recommend_immune_tuning (coo_tools.py): how many tuning recommendations the COO logged this answer, so code can bound it
    scenario_runs: int = 0  # model_scenarios (orchestration/scenario_modeler.py): how many what-if models this answer ran, so code can bound it
    internal_rag_counts: Any = field(default_factory=internal_rag_tools.ToolCounts)  # the Century Internal RAG tools (internal_rag_tools.py): searches, reads, decisions and proposals this answer made, so code can bound them
    # THE ORCHESTRATION PLAN (the Chief of Staff's execution plan, passed by the endpoint when ENABLE_CHIEF_OF_STAFF is on): what it really did to THIS answer's tool list.
    # Facts for the audit record, written by code in tool_loop and never by the model. All empty when no plan was given.
    plan_tools_offered: list[str] = field(default_factory=list)
    plan_tools_removed: list[str] = field(default_factory=list)
    plan_refused_calls: list[str] = field(default_factory=list)
    inventory_rows: int = 0
    cost_rows: int = 0
    farm_rows: int = 0
    diagnostic: dict[str, Any] | None = None
    diagnosed: int = 0

    def attempted(self) -> int:
        return len(self.reads)


def norm(target: Any) -> str:
    return str(target).strip().lower()


def _spec(name: str, description: str, props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props, **({"required": required} if required else {})}}


def _farm_spec(role: str) -> dict[str, Any]:
    kinds = list(farm_records.kinds_for(role))
    return _spec(
        "read_farm_records",
        f"Read recent farm records you are allowed to see ({', '.join(kinds)}). Read-only. An empty result means no records are loaded: "
        "say so, never estimate. ALWAYS read before you propose something that depends on them.",
        {"kind": {"type": "string", "enum": kinds}, "parameter": {"type": "string", "description": "e.g. dissolved_oxygen"},
         "site": {"type": "string"}, "days": {"type": "integer", "description": "how far back, 1-365 (default 30)"}})


def _audit_id_prop() -> dict[str, Any]:
    return {"audit_id": {"type": "integer", "description": "The audit entry number. Leave out for the most recent relevant one."}}


SPECS: dict[str, list[dict[str, Any]]] = {
    "cao": [
        _farm_spec("cao"),
        _spec("read_knowledge_base", "Search Century Aqua's document library (trial data, patents, regulations, market reports). Read-only.",
              {"query": {"type": "string"}}, ["query"]),
        _spec("diagnose_recommendation",
              "Find out WHY a recommendation or protocol was rejected, left pending or judged unusable, and what data was missing. Read-only. "
              "Use it immediately when asked why; never offer to investigate.", _audit_id_prop()),
        cto_tools.SPEC,  # the plan goes to the COO for approval: staged on the outcome and stored with the answer, never written anywhere here
    ],
    "coo": [
        _farm_spec("coo"),
        _spec("read_audit_log",
              "Read recent decisions in the audit log: who proposed what, risk, the human or COO decision, the pull request. Metadata only, "
              "never the text of a question or answer. Read-only.",
              {"agent_id": {"type": "string", "enum": ["cao", "coo", "cto", "cmo"]}, "days": {"type": "integer"}, "limit": {"type": "integer"}}),
        _spec("read_operations_summary", "Read the code-written Operations Summary (exact counts of tasks the COO reviewed and approved). Read-only.",
              {"days": {"type": "integer"}}),
        _spec("diagnose_operational_routing",
              "Find out WHY a task did not reach COO review, or why a COO verdict failed. Read-only. "
              "Use it immediately when asked why; never offer to investigate.", _audit_id_prop()),
        knowledge_queue.TOOL_SPEC,  # writes the queue and the knowledge base: COO only, switched off by default, bounded
        *coo_tools.SPECS,  # SOLE APPROVER (COO only): review_executive_task, notify_ceo_of_critical_decision, get_all_audit_logs, generate_audit_report. Never in another role's list.
        coo_emergency_tools.SPEC,  # the governance gate of the Emergency Response Team: approve or reject the CTO's hotfix (COO only)
        doc_review_tools.SPEC,  # the governance gate of the Documentation Automator: approve or reject the CTO's documentation draft (COO only; NOT review_internal_document, never ingests)
    ],
    "cmo": [
        _spec("read_brand_file",
              "Read ONE brand document, past copy, site component or public asset record from the project repository (read-only). "
              "ALWAYS read an existing file before you propose to change it, and read the brand rules before you propose copy. "
              "Secret and private files cannot be read.",
              {"file_path": {"type": "string", "description": "Path from the repository root, e.g. frontend/src/app/page.tsx"}}, ["file_path"]),
        _spec("diagnose_asset_request",
              "Find out WHY an asset request was rejected or dropped, and which brand rule or parser check failed. Read-only. "
              "Use it immediately when asked why; never offer to investigate.", _audit_id_prop()),
        cto_tools.SPEC,  # the plan goes to the COO for approval: staged on the outcome and stored with the answer, never written anywhere here
    ],
}
for _role in SPECS:  # every executive gets the shared episodic memory (save_memory, search_memory): one record, found by meaning, kept for later chats
    SPECS[_role].extend(memory_tools.SPECS)
READ_TOOLS = {"read_farm_records", "read_knowledge_base", "read_audit_log", "read_operations_summary", "read_brand_file"}
QUEUE_TOOL = knowledge_queue.TOOL_NAME  # manage_fetch_queue: handled by knowledge_queue.handle, not by run_read
DIAGNOSTIC_TOOLS = {"diagnose_recommendation": "cao", "diagnose_operational_routing": "coo", "diagnose_asset_request": "cmo"}


def tool_names(role: str) -> list[str]:
    return [s["name"] for s in SPECS.get(role, [])]


def log_tools_available(role: str, extra: list[str] | None = None, suffix: str = "") -> None:
    """One line at the start of an answer, like the CTO's: a print, so Render shows it. Never a secret."""
    print(f"{role.upper()} tools available: {[*(extra or []), *tool_names(role)]}{suffix}", flush=True)


def _log_read_sync(role: str, entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
            (f"ai_{role}", "executive_read", "Tool", str(entry.get("tool"))[:60], db.json_param(entry)))


async def _log(role: str, entry: dict[str, Any]) -> None:
    print(f"{role.upper()} read: {entry['tool']} target={entry['target']} ok={entry['ok']} rows={entry.get('rows')}", flush=True)
    if not db.is_configured():
        return
    try:
        await asyncio.wait_for(db.run(_log_read_sync, role, entry), timeout=4.0)
    except Exception as exc:  # the log is best-effort: a read is never blocked by it
        logger.error("exec_tools: could not log a read (%s)", type(exc).__name__)


def _result(block: Any, text: str, error: bool = False) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": block.id, "is_error": error, "content": plan_rules.redact_secrets(text)[:MAX_TEXT_CHARS * 2]}


def brand_path(path: Any) -> str:
    """A clean brand path the CMO may read, or PlanError. Secret files are refused by the shared read rule first."""
    clean = plan_rules.check_path_for_read(path)
    low = clean.lower()
    if any(low.startswith(p) for p in BRAND_REFUSED) or not any(low.startswith(p) for p in BRAND_PREFIXES):
        raise plan_rules.PlanError(f"{clean} is outside the brand and public files you may read")
    return clean


def _read_brand(path: Any) -> tuple[str, bool, str]:
    """(text, ok, normalised path). A binary public asset is reported as existing (it cannot be shown as text)."""
    from app.agents import tools

    try:
        clean = brand_path(path)
    except plan_rules.PlanError as exc:
        return f"ERROR: {exc}", False, norm(path) if isinstance(path, str) else ""
    text = tools.github_read_file(clean, "main")
    if text.startswith("ERROR:") and "binary file" in text and tools.github_file_status(clean) == "exists":
        return f"ASSET {clean} exists on main. It is a binary file (an image or video), so only its existence and name can be read.", True, norm(clean)
    ok = not text.startswith("ERROR:") and tools.CUT_OFF_MARK not in text  # a cut-off file has NOT been read in full
    return text, ok, norm(clean)


def _audit_text(rows: list[dict[str, Any]]) -> str:
    lines = []
    for r in rows:
        req = admin_store.parse_json(r.get("authorizationRequest"))
        req = req if isinstance(req, dict) else {}
        review = req.get("operational_review") if isinstance(req.get("operational_review"), dict) else {}
        execution = req.get("execution") if isinstance(req.get("execution"), dict) else {}
        lines.append(f"[{r['id']}] {admin_store.iso_utc(r.get('timestamp'))} | {r['agentId']} | decision: {r['humanAction']} by "
                     f"{r.get('humanActionBy') or 'nobody'} | risk: {req.get('risk_level') or 'n/a'} | route: {review.get('route') or 'none'} | "
                     f"pull request: {execution.get('status') or 'none'} | {str(req.get('action_summary') or 'no request')[:160]}")
    if not lines:
        return "The audit log has no matching entries."
    return f"{len(lines)} audit entr(ies), newest first (metadata only):\n" + "\n".join(lines)


def _audit_sync(agent_id: str | None, days: int, limit: int) -> list[dict[str, Any]]:
    sql = 'SELECT "id","agentId","timestamp","humanAction","humanActionBy","authorizationRequest" FROM "AgentAuditLog" WHERE "timestamp" >= %s'
    params: list[Any] = [db.naive_utc(datetime.now(timezone.utc) - timedelta(days=days))]
    if agent_id:
        sql += ' AND "agentId" = %s'
        params.append(agent_id)
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(sql + ' ORDER BY "timestamp" DESC, "id" DESC LIMIT %s', (*params, limit))
        return db.fetch_all(cur)


def _clamp(value: Any, default: int, high: int) -> int:
    return default if not isinstance(value, int) or isinstance(value, bool) else max(1, min(high, value))


async def run_read(role: str, name: str, args: dict[str, Any], outcome: ExecOutcome) -> tuple[str, bool, str, int | None]:
    """Run ONE read tool for ``role``. Returns (text, ok, target, rows). The role is code's, so scope cannot be argued with."""
    if name not in tool_names(role) or name not in READ_TOOLS:
        return f"ERROR: {name} is not one of your tools", False, "", None
    if name == "read_farm_records":
        kind = args.get("kind") if isinstance(args.get("kind"), str) else None
        text, rows = await asyncio.to_thread(farm_records.read_records, role, kind, args.get("parameter"), args.get("site"), args.get("days"))
        if rows is not None:
            for k in ([kind] if kind else list(farm_records.kinds_for(role))):
                outcome.read_targets.add(k)
            outcome.farm_rows += rows
            if role == "coo" and kind in (None, "inventory"):
                outcome.inventory_rows += rows
            if role == "coo" and kind in (None, "cost"):
                outcome.cost_rows += rows
        return text, rows is not None, kind or f"all_{role}_records", rows
    if name == "read_knowledge_base":
        from app.rag.retrieval import retrieve_context_with_sources

        query = args.get("query") if isinstance(args.get("query"), str) else ""
        result = await retrieve_context_with_sources(query[:500])
        outcome.kb_sources.extend(s.source_file for s in result.sources)
        empty = "The knowledge base returned nothing for that query (or is not configured). Say so; do not stretch it."
        return (result.context[:MAX_TEXT_CHARS] or empty), True, KB_TARGET, len(result.sources)
    if name == "read_audit_log":
        agent = args.get("agent_id") if args.get("agent_id") in ("cao", "coo", "cto", "cmo") else None
        if not db.is_configured():
            return "ERROR: the audit log is not available", False, AUDIT_TARGET, None
        rows = await db.run(_audit_sync, agent, _clamp(args.get("days"), 14, 90), _clamp(args.get("limit"), 15, MAX_AUDIT_ROWS))
        return _audit_text(rows), True, AUDIT_TARGET, len(rows)
    if name == "read_operations_summary":
        facts = await operations_log.collect(_clamp(args.get("days"), 7, operations_log.MAX_DAYS))
        if not facts:
            return "ERROR: the operations log could not be read", False, SUMMARY_TARGET, None
        return operations_log.summary_text(facts), True, SUMMARY_TARGET, facts["reviewed"]
    text, ok, target = await asyncio.to_thread(_read_brand, args.get("file_path"))
    if ok:
        outcome.texts[target] = text
    return text, ok, target, None


async def handle_block(role: str, block: Any, outcome: ExecOutcome) -> dict[str, Any] | None:
    """The tool_result for one tool_use block if it is one of this module's tools, else None (the caller handles its own). Never raises."""
    name = getattr(block, "name", None)
    args = getattr(block, "input", None)
    args = args if isinstance(args, dict) else {}
    try:
        if name in DIAGNOSTIC_TOOLS:
            from app.agents import exec_diagnostics

            if DIAGNOSTIC_TOOLS[name] != role:
                return _result(block, f"{name} is not one of your tools", True)
            if outcome.diagnosed >= MAX_DIAGNOSTICS_PER_TURN:
                return _result(block, "The diagnostic already ran in this answer. Use its report.", True)
            outcome.diagnosed += 1
            audit_id = args.get("audit_id") if isinstance(args.get("audit_id"), int) and not isinstance(args.get("audit_id"), bool) else None
            report = await exec_diagnostics.diagnose(role, audit_id)
            outcome.diagnostic = report
            return _result(block, exec_diagnostics.render_report(report), not report.get("ok"))
        if name in memory_tools.TOOL_NAMES and name in tool_names(role):
            text, ok, target, rows = await memory_controller.handle(role, name, args, outcome)  # gated and logged by the memory controller, then memory_tools; NOT a "read": it must not use the read budget
            return _result(block, text, not ok)
        if name == prediction_tools.TOOL_NAME:  # a formal forecast (CAO and COO, Enterprise and Consultation only). Not a read: it must not use the read budget.
            if role not in prediction_tools.ROLES:
                return _result(block, f"{name} is not one of your tools", True)
            text, ok = await prediction_tools.handle(role, args, outcome)  # refuses a tier that may not track predictions a second time, and never raises
            return _result(block, text, not ok)
        if name == scenario_modeler.TOOL_NAME:  # a what-if model (CAO and COO, Enterprise and Consultation, ENABLE_SCENARIO_MODELING on). Not a read: it must not use the read budget.
            if role not in scenario_modeler.TOOL_ROLES:
                return _result(block, f"{name} is not one of your tools", True)
            text, ok = await scenario_modeler.handle_tool(role, args, outcome)  # refuses a tier or role that may not use it a second time, and never raises
            return _result(block, text, not ok)
        if name in internal_rag_tools.TOOL_NAMES:  # the Century Internal RAG (Tier 4 only: handle refuses another tier, a role without the tool and a switched-off module a second time). Not a read: no read budget.
            text, ok = await internal_rag_tools.handle(role, name, args, outcome.user_tier, outcome.internal_rag_counts)
            return _result(block, text, not ok)
        if name == cto_tools.TOOL_NAME:  # a plan for the COO (CAO and CMO; the CTO has its own router). Staged on the outcome; nothing is written here.
            if name not in tool_names(role):
                return _result(block, f"{name} is not one of your tools", True)
            text, ok = cto_tools.submit(args, outcome)
            return _result(block, text, not ok)
        if name == QUEUE_TOOL and name in tool_names(role):
            text, ok, target, rows = await knowledge_queue.handle(role, args, outcome)
            entry = {"tool": name, "target": target, "ok": ok, "rows": rows}
            await knowledge_queue._log({"action": target.split(":")[-1], "request_id": None if args.get("action") == "list" else (rows if isinstance(rows, int) else args.get("request_id")), "ok": ok,
                                        "note": f"requester={args.get('requester')}" if args.get("action") == "add" else ""})
            outcome.reads.append(entry)
            return _result(block, text, not ok)
        if name in coo_emergency_tools.TOOL_NAMES:  # the COO's hotfix approval (Step 3 of the Emergency Response Team). Another role is refused here, and the tool asks the agent registry a second time.
            if name not in tool_names(role):
                return _result(block, f"{name} is not one of your tools", True)
            text, ok, target, rows = await coo_emergency_tools.handle(role, args, outcome)
            return _result(block, text, not ok)
        if name in doc_review_tools.TOOL_NAMES:  # the COO's documentation-draft review (Part 2 of the Documentation Automator). Another role is refused here, and the tool asks the agent registry a second time.
            if name not in tool_names(role):
                return _result(block, f"{name} is not one of your tools", True)
            text, ok, target, rows = await doc_review_tools.handle(role, args, outcome)
            return _result(block, text, not ok)  # NOTE: this module's _result masks secret-looking text for the MODEL's copy only; the audit row keeps the COO's own reasoning (doc_review_tools)
        if name in coo_tools.TOOL_NAMES:  # the COO's approval authority. Another role is refused here, and coo_tools.handle refuses it a second time.
            if name not in tool_names(role):
                return _result(block, f"{name} is not one of your tools", True)
            text, ok, target, rows = await coo_tools.handle(role, name, args, outcome)
            if name in (coo_tools.AUDIT_TOOL, coo_tools.REPORT_TOOL, coo_tools.IMMUNE_REVIEW_TOOL):  # a read: logged like one, but it does not spend the read budget (coo_tools bounds it itself)
                await _log(role, {"tool": name, "target": target, "ok": ok, "rows": rows})
            return _result(block, text, not ok)
        if name not in READ_TOOLS:
            return None
        if outcome.attempted() >= MAX_READS_PER_TURN:
            return _result(block, f"Read limit reached ({MAX_READS_PER_TURN} per answer). Work with what you have already read.", True)
        text, ok, target, rows = await run_read(role, name, args, outcome)
        entry = {"tool": name, "target": target, "ok": ok, "rows": rows}
        outcome.reads.append(entry)
        if ok and target:
            outcome.read_targets.add(target)
        await _log(role, entry)
        return _result(block, text, not ok)
    except Exception as exc:  # a read tool must never take the app down
        logger.error("exec_tools: %s failed (%s)", name, type(exc).__name__)
        if name in memory_tools.TOOL_NAMES:  # never the generic line for memory: say which tool, and the real error (scrubbed), so production can be diagnosed
            action = "save" if name == memory_tools.SAVE_TOOL else "search"
            return _result(block, memory_tools._failure(action, "internal", "Unexpected error while running the memory tool.", exc)[0], True)
        return _result(block, "ERROR: the read could not be completed", True)


# ------------------------------------------------------------------------------------------------ JIT literature fetch (Phase 1: the tool exists, no agent is offered it)
JIT_TOOL_NAME = "fetch_literature_on_demand"
JIT_MIN_TIER = 2  # internal_rag_tools.TIER_NUMBERS: free 1, pro 2, enterprise and consultation 3, internal 4
JIT_DISABLED, JIT_TIER_REFUSED, JIT_BUDGET_REFUSED = "JIT fetch is currently disabled", "JIT fetch requires Pro tier or higher", "JIT fetch daily budget is used up"
JIT_AUDIT_ACTOR, JIT_AUDIT_ACTION, JIT_AUDIT_TARGET, JIT_AUDIT_TIMEOUT_SECONDS = "ai_jit_fetch", "jit_fetch", "JitFetch", 3.0
# NOT in SPECS and NOT dispatched by handle_block: no model is offered this tool in Phase 1 (Phase 2 decides when). Kept here so that wiring it is one line.
JIT_TOOL_SPEC = _spec(JIT_TOOL_NAME,
                      "Fetch up to 3 recent, relevant papers on demand for a question the library could not answer well. Slower and paid: use only when the knowledge base came back thin. "
                      "Returns short summaries with their sources; say where a claim comes from.",
                      {"query": {"type": "string", "description": "The question, in plain words."}, "domain": {"type": "string", "description": "A knowledge domain, e.g. fish_health or aquaculture_technology."},
                       "max_papers": {"type": "integer", "description": "1 to 3 (default 3)."}}, ["query", "domain"])


def _jit_audit_sync(details: dict[str, Any]) -> int:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING id',
                    (JIT_AUDIT_ACTOR, JIT_AUDIT_ACTION, JIT_AUDIT_TARGET, str(details.get("query_hash", ""))[:60], db.json_param(details)))
        return int(cur.fetchone()[0])


async def _jit_audit(details: dict[str, Any]) -> int | None:
    """One AdminAuditLog row: the query's HASH (never its text), the domain, the tier, papers, tokens and cost. Best effort: NEVER RAISES, never waits long, and a run is not undone by it."""
    print(f"JIT fetch: {details}", flush=True)
    if not db.is_configured():
        return None
    try:
        return await asyncio.wait_for(db.run(_jit_audit_sync, details), timeout=JIT_AUDIT_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.error("exec_tools: could not write the JIT fetch audit row (%s)", type(exc).__name__)
        return None


async def fetch_literature_on_demand(query: str, domain: str, max_papers: int = 3, *, user_tier: str | None = None, user_id: str = "") -> dict[str, Any]:
    """
    Fetch relevant papers just in time (app/orchestration/jit_fetcher.py), behind four gates, in this order, each answered with {"error": ...} and nothing spent:
      1. ENABLE_JIT_FETCH (default off, read on every call).
      2. The CALLER's tier, passed by code and never by the model: free, an unknown tier or none is refused (fails closed); Pro and above may.
      3. The daily budget (cost_governance.JitFetchBudget, JIT_FETCH_DAILY_BUDGET_USD, default 2.0): the WORST-CASE cost of the run is held first, so a run that could pass the limit never starts.
         A cached question costs nothing and skips the budget.
      4. The pipeline itself (its relevance threshold is the constant 0.7).
    Every run (and every budget refusal) is written to the audit trail with the question's hash, tokens, papers and cost. NEVER RAISES.
    """
    try:
        if not jit_fetcher.enabled():
            return {"error": JIT_DISABLED}
        if internal_rag_tools.tier_number(user_tier) < JIT_MIN_TIER:
            return {"error": JIT_TIER_REFUSED}
        wanted = jit_fetcher.effective_max_papers(max_papers)
        facts = {"query_hash": jit_fetcher.query_hash(query), "domain": domain if isinstance(domain, str) else "", "tier": str(user_tier).strip().lower()[:20], "user_id": str(user_id or "")[:60],
                 "max_papers": wanted}
        budget = cost_governance.get_jit_budget()
        estimate = 0.0 if jit_fetcher.is_cached(query, domain, wanted) else jit_fetcher.estimate_cost_usd(wanted)
        ok, why = budget.reserve(estimate)
        if not ok:
            await _jit_audit({**facts, "outcome": "refused_budget", "reason": why, "estimated_cost_usd": estimate, "cost_usd": 0.0, "tokens_estimate": 0, "papers_fetched": 0,
                              "budget": budget.report()})
            return {"error": JIT_BUDGET_REFUSED}
        actual = 0.0
        result: dict[str, Any] = {}
        try:
            result = await jit_fetcher.fetch_papers(query, domain, wanted)
            actual = float(result.get("cost_usd") or 0.0)
        finally:
            budget.settle(estimate, actual)  # always: the hold is released even if the run failed
        await _jit_audit({**facts, "outcome": "error" if result.get("error") else "fetched", "error": str(result.get("error") or "")[:120], "estimated_cost_usd": estimate, "cost_usd": actual,
                          "tokens_estimate": int(result.get("tokens_estimate") or 0), "papers_fetched": len(result.get("papers") or []), "candidates": int(result.get("candidates") or 0),
                          "cached": bool(result.get("cached"))})
        return result
    except Exception as exc:  # a tool must never take the answer down
        logger.error("exec_tools: %s failed (%s)", JIT_TOOL_NAME, type(exc).__name__)
        return {"error": f"JIT fetch failed unexpectedly ({type(exc).__name__})"}



# ------------------------------------------------------------------------------------------------ the orchestration plan: tools it switched off
COS_TOOL_DISABLED = "Tool not available: {name} is switched off for this request by the orchestration limits. Carry on without it."
PLAN_MEMORY_GATED = ("gated", "already_off")  # the memory_gate decisions that mean "this kind of request may not write a memory"
COS_META_NOTES = 5


def _strs(value: Any, limit: int, width: int = 120) -> list[str]:
    """The text items of a list (at most ``limit``, each cut to ``width``); anything else is []. Keeps what goes into the audit record plain and bounded."""
    return [item[:width] for item in value[:limit] if isinstance(item, str)] if isinstance(value, list) else []


def plan_disabled_tools(role: str, execution_plan: Any) -> set[str]:
    """
    The tool names an orchestration plan switches OFF for ``role`` on this answer. An empty set (so nothing changes) for no plan, a plan that is not "ready" (a refused request
    constrains nothing) or one that cannot be read. NEVER RAISES. Two sources, both written by code in the plan:
      * ``constraints.disabled_tools`` (or a top-level ``disabled_tools``): applies when the plan SELECTED this role (or names no agents). A plan constrains the agents it chose, so a
        factual question sent to the CAO, which the plan gave to Dr. Aqua, does not borrow Dr. Aqua's list. A tool the plan's own ``tools_by_agent`` still allows this role is kept:
        the flat list is the union over every selected agent, and one agent's switch-off must not become another's.
      * ``save_memory``, whenever ``memory_gate.decision`` is "gated" or "already_off": the memory controller said this TYPE of request may not write a memory, and that is true whichever
        agent answers. In "shadow" mode the decision is "shadow" and nothing is removed.
    """
    try:
        if not isinstance(execution_plan, dict) or execution_plan.get("status") != "ready":
            return set()
        raw = execution_plan.get("constraints") if isinstance(execution_plan.get("constraints"), dict) else {}
        listed = raw.get("disabled_tools") if isinstance(raw.get("disabled_tools"), list) else execution_plan.get("disabled_tools")
        selected = execution_plan.get("selected_agents")
        disabled: set[str] = set()
        if isinstance(listed, list) and (not isinstance(selected, list) or role in selected):
            by_agent = raw.get("tools_by_agent") if isinstance(raw.get("tools_by_agent"), dict) else {}
            kept = set(_strs(by_agent.get(role), 200))
            disabled |= {t for t in listed if isinstance(t, str)} - kept
        gate = execution_plan.get("memory_gate")
        if isinstance(gate, dict) and gate.get("decision") in PLAN_MEMORY_GATED:
            disabled.add(memory_tools.SAVE_TOOL)
        return disabled
    except Exception as exc:  # a plan must never fail an answer
        logger.warning("exec_tools: the orchestration plan could not be read (%s); no tool is removed", type(exc).__name__)
        return set()


def _slice_record(value: Any) -> dict[str, Any] | None:
    """The gateway's note that an agent was asked a sub-task instead of the user's message, bounded and plain; None when there is none."""
    if not isinstance(value, dict):
        return None
    limits = value.get("constraints") if isinstance(value.get("constraints"), dict) else {}
    return {"sub_task_id": str(value.get("sub_task_id") or "")[:20], "instruction_replaced": bool(value.get("instruction_replaced")),
            "original_query_chars": value.get("original_query_chars") if isinstance(value.get("original_query_chars"), int) else None,
            "max_tool_rounds": limits.get("max_tool_rounds"), "max_output_tokens": limits.get("max_output_tokens")}


def cos_meta(role: str, execution_plan: Any, outcome: ExecOutcome, *, model_used: str, retrieval: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """
    The Chief of Staff's side of the audit record, stored under AgentAuditLog.executionMeta["chief_of_staff"] in the CTO pilot's shape: WHAT IT DECIDED (the plan, summarised) next to
    WHAT THIS AGENT DID (the tools really offered and removed, the calls refused). None when no plan was given, so the stored telemetry stays exactly as it was. Plain JSON, bounded, no
    query text and no answer text. ``not_enforced`` says honestly which limits of the plan were only recorded: here only TOOL AVAILABILITY is enforced. NEVER RAISES.
    ``retrieval`` (optional, default None; exec_retrieval.retrieval_for_audit builds it, and only with ENABLE_GAUSSIAN_RAG_OPTIMIZATION on): the numbers-only record the Gaussian Optimizer learns from, stored under
    applied.retrieval exactly as the CTO's is. With None the record is byte-for-byte what it was before this parameter existed.
    """
    if not isinstance(execution_plan, dict):
        return None
    try:
        constraints = execution_plan.get("constraints") if isinstance(execution_plan.get("constraints"), dict) else {}
        gate = execution_plan.get("memory_gate") if isinstance(execution_plan.get("memory_gate"), dict) else {}
        split = execution_plan.get("decomposition") if isinstance(execution_plan.get("decomposition"), dict) else {}
        parallel = execution_plan.get("parallel_execution") if isinstance(execution_plan.get("parallel_execution"), dict) else {}
        record = {
            "enforced": execution_plan.get("status") == "ready",
            "role": role,
            "plan": {
                "status": execution_plan.get("status"), "query_type": execution_plan.get("query_type"), "classification_source": execution_plan.get("classification_source"),
                "user_tier": execution_plan.get("user_tier"), "selected_agents": _strs(execution_plan.get("selected_agents"), 6, 40), "execution_mode": execution_plan.get("execution_mode"),
                "high_risk": execution_plan.get("high_risk"), "estimated_cost_weight": execution_plan.get("estimated_cost_weight"), "confidence_score": execution_plan.get("confidence_score"),
                "router": execution_plan.get("router"), "notes": _strs(execution_plan.get("notes"), COS_META_NOTES, 300),
                "constraints": {"max_tool_rounds": constraints.get("max_tool_rounds"), "max_output_tokens": constraints.get("max_output_tokens"),
                                "allowed_tools": _strs(constraints.get("allowed_tools"), 40, 60), "disabled_tools": _strs(constraints.get("disabled_tools"), 40, 60),
                                "model_override": constraints.get("model_override")},
                "memory_gate": {"decision": gate.get("decision"), "mode": gate.get("mode"), "gated_agents": _strs(gate.get("gated_agents"), 6, 40), "reason": str(gate.get("reason") or "")[:300]},
                "decomposition": {"decomposed": split.get("decomposed"), "sub_task_count": split.get("sub_task_count"), "reason": str(split.get("reason") or "")[:200]},
                "parallel_status": parallel.get("status"),
                # Set by the endpoint's gateway when this agent was asked its slice of a decomposition INSTEAD of the user's own message: which sub-task, and its limits.
                "endpoint_sub_task": _slice_record(execution_plan.get("endpoint_sub_task")),
            },
            "applied": {"tools_offered": list(outcome.plan_tools_offered), "tools_removed": list(outcome.plan_tools_removed), "refused_calls": list(outcome.plan_refused_calls),
                        "model": model_used, "model_switched": False, "not_enforced": ["max_tool_rounds", "max_output_tokens", "model_override"]},
        }
        if retrieval is not None:  # only when the agent's own search was tuned and recorded (the flag on): with None the stored record is exactly what it was
            record["applied"]["retrieval"] = retrieval
        return record
    except Exception as exc:  # the audit row must never be lost to this
        logger.warning("exec_tools: the orchestration audit record could not be built (%s); the answer is recorded without it", type(exc).__name__)
        return None


def plan_execution_meta(role: str, execution_plan: Any, outcome: ExecOutcome, *, model_used: str, retrieval: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The ``execution_meta`` an agent hands to audit.record_response: {"chief_of_staff": cos_meta(...)}, or None when no plan was given (the row is then recorded exactly as before). ``retrieval`` as in cos_meta."""
    meta = cos_meta(role, execution_plan, outcome, model_used=model_used, retrieval=retrieval)
    return {"chief_of_staff": meta} if meta is not None else None


async def tool_loop(client: Any, role: str, *, model: str, max_tokens: int, system: str, messages: list[dict],
                    extra_tools: list[dict] | None = None, extra_handler: Any = None, log_suffix: str = "", user_tier: str | None = None, user_id: str = "",
                    rag_sources: list[str] | None = None, execution_plan: dict | None = None, withhold_tools: set[str] | None = None) -> tuple[Any, ExecOutcome]:
    """
    ONE answer with the role's read-only tools on offer. ``extra_tools``/``extra_handler`` let the CMO keep its generate_image tool in the same
    loop: the handler gets a tool_use block and returns a tool_result or None. Bounded by MAX_TOOL_ROUNDS, then one last call with tools off.
    ``user_tier`` is the caller's tier. Only for the CAO and COO on Enterprise or Consultation is record_prediction ADDED to the tools; with no tier (every existing caller) the list is exactly
    SPECS[role], as before. ``user_id`` and ``rag_sources`` are kept on the outcome for the prediction tool.
    ``execution_plan`` (optional, from the endpoint when the orchestration layer is on): the tools it switches off (plan_disabled_tools) are REMOVED from the list the model is offered AND
    refused if the model calls one anyway (a prompt is not a gate). Only tool availability is enforced. With no plan nothing changes: same tools, same loop, byte for byte.
    ``withhold_tools`` (optional): tool names the CALLER holds back for this one answer (the JIT fetch withholds save_memory on a turn that carries fetched papers), removed from the list and refused if called, exactly like a plan's.
    """
    outcome = ExecOutcome(role, user_tier=user_tier, user_id=user_id or "", rag_sources=list(rag_sources or []))
    if role not in SPECS:  # not one of the three roles: no tools at all, a plain call (same as a cross-check review)
        return await specialist_debug.logged_create(role, client, call="no-tools", model=model, max_tokens=max_tokens, system=system, messages=list(messages), **specialist_thinking_kwargs(model)), outcome

    predictive = prediction_tools.offered(role, user_tier)  # [] unless this role and tier may log predictions
    modelling = scenario_modeler.tool_offered(role, user_tier)  # [] unless ENABLE_SCENARIO_MODELING is on and this role and tier may run a what-if model
    disabled = plan_disabled_tools(role, execution_plan) | set(withhold_tools or ())  # empty with no plan and no withheld tool
    internal = internal_rag_tools.offered(role, user_tier)  # [] unless the caller is on the internal tier (4), the module is on and this role owns a tool: with no tier, the list is exactly as before
    if internal and isinstance(execution_plan, dict) and execution_plan.get("status") == "ready":  # an orchestrated run may SEARCH the knowledge base, but never decide a proposal as a side effect
        disabled = disabled | {spec["name"] for spec in internal if spec["name"] != internal_rag_tools.TOOL_QUERY}
    on_offer = [*(extra_tools or []), *SPECS[role], *predictive, *modelling, *internal]
    tools = [t for t in on_offer if t.get("name") not in disabled]
    if execution_plan is not None:
        outcome.plan_tools_offered = [t["name"] for t in tools]
        outcome.plan_tools_removed = [t["name"] for t in on_offer if t.get("name") in disabled]
    common: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "system": system, **specialist_thinking_kwargs(model)}  # thinking off for Sonnet, so it cannot spend the answer's cap
    if tools:  # every tool switched off: no list at all (an empty one is not a valid request)
        common["tools"] = tools
    removed_note = f" (removed by the orchestration plan: {outcome.plan_tools_removed})" if outcome.plan_tools_removed else ""
    log_tools_available(role, [t["name"] for t in extra_tools or []], log_suffix + (" (prediction tracking on)" if predictive else "") + removed_note)
    convo = list(messages)
    create = specialist_debug.creator(role)  # llm_cache.create plus one diagnostic line per call, labelled initial / tool-round-N / final-tools-off
    response = await create(client, messages=convo, **common)
    for _ in range(MAX_TOOL_ROUNDS):
        if response.stop_reason != "tool_use":
            return response, outcome
        results = []
        for block in response.content:
            if getattr(block, "type", None) != "tool_use":
                continue
            if getattr(block, "name", None) in disabled:  # switched off by the plan, called anyway: refused in code, never run
                logger.warning("exec_tools: %s refused for %s, the orchestration plan switched it off for this request", block.name, role)
                outcome.plan_refused_calls.append(str(block.name))
                results.append(_result(block, COS_TOOL_DISABLED.format(name=block.name), True))
                continue
            done = await handle_block(role, block, outcome)
            if done is None and extra_handler is not None:
                done = await extra_handler(block)
            results.append(done or _result(block, f"Unknown tool. Only {', '.join([*(t['name'] for t in extra_tools or []), *tool_names(role)])} exist.", True))
        if not results:
            return response, outcome
        convo = [*convo, {"role": "assistant", "content": response.content}, {"role": "user", "content": results}]
        response = await create(client, messages=convo, **common)
    if response.stop_reason == "tool_use":
        pending = [{"type": "tool_result", "tool_use_id": b.id, "is_error": True, "content": "Tool limit reached. Write your final answer now."}
                   for b in response.content if getattr(b, "type", None) == "tool_use"]
        convo = [*convo, {"role": "assistant", "content": response.content}, {"role": "user", "content": pending}]
        response = await create(client, messages=convo, tool_choice={"type": "none"}, **common)
    return response, outcome
