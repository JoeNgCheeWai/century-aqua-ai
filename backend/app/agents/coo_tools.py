"""
The COO's AUTHORITY tools: the COO is the SOLE approver of executive tasks. COO ONLY. Five tools (the fifth, promote_memory, is the memory review below):

review_executive_task(task_id, decision, reasoning)   decision is 'approve', 'reject' or 'escalate'. ``task_id`` is the audit entry number. Any
                                                      pending task of the CTO, CAO or CMO (never the COO's own).
  approve   -> the SAME shared approval path a person's click uses (authorization.apply_decision): recorded as AI_COO, atomic and final, the stored plan
               re-validated, run once, a pull request opened and NEVER merged. The executive then proceeds on its own.
  reject    -> the same path with 'reject': the task is cancelled, nothing runs, the reason is on record.
  escalate  -> the task stays Pending for the CEO. If it is CRITICAL (see coo_escalation.critical_reasons) the CEO is ALSO NOTIFIED, by code.
notify_ceo_of_critical_decision(task_id, explanation, recommendation)   tell the CEO, in plain language, why a task needs them (a notification, not a box).
get_all_audit_logs(agent_id, action_type, limit)      read-only: decision METADATA across all executives, never the text of a question or an answer.
generate_audit_report(period)                         code-written findings for a day, week or month (audit_report.py): what the COO approved, what is
                                                      waiting, and anything that looks wrong (unapproved execution, an approval that breaks today's rules).
promote_memory(signature)                             the memory review: move ONE executive memory from probation to active, so the other executives can find it.
  ``signature`` is the memory's id ("mem-" + 32 hex characters, ExecutiveMemory.vectorId). It calls app/memory/controller.promote, which sets the status (never a
  delete) and writes the AdminAuditLog row ``memory_status_change`` in the same transaction; this tool also writes its own row (action ``coo_memory_promotion``:
  the signature, the memory's role, what happened; never the memory's text), including for a refusal that reached the database. Rules, all in code:
    * COO ONLY, and only a memory whose reviewer is the COO in the controller's policy table (the CAO's, CTO's and CMO's). The COO's OWN memories are the CEO's to
      review (it never reviews itself), and the CEO's are never held back.
    * A CSO MEMORY IS ESCALATED, NOT PROMOTED (B-079, POLICY["roles"]["CSO"] has ``escalate_to: ceo``): the COO reviews it, but a CSO note can shape a scientific answer, so the CEO decides. Given
      the signature and the COO's reasoning, the tool leaves the note on probation and writes the AdminAuditLog row ``cso_note_escalated_to_ceo`` (fail closed: no row, no escalation). It does
      not need COO_AUTO_APPROVAL, because it approves nothing. The CEO then releases it through POST /api/memory/{signature}/promote.
    * ONLY A MEMORY ON PROBATION. An active one is a no-op; an ARCHIVED one is refused (an archive is a soft delete someone chose: restoring it is the CEO's).
    * THE SAME OFF SWITCH as approvals (COO_AUTO_APPROVAL), and the KILL SWITCH: a killed COO has no memory access, and an unreadable kill state refuses (fail closed).
    * BOUNDED per answer (MAX_PROMOTIONS_PER_TURN). It works from the SIGNATURE alone and does not show the memory's text first: a reviewer that cannot read what it is
      promoting is a weak review, so the signature should come from a person who has read it (see the design doc, "promote path").
  The tool changes nothing about WHAT is held on probation or when: that is the controller's write gate, untouched here.

THE RULES, ALL IN CODE (the COO is a model; it is never the only gate):
  * COO ONLY. Only the COO's tool list holds these names (exec_tools.SPECS), and handle() refuses any other role.
  * ONLY A PENDING EXECUTIVE TASK from the CTO, CAO or CMO. A decision is final: a task someone else already decided is refused.
  * CODE FLOOR ON APPROVAL. coo_escalation.critical_reasons lists what is critical (schema, security, governance, dependencies, billing, new integrations,
    commands, critical risk and, for the CAO and CMO, what code reserves for the CEO). If there is any, 'approve' does NOT approve: the task is escalated
    and the CEO is notified. completeness_reasons (not fully reported, failed self-check) refuse an approval too, but send it BACK: reject it with the reasons.
  * THE SAME OFF SWITCH. approve and reject need COO_AUTO_APPROVAL on. Escalate and notify never need it: they only hand a task to the CEO.
  * EVERYTHING IS ON THE RECORD, automatically (task_events): the executive's own audit log AND the COO's. The decision and its reasoning are also appended
    to the task's own row under ``authorizationRequest.coo_decisions`` (history, never overwritten).
  * BOUNDED per answer: MAX_DECISIONS_PER_TURN decisions, MAX_NOTIFICATIONS_PER_TURN notifications and MAX_AUDIT_QUERIES_PER_TURN audit reads or reports.

What this does NOT do: it does not read the code inside a file, so the COO decides from the summary, impact and the file PATHS, with the code floor
under it. A pull request opened by an approval is not a live change: a person still reviews and merges it. A notification is IN-APP only (no email or push).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.agents import coo_escalation, memory_tools
from app.agents import execution_plan as plan_rules
from app.governance import admin_store, audit_report, ceo_notifications, db, immune_review, operations_log, task_events
from app.governance.scoring import REVIEW_THRESHOLD
from app.memory import controller as memory_controller

logger = logging.getLogger(__name__)

REVIEW_TOOL, AUDIT_TOOL = "review_executive_task", "get_all_audit_logs"
NOTIFY_TOOL, REPORT_TOOL = "notify_ceo_of_critical_decision", "generate_audit_report"
PROMOTE_TOOL = "promote_memory"
CONSOLIDATE_TOOL = "consolidate_memories"
IMMUNE_REVIEW_TOOL, IMMUNE_TUNING_TOOL = "review_immune_flags", "recommend_immune_tuning"  # immune system OVERSIGHT: a read and a note for the CEO. Neither changes any rule, threshold or answer.
TOOL_NAMES = (REVIEW_TOOL, NOTIFY_TOOL, AUDIT_TOOL, REPORT_TOOL, PROMOTE_TOOL, CONSOLIDATE_TOOL, IMMUNE_REVIEW_TOOL, IMMUNE_TUNING_TOOL)
TUNING_ACTOR, TUNING_STATUS = "ai_coo", "pending_ceo_approval"
MIN_TUNING_CHARS, MAX_TUNING_CHARS, MAX_TUNING_PER_TURN, TUNING_TIMEOUT_SECONDS = 40, 2000, 1, 3.0
MAX_CONSOLIDATIONS_PER_TURN = 2
CONSOLIDATE_TIMEOUT_SECONDS = 20.0  # a consolidation reads and writes rows only (no model, no embedding); past this the report is returned without it
PROMOTE_LOG_ACTION = "coo_memory_promotion"  # this tool's own AdminAuditLog row (the status change itself is the controller's memory_status_change row)
PROMOTE_ACTOR = "ai_coo"  # who the status change is recorded as (the same ai_<role> pattern the memory tools use)
PROMOTE_REASON = "promoted from probation by the COO (promote_memory)"
ESCALATE_LOG_ACTION = "cso_note_escalated_to_ceo"  # B-079: the AdminAuditLog row the COO writes when it passes a CSO note on to the CEO (the note itself is not changed)
ESCALATE_STATUS = "pending_ceo_approval"
SIGNATURE = re.compile(r"^mem-[0-9a-f]{32}$")  # memory_tools.vector_id: "mem-" + the first 32 hex characters of a sha256
MAX_PROMOTIONS_PER_TURN = 3
ROLE = "coo"  # the only role that may use any of these tools
DECISIONS = ("approve", "reject", "escalate")
AGENTS = ("cao", "coo", "cto", "cmo")
DECIDABLE = ("cto", "cao", "cmo")  # the executives whose pending tasks the COO decides; never its own
KIND_LABEL = "executive task"
MAX_DECISIONS_PER_TURN = 5
MAX_NOTIFICATIONS_PER_TURN = 3
MAX_AUDIT_QUERIES_PER_TURN = 3
MAX_REASONING_CHARS = 600
MAX_LIMIT, DEFAULT_LIMIT = 25, 20
MAX_ID = 2_000_000_000  # fits the database's integer column
EXECUTION_FAILED = ("failed", "refused", "unconfigured", "already_claimed")

# action_type -> (SQL condition on AgentAuditLog, parameters). Fixed text only: nothing a model writes is ever put into SQL, only passed as a parameter.
ACTION_TYPES: dict[str, tuple[str, tuple[Any, ...]]] = {
    "pending": ('"humanAction" = CAST(%s AS "HumanAction")', ("Pending",)),
    "approved": ('"humanAction" = CAST(%s AS "HumanAction")', ("Approved",)),
    "rejected": ('"humanAction" = CAST(%s AS "HumanAction")', ("Rejected",)),
    "modified": ('"humanAction" = CAST(%s AS "HumanAction")', ("Modified",)),
    "coo_approved": ("\"authorizationRequest\"->'operational_review'->>'route' = %s", (operations_log.ROUTE_APPROVED,)),
    "coo_escalated": ("\"authorizationRequest\"->'operational_review'->>'route' IN (%s, %s)",
                      (operations_log.ROUTE_DECLINED, operations_log.ROUTE_UNAVAILABLE)),
    "coo_decision": ("jsonb_exists(\"authorizationRequest\", 'coo_decisions')", ()),
    "execution_failed": ("\"authorizationRequest\"->'execution'->>'status' IN (%s, %s, %s, %s)", EXECUTION_FAILED),
    "low_score": ('"constitutionalScore" < %s', (REVIEW_THRESHOLD,)),
}

Result = tuple[str, bool, str, int | None]  # (text for the model, ok, target, rows): the shape every executive tool returns


def _spec(name: str, description: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"name": name, "description": description, "input_schema": {"type": "object", "properties": props, "required": required}}


SPECS: list[dict[str, Any]] = [
    _spec(REVIEW_TOOL,
          "Decide ONE pending task of the CTO, CAO or CMO (an audit entry from get_all_audit_logs with action_type 'pending'). 'approve' records your approval and, if the task "
          "has a plan, opens a pull request that a person still merges, and the executive then proceeds on its own; 'reject' cancels it; 'escalate' sends it to the CEO. Code "
          "refuses an approval, and escalates instead and notifies the CEO, for anything critical (schema, security, governance, dependencies, billing, new integrations, "
          "commands, critical risk). A decision is final. Give a brief, specific reason.",
          {"task_id": {"type": "string", "description": "The audit entry number of the task, e.g. \"42\"."},
           "decision": {"type": "string", "enum": list(DECISIONS)},
           "reasoning": {"type": "string", "description": "Why, in one or two plain sentences. It is stored on the record."}},
          ["task_id", "decision", "reasoning"]),
    _spec(NOTIFY_TOOL,
          "Tell the CEO about a CRITICAL decision, in plain language, as a notification (not a box). Use it after you escalate a critical task. explanation says WHY it is "
          "critical in words a non-technical CEO understands (no file names or jargon); recommendation says what you advise. The CEO can discuss it with you before deciding.",
          {"task_id": {"type": "string", "description": "The audit entry number of the critical task."},
           "explanation": {"type": "string", "description": "Why this is critical, in plain language."},
           "recommendation": {"type": "string", "description": "What you recommend the CEO decides, and why."}},
          ["task_id", "explanation", "recommendation"]),
    _spec(AUDIT_TOOL,
          "Read the audit log across ALL executives: past actions, decisions and errors. Read-only; decision metadata only (who, when, risk, decision, pull request status, "
          "files a task would change), never the text of a question or an answer. action_type narrows it: " + ", ".join(ACTION_TYPES) + ". Use agent_id 'all' for every executive.",
          {"agent_id": {"type": "string", "enum": [*AGENTS, "all"]},
           "action_type": {"type": "string", "enum": list(ACTION_TYPES), "description": "Optional."},
           "limit": {"type": "integer", "description": f"How many entries, 1-{MAX_LIMIT} (default {DEFAULT_LIMIT}), newest first."}},
          ["agent_id"]),
    _spec(REPORT_TOOL,
          "Generate a code-written audit report for a period: day, week or month. It counts what each executive submitted and what was decided, and flags anything that looks wrong "
          "(a pull request with no approval, an approval nobody is recorded for, an approval of something now critical, a task waiting too long). It also says what it cannot see. "
          "Report only what it says; never add a finding it did not give.",
          {"period": {"type": "string", "enum": list(audit_report.PERIODS)}}, ["period"]),
    _spec(PROMOTE_TOOL,
          "Promote ONE executive memory from probation to active, so the other executives can find it. A memory is on probation when the memory controller held it back as "
          "borderline: it is saved but not served to anyone. signature is the memory's id, 'mem-' followed by 32 hex characters; the CEO or the memory decision log gives it "
          "to you, you cannot guess it. You can promote the CAO's, CTO's and CMO's memories only: your own are the CEO's to review, and an archived memory stays archived. "
          "It needs the same switch as approvals. It records who promoted what, never the memory's text. A CSO memory you do NOT promote: give its signature AND your reasoning "
          "(is it a lasting, sourced scientific lesson, or a guess?) and it is escalated to the CEO, who decides; it stays on probation, not served, until then.",
          {"signature": {"type": "string", "description": "The memory's id, e.g. mem-0123456789abcdef0123456789abcdef."},
           "reasoning": {"type": "string", "description": "Only for a CSO memory: why the CEO should (or should not) release it, in one or two plain sentences. It is stored on the record."}},
          ["signature"]),
    _spec(CONSOLIDATE_TOOL,
          "Merge SIMILAR executive memories that are on probation into ONE active memory per group, and archive the other episodes (they are kept, never deleted). Similarity is a fixed "
          "word-overlap rule, so the same memories always merge the same way; the kept memory is the best-worded one, unchanged. Only the CAO's, CTO's and CMO's memories (your own are "
          "the CEO's). preview=true shows what WOULD merge and changes nothing; otherwise it needs the same switch as approvals. Every merge is on the audit record (memory_consolidation).",
          {"role": {"type": "string", "enum": ["CAO", "CTO", "CMO"], "description": "Optional: only this role's memories. Left out, all three."},
           "preview": {"type": "boolean", "description": "True to only show what would be merged."}}, []),
    _spec(IMMUNE_REVIEW_TOOL,
          "Read what the IMMUNE SYSTEM has flagged or blocked: prompt-injection blocks, specialist answers flagged as off-role, and runs stopped for spend. Read-only; counts by guardrail, "
          "severity and agent, and the newest ten events with their reasons (never a question's text). Severity is assigned by code from the guardrail type, not measured. Only output flags "
          "name an agent. The log cannot say which flags were WRONG: judge false positives from the reasons. Report only what it says.",
          {"days_back": {"type": "integer", "description": f"How many days back, 1-{immune_review.MAX_DAYS} (default {immune_review.DEFAULT_DAYS})."},
           "guardrail_type": {"type": "string", "enum": list(immune_review.GUARDRAILS), "description": "Optional."},
           "agent_role": {"type": "string", "description": "Optional: only output flags about this role, e.g. cao."},
           "min_severity": {"type": "string", "enum": list(immune_review.SEVERITIES), "description": "Optional: this severity or higher."}}, []),
    _spec(IMMUNE_TUNING_TOOL,
          "Record YOUR analysis of the immune system, with the rule or threshold changes you recommend, for the CEO to review. It CHANGES NOTHING: no rule, threshold or switch moves; it only "
          "writes your text to the audit log as pending. Base it on what review_immune_flags returned: false-positive patterns, how well each guardrail works, the cost-anomaly threshold. "
          "Say what you saw, what you suggest and what you could not tell. At most once per answer.",
          {"analysis": {"type": "string", "description": f"Your analysis and recommendation in plain language, {MIN_TUNING_CHARS}-{MAX_TUNING_CHARS} characters."}}, ["analysis"]),
]


# ------------------------------------------------------------------------------------------------ small helpers
def _fail(text: str, target: str = "") -> Result:
    return text, False, target, None


def parse_task_id(value: Any) -> int | None:
    """The audit entry number from what the model wrote ("42", "#42", 42), or None. A bool, a negative or an absurd number is not an id."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().lstrip("#").isdigit():
        number = int(value.strip().lstrip("#"))
    else:
        return None
    return number if 0 < number <= MAX_ID else None


def clean_reasoning(value: Any) -> str:
    """The COO's reason, trimmed, capped and with anything that looks like a key masked. '' if there is none (a decision needs a reason)."""
    return plan_rules.redact_secrets(" ".join(value.split()))[:MAX_REASONING_CHARS] if isinstance(value, str) else ""


def _clamp(value: Any, default: int, high: int) -> int:
    return default if not isinstance(value, int) or isinstance(value, bool) else max(1, min(high, value))


def _coo_verdict(decision: str, reasoning: str) -> dict[str, Any]:
    """The same shape coo_review.CooVerdict.as_dict() stores, so the diagnostic and the Operations Summary read it unchanged."""
    return {"approved": decision == "approve", "reasons": {"decision": reasoning}, "summary": reasoning, "failure": None}


# ------------------------------------------------------------------------------------------------ the database
def _read_task_sync(audit_id: int) -> dict[str, Any] | None:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "id","agentId","humanAction","humanActionBy","authorizationRequest" FROM "AgentAuditLog" WHERE "id"=%s', (audit_id,))
        rows = db.fetch_all(cur)
    return rows[0] if rows else None


def _append_decision_sync(audit_id: int, entry: dict[str, Any]) -> bool:
    """Append one decision to the task's own history (``coo_decisions``). Append only: an earlier decision is never overwritten or removed."""
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'UPDATE "AgentAuditLog" SET "authorizationRequest" = jsonb_set("authorizationRequest", \'{coo_decisions}\', '
            'COALESCE("authorizationRequest"->\'coo_decisions\', CAST(\'[]\' AS jsonb)) || CAST(%s AS jsonb)) '
            'WHERE "id"=%s AND jsonb_typeof("authorizationRequest") = \'object\' RETURNING "id"',
            (db.json_param([entry]), audit_id))
        return bool(db.fetch_all(cur))


def _note_sync(audit_id: int, entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
            ("ai_coo", "coo_task_decision", "AgentAuditLog", str(audit_id)[:60], db.json_param(entry)))


def _audit_sync(agent_id: str | None, action_type: str | None, limit: int) -> list[dict[str, Any]]:
    clauses, params = [], []
    if agent_id:
        clauses.append('"agentId" = %s')
        params.append(agent_id)
    if action_type:
        condition, extra = ACTION_TYPES[action_type]
        clauses.append(condition)
        params.extend(extra)
    sql = ('SELECT "id","agentId","timestamp","humanAction","humanActionBy","constitutionalScore","authorizationRequest" FROM "AgentAuditLog"'
           + (" WHERE " + " AND ".join(clauses) if clauses else "") + ' ORDER BY "timestamp" DESC, "id" DESC LIMIT %s')
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(sql, (*params, limit))
        return db.fetch_all(cur)


async def _best_effort(function: Any, *args: Any) -> bool:
    """Run one logging write without ever raising or hanging the answer. True if it ran."""
    if not db.is_configured():
        return False
    try:
        await asyncio.wait_for(db.run(function, *args), timeout=2.0)
        return True
    except Exception as exc:
        logger.error("coo_tools: could not write a record (%s)", type(exc).__name__)
        return False


async def _record(audit_id: int, decision: str, reasoning: str, outcome: str, agent_id: str | None = None, risk: str | None = None) -> bool:
    """
    Put the COO's decision on the record. Always APPENDS to ``coo_decisions`` (the full history, never overwritten). Also writes ``operational_review``
    so the Operations Summary counts it: an approval overwrites it (as the shared automatic path does), an escalation writes it only if the task has no
    review yet (the write is guarded, so an earlier review is never replaced). And it writes the AUTOMATIC task event (task_events) to the executive's
    own audit log and to the COO's, so no one has to log anything by hand. Returns True if the history was written.
    """
    from app.agents import operational_approval as oa

    entry = {"decision": decision, "reasoning": reasoning, "outcome": outcome, "by": oa.ACTOR, "at": oa._stamp(), "via": REVIEW_TOOL}
    written = await _best_effort(_append_decision_sync, audit_id, entry)
    if outcome == "approved":
        await oa._record(audit_id, operations_log.ROUTE_APPROVED, KIND_LABEL, [reasoning], _coo_verdict("approve", reasoning), force=True)
    elif outcome == "escalated":
        await oa._record(audit_id, operations_log.ROUTE_DECLINED, KIND_LABEL, [reasoning], _coo_verdict("escalate", reasoning))
    await _best_effort(_note_sync, audit_id, {"decision": decision, "outcome": outcome})
    await task_events.record(audit_id, agent_id, "coo_decision", decision=decision, outcome=outcome, reasoning=reasoning, risk=risk)
    print(f"COO decision: task={audit_id} decision={decision} outcome={outcome}", flush=True)
    return written


# ------------------------------------------------------------------------------------------------ review_cto_task
async def _apply(audit_id: int, decision: str) -> dict[str, Any] | str:
    """The shared approval path, as the delegate. The decision dict on success, or a plain error string (nothing was decided here)."""
    from app.agents import operational_approval as oa
    from app.api import authorization

    try:
        return await authorization.apply_decision(audit_id, decision, oa.ACTOR, remember=False)
    except Exception as exc:  # a person decided first, the gate refused, or the database failed: nothing was decided here
        detail = getattr(exc, "detail", None) or type(exc).__name__
        logger.error("coo_tools: could not %s audit #%s (%s)", decision, audit_id, type(exc).__name__)
        return f"NOT DECIDED: task #{audit_id} could not be {decision}d ({str(detail)[:200]}). Nothing was changed by you."


async def _load_pending_task(audit_id: int) -> tuple[dict[str, Any] | None, str, str]:
    """(the stored request, the executive's id, "") for a pending task of the CTO, CAO or CMO, else (None, "", a plain reason). Never raises past the caller's guard."""
    row = await db.run(_read_task_sync, audit_id)
    if row is None:
        return None, "", f"there is no audit entry #{audit_id}."
    agent = str(row["agentId"])
    if agent not in DECIDABLE:
        return None, "", f"audit entry #{audit_id} is a {agent.upper()} entry. You decide the CTO's, CAO's and CMO's tasks, never your own."
    request = admin_store.parse_json(row.get("authorizationRequest"))
    if not isinstance(request, dict):
        return None, agent, f"audit entry #{audit_id} has no authorization request, so there is nothing to decide."
    if str(row["humanAction"]) != "Pending":
        who = f" by {row['humanActionBy']}" if row.get("humanActionBy") else ""
        return None, agent, f"task #{audit_id} was already {row['humanAction']}{who}. A decision is final; nothing was changed."
    return request, agent, ""


def _reserved_for_ceo(request: dict[str, Any], agent: str = "") -> list[str]:
    """
    What code reserves for the CEO that the path and word rules do not see, for a CAO or CMO item: animals, chemicals, statutory reporting or money
    (exec_requests.sensitivity), and any risk above low or medium (exec_approval.DELEGABLE_RISK). For a RECOMMENDATION this MIRRORS exec_approval.ceo_gate,
    which authorization.apply_decision enforces on the COO whoever calls it. A plan a CAO or CMO submitted through submit_plan_for_approval has no ``kind``,
    so apply_decision would not see it: the same rule is applied here, keyed on WHO submitted it. A CTO plan is not covered (a CTO interface task may
    legitimately say "feed"): its critical list is coo_escalation.critical_reasons.
    """
    from app.agents import exec_approval, exec_requests

    if request.get("kind") != exec_requests.KIND and not (agent in ("cao", "cmo") and request.get("submitted_via")):
        return []
    reasons = list(exec_requests.sensitivity(request))
    if request.get("risk_level") not in exec_approval.DELEGABLE_RISK:
        reasons.append(f"it is rated {request.get('risk_level')} risk, and code reserves a {agent.upper() or 'CAO or CMO'} item above medium risk for the CEO")
    return reasons

def _approved_text(audit_id: int, done: dict[str, Any]) -> str:
    execution = done.get("execution") if isinstance(done.get("execution"), dict) else None
    if execution is None:
        tail = "It had no execution plan, so approving recorded the decision and nothing was run."
    elif execution.get("status") == "succeeded":
        tail = f"It opened a pull request: {execution.get('pr_url')}. It is NOT merged or live: a person still reviews and merges it."
    else:
        tail = f"The pull request could not be completed ({execution.get('status')}): {str(execution.get('error') or 'no detail')[:200]}. Nothing was merged."
    return f"Task #{audit_id} was approved by the COO. The executive may now proceed. {tail}"


def _plain_title(request: dict[str, Any], agent: str) -> str:
    return f"{agent.upper()} task needs your decision: {str(request.get('action_summary') or 'a task')[:140]}"


async def _notify(audit_id: int, agent: str, request: dict[str, Any], why: str, advice: str, risk: str | None) -> tuple[int | None, str]:
    """Create the CEO's notification and the event for it. Returns (notification id or None, plain message). NEVER RAISES."""
    new_id, message = await ceo_notifications.create(audit_id, agent, _plain_title(request, agent), why, advice, risk)
    if new_id is not None:
        await task_events.record(audit_id, agent, "ceo_notified", notification_id=new_id, risk=risk, explanation=why)
    return new_id, message


async def review_executive_task(task_id: Any, decision: Any, reasoning: Any) -> Result:
    """Decide one pending task of the CTO, CAO or CMO: approve, reject or escalate. NEVER RAISES. Returns (text for the model, ok, target, rows)."""
    from app.agents import operational_approval as oa

    audit_id = parse_task_id(task_id)
    target = f"task:{audit_id}" if audit_id else "task"
    if audit_id is None:
        return _fail('ERROR: task_id must be the audit entry number of the task, for example "42".', target)
    if decision not in DECISIONS:
        return _fail(f"ERROR: decision must be one of {', '.join(DECISIONS)}.", target)
    reason = clean_reasoning(reasoning)
    if not reason:
        return _fail("ERROR: give a reason. Every decision is stored with the COO's reasoning.", target)
    if not db.is_configured():
        return _fail("ERROR: the audit log is not available, so nothing was decided.", target)
    request, agent, problem = await _load_pending_task(audit_id)
    if request is None:
        return _fail(f"ERROR: {problem}", target)
    risk = request.get("risk_level") if request.get("risk_level") in ("low", "medium", "high", "critical") else None
    critical = [*coo_escalation.critical_reasons(request), *_reserved_for_ceo(request, agent)]

    if decision == "escalate":
        await _record(audit_id, decision, reason, "escalated", agent, risk)
        if critical:  # a critical escalation reaches the CEO as a notification made by code, so it cannot be forgotten
            notified, how = await _notify(audit_id, agent, request, "; ".join(dict.fromkeys(critical)) + ". " + reason, reason, "critical")
            tail = (f" The CEO was notified (notification #{notified}). Now call {NOTIFY_TOOL} to give them the plain-language explanation and your recommendation."
                    if notified else f" The CEO could NOT be notified ({how}); say so plainly.")
        else:
            tail = f" It is not critical, so no notification was sent; it waits in the CEO's decision list. Use {NOTIFY_TOOL} if the CEO should hear about it now."
        return f"Task #{audit_id} was escalated to the CEO and stays Pending with your reasoning on its record. Nothing was approved or run.{tail}", True, target, 1
    if not oa.enabled():
        return _fail(f"NOT DECIDED: COO approval authority is switched OFF ({oa.ENV_SWITCH} is not on), so task #{audit_id} stays Pending. "
                     "Escalate it instead, and tell the CEO plainly that you could not approve or reject it.", target)
    if decision == "approve":
        if critical:  # the code floor: a critical task is escalated whatever the COO decided, and the CEO is told
            why = "; ".join(dict.fromkeys(critical))
            await _record(audit_id, "approve", f"{reason} [Code escalated it instead: {why}]"[:MAX_REASONING_CHARS + 400], "escalated", agent, risk)
            notified, how = await _notify(audit_id, agent, request, why + ". " + reason, reason, "critical")
            note = f"The CEO was notified (notification #{notified})." if notified else f"The CEO could NOT be notified ({how}); say so plainly."
            return (f"NOT APPROVED: code escalated task #{audit_id} to the CEO because {why}. {note} Now call {NOTIFY_TOOL} to explain it in plain language. "
                    "Never describe it as approved.", False, target, 1)
        problems = coo_escalation.completeness_reasons(request)
        if problems:  # not critical, but not ready: it goes back, it does not go to the CEO
            return _fail(f"NOT APPROVED: task #{audit_id} is not ready: {'; '.join(problems)}. Reject it with these reasons so the executive fixes it and resubmits. "
                         "It is not critical, so the CEO is not involved.", target)
    done = await _apply(audit_id, decision)
    if isinstance(done, str):
        return _fail(done, target)
    await _record(audit_id, decision, reason, "approved" if decision == "approve" else "rejected", agent, risk)
    if decision == "reject":  # (an execution is logged by apply_decision itself, for every decider)
        return f"Task #{audit_id} was rejected by the COO and cancelled. Nothing was run. The decision is final and your reasoning is on its record.", True, target, 1
    return _approved_text(audit_id, done), True, target, 1


async def notify_ceo_of_critical_decision(task_id: Any, explanation: Any, recommendation: Any) -> Result:
    """Tell the CEO, in plain language, why a task is critical. Refreshes the notification code already made at escalation. NEVER RAISES."""
    audit_id = parse_task_id(task_id)
    target = f"task:{audit_id}" if audit_id else "task"
    if audit_id is None:
        return _fail('ERROR: task_id must be the audit entry number of the task, for example "42".', target)
    why = ceo_notifications.clean(explanation, ceo_notifications.MAX_EXPLANATION)
    advice = ceo_notifications.clean(recommendation, ceo_notifications.MAX_RECOMMENDATION)
    if not why or not advice:
        return _fail("ERROR: give both a plain-language explanation of WHY it is critical and your recommendation.", target)
    if not db.is_configured():
        return _fail("ERROR: the database is not available, so the CEO could not be notified.", target)
    request, agent, problem = await _load_pending_task(audit_id)
    if request is None:
        return _fail(f"ERROR: {problem}", target)
    notified, how = await _notify(audit_id, agent, request, why, advice, "critical")
    if notified is None:
        return _fail(f"NOT NOTIFIED: the CEO could not be notified ({how}). Say so plainly and do not claim they were told.", target)
    return (f"The CEO was notified (notification #{notified}, {how}): it shows in their Mission Control bell and decision list. It is in-app only, so it reaches them "
            "when Mission Control is open. They can discuss it with you before deciding, and the task stays Pending until they decide.", True, target, 1)


async def generate_audit_report(period: Any) -> Result:
    """
    The code-written audit report for a day, week or month. NEVER RAISES. Returns (text for the model, ok, target, rows).
    A SUCCESSFUL report also triggers the memory consolidation (see _consolidation_after_report): similar probation memories are merged, and the report says so.
    """
    text, ok = await audit_report.generate(period)
    if ok:
        note = await _consolidation_after_report()
        if note:
            text = f"{text}\n\n{note}"
    return text, ok, "audit_report", None


async def _consolidation_after_report() -> str | None:
    """
    The consolidation that runs when the COO generates its audit report. Best effort and never raises: the report must come back whatever happens here.
    * the COO is switched off, or its kill state cannot be read: nothing runs and nothing is said (a killed agent has no memory access).
    * COO_AUTO_APPROVAL on: consolidate for real, and report what was merged.
    * COO_AUTO_APPROVAL off (as shipped): only a PREVIEW, so the report says what is waiting without changing anything.
    Nothing to merge (the usual answer, and always in shadow mode, where nothing is held) adds no line to the report.
    """
    try:
        if not db.is_configured() or await memory_tools.switched_off(ROLE):
            return None
        from app.agents import operational_approval as oa

        live = oa.enabled()
        result = await asyncio.wait_for(memory_controller.consolidate(actor=PROMOTE_ACTOR, apply=live), timeout=CONSOLIDATE_TIMEOUT_SECONDS)
        if not result.get("ok") or not result.get("clusters"):
            return None
        return memory_controller.render_consolidation(result) + ("" if live else f"\nPreview only: COO approval authority is switched OFF ({oa.ENV_SWITCH} is not on), so nothing was merged.")
    except Exception as exc:  # the report is already written; consolidation is an extra
        logger.error("coo_tools: the consolidation after the audit report failed (%s); the report is returned without it", type(exc).__name__)
        return None


async def consolidate_memories(role: Any = None, preview: Any = None) -> Result:
    """
    Merge similar PROBATION memories into one active memory and archive the raw episodes (controller.consolidate). NEVER RAISES. Returns (text, ok, target, rows).
    Refused, with a plain reason and nothing changed: a role the COO does not review, no database, a switched-off COO or an unreadable kill state (fail closed), and, unless
    ``preview`` is true, the COO_AUTO_APPROVAL switch being off. A preview only reads.
    """
    target = "memory:consolidate"
    wanted = None
    if role is not None and not (isinstance(role, str) and not role.strip()):
        wanted = role.strip().upper() if isinstance(role, str) else ""
        if wanted not in ("CAO", "CTO", "CMO"):
            return _fail("ERROR: role must be CAO, CTO or CMO (or left out for all three). Your own memories are the CEO's to review. Nothing was changed.", target)
    if preview is not None and not isinstance(preview, bool):
        return _fail("ERROR: preview must be true or false. Nothing was changed.", target)
    if not db.is_configured():
        return _fail("ERROR: the database is not available, so nothing was consolidated.", target)
    off = await memory_tools.switched_off(ROLE)  # the kill switch is never shadowed or switched off: a killed COO has no memory access
    if off:
        return _fail(f"NOT CONSOLIDATED: {off}", target)
    from app.agents import operational_approval as oa

    if not preview and not oa.enabled():
        return _fail(f"NOT CONSOLIDATED: COO approval authority is switched OFF ({oa.ENV_SWITCH} is not on), so nothing was merged. Ask again with preview=true to see what would be "
                     "merged, and tell the CEO plainly that you could not merge it.", target)
    result = await memory_controller.consolidate(wanted, actor=PROMOTE_ACTOR, apply=not preview)
    text = memory_controller.render_consolidation(result)
    merged = sum(1 for c in (result.get("clusters") or []) if c.get("done"))
    return text, bool(result.get("ok")), target, merged if result.get("applied") else len(result.get("clusters") or [])


# ------------------------------------------------------------------------------------------------ promote_memory
def _memory_row_sync(signature: str) -> dict[str, Any] | None:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "role","title","status" FROM "ExecutiveMemory" WHERE "vectorId"=%s', (signature,))
        rows = db.fetch_all(cur)
    return rows[0] if rows else None


def _promotion_note_sync(signature: str, entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
            (PROMOTE_ACTOR, PROMOTE_LOG_ACTION, "ExecutiveMemory", signature[:60], db.json_param(entry)))


def _escalation_note_sync(signature: str, entry: dict[str, Any]) -> None:
    with db.transaction() as conn:
        conn.cursor().execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb))',
            (PROMOTE_ACTOR, ESCALATE_LOG_ACTION, "ExecutiveMemory", signature[:60], db.json_param(entry)))


async def _escalate_memory(signature: str, role: str, status: str, escalate_to: str, title: Any, reasoning: Any, target: str) -> Result:
    """
    The COO's review of a note whose policy says the CEO decides (the CSO's): record the escalation and change NOTHING else. The reasoning is the COO's own words (cleaned, secrets masked,
    bounded) and is required. FAIL CLOSED: if the audit row cannot be written the note is NOT escalated and the COO is told so, because an escalation nobody can see is not one.
    """
    why = clean_reasoning(reasoning)
    if not why:
        return _fail(f"ERROR: a {role} memory is the {escalate_to.upper()}'s to decide, so give your reasoning with it (one or two plain sentences: is it a lasting, sourced lesson?). "
                     "Call promote_memory again with the same signature and your reasoning. Nothing was recorded.", target)
    entry = {"signature": signature, "role": role, "previous_status": status, "escalated_to": escalate_to, "status": ESCALATE_STATUS, "reasoning": why, "by": PROMOTE_ACTOR}
    if not await _best_effort(_escalation_note_sync, signature, entry):
        return _fail("NOT ESCALATED: the escalation could not be written to the audit log, so the CEO cannot see it. The memory is unchanged, still on probation. "
                     "Do not say it was escalated.", target)
    logger.warning("coo_tools: the COO escalated a %s memory (%s) to the %s", role, signature, escalate_to.upper())
    return (f"Escalated: the {role} memory {signature} ('{str(title)[:120]}') is NOT active. It stays on probation, served to no one, until the {escalate_to.upper()} decides. "
            f"Your reasoning is on the audit record ({ESCALATE_LOG_ACTION}). Tell the {escalate_to.upper()} plainly that you did not promote it and that it is waiting for them."), True, target, 1


async def promote_memory(signature: Any, reasoning: Any = None) -> Result:
    """
    Promote ONE executive memory from probation to active (controller.promote). NEVER RAISES. Returns (text for the model, ok, target, rows).
    Refused, with a plain reason and nothing changed: a signature that is not a memory id, an agent that is switched off or whose kill state cannot be read, the
    COO_AUTO_APPROVAL switch off, no such memory, a memory the COO may not review (its own, the CEO's), an archived one. An already-active memory is a no-op.
    A memory whose role has ``escalate_to`` in the policy (the CSO's, B-079) is never promoted here: it is ESCALATED to the CEO with ``reasoning`` (see _escalate_memory), and that needs no
    COO_AUTO_APPROVAL (an escalation approves nothing). ``reasoning`` is used only for that and ignored for every other role.
    """
    text = signature.strip() if isinstance(signature, str) else ""
    target = f"memory:{text[:60]}" if text else "memory"
    if not SIGNATURE.match(text):
        return _fail('ERROR: signature must be a memory id: "mem-" followed by 32 lower-case hex characters (for example mem-0123456789abcdef0123456789abcdef).', target)
    if not db.is_configured():
        return _fail("ERROR: the database is not available, so nothing was promoted.", target)
    off = await memory_tools.switched_off(ROLE)  # the kill switch is never shadowed or switched off: a killed COO has no memory access
    if off:
        return _fail(f"NOT PROMOTED: {off}", target)
    from app.agents import operational_approval as oa

    row = await db.run(_memory_row_sync, text)  # read first: whether the switch below applies depends on the memory's role (an escalation approves nothing)
    if row is None:
        return _fail(f"ERROR: there is no memory with the signature {text}. Nothing was changed.", target)
    role, status = str(row["role"]), str(row["status"])
    policy = memory_controller.POLICY["roles"].get(role, {})
    reviewer, escalate_to = policy.get("review"), policy.get("escalate_to")
    if not escalate_to and not oa.enabled():
        return _fail(f"NOT PROMOTED: COO approval authority is switched OFF ({oa.ENV_SWITCH} is not on), so memory {text} stays as it is. "
                     "Tell the CEO plainly that you could not promote it.", target)
    if reviewer != ROLE:
        who = "the CEO" if reviewer == "ceo" else "no one: it is never held back" if reviewer == "none" else "someone else"
        return _fail(f"NOT PROMOTED: a {role} memory is reviewed by {who}, not by you. You review the CAO's, CTO's and CMO's memories only. Nothing was changed.", target)
    note = {"signature": text, "role": role, "previous_status": status}
    if status == "archived":
        await _best_effort(_promotion_note_sync, text, {**note, "outcome": "refused_archived"})
        return _fail("NOT PROMOTED: that memory is ARCHIVED, which is a deliberate soft delete, not a hold. Restoring it is the CEO's decision. Nothing was changed.", target)
    if status == "active":
        return f"Memory {text} ({role}) is already active. Nothing was changed.", True, target, 0
    if status != "probation":
        return _fail(f"ERROR: that memory has the status {status!r}, which this tool does not promote from. Nothing was changed.", target)
    if escalate_to:  # the CSO's: the COO reviews, the CEO decides
        return await _escalate_memory(text, role, status, str(escalate_to), row.get("title", ""), reasoning, target)
    result = await memory_controller.promote(text, PROMOTE_ACTOR, PROMOTE_REASON, by_vector_id=True)
    if not result.get("ok"):
        await _best_effort(_promotion_note_sync, text, {**note, "outcome": "failed", "reason": str(result.get("reason"))[:80]})
        return _fail(f"NOT PROMOTED: the memory controller could not change it ({result.get('reason')}). Nothing was changed.", target)
    await _best_effort(_promotion_note_sync, text, {**note, "outcome": "promoted" if result.get("changed") else "unchanged", "previous_status": result.get("previous", status)})
    logger.warning("coo_tools: the COO promoted a %s memory (%s) from probation to active", role, text)
    return (f"Promoted: the {role} memory {text} ('{str(row['title'])[:120]}') is now active, so the executives can find it. The change is on the audit record "
            "(memory_status_change and coo_memory_promotion)."), True, target, 1


# ------------------------------------------------------------------------------------------------ get_audit_logs
def _row_text(row: dict[str, Any]) -> str:
    """One audit entry as a few lines of METADATA. Never a question or an answer."""
    request = admin_store.parse_json(row.get("authorizationRequest"))
    request = request if isinstance(request, dict) else {}
    review = request.get("operational_review") if isinstance(request.get("operational_review"), dict) else {}
    execution = request.get("execution") if isinstance(request.get("execution"), dict) else {}
    line = (f"[{row['id']}] {admin_store.iso_utc(row.get('timestamp'))} | {row['agentId']} | decision: {row['humanAction']} by {row.get('humanActionBy') or 'nobody'} "
            f"| score {row.get('constitutionalScore')} | risk: {request.get('risk_level') or 'n/a'} | route: {review.get('route') or 'none'} "
            f"| pull request: {execution.get('status') or 'none'} | {str(request.get('action_summary') or 'no request')[:160]}")
    plan = request.get("execution_plan") if isinstance(request.get("execution_plan"), dict) else None
    if plan:
        files = [f"{i.get('path')} ({len(str(i.get('content', '')))} chars)" for i in plan.get("files_to_update", []) if isinstance(i, dict)]
        line += "\n    changes: " + ", ".join(files[:6]) + (f" and {len(files) - 6} more" if len(files) > 6 else "")
    if request.get("files_to_change"):  # a plan submitted through submit_plan_for_approval names its files here (it has no file contents)
        names = [str(p) for p in request["files_to_change"] if isinstance(p, str)]
        line += "\n    would change: " + ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    if str(row["agentId"]) in DECIDABLE and str(row["humanAction"]) == "Pending" and request:
        critical = [*coo_escalation.critical_reasons(request), *_reserved_for_ceo(request, str(row["agentId"]))]
        problems = coo_escalation.completeness_reasons(request)
        line += "\n    impact: " + str(request.get("impact") or "not stated")[:200]
        line += "\n    code check: " + (("CRITICAL, so it is the CEO's: " + "; ".join(dict.fromkeys(critical))) if critical
                                         else (("not ready: " + "; ".join(problems)) if problems else "no critical reason found; the COO may decide it"))
    decisions = request.get("coo_decisions") if isinstance(request.get("coo_decisions"), list) else []
    if decisions and isinstance(decisions[-1], dict):
        last = decisions[-1]
        line += f"\n    COO decision: {last.get('decision')} -> {last.get('outcome')} ({str(last.get('reasoning') or '')[:160]})"
    return line


async def get_all_audit_logs(agent_id: Any, action_type: Any = None, limit: Any = None) -> Result:
    """Read recent audit entries across ALL the executives, newest first. NEVER RAISES. Returns (text, ok, target, rows)."""
    who = agent_id.strip().lower() if isinstance(agent_id, str) else ""
    if who not in (*AGENTS, "all"):
        return _fail(f"ERROR: agent_id must be one of {', '.join([*AGENTS, 'all'])}.", "audit_log")
    kind = action_type if isinstance(action_type, str) and action_type.strip() else None
    if kind is not None and kind not in ACTION_TYPES:
        return _fail(f"ERROR: action_type must be one of {', '.join(ACTION_TYPES)} (or left out).", "audit_log")
    if not db.is_configured():
        return _fail("ERROR: the audit log is not available", "audit_log")
    rows = await db.run(_audit_sync, None if who == "all" else who, kind, _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT))
    if not rows:
        return "The audit log has no matching entries.", True, "audit_log", 0
    return f"{len(rows)} audit entr(ies), newest first (metadata only):\n" + "\n".join(_row_text(r) for r in rows), True, "audit_log", len(rows)


# ------------------------------------------------------------------------------------------------ immune system oversight
def _render_immune(data: dict[str, Any]) -> str:
    f = data["filters"]
    shown = ", ".join(f"{k}={v}" for k, v in f.items() if v) or "none"
    lines = [f"Immune system, last {data['window_days']} day(s) (filters: {shown}): {data['total']} event(s).", data["severity_note"]]
    if not data["total"]:
        return "\n".join(lines + ["Nothing matched. That means nothing was logged, not that the guardrails are working: they log only what they block or flag, and only while ENABLE_IMMUNE_SYSTEM is on."])
    lines.append("By guardrail: " + ", ".join(f"{k} {n}" for k, n in data["by_guardrail"].items()))
    lines.append("By severity: " + ", ".join(f"{k} {n}" for k, n in data["by_severity"].items() if n))
    lines.append("By agent (output flags only): " + (", ".join(f"{k} {n}" for k, n in data["by_agent"].items()) or "none"))
    lines.append(f"Newest {len(data['recent'])}:")
    lines += [f"[{i['id']}] {i['timestamp']} | {i['guardrail']} ({i['severity']}) {i['outcome']}" + (f" | {i['agent']}" if i["agent"] else "") + (f" via {i['checked_by']}" if i["checked_by"] else "")
              + f" | {i['reason']}" for i in data["recent"]]
    return "\n".join(lines)


async def review_immune_flags(days_back: Any = None, guardrail_type: Any = None, agent_role: Any = None, min_severity: Any = None) -> Result:
    """Read-only summary of the immune system's flags (immune_review.summarize). NEVER RAISES. Returns (text, ok, target, rows). Never a question's text."""
    target = "immune_flags"
    if not db.is_configured():
        return _fail("ERROR: the audit log is not available, so the immune system's flags cannot be read. Do not say there were none.", target)
    try:
        data = await asyncio.wait_for(immune_review.summarize(days_back, guardrail_type, agent_role, min_severity), timeout=10.0)
    except immune_review.FilterError as exc:
        return _fail(f"ERROR: {exc}", target)
    except Exception as exc:
        logger.error("coo_tools: review_immune_flags could not read (%s)", type(exc).__name__)
        return _fail("ERROR: the immune system's flags could not be read. Do not say there were none.", target)
    return _render_immune(data), True, target, data["total"]


def _tuning_sync(details: dict[str, Any]) -> str:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details") VALUES (%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING "id"',
                    (TUNING_ACTOR, immune_review.RECOMMEND_ACTION, "ImmuneSystem", "tuning", db.json_param(details)))
        return str(db.fetch_all(cur)[0]["id"])


async def recommend_immune_tuning(analysis: Any) -> Result:
    """
    Log the COO's analysis as an ``immune_tuning_recommended`` AdminAuditLog row, status pending_ceo_approval. NEVER RAISES. It changes NO rule, threshold or switch: the row is a note for the CEO
    (the shape of coo_memory_promotion's row). The text is cleaned (secrets masked, spaces collapsed) and bounded. Returns (text, ok, target, rows).
    """
    target = "immune_tuning"
    text = " ".join(plan_rules.redact_secrets(analysis).split()) if isinstance(analysis, str) else ""
    if len(text) < MIN_TUNING_CHARS:
        return _fail(f"ERROR: give your analysis in at least {MIN_TUNING_CHARS} characters: what you saw in the flags, what you recommend and what you could not tell. Nothing was recorded.", target)
    if len(text) > MAX_TUNING_CHARS:
        return _fail(f"ERROR: the analysis is {len(text)} characters; the limit is {MAX_TUNING_CHARS}. Shorten it. Nothing was recorded.", target)
    if not db.is_configured():
        return _fail("NOT RECORDED: the audit log is not available, so the CEO cannot see this recommendation. Do not say it was recorded.", target)
    try:
        row_id = await asyncio.wait_for(db.run(_tuning_sync, {"analysis": text, "status": TUNING_STATUS, "recommended_by": "coo", "changes_applied": False}), timeout=TUNING_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.error("coo_tools: recommend_immune_tuning could not write (%s)", type(exc).__name__)
        return _fail("NOT RECORDED: the recommendation could not be written. Do not say it was recorded.", target)
    return (f"Recorded as audit entry #{row_id} ({immune_review.RECOMMEND_ACTION}, {TUNING_STATUS}). Nothing was changed: no rule, threshold or switch moved. The CEO decides whether to act on it. "
            "Say it was recorded for the CEO's review, never that it was applied."), True, target, 1


# ------------------------------------------------------------------------------------------------ the entry point exec_tools calls
async def handle(role: str, name: str, args: dict[str, Any], outcome: Any) -> Result:
    """Run one of the COO's tools for ``role``. Refuses every role but the COO. Bounded per answer. NEVER RAISES."""
    if role != ROLE or name not in TOOL_NAMES:
        return _fail(f"{name} is not one of your tools")
    try:
        if name == IMMUNE_REVIEW_TOOL:  # a read: it shares the audit-read allowance
            if getattr(outcome, "audit_queries", 0) >= MAX_AUDIT_QUERIES_PER_TURN:
                return _fail(f"Audit-read limit reached ({MAX_AUDIT_QUERIES_PER_TURN} per answer). Work with what you have already read.", "immune_flags")
            outcome.audit_queries = getattr(outcome, "audit_queries", 0) + 1
            return await review_immune_flags(args.get("days_back"), args.get("guardrail_type"), args.get("agent_role"), args.get("min_severity"))
        if name == IMMUNE_TUNING_TOOL:
            if getattr(outcome, "immune_tunings", 0) >= MAX_TUNING_PER_TURN:
                return _fail("A tuning recommendation was already recorded in this answer. Put any further thoughts in your reply to the CEO.", "immune_tuning")
            outcome.immune_tunings = getattr(outcome, "immune_tunings", 0) + 1
            return await recommend_immune_tuning(args.get("analysis"))
        if name == REVIEW_TOOL:
            if getattr(outcome, "coo_decisions", 0) >= MAX_DECISIONS_PER_TURN:
                return _fail(f"Decision limit reached ({MAX_DECISIONS_PER_TURN} per answer). Tell the CEO which tasks are still waiting.", "task")
            outcome.coo_decisions = getattr(outcome, "coo_decisions", 0) + 1
            return await review_executive_task(args.get("task_id"), args.get("decision"), args.get("reasoning"))
        if name == NOTIFY_TOOL:
            if getattr(outcome, "ceo_notifications", 0) >= MAX_NOTIFICATIONS_PER_TURN:
                return _fail(f"Notification limit reached ({MAX_NOTIFICATIONS_PER_TURN} per answer). Tell the CEO plainly which critical tasks you could not announce.", "task")
            outcome.ceo_notifications = getattr(outcome, "ceo_notifications", 0) + 1
            return await notify_ceo_of_critical_decision(args.get("task_id"), args.get("explanation"), args.get("recommendation"))
        if name == PROMOTE_TOOL:
            if getattr(outcome, "memory_promotions", 0) >= MAX_PROMOTIONS_PER_TURN:
                return _fail(f"Promotion limit reached ({MAX_PROMOTIONS_PER_TURN} per answer). Tell the CEO which memories are still on probation.", "memory")
            outcome.memory_promotions = getattr(outcome, "memory_promotions", 0) + 1
            return await promote_memory(args.get("signature"), args.get("reasoning"))
        if name == CONSOLIDATE_TOOL:
            if getattr(outcome, "memory_consolidations", 0) >= MAX_CONSOLIDATIONS_PER_TURN:
                return _fail(f"Consolidation limit reached ({MAX_CONSOLIDATIONS_PER_TURN} per answer). Tell the CEO which memories are still on probation.", "memory")
            outcome.memory_consolidations = getattr(outcome, "memory_consolidations", 0) + 1
            return await consolidate_memories(args.get("role"), args.get("preview"))
        if getattr(outcome, "audit_queries", 0) >= MAX_AUDIT_QUERIES_PER_TURN:
            return _fail(f"Audit-read limit reached ({MAX_AUDIT_QUERIES_PER_TURN} per answer). Work with what you have already read.", "audit_log")
        outcome.audit_queries = getattr(outcome, "audit_queries", 0) + 1
        if name == REPORT_TOOL:
            return await generate_audit_report(args.get("period"))
        return await get_all_audit_logs(args.get("agent_id"), args.get("action_type"), args.get("limit"))
    except Exception as exc:  # a tool must never take the app down
        logger.error("coo_tools: %s failed (%s)", name, type(exc).__name__)
        return _fail(f"ERROR: {name} could not be completed ({type(exc).__name__}). Nothing was changed.")
