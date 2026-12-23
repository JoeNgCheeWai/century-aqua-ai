# Epistemic Memory: design (v1 PARTLY implemented, 2026-12-04)

## Implementation status (read first)
Built and tested (`tests/test_epistemic_memory.py`): the six columns, confidence scoring, citation handles and counts, the forged-citation strip, recall counting, and
`sourceChatId` on write. Where the build **differs from the sections below**, the build wins:
- **Columns:** the brief's six, not section 2's. Named `reliability` (not `verificationStatus`) so it cannot be confused with the lifecycle `status`; `sourceType` defaults to
  `document` in the schema (the brief); the migration relabels rows that existed BEFORE it as `user_interaction`, once, only when it adds the column. No `confidence` snapshot column.
- **Source types:** `blog` (not `web`); no separate `unclassified document` row: `document` is it (0.65, 360 d). Weights and half-lives are the brief's. `blog` is 180 d.
- **No `MemoryCitation` table and no `MEMORY_EPISTEMIC_MODE`.** The handle map lives on the answer's outcome object (in memory, for that answer) and is not persisted per
  response (section 5 point 4 is NOT done); counts go straight onto the memory row. Confidence is always computed and shown; nothing is dropped for low confidence.
- **Not done:** the `memory_citations` API response field, calibration preferring cited notes (section 7), the report additions, `verifiedBy`, and any way for a person to set
  `reliability` or `lastVerifiedAt` (only SQL today). No code writes `system_observation`, `peer_reviewed`, `industry_report`, `blog` or `external_api` yet: every model save is `user_interaction`.
- **`sourceChatId`** is a per-answer id made by code (`ans-` + uuid), not a real chat id (none exists in the request models); a real `chat_id` on the outcome would win.
- **Usage** is `1 + 0.03 x calibrationScore` clamped to 0.7..1.3, as section 4 says. `recallCount` counts every note a search served, once per search.
- The `[M#]` strip also covers the learning loop's block (`strategy_store.format_memory_block`), not only `render_hits`.

Scope: confidence scoring, source reliability, citation tracking for `ExecutiveMemory`. Builds on `memory_controller_design.md`
(sections 2.5 and C6 quote the docs "AI Orchestration for Memories" and "Century Aqua AI - SaaS Development": source type, citation count,
date, reliability score; High/Medium/Low as a display over a stored number). I used those quotes; I did not re-open the .docx files.

## 0. Migration state (read-only check, 2026-12-04)
- Both migrations exist and are tracked in git: `20261203100000_add_executive_memory_status` (`status TEXT NOT NULL DEFAULT 'active'` plus index `ExecutiveMemory_role_status_idx`) and `20261204100000_add_executive_memory_calibration_score` (`calibrationScore INTEGER NOT NULL DEFAULT 0`, `IF NOT EXISTS`). Which databases have them applied is not known to me: `memory_controller_design.md` records the status migration as local-only, and I queried no database.
- `git diff frontend/prisma/schema.prisma` shows exactly one added line, `url = env("DATABASE_URL")` in `datasource db`. The `ExecutiveMemory` block is unchanged from HEAD and already has `status` and `calibrationScore`.
- `calibrationScore`: declared `Int @default(0)` (Postgres `INTEGER NOT NULL DEFAULT 0`, no CHECK constraint). Its only writer in app code is `controller._calibrate_sync`: +/-1 per decision, then `_clamp_score` to -10..10. So by code it is bounded to -10..10; direct SQL is not (a test helper inserts arbitrary scores). The observed range in real data is not measured (no database was read; the earlier doc reports 0 local rows).
- `system_observation` today: nothing writes it. Memory text is model-authored (`handle()` passes the tool call's title, insight, context, no source). The nearest real data is `FarmRecord` (kind, parameter, value, `source` free text, `importBatch`), which the backend only reads (a search of backend and frontend .py/.ts/.tsx/.js/.mjs/.sql files finds an INSERT or Prisma create only in two test files, so any import runs outside this repo's code): imported rows of unverified provenance, not a proven sensor feed. The other candidates are audit-log rows written by code, which describe the system's own behaviour, not the farm. A model's own claim about a log is not an observation (see section 3).

## 1. Discovery: what exists (paths differ from the brief)
- Controller: `app/memory/controller.py` (not `agents/memory_controller.py`). Calibration is in the same file (`calibrate`, `calibrate_for_audit`); there is no `governance/calibration.py`.
- `ExecutiveMemory`: `id, vectorId, role, title, insight, context, sourceChatId, status, calibrationScore, createdAt`, plus `ownerId` (B-054: the user a memory belongs to; NULL is the shared executive pool). `sourceChatId` is never set on the model path.
- Read path: `memory_tools.search(query, role_filter, user_id)` (Pinecone filter: executive memory of the caller or the pool, never another user's) -> hit `{id, role, title, insight, context, created_at, score}` from Pinecone metadata -> `_Hooks.on_hits` reads Postgres `status` only -> `judge_hit` (orphan/status/low_score/stale). Shadow logs, enforce drops.
- Calibration today: +1/-1 (clamped -10..10) on ACTIVE same-role memories whose words overlap an approved/rejected request (`bears_on`). It does NOT know a memory was retrieved or used; it measures human agreement only.
- Council: reads no memory (`council_governance.py` says a test pins this). Out of scope, unchanged.
- `POLICY["tiers"]["epistemic"] = "enterprise"` already reserves the tier. Agent-stated confidence exists only in answers and `CouncilTurnLog`.

**Gaps:** no source type, source id, confidence, verification state, last-verified time, recall or citation count, and no link between a memory and the answer it shaped.

## 2. Schema extensions (one additive migration, all nullable or defaulted)
`ExecutiveMemory` gains:
| Field | Type | Meaning |
|---|---|---|
| `sourceType` | `String?` | peer_reviewed, industry_report, document, web, system_observation, user_interaction, external_api (section 3). NULL = legacy, read as user_interaction |
| `sourceId` | `String?` | what it came from: library urlKey, chat id, AgentAuditLog id, API/URL key |
| `verificationStatus` | `String @default("unverified")` | unverified, verified, disputed |
| `lastVerifiedAt`, `verifiedBy` | `DateTime?`, `String?` | who re-checked it and when |
| `recallCount`, `citationCount` | `Int @default(0)` | times served to an agent / times cited in an answer |
| `confidence` | `Int?` | 0-100 snapshot for reports and sorting; the served value is recomputed (section 4) |

New table `MemoryCitation(id, answerId, auditLogId Int?, handle, memoryId, vectorId, kind 'recalled'|'cited', createdAt)`: one row per memory shown in one answer, so it IS the persisted handle-to-memoryId map. Indexes `(answerId)`, `(auditLogId)` and `(memoryId, createdAt)`.
Like `ApprovedStrategies.auditLogId`, no foreign keys. `AgentAuditLog` is NOT altered (its `sourcesCited` stays for library documents).

## 3. Source reliability registry (`POLICY["epistemic"]["sources"]`, provisional)
| Type | Weight | Half-life | Rationale |
|---|---|---|---|
| peer_reviewed | 0.95 | 1080 d | reviewed literature; the most checked source we hold, and slow to go out of date |
| system_observation | 0.80 | 120 d | written by code from an existing row, never by a model (see below); fast-moving farm state |
| industry_report | 0.75 | 540 d | professional but not independently reviewed; may carry commercial bias |
| document (unclassified) | 0.65 | 360 d* | a library document whose type is unknown: usable, not trusted |
| user_interaction | 0.60 | 90 d | a person's or an agent's statement in chat; unverified, goes stale fast |
| external_api | 0.50 | 180 d | third-party data we do not control or vet; can change |
| web (blog/web) | 0.40 | 180 d* | anyone can publish it; lowest of the sourced types |
\* Not set in the review: my assumption, change freely. Floor for recency is 0.30 for every type.
Sub-tier comes from code, never the model: a `POLICY` map from the library chunk's `document_type` to a type, unknown = `document`. I do not know that `auto_sourced_literature` is peer reviewed, so it maps to `document` until a person says otherwise.

Defaults only. The docs say weights should "shift as evidence accumulates", but nothing here auto-tunes in v1: a report shows approval rate per
source type and a person edits the table (the same shadow-then-decide approach as the salience thresholds).
**The model can never choose its own source type.** `save_memory` from a chat is always `user_interaction`. Only code paths set the others
(ingest -> the document family, fetchers -> external_api); otherwise an agent could inflate its own reliability.

**Why `system_observation` is 0.80, not the 0.90 of the first draft (Part A finding).** There is no sensor feed behind it today. `FarmRecord` is imported
with a free-text `source` and the backend never writes it, so a row is "first-hand" only in that code, not a model, supplied it. The rule that earns the
type is enforced in code: a memory is `system_observation` only when a code path creates it from an EXISTING row (`FarmRecord.id`, `AgentAuditLog.id` or
`AdminAuditLog.id`) and stores that id in `sourceId`. A model's text about a log or a record, however factual it sounds, stays `user_interaction`.
v1 writes none automatically: the type is reserved, so nothing is promoted by wording. Raise the weight only once a real measurement feed exists.

## 4. Confidence algorithm (pure function, `controller.confidence(row, now)`)
`confidence = clamp(source_weight x recency x verification x usage, 0, 0.99)`, stored and shown as 0-100 (Clause 3 and Clause 11 already use percent).
- recency = `max(0.30, 0.5 ^ (age_days / half_life[sourceType]))` with the half-lives in section 3; age from `max(lastVerifiedAt, createdAt)`. Computed at READ time: there is no scheduler, so a stored value would go stale.
- verification = unverified 0.80, verified 1.00, disputed 0.40.
- usage = `clamp(1 + 0.03 x calibrationScore, 0.7, 1.3)`, NULL counts as 0. At 0.03 per point the bounded -10..10 counter spans exactly 0.7 to 1.3; the clamp is the safety net for an out-of-range value, because the column has no CHECK constraint.
- Bands for display: High >= 75, Medium 50-74, Low < 50.

Worked (hand-computed, not real data):
- New chat memory: 0.60 x 1.00 x 0.80 x 1.00 = 0.48, so 48 (Low).
- Unverified peer-reviewed memory, 1 day old, calibration 0: 0.95 x 0.999 x 0.80 x 1.00 = 0.76, so 76 (High).
- Same source, verified, 730 days since verification: recency 0.5^(730/1080) = 0.626, so 0.95 x 0.626 x 1.00 x 1.00 = 0.59, so 59 (Medium).
- Chat memory at 180 days, calibration -4: recency 0.25 hits the 0.30 floor, usage 0.88, so 0.60 x 0.30 x 0.80 x 0.88 = 0.13, so 13 (Low).

The floor is deliberate but harsh for old documents that are still true; re-verifying resets the age. Tune the constants from the report.
`confidence` (the stored snapshot) is rewritten on save, verify and calibrate.

## 5. Citation tracking (code decides, not the model)
1. `_Hooks.on_hits` (already runs per search) gives each served memory a handle `M1..Mn` and records `{handle: memoryId}` (`ExecutiveMemory.id`, with the vectorId) for this answer. `memoryId` comes from the Postgres query in section 6.
2. `render_hits` shows `[M1] (CAO, relevance 0.71, confidence 72% Medium, source: document)`. The `M` prefix avoids clashing with the library's `[n]`.
3. After the answer, code scans for `[M#]` (like `scoring.extract_sources`). Only handles that were shown count; invented ones are ignored.
4. PERSIST the map per response: write one `MemoryCitation` row per shown memory (`answerId`, `handle`, `memoryId`, `vectorId`, `kind` recalled or cited), and bump `recallCount` / `citationCount` in the same transaction. Rows are keyed by `answerId` (section 6), so they survive a failed audit write; `auditLogId` is filled in when the audit row exists. Then "[M2] in audit #N" can always be resolved to one memory. Best effort, never raises, never delays an answer (same policy as `_log`).
5. Call sites: the four agents' answer paths (`exec_tools.handle_block` for CAO/COO/CMO, `cto_agent` loop), after `record_response`.
6. FORGED CITATIONS: memory text is written by models, so a saved insight could contain `[M2]` and be read back as a real reference. Before ANY memory text is injected into a prompt (`render_hits` via `_excerpt`, and any other path that shows memory text), strip `\[\s*M\s*\d+\s*\]` (case-insensitive) from title, insight and context, replacing each with `(ref removed)`. The replacement has no brackets, so fragments cannot rebuild a handle (`[M[M1]1]`). The strip is at READ time, so rows already stored are covered; a save-time strip is optional later. The post-answer scan also counts only handles in that answer's own map.

"Cited" means referenced, not proven to have influenced the decision; reports must say so. A prompt line telling agents to cite `[M#]` is
needed, and the CEO's CONTINUOUS LEARNING directive stays untouched (a test pins it).

## 6. Retrieval changes (`controller.py`, `memory_tools.py`)
- Replace `_statuses_sync` with one query returning status, sourceType, verificationStatus, lastVerifiedAt, calibrationScore, counts, createdAt (one round trip, same 3 s timeout). Each missing column is tolerated on its own (the existing `_undefined_column` pattern), falling back to defaults.
- `on_hits` attaches `confidence`, `confidence_band`, `source_type`, `signature` to each hit. New `MEMORY_EPISTEMIC_MODE` = off | shadow (default: compute and log) | enforce; unknown values mean shadow, as `MEMORY_CONTROLLER_MODE` does.
- Enforce (later, from data): drop `confidence < 25`. Phase 2 option: fetch top 8, re-rank by `relevance x (0.5 + 0.5 x confidence)`, serve 3. Not in v1, because it changes `TOP_K` behaviour.
- `with_memory` (ApprovedStrategies) is unchanged: approvals are human decisions and stay out of v1.
- `consolidate()`: the merged memory keeps the head's source, sums the counts and resets to unverified, because it is a new claim.
- Tier: epistemic output only when the agent's tier passes `POLICY["tiers"]["epistemic"]`; all executives are `internal` today, so none is blocked.
- API response: the agent responses (CAO/COO/CTO/CMO) gain an optional `memory_citations` list, default `[]`, so old callers are unaffected. Each item: `handle, memory_id, signature, source_type, confidence` (integer 0-100), `confidence_band`, `cited` (bool). Bands on the rounded integer: **High >= 75, Medium 50-74, Low < 50**, and `unknown` when it cannot be computed (no Postgres row). The cutoffs live in `POLICY` and are provisional; the enforce-mode drop floor stays 25.
- `sourceChatId`: today `handle()` calls `save()` without it, so it is always NULL. v1 mints one per-answer id (`ans-` + uuid4, by code, in `ExecOutcome` / `ToolOutcome`) and passes it as `source_chat_id`. The request models carry no chat or session id, so this is the finest identity available; if a caller later sends a validated `chat_id`, prefer that. The same value is `MemoryCitation.answerId`, so a memory links to the answer that wrote it. It also lands in Pinecone metadata (already copied there). Existing rows stay NULL; the `vectorId` hash does not include it, so de-duplication is unchanged.


## 7. Calibration integration
- `calibrate_for_audit` first uses memories actually `cited` for that `auditLogId`; word overlap stays as the fallback for older rows. Cited memories move by a step of 2, overlap-only ones by 1 (clamp -10..10 unchanged).
- `calibrationScore` feeds `usage` in section 4 (0.03 per point, clamped 0.7 to 1.3), which closes the loop. It stays "a human agreed or disagreed", never "true". Verification is a separate field set only by a person.
- Report: extend `scripts/memory_decision_report.py` (read-only) with confidence bucket vs approval rate and approval rate per source type. That answers "were 70% memories right 70% of the time?".
- Limit: there is no farm outcome data yet (the docs' own caveat), so calibration reflects approvals only.

## 8. Migration and rollback
- One file, `<timestamp>_add_epistemic_memory/migration.sql`: `ADD COLUMN IF NOT EXISTS` for each column and `CREATE TABLE IF NOT EXISTS` for `MemoryCitation`, with `schema.prisma` updated to match. No backfill: NULL and defaults mean "legacy".
- The code works before or after the migration (each column is tolerated separately), so deploy order does not matter.
- Risks: whether production has the status and calibration migrations is unverified (the earlier doc says status was local-only), so check before relying on either; the working-tree `schema.prisma` differs from HEAD only by the `url = env("DATABASE_URL")` line, so commit that separately from the epistemic migration; extra work on every read (one query, same as today's status read); Pinecone metadata is unchanged, so old vectors keep working.
- Rollback: set `MEMORY_EPISTEMIC_MODE=off` (instant, no deploy); revert the code; the new columns are inert. Dropping them is a last resort, after a backup or Neon branch. Apply to a Neon branch first.

## 9. Test strategy (unittest, with the in-memory Postgres stand-in used by `test_memory_controller.py`)
1. Formula: the four worked examples above as exact cases; monotonic (older lowers, verified raises, disputed lowers); usage clamped at 0.7 and 1.3 even for an out-of-range score such as 50 or -50; each half-life; recency floor 0.30; cap 0.99; legacy NULL row; band edges at 49, 50, 74, 75.
2. Registry: four types, weights in 0 to 1, unknown type refused, and the model path cannot set a type.
3. Citations: only shown handles count; a duplicate handle counts once per answer; no clash with `[n]`; counters match rows; a failure never raises or blocks an answer.
4. Retrieval: hits carry confidence and signature; shadow serves the same notes as today; enforce drops low confidence; each missing column is tolerated alone.
5. Calibration: cited memories preferred, fallback to overlap, step sizes, clamp, audit row shape unchanged.
6. Migration: the SQL contains each column and `IF NOT EXISTS`; `schema.prisma` matches (as `test_llm_executor_governance.py` does); the kill-switch tests and the "Council has no memory" test still pass.
7. Forged citations: `[M1]`, `[m1]`, `[ M 12 ]` and `[M[M1]1]` in a title, insight or context are neutralised before injection and cannot produce a `cited` row; a handle not in the answer's map is ignored.
8. Persisted map: one row per shown memory with the right `memoryId`, written even when the audit id is None; a failed write never blocks the answer.
9. `sourceChatId`: a save through `handle()` stores the per-answer id in Postgres and Pinecone metadata; it equals `MemoryCitation.answerId`.

## 10. Out of scope for v1
- **Conflict detection** (finding memories that contradict each other) and any arbitration between them. `disputed` is set only by a person. The earlier design doc already defers this to the conflict-detection review.
- Automatic tuning of source weights or half-lives; calibration from farm outcomes (none exist yet); predictive memory; changes to the Council, which reads no memory.

