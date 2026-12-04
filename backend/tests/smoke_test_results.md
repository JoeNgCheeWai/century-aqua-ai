# Orchestration pipeline smoke test: results

Run on 2 December 2026, against the **local** `prisma dev` database (`caip_local`, localhost:51239) and the **real** Anthropic API.
Nothing here touched a hosted database. Both internal keys (`INTERNAL_ORCHESTRATION_KEY`, `INTERNAL_ADMIN_KEY`) were generated in memory by the
test driver for each run and handed only to that process; they were never written to any file. `ANTHROPIC_API_KEY` came from `backend/.env`.

## Verdict

**The pipeline works end to end, but only after one real bug was found and fixed.** The first smoke run FAILED on the very first call. That is the
value of this test: 1,800+ mocked tests passed and none could have caught it. Details are in "The failure and the fix" below.

After the fix, every check in Steps 2, 3, 4 (single agent) and 5 passed, and Step 6 ran correctly (three agents, three audit rows, labelled response).
The automated driver then aborted on one of its OWN checks, which had a wrong expectation (see "Discrepancies", item 1). I verified the rest of Step 6 and
the multi-agent cost record with a separate read-only script instead of spending another real multi-agent call.

## Step 1: migrations

| Item | Result |
|---|---|
| Target database | local `caip_local` on localhost:51239 (not Neon) |
| Migrations applied | **5**: `20261119100000_add_ceo_notification`, `20261202100000_add_negative_donation_staging`, `20261202110000_add_pending_escalation_status`, `20261202110100_add_token_ledger_and_donation_approval`, `20261202120000_add_execution_meta_and_agent_kill_state`. (The plan listed four; `...110100_add_token_ledger...` was also pending and is the one that creates `TokenLedger`.) |
| `_prisma_migrations` afterwards | 17 recorded, none unfinished or rolled back |
| `NegativeDonationStaging` | exists; `contributorId` (text, null), `approvedAt` (timestamp, null), `approvedBy` (text, null) present |
| `TokenLedger` | exists; unique index on `(donationSignature, kind)` present |
| `AgentAuditLog.executionMeta` | present (jsonb, nullable) |
| `AgentState.killedAt` / `killedBy` | present (timestamp / text, both nullable) |
| `NegativeDonationStatus` enum | `staging`, `promoted`, `rejected`, `pending_escalation` |
| Existing data | the 11 pre-existing `AgentAuditLog` rows were untouched |

The Prisma model names are `NegativeDonationStaging`, `TokenLedger`, `AgentAuditLog` and `AgentState` (not snake_case table names).

**Issues on the way to success (all resolved):**
1. The local dev server was wedged: it accepted TCP connections but never answered a query. `prisma dev stop caip-local` stopped it cleanly.
2. The restart then failed with `Lock file is already being held`. No live process held it, so only the stale `durable-streams\caip-local\server.lock.lock` was
   deleted (the database folder and the older empty `server.lock` were left alone). The restart then worked.
3. `prisma migrate` failed with `P1001: Can't reach database server` until the connection URL carried `sslmode=disable`. `frontend/.env`'s URL has only
   `?schema=public`; pg8000 (the backend) connects fine because it skips TLS for localhost. I set `sslmode=disable` in the command's environment only; no
   file was changed. **Anyone running `prisma migrate` against this local server will hit the same P1001.**

## The failure and the fix

**First smoke run, Step 2, `dr_aqua` (Haiku): FAILED.** HTTP 502, `status: failed`.

| Attempt | max_tokens | Input | Output | Stop reason |
|---|---|---|---|---|
| 1 | 1000 | 1986 | 1000 | max_tokens |
| 2 | 800 | 2019 | 800 | max_tokens |
| 3 | 640 | 2019 | 640 | max_tokens |

**Cause (confirmed with real calls):** hidden thinking tokens count against `max_tokens`. A diagnostic call showed `thinking_tokens: 676` of 1000 output
tokens, leaving about 324 for the visible answer. The executor's retries LOWER the cap by 20%, which made it worse each time. The answer itself was fine.

**Probing Haiku (one real call each, same prompt and 1000-token cap):**

| Setting | Accepted? | Thinking tokens | Output tokens | Completed? |
|---|---|---|---|---|
| `thinking={"type": "between_tools"}` (council's value for Sonnet) | **No, HTTP 400** "not supported for this model" | n/a | n/a | n/a |
| **`thinking={"type": "disabled"}`** | yes | **0** | 459 | **yes** |
| `thinking={"type": "adaptive"}` | yes | 758 | 1000 | no |
| no `thinking`, `output_config={"effort": "low"}` | yes | 550 | 1000 | no |

**Fix (in `backend/app/orchestration/llm_executor.py`):** a per-model setting, `THINKING_BY_TIER`: Haiku gets `{"type": "disabled"}`, Sonnet gets the
council's `between_tools` (`COUNCIL_THINKING`), and a model that is not listed gets **no** `thinking` parameter. Also, every response's
`usage.output_tokens_details.thinking_tokens` is now read, summed across attempts, logged as a warning when it causes a truncation, and written to the audit
row's `executionMeta.thinking_tokens` (and to each entry of `attempt_log`). 28 regression tests cover it (`test_llm_executor_thinking.py`).

**Validation:** one real `dr_aqua` call through the actual `execute_plan`: `completed`, 1 attempt, `stop_reason: end_turn`, 1985 in / 374 out, **thinking 0**,
$0.001, audit row #2675 with `thinking_tokens: 0`.

## Steps 2 to 4: the factual query (`dr_aqua`, Haiku)

Request to `POST /api/orchestrate/execute` over real HTTP on localhost:

```json
{"query": "What is the optimal salinity range for marine tilapia in cage systems?", "user_tier": "enterprise"}
```

| Field | Observed |
|---|---|
| HTTP / `status` | 200 / `completed`, 7.7 s |
| Classification | `factual`; routed to `["dr_aqua"]` only; model `claude-haiku-5-5` |
| `agents` | one entry: `dr_aqua`, `status: "completed"` (the audit row calls this `success`) |
| Tokens | 1985 in / 553 out; thinking 0; 1 API call, 1 attempt |
| `cost_usd` / `total_cost_usd` | 0.001 / 0.001 (equals the registry's `cost_per_query_usd` for `dr_aqua`) |
| `response` | `## Dr. Aqua Analysis` followed by a real, on-topic answer: roughly 15 to 25 ppt, with practical notes on monitoring, oxygen, gradual acclimation and next steps |

**Step 3, audit log (`AgentAuditLog`, row #2676):** `executionMeta` = `status: success`, `orchestration_id` equal to the plan's, `input_tokens` 1985,
`output_tokens` 553, `thinking_tokens` 0, `cost_usd` 0.001, `attempts` 1, `user_tier: enterprise`, `query_preview` = the first 50 characters of the query,
`error: null`. The row's `userId` is the caller and its `response` is the model's answer. All of these equal the HTTP response.

**Step 4, cost tracking:** the `CostTracker` record for this orchestration holds the ACTUAL spend: `actual_cost_usd` 0.001 (the registry price), actual tokens
1985 / 553, `status: completed`. The estimate (1000 tokens, $0.001) is kept beside it for comparison.
Persistence: the `CostTracker` is **in memory only** (it lives in the server process and is lost on restart). What IS persisted is each agent's cost in the
audit row's `executionMeta.cost_usd`, which is what I verified.

## Step 5: kill switch

| Action | Result |
|---|---|
| `POST /api/admin/agents/dr_aqua/kill` with a WRONG admin key | 401, nothing changed |
| `POST /api/admin/agents/dr_aqua/kill` with the admin key | 200 `{"status": "killed", "agent": "dr_aqua", "killedAt": "2026-12-02T06:18:20Z"}` |
| Database | `AgentState.killedAt` set, `killedBy` = the admin id; `AdminAuditLog` has an `agent_kill` entry under that id |
| Same query again | HTTP 502, `status: failed`; `dr_aqua` shows `status: "blocked_by_kill_switch"`, response "Agent blocked by the kill switch", **0 tokens, $0.00, 0 API calls** |
| Audit log for the blocked attempt | row #2677: `status: blocked_by_kill_switch`, `attempts: 0`, `cost_usd: 0.0`, `error: blocked_by_kill_switch`, score 0 |
| `CostTracker` | recorded the blocked run as `failed` with actual cost 0.0 |
| `POST /api/admin/agents/dr_aqua/restore` | 200 `{"status": "restored", "agent": "dr_aqua"}`; `killedAt`/`killedBy` cleared; `AdminAuditLog` has an `agent_restore` entry |
| Query once more | HTTP 200, `completed`, 1985 in / 413 out, $0.001, audit row #2678 `success` |

The agent was restored at the end. Final state checked directly: `dr_aqua` `killedAt` is NULL.

## Step 6: multi-agent orchestration

```json
{"query": "Evaluate 5-year market expansion viability for marine tilapia in high-salinity zones", "user_tier": "consultation"}
```

HTTP 200, `status: completed`, 29.8 s, classified `strategic`, model `claude-sonnet-5-5`, routed to `["cao", "cmo", "coo"]` (no CTO: it is internal-tier only).
All three agents were called concurrently and independently; there was no synthesis call.

| Agent | Attempts | Input | Output | Thinking | `cost_usd` | Audit row |
|---|---|---|---|---|---|---|
| `cao` | 1 | 5,354 | 2,778 | 0 | 0.01 | #2680, `success`, score 100 |
| `cmo` | 1 | 7,853 | 1,876 | 0 | 0.01 | #2679, `success`, score 100 |
| `coo` | **2** (first hit `max_tokens` at 2000, retry at 1600 completed with 980) | 14,207 | 2,980 | 0 | **0.01** (2 calls x 0.005) | #2681, `success`, attempts 2, score 100 |
| **Total** | 4 API calls | **27,414** | **7,634** | 0 | **0.03** | 3 rows |

* Each agent has its own token counts (not one number copied); the totals equal the sums (27,414 / 7,634; $0.03).
* The `response` field is the labelled concatenation: `## CAO Analysis`, `## CMO Analysis`, `## COO Analysis`, in that order, each holding that agent's answer
  (16,062 characters in all). The CAO answer has its own `##` sub-headings, so the response has more `##` lines than three.
* The audit log has **three entries, one per agent**, each with `orchestration_id` equal to the plan's, `user_tier: consultation`, and token counts equal to the response.
* The plan's ESTIMATE was 10,000 output tokens and $0.025; the ACTUAL was 7,634 output tokens and $0.03.
* I re-read all four runs' audit rows from the database against the recorded responses (read-only, no new API calls): **every row matches its response**
  (tokens, thinking, attempts, cost, tier, `orchestration_id`), and each response's total cost equals the sum of its agents' costs (0.03).
* **Not verified for this run:** the multi-agent `CostTracker` record itself. The driver stopped (see discrepancy 1) before its Step 4 check on this run, and the
  tracker lives in the server process, which has exited. The response did report `cost_tracked: true`, and the single-agent tracker records were verified in full.

## Discrepancies between expected and actual behaviour

1. **COO cost is $0.01, not $0.005. This is correct behaviour; the driver's check was wrong.** The registry price is a flat $0.005 PER API CALL, and the COO made
   two calls (its first answer was cut off at its 2000-token cap and was retried), so $0.01. The driver compared against the single-call price and aborted at that
   check (it reported 100 of 102 checks passed). Nothing needs fixing in the executor.
2. **A real retry happened on the COO, which the mocks never showed.** The COO's registry cap is 2000 output tokens; its full answer needed about 2,980. The retry
   (cap 1600, "reduce length" note) completed at 980 tokens. It worked, but **the COO's cap is tight enough that a retry, and double cost, is likely on strategic
   questions.** Worth deciding whether 2000 is the right cap for the COO.
3. **Plan estimate vs actual:** estimated 10,000 tokens and $0.025; actual 7,634 tokens and $0.03. The estimate counts each agent once; the actual includes the retry.
4. **`CostTracker` is in memory only.** It resets when the server restarts. Per-agent cost persists in the audit rows' `executionMeta.cost_usd`.
5. **The first (failed) run's audit row #2674 has no `thinking_tokens`:** it was written before the field existed. Every later row has it.
6. **Constitutional scores differ by agent:** the executives scored 100, `dr_aqua` scored 30. The surface scorer wants a confidence level and a "Recommendation for human
   review" line that Dr. Aqua's public persona does not write. It is a property of the scorer and the prompt, not the executor, but `dr_aqua` rows will show as
   needing review in Mission Control.
7. **A blocked-only plan returns HTTP 502** with the full body, as specified, which a client may read as a server fault.

## Cost of this exercise (real API calls)

| Call | Tokens (in / out) | Registry cost |
|---|---|---|
| First smoke run, `dr_aqua`, 3 failed attempts | 6,024 / 2,440 | $0.003 |
| Diagnostic call (thinking on) | 1,986 / 1,000 | outside the executor |
| Haiku probes (3 settings, plus the rejected `between_tools` call) | about 5,950 / 1,960 | outside the executor |
| Validation call after the fix | 1,985 / 374 | $0.001 |
| Smoke run 2 (`dr_aqua` x2, the killed attempt made no call, strategic x4 calls) | 31,384 / 8,600 | $0.032 |

Real provider spend is a few cents; the multi-agent run was the bulk. The registry figures are flat per-call placeholders, not the provider's token pricing.

## State left behind

* Local database: 5 more migrations applied; about 10 new `AgentAuditLog` rows from this test (ids 2674 onward) and 2 `AdminAuditLog` rows (`agent_kill`,
  `agent_restore`, admin ids starting `smoke_admin_`). `dr_aqua` is restored (`killedAt` NULL). This test data was not cleaned up.
* The local `prisma dev` server `caip-local` is running.
* Temporary scripts live outside the repo in `%TEMP%` (`smoke_driver.py`, `diagnose_haiku.py`, `probe_*.py`, `validate_fix.py`, `verify_recorded.py`, `db_state.py`,
  and `smoke_results.json` with the full recorded responses). None were committed. No keys were written to any file.

## What this test did NOT prove

* **The CTO / JSON-schema path** (`enforce_json_schema` with the API's structured output) was not run for real: neither query was a code edit. Only mocks cover it,
  and mocks could not have caught the thinking problem either. **Recommend one real internal-tier code-edit call before relying on it.**
* **Sonnet's alternatives:** `between_tools` was accepted by Sonnet in this run (three agents answered, thinking 0); I did not probe other values.
* **Hosted (Neon) migrations:** untested. Only the local server was migrated.
