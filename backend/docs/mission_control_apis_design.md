# Mission Control Dashboard: backend APIs (design)

Status: DESIGN ONLY. Nothing here is implemented. Four read-only `GET` endpoints under `/api/admin`, built on existing tables and helpers.
No migration, no new table, no write path. Written from the code as it is at commit 9d15779 plus the working tree.

---

## 1. Data sources inventory

### 1.1 AgentAuditLog (`audit.py`, Prisma `AgentAuditLog`)
One row per executive answer or executor/council model call. Columns: `id, agentId, userId, query, response, constitutionalScore (1-100, 0 = failed/blocked), sourcesCited[], reasoningChain[], scenarios, preConsultationRequests, authorizationRequest (json), humanAction (Pending|Approved|Modified|Rejected), humanActionAt, humanActionBy, executionMeta (json), timestamp`.
Indexes: `(agentId, timestamp)`, `(userId, timestamp)`, `(humanAction)`.
- `executionMeta` (written by `audit.record_execution`, also used by the Council's `record_agent_run`): `{orchestration_id, status: success|failed|blocked_by_kill_switch, input_tokens, output_tokens, thinking_tokens, cost_usd, attempts, error, user_tier, query_preview (50 chars), model, attempt_log}` plus `stage`, `domain` for Council calls. NULL on ordinary answers.
- `query` and `response` are free text (up to 20,000 chars). The new endpoints must never return them (section 5).

### 1.2 AdminAuditLog (Prisma `AdminAuditLog`)
`id, actorId, action, targetType, targetId, details (json), ipAddress, timestamp`. Indexes: `(timestamp)`, `(actorId, timestamp)`. **No index on `action`.**
Known actions: `agent_reset`, `agent_kill`, `agent_restore` (kill_switch.py), `memory_decision`, `memory_status_change` (memory controller), `coo_task_decision`, `coo_memory_promotion` (coo_tools.py), `executive_queue`, `council_governance` (one row per Council session: ids, statuses, counts, never text).
No endpoint exposes this table today.

### 1.3 Cost tracking
- **Persistent, per call:** `AgentAuditLog.executionMeta` (above). This is the only durable per-call cost record.
- **In-memory only:** `orchestrator_agent.CostTracker.orchestrations` (`OrchestrationCost`: estimate plus `actual_*` fields). It is per process and lost on restart or redeploy, so it is NOT a data source for the API.
- **Cost is a flat price, not token pricing.** `llm_executor` charges `registry.cost_per_query_usd` per billable API call (a retry is another call). Tokens are real counts. Every dollar figure the API returns must carry `cost_basis`.
- **`TokenLedger` (Prisma) is not LLM cost.** It is the payout record for negative-design-space donations: `id, contributorId, donationSignature, amount (Int), kind, createdAt`, unique `(donationSignature, kind)`, index `(contributorId, createdAt)`. The name `token-ledger` is a naming trap, so the endpoint keeps the two concepts in separate sections.
- `CouncilSessionLog` has `modelCalls` and `totalTokens` (one total, no input/output split). Council calls are ALSO in `AgentAuditLog.executionMeta` (orchestration_id = session id), so adding both would double count. `executionMeta` is the single cost source.

### 1.4 Agent metadata (`registry.py`)
`AgentSpec`: `agent_id, title, key_env, answer_path, min_tier, cost_per_query_usd, max_output_tokens, model_tier (haiku|sonnet|opus)`, derived `available`. `AGENTS` = cao, coo, cto, cmo; `PUBLIC_AGENTS` = dr_aqua (`answer_path=None`).
Tier ladder: free < pro < enterprise < consultation < internal. Current `min_tier`: cao enterprise, coo pro, cto internal, cmo consultation, dr_aqua free.

### 1.5 Kill switch state (`kill_switch.py`, Prisma `AgentState`)
`AgentState`: `agentId (unique), conversationHistory (json: query/reply text), resetEpoch, lastReset, killedAt, killedBy, constitutionalViolations, updatedAt`. One row per agent, created lazily on first use (an agent with no row has never been used and is not killed).
- `killed_agents(ids)` returns `{agent: {killed_at, killed_by}}`. It returns `{}` if the database is not configured or the `killedAt` column is missing, and raises `KillSwitchUnavailable` on any other read problem (fail closed).
- `conversationHistory` holds question text and must not be exposed.

### 1.6 Memory controller (`memory/controller.py`, Prisma `ExecutiveMemory`)
`ExecutiveMemory.status`: `active | probation | archived` (soft delete only). Probation is only set in `enforce` mode (the default is `shadow`, where nothing is held).
`controller.list_held()` returns `(items, total)`, oldest first, capped at `HELD_LIMIT = 500`. Item: `{signature (vectorId), title, agent_name, created_at, salience_score, salience_band, review_by}`. It raises `StatusColumnMissing` when the migration is absent. `GET /api/memory/held` already serves this (404 when empty, by design). Reviewer by role: the COO reviews CAO/CTO/CMO memories; the CEO reviews the COO's.
Held memories are not CEO approvals except the COO's own, so they are not part of `escalations` in v1 (see section 7).

### 1.7 Sources of "pending for the CEO"
| Source | Pending condition | Notes |
|---|---|---|
| `CeoNotification` | `status IN (unread, read)` | The COO decides everything except CRITICAL items, which it escalates here. `auditId` links to the task. |
| `AgentAuditLog` | `authorizationRequest IS NOT NULL AND humanAction='Pending'` | Includes tasks the COO can still decide itself, so it is a superset of "CEO approvals". |
| `CouncilSessionLog` | `status IN (ESCALATED_TO_CEO, NEEDS_CEO_INPUT) AND humanAction='Pending'` | Terminal sessions waiting for a decision. |
| `NegativeDonationStaging` | `status='pending_escalation'` | Approved by `PATCH /api/donations/negative/{signature}/approve`. |

### 1.8 Existing endpoints to reuse, not duplicate
| Route | Key | Gives |
|---|---|---|
| `GET /api/audit-logs` | council | Paginated `AgentAuditLog` with full text |
| `GET /api/ceo-notifications` | council | Paginated `CeoNotification`, `unread` badge |
| `GET /api/council/sessions` | council | Paginated Council sessions |
| `GET /api/memory/held` | admin | Held memories |
| `GET /api/operations/summary`, `GET /api/coo-decisions` | council | Operations and COO decision reports |
| `POST /api/admin/agents/{agent}/kill`, `/restore` | admin | Kill switch state change (needs `X-Admin-Id`) |
| `POST /api/admin/agents/{agent}/reset` | CAO key | Conversation reset (needs `X-Admin-Id`) |
| `POST /api/authorization/{id}/approve`, `/reject` | council | The decision itself |

The four new endpoints are read-only aggregations for the dashboard. Decisions stay on the routes above.

---

## 2. Conventions shared by all four endpoints

- **Auth:** header `X-Internal-Admin-Key`, checked by `security.require_admin_key` FIRST, before any parameter is read (503 if `INTERNAL_ADMIN_KEY` is unset, 401 if wrong). Reads need no `X-Admin-Id`. Open decision on the key: section 7.
- **Router:** new modules under `backend/app/api/admin/`, mounted in `main.py` with `prefix="/api/admin"` like `admin_kill_router`.
- **Casing and times:** snake_case JSON; times through `admin_store.iso_utc` (UTC with `Z`).
- **Pagination envelope:** `{items, total, limit, offset}`; `limit` 1-100, default 20 (audit: 1-200, default 50, as `/api/audit-logs`); `offset >= 0`. `total` counts every matching row.
- **Errors:** 401 bad key, 422 bad parameter, 503 database not configured or unreadable. **A database error is never an empty result**: an empty list would tell the CEO nothing needs them (the rule `ceo_notifications` already follows). Error text never includes the exception message.
- **Read-only:** SELECT only; a read writes no audit row.

## 3. Endpoint specifications

All four: method `GET`, header `X-Internal-Admin-Key`.

### 3.1 `GET /api/admin/escalations`: pending CEO approvals

Query: `kind` (`all` default | `notification` | `authorization` | `council` | `donation`), `risk_level` (`low|medium|high|critical`), `agent_id`, `limit`, `offset`.
A merged feed, newest first by `created_at`, with `kind` as the discriminator. The sources are four tables, so each source is read with one bounded query (capped at `offset + limit` rows) and the merge is paged in Python.

```json
{
  "items": [
    {
      "kind": "notification",
      "id": "ceo_notification:12",
      "ref": {"notification_id": 12, "audit_id": 345},
      "agent_id": "cto",
      "title": "string (<=200)",
      "risk_level": "critical",
      "status": "unread",
      "created_at": "2026-12-04T01:02:03Z",
      "decide_via": "POST /api/authorization/345/approve"
    },
    {"kind": "authorization", "id": "audit:346", "ref": {"audit_id": 346}, "agent_id": "cmo", "title": "<action_summary, <=200>", "risk_level": "high", "status": "Pending", "created_at": "...", "decide_via": "POST /api/authorization/346/approve"},
    {"kind": "council", "id": "council:<uuid>", "ref": {"session_id": "<uuid>"}, "agent_id": null, "title": null, "risk_level": null, "status": "ESCALATED_TO_CEO", "created_at": "...", "decide_via": null},
    {"kind": "donation", "id": "donation:<signature>", "ref": {"signature": "string"}, "agent_id": null, "title": null, "risk_level": "string", "status": "pending_escalation", "created_at": "...", "decide_via": "PATCH /api/donations/negative/<signature>/approve"}
  ],
  "total": 4,
  "counts_by_kind": {"notification": 1, "authorization": 1, "council": 1, "donation": 1},
  "unread_notifications": 1,
  "limit": 20,
  "offset": 0
}
```
- `title` comes from `CeoNotification.title` or `authorizationRequest.action_summary` (cut to 200 chars, secrets masked). A Council session has no title: its query text is NOT returned (`GET /api/council/sessions` has it, cut to 400 chars, behind the council key).
- `decide_via` is informational. This endpoint never decides anything.
- An `authorization` row that already has an open `notification` (same `audit_id`) is dropped from `items` so it is not listed twice, but is still counted in `counts_by_kind`.
- `donation` `risk_level` is `NegativeDonationStaging.riskLevel`; `created_at` is `createdAt`. The donor (`contributorId`) and `donationData` are not returned.

### 3.2 `GET /api/admin/token-ledger`: cost tracking and usage

Query: `days` (1-90, default 30) or `start_date`/`end_date` (same parser as `audit_logs.parse_bound`), `agent_id`, `group_by` (`agent` default | `day` | `model` | `tier`), `include_payouts` (bool, default true).
Aggregates `AgentAuditLog.executionMeta` (rows where it is not null). No row text is read.

```json
{
  "period": {"start": "2026-11-04T00:00:00Z", "end": "2026-12-04T00:00:00Z", "days": 30},
  "cost_basis": "registry cost_per_query_usd per model call (not token pricing)",
  "totals": {
    "runs": 120, "api_calls": 131,
    "input_tokens": 410000, "output_tokens": 98000, "thinking_tokens": 12000,
    "cost_usd": 1.31,
    "rows_missing_cost": 0,
    "by_status": {"success": 110, "failed": 6, "blocked_by_kill_switch": 4}
  },
  "group_by": "agent",
  "groups": [
    {"key": "cao", "runs": 40, "api_calls": 44, "input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cost_usd": 0.44, "failed": 2, "blocked": 1}
  ],
  "payouts": {
    "note": "TokenLedger records donation token payouts, a different thing from LLM cost",
    "total_amount": 1200, "rows": 14, "by_kind": {"negative_donation_immediate": 900, "negative_donation_delayed": 300}
  }
}
```
- Not paginated (aggregates). `groups` is bounded: agents, models and tiers are few, and `day` is at most 90 groups.
- `runs` is the number of rows; `api_calls` is the sum of `attempts` (a retry is another billable call).
- `cost_usd` is summed from the stored value and rounded to 4 places. A row with no `cost_usd` counts as 0 and is counted in `rows_missing_cost`.
- `payouts` is left out when `include_payouts=false`, uses the same period, and is never added into `totals`. Contributor ids are NOT listed.
- Council calls appear under their own `agent_id`. `stage` is not a grouping key in v1.

### 3.3 `GET /api/admin/audit`: filtered audit reports

Source: `AdminAuditLog` (who changed what). It does NOT return `AgentAuditLog` text: `GET /api/audit-logs` does that.
Query: `actor_id`, `action` (exact), `target_type`, `target_id`, `start_date`, `end_date`, `limit` (1-200, default 50), `offset`, `summary` (bool, default false).

```json
{
  "items": [
    {
      "id": 2677,
      "actor_id": "mission-control",
      "action": "agent_kill",
      "target_type": "Agent",
      "target_id": "dr_aqua",
      "details": {"killedAt": "2026-12-02T06:18:20"},
      "details_redacted": false,
      "ip_address": "10.1.2.3",
      "timestamp": "2026-12-02T06:18:20Z"
    }
  ],
  "total": 1, "limit": 50, "offset": 0,
  "period": {"start": "2026-11-04T00:00:00Z", "end": null, "defaulted": true},
  "summary": null
}
```
With `summary=true`, `summary` is `{"by_action": {"agent_kill": 3}, "by_actor": {"mission-control": 3}}` for the same filters (two `GROUP BY` queries, each capped at 50 groups).
- `details` goes through a per-action allowlist (section 5). An action with no allowlist entry returns `details: null` and `details_redacted: true`.
- Newest first (`timestamp DESC, id DESC`). `action` has no index, so **without `start_date` the period defaults to the last 30 days** (reported in `period.defaulted`); a bare call never scans the whole table.

### 3.4 `GET /api/admin/agents/status`: kill switch and agent health

Query: `include_public` (bool, default true: adds `dr_aqua`), `window_hours` (1-168, default 24). Not paginated (5 agents).

```json
{
  "generated_at": "2026-12-04T02:00:00Z",
  "window_hours": 24,
  "kill_switch": {"readable": true, "killed_count": 1},
  "agents": [
    {
      "agent_id": "cao",
      "title": "Chief Aquaculture Officer",
      "public": false,
      "available": true,
      "min_tier": "enterprise",
      "model_tier": "sonnet",
      "cost_per_query_usd": 0.01,
      "max_output_tokens": 4000,
      "key_configured": true,
      "state": "running",
      "killed_at": null,
      "killed_by": null,
      "reset_epoch": 2,
      "last_reset": "2026-11-20T01:00:00Z",
      "constitutional_violations": 0,
      "last_activity_at": "2026-12-04T01:40:00Z",
      "window": {"runs": 12, "success": 11, "failed": 1, "blocked": 0, "pending_authorizations": 2}
    }
  ]
}
```
- `state` is `running` or `killed`. The kill state is read through `kill_switch.killed_agents` (not a new query), so it follows the rule the executor uses. If it raises `KillSwitchUnavailable` the endpoint answers **503**: an unreadable safety control is never reported as `running` (open decision 4 covers the alternative).
- `key_configured` is `bool(os.getenv(key_env))`. The key, its length and its value are never returned.
- `available` is `AgentSpec.available`, so `dr_aqua` shows `available: false` by design.
- `window.runs/success/failed/blocked` come from `executionMeta.status` of `AgentAuditLog` rows in the last `window_hours`. `pending_authorizations` is `humanAction='Pending' AND authorizationRequest IS NOT NULL` and is NOT limited to the window (a pending item is pending whenever it was raised). `last_activity_at` is the newest `AgentAuditLog.timestamp` for the agent.
- An agent with no `AgentState` row gets `reset_epoch: 0`, `last_reset: null`, `constitutional_violations: 0`, `state: "running"` (never used, so never killed).
- Route clash: the existing kill/restore/reset routes are `POST` with a longer path, so `GET /api/admin/agents/status` does not collide with them; a test pins that.

---

## 4. Query patterns

- **Filters** are whitelisted parameters bound with `%s` placeholders (values are never string-built); column names are fixed strings in code. Enumerated parameters (`kind`, `group_by`, `risk_level`) are checked against tuples and answer 422 otherwise. `agent_id` uses `db.valid_agent_id`; `actor_id`, `action`, `target_type`, `target_id` have `max_length` 100 and the `_ACTOR` character set from `security.py`.
- **Dates:** reuse `audit_logs.parse_bound` (a date is a whole UTC day, naive-UTC datetimes for the database, `start < end` else 422). Move it to a shared module instead of copying it.
- **Pagination:** `LIMIT %s OFFSET %s` with a stable order (`timestamp DESC, id DESC`); `total` from a second `COUNT(*)` with the same WHERE, in the same transaction (the `ceo_notifications._list_sync` pattern).
- **Aggregation:** sums over `("executionMeta"->>'cost_usd')::numeric` etc. with `COALESCE(..., 0)`, filtered by `"executionMeta" IS NOT NULL AND "timestamp" >= %s AND "timestamp" < %s`. No new index is planned: `(agentId, timestamp)` covers the per-agent case and the 90-day cap bounds the rest. If production data makes it slow, an index is a separate, later migration decision.
- **Where the SQL lives:** in `admin_store.py` (where `list_audit_logs` already is); the routers stay thin, as in `audit_logs.py`.
- **Missing migration:** columns added later (`killedAt`, `executionMeta`, `humanActionAt`, `ExecutiveMemory.status`) and tables like `CeoNotification` must give a 503 that names the migration, never an empty result (the `StatusColumnMissing` precedent).

---

## 5. Security considerations

1. **Key first, nothing before it.** `require_admin_key` runs before parameter validation, so an unauthenticated caller learns nothing, including whether an agent exists.
2. **Admin key only (recommended).** No agent key opens these. Tests assert that each agent key, the council key (if the admin key is chosen) and a wrong admin key all get 401, and that an unset `INTERNAL_ADMIN_KEY` gives 503, like `test_memory_held_endpoint.py`.
3. **Never return text from the audit tables.** No `query`, `response`, `conversationHistory`, `authorizationRequest` body, council `query`, `reasoning`, or memory `insight`/`context`. Titles are capped and passed through `redact_secrets` (as `ceo_notifications.clean` does).
4. **`AdminAuditLog.details` allowlist.** The documented rule is "ids, statuses, counts, numbers, never text", but some writers add free fields (`executive_queue` has a `note`; `coo_task_decision` stores an `entry`). Each known action gets a list of allowed keys; an unknown action returns `details: null` and `details_redacted: true`. A test fails when a writer's action name has no allowlist entry.
5. **Shared-key limit.** The key identifies the calling system, not a person (PROJECT_CONTEXT.md, "Honest limits"). These endpoints are called by the Next.js server after its own staff check, never from a browser. If a read is logged, log the id and never the key.
6. **Fail closed, never empty.** An unreadable database or kill state gives 503. The status endpoint never reports `running` for an agent whose state could not be read.
7. **No secrets in responses.** `key_configured` is a boolean. `ip_address` is returned only by the admin audit endpoint, where `AdminAuditLog` already records it for accountability.
8. **Abuse limits.** `limit` caps, 90-day cap on `days`, a 30-day default window on the audit endpoint, group caps, `max_length` on every string parameter. No free-text `search` on these endpoints (an unindexed scan over text).
9. **Read-only guarantee.** SELECT only. A test asserts no INSERT/UPDATE/DELETE is issued and that `AdminAuditLog` and `AgentAuditLog` row counts are unchanged after a call (the pattern used for `GET /api/memory/held`).
10. **Public exposure.** The Render URL is public, so the key is the only barrier at the backend. The backend has no rate limiting today (out of scope; noted).

---

## 6. Implementation plan

Ordered by risk: the smallest, most self-contained endpoint first. Each step ends with its own tests passing.

1. **Shared pieces** (`backend/app/governance/admin_store.py`, a small shared date helper): move `parse_bound` out of `audit_logs.py` (re-exported there so existing imports and tests keep working); add the `details` allowlist in one place.
2. **`GET /api/admin/agents/status`** (new `backend/app/api/admin/agents/status.py`): registry, `kill_switch.killed_agents`, one `AgentState` SELECT, one grouped `AgentAuditLog` SELECT.
3. **`GET /api/admin/audit`** (new `backend/app/api/admin/audit.py`): `admin_store.list_admin_audit` plus the summary queries.
4. **`GET /api/admin/token-ledger`** (new `backend/app/api/admin/token_ledger.py`): `admin_store.usage_summary` (aggregate SQL) plus the `TokenLedger` payout SELECT.
5. **`GET /api/admin/escalations`** (new `backend/app/api/admin/escalations.py`): four bounded reads merged in Python. Last because it spans four tables.
6. **Mount** the routers in `backend/app/main.py` with `prefix="/api/admin"`, next to `admin_kill_router`.
7. **Tests** (`backend/tests/test_mission_control_admin_api.py`, in the style of `test_mission_control_api.py`: a fake store plus a real-SQL class against the local database): auth (missing, wrong, unset = 503, every other key = 401); parameter validation (422); pagination and `total`; empty vs 503; no text in any serialized response; the `details` allowlist; read-only (row counts); unreadable kill switch = 503; missing column = 503; `status` not captured by an agent path.
8. **Docs:** add the four routes to the endpoint table in `PROJECT_CONTEXT.md`. No `render.yaml` change (no new variable).
9. **Verification gate:** the new tests, then the existing Mission Control tests, then the full suite (`backend\venv\Scripts\python.exe -m unittest discover backend/tests -v`; 2,322 tests, about 5 minutes).

Size estimate: 5 new source files, 1 new test file, small edits to `admin_store.py`, `audit_logs.py`, `main.py` and `PROJECT_CONTEXT.md`. No migration, no schema change.

---

## 7. Open decisions (answer before step 1)

1. **Which key?** `INTERNAL_ADMIN_KEY` fits the `/api/admin` prefix and `/api/memory/held`. But the frontend Mission Control client (`frontend/src/lib/mc-backend.ts`) and every existing Mission Control read (`/api/audit-logs`, `/api/ceo-notifications`, `/api/council/sessions`) use `INTERNAL_COUNCIL_KEY`. Recommendation: the admin key, and teach `mc-backend.ts` to send it for `/api/admin/*` reads. The alternative is the council key: less frontend work, but then one key opens both kinds of route.
2. **What does "audit" mean?** This design takes it as `AdminAuditLog` (who changed what), because `/api/audit-logs` already covers `AgentAuditLog`. If a combined report is wanted, add `source=admin|agent` in v2.
3. **Escalations scope:** CEO-only (`notification`, `council`, `donation`), or also every pending authorization (which the COO can decide itself)? The design includes all four with `kind`, so the dashboard can filter. Held memories are left out (section 1.6).
4. **Unreadable kill switch on the status endpoint:** 503 (recommended) or 200 with `state: "unknown"`.
5. **Cost history:** the in-memory `CostTracker` is lost on restart, so "estimated vs actual" cannot be reported historically. Only `executionMeta` survives. Persisting the tracker is out of scope here.
6. **Per-token pricing:** the registry has only a flat price per call, so `cost_usd` is an approximation. Real token pricing would need a price table (a registry change, not an API change).

