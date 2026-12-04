# Database-backed tests: diagnosis

Diagnostic only. **Nothing was fixed and no repo file was changed** (apart from this report). Run on 2 December 2026 against the **local** `prisma dev` database
(`caip_local`, localhost:51239); never Neon. Scripts and per-file logs are in `%TEMP%\dbtests\` (outside the repo).

## Short answer

1. **13 of the 14 database-backed test files pass; the 14th (`test_executive_capability`) hit my 10-minute ceiling.** Re-run without the slowness it has exactly one failing
   test, which is stale and unrelated (item 3). Nothing about the new columns (`executionMeta`, `killedAt`, `killedBy`) is involved: **0 lines across all 14 logs mention them or a missing column.**
2. **The slowness is one environment problem, not slow queries.** Connecting to `localhost` costs **about 2.0 s per database call** on this machine: `localhost` resolves to the IPv6
   address `::1` first, the local dev server listens on IPv4 only, and Windows waits about 2 s for the IPv6 refusal before falling back. The same call to `127.0.0.1` costs **about 0.01 s**.
   With the host spelled `127.0.0.1`, the whole backend suite (1990 tests) ran in **263 s** instead of over an hour.
3. **One genuinely failing test, not from my work and never run before:** `test_executive_capability.ToolDispatchTests.test_the_tool_sets_are_exactly_the_specified_ones_and_have_no_write_tool`.
   It was hidden because it is database-gated.
4. **The earlier "1851 OK" full-suite figures were too good.** With the database down, 112 database-backed tests were skipped and counted as fine. I should have said so then.

## Results per file (default settings, the way the suite normally runs them)

The ceiling per file was 10 minutes. The 60 s you suggested would have marked nearly everything as a timeout, because each file makes dozens of database calls at about 2 s each.

| File | Result | Wall time | Run / defined | Tier |
|---|---|---|---|---|
| `test_executive_memory` | OK, but **47 of 53 skipped** | 6.6 s | 6 / 53 | fast, misleading (item A) |
| `test_knowledge_queue` | OK, but **29 of 39 skipped** | 6.2 s | 10 / 39 | fast, misleading (item A) |
| `test_boardroom_storage_sql` | OK | 56.0 s | 4 / 4 | 30-60 s |
| `test_cao_reasoning` | OK | 56.3 s | 32 / 32 | 30-60 s |
| `test_coo_agent` | OK | 53.5 s | 46 / 46 | 30-60 s |
| `test_cmo_agent` | OK | 72.2 s | 75 / 75 | over 60 s |
| `test_cto_agent` | OK | 122.6 s | 75 / 75 | over 60 s |
| `test_mission_control_api` | OK | 156.7 s | 39 / 39 | over 60 s |
| `test_governance_db` | OK | 225.8 s | 15 / 15 | over 60 s |
| `test_learning_loop` | OK | 248.1 s | 8 / 8 | over 60 s |
| `test_coo_operational_approval_sql` | OK | 255.0 s | 12 / 12 | over 60 s |
| `test_execution_claim_sql` | OK | 293.9 s | 11 / 11 | over 60 s |
| `test_strategy_memory` | OK | 307.8 s | 28 / 28 | over 60 s |
| `test_executive_capability` | **TIMEOUT at 600 s** (62 of 107 tests finished) | 600 s | n/a / 107 | timeout |

Of the five files you named, four exist and are in the table. **`test_memory_tools.py` does not exist**; its tests are in `test_executive_memory`.
No file that ran in full finished under 30 s.

Slowest single tests: the `test_governance_db` rolling-buffer test at **59 s** (about 25 calls); the kill-switch reset tests at 13 to 19 s each; up to 27 s each in
`test_mission_control_api`; 27 to 52 s each in `test_strategy_memory` and `test_execution_claim_sql`. Every one is a chain of database calls that each pay the connect delay.

## Root cause of the slowness (measured)

| Measurement | Result |
|---|---|
| Raw TCP connect to `127.0.0.1:51239` | 0.000 s |
| Raw TCP connect to `::1:51239` | **refused after 2.04 s** |
| `getaddrinfo('localhost')` | `['::1', '127.0.0.1']` (IPv6 first) |
| pg8000 connect to host `'127.0.0.1'` | 0.00 to 0.02 s |
| pg8000 connect to host `'localhost'` | **2.02 to 2.05 s**, every time |
| 20 queries on one open connection | median 4.6 ms, max 10.9 ms |
| 5 fresh connect, query, close cycles to `127.0.0.1` | 0.06 s in total |

So queries are fast and the tables are tiny; no index is missing. The cost is the per-call **connect** to `localhost`. `app/governance/db.py` opens a new connection for every call
on purpose (documented in its header), so the 2 s is paid every time. `backend/.env` and `frontend/.env` both use `localhost`.

**Experiment (no file changed; the variable was set for the child process only):** the same URL with the host spelled `127.0.0.1`.

| File | Before | After |
|---|---|---|
| `test_governance_db` | 225.8 s | **12.9 s** |
| `test_executive_memory` | 6.6 s, 47 skipped | 21.3 s, **0 skipped, 53 ran, OK** |
| `test_knowledge_queue` | 6.2 s, 29 skipped | 24.7 s, **0 skipped, 39 ran, OK** |
| `test_executive_capability` | timed out at 600 s | **42.7 s**, 107 ran, 1 failure (item 3) |
| **Entire backend suite** | over an hour, never finished | **263.5 s, 1990 ran, 1 failure** |

This is **not related to my changes**: it is the machine's name resolution plus a local server that listens on IPv4 only, and it affects any code that connects to `localhost`.
On Render, with a real hostname, it does not arise.

## Item A: tests that skip when run on their own

`test_executive_memory` and `test_knowledge_queue` skip most tests in the default run even with the database up. Their `setUpClass` checks the table exists **before** the test's own
`setUp` points `GOVERNANCE_DATABASE_URL` at the local database. With no URL in the process environment, `_sql(...)` raises `GovernanceDBError`, which they turn into
"skipped: needs the LOCAL prisma dev database". Setting the variable in the process (as in the experiment) makes them run and pass (53/53 and 39/39).
This is a **pre-existing test-design quirk**: the plain suite silently skips these even when the database is up.

## Item 3: the one real failure (pre-existing, stale test)

`test_executive_capability.ToolDispatchTests.test_the_tool_sets_are_exactly_the_specified_ones_and_have_no_write_tool`:

```
AssertionError: Lists differ: ['read_farm_records', 'read_knowledge_base', 'diagnose_recommendation', 'submit_plan_for_approval', 'save_memory', 'search_memory']
              != ['read_farm_records', 'read_knowledge_base', 'diagnose_recommendation', 'save_memory', 'search_memory']
```

* The code gives the CAO and CMO the tool `submit_plan_for_approval` (`exec_tools.py` lines 120 and 145, `cto_tools.SPEC`). The test's expected list predates it.
* **Not mine:** git shows `exec_tools.py`, `cto_tools.py` and the test all unmodified, and I did not touch them. It fails in all three environments I tried
  (no database URL, `localhost`, `127.0.0.1`).
* **Why it was invisible:** `ToolDispatchTests` is database-gated, so it was skipped whenever the database was down, and every earlier full run went green without it.
* It is the only failure in the whole suite (1990 ran, 1 failed).
* The likely fix is one line in the test (add `"submit_plan_for_approval"` to the expected CAO and CMO lists). The COO and CMO lists on the following lines should be checked at the same time.
  **Not fixed, per your instruction.**

## What stuck `test_executive_capability` at 600 s

At the ceiling it was in `LearningLoopRealPostgresTests.test_approving_a_coo_recommendation_saves_a_strategy_for_the_coo`, test 63 of 107, at about 10 s per test. Run alone, that test
passed in 37.7 s. So **nothing hung**: the file needs about 20 to 25 minutes at about 2 s per call, longer than my ceiling.

The `TimeoutError` lines in the logs come from best-effort logging helpers with a 2 s timeout and a 60 s cooldown (`task_events.LOG_TIMEOUT_SECONDS = 2.0`, `memory_tools.LOG_TIMEOUT_SECONDS = 2.0`).
A connect of about 2 s lands right on that limit, so they give up and log instead of writing. They are designed to be non-blocking, but it means the audit and event writes they guard are being
**dropped during these runs** whenever the connect delay is present.

## Is any of this related to the recent changes?

* **Orchestrator, executor, governance, audit logging, kill switch, admin endpoints, donations:** no failure and no slowness traces back to them. The new test files use an in-memory stand-in,
  not the database, and the 14 database-backed files that do use it pass.
* **New columns (`executionMeta`, `killedAt`, `killedBy`):** unrelated. No log mentions them, and `test_governance_db` (which exercises `AgentState` and the kill-switch reset against the real
  table) passes with the new columns present.
* **The migrations I applied:** fine. Tests that read `AgentState` and `AgentAuditLog` pass.

## What the tests changed in the database

Row counts. "Before" is the baseline taken before the per-file runs. "Now" was taken after everything, including my later experiment runs (`127.0.0.1` reruns of three files and
the whole suite). **An earlier version of this report used a snapshot taken before those experiment runs; the "Now" column is the correct one.**

| Table | Before | Now | Change |
|---|---|---|---|
| `AgentAuditLog` | 19 | 19 | none |
| `AgentState` | 5 | 5 | none (no agent is killed) |
| `AdminAuditLog` | 355 | **547** | **+192** |
| `ApprovedStrategies` | 38 | **44** | **+6** |
| `ExecutiveMemory` | 6 | **0** | **-6** |
| `CeoNotification`, `FarmRecord`, `FetchRequest`, `CouncilSessionLog`, `CouncilTurnLog`, `CrossValidationLog`, `IngestedSource`, `NegativeDonationStaging`, `TokenLedger` | 0 | 0 | none |

**Leftover rows I can account for:**
* `AdminAuditLog` +192: `task_event` and `coo_oversight` entries from actors such as `ai_cao`, `ai_cto`, `ai_testbot` and `ai_coo`. The learning-loop and COO approval tests write them
  and do not clean them up. About 160 of the +192 came from my own experiment reruns, so they are partly **a side effect of this diagnosis**, not only pre-existing debris.
* `ApprovedStrategies` +6: all approved by `joe`, same cause.
* The two `smoke_admin_*` rows (`agent_kill`, `agent_restore`) from the earlier smoke test are still there.

**The 6 `ExecutiveMemory` rows that disappeared: I cannot prove what they were.**
* The rows were present at baseline and gone after my rerun of `test_executive_memory` with the database URL set. That rerun actually executes the file's 53 tests, and each test's `setUp`
  runs `DELETE FROM "ExecutiveMemory" WHERE "title" LIKE 'memtest%'`. The only other delete in the code is the app's rollback of a half-finished save, by id.
* So the 6 rows were very likely test debris whose titles began with `memtest` (for example from the full-suite run I stopped earlier). A real saved memory with any other title could not have been removed by a test.
* **I did not record the 6 rows' titles before running, so this is an inference, not a verified fact.** If any of them were real memories, they are gone, and the vector entries in Pinecone
  (if any were written) would now point at nothing. Worth a quick check on your side.

I did not clean anything else up.

## Options (nothing done yet)

1. **Make `localhost` fast.** The least invasive way is to use `127.0.0.1` in `backend/.env` and `frontend/.env`, or to make the local dev server listen on IPv6 too.
   The backend suite goes from over an hour to about 4 minutes, and the best-effort logging stops timing out. It is a config change on your machine, not a code change.
2. **Fix the one stale test** (add `submit_plan_for_approval` to the expected CAO and CMO tool lists).
3. **Fix the skip quirk** in `test_executive_memory` and `test_knowledge_queue` so they run when the database is up (set the URL before the class-setup check).
4. **Clean up** the leftover test rows in `AdminAuditLog` and `ApprovedStrategies`, if you want a pristine local database.

## Fixes applied and verified (follow-up)

| Step | Result |
|---|---|
| 1. `ExecutiveMemory` | 0 rows, 0 with a `memtest%` title. The table is empty, so this is consistent with the 6 rows being test data but cannot prove it (their titles were never recorded). |
| 2. IPv6 fix | `localhost` changed to `127.0.0.1` in `backend/.env` (`GOVERNANCE_DATABASE_URL`), `frontend/.env` (`DATABASE_URL`) and the two example URLs in `frontend/.env.example`. Nothing else in any URL was changed. `render.yaml`, `config.py` and the other files hold no localhost database URL. |
| 3. Stale test | `test_the_tool_sets_are_exactly_the_specified_ones_and_have_no_write_tool` expected old tool lists. It now expects the committed lists: `submit_plan_for_approval` for the CAO and CMO, and the four COO authority tools for the COO. The same lists are already pinned by `test_coo_approval.py`. |
| 4. Cleanup | Deleted 192 + 108 `AdminAuditLog` rows and 6 + 3 `ApprovedStrategies` rows (the second batch was written by the Step 6 suite run). Counts are back to the baseline: `AdminAuditLog` 355, `ApprovedStrategies` 38, `AgentAuditLog` 19, `AgentState` 5. `ExecutiveMemory` stays at 0 (baseline was 6). |
| 5. Speedup | `test_governance_db`: 225.8 s before, 14.2 s after. `test_executive_memory` run alone skips 6 tests in 2 s; with the URL set it runs all 53 in 21.3 s. |
| 6. Full suite | 1990 tests, OK, 0 failures, 0 errors, in 264.7 s (about 268 s wall clock). |

## Test cleanup fix (follow-up)

The suite no longer leaves rows in the local database. Cause: the executives' automatic `task_event` / `coo_oversight` log rows (`AdminAuditLog`, which point at a test `AgentAuditLog` row by `targetId` with no foreign key), the learning loop's `ApprovedStrategies` row (`auditLogId`, also no foreign key), and the COO queue's `executive_queue` rows were not covered by the existing cleanup helpers.

Teardown-only changes (no assertion or source change), each scoped to the test's own audit rows (`userId` = the test tag, or `agentId` = `testbot`):
* `test_mission_control_api._cleanup` (shared by about 8 files), `test_cao_reasoning._cleanup` (shared by the CMO, COO and CTO files), `test_governance_db._cleanup`, `test_executive_capability.WithDb._clean`: delete the linked `AdminAuditLog` and `ApprovedStrategies` rows before the audit row.
* `test_knowledge_queue.WithDb._clean`: also deletes the `ai_coo` `executive_queue` rows written after the test started.

Verified: before and after a full run, `AdminAuditLog` = 355 and `ApprovedStrategies` = 38, with identical content fingerprints; 1990 tests, OK, 0 failures, 0 errors, 0 skipped.
