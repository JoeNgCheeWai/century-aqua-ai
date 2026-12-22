# Memory Controller: discovery and design

**Status:** the controller is **built, committed on the branch `feat/memory-controller` and set to shadow mode in `render.yaml`; NOT yet deployed to any environment, awaiting shadow data** (see "Implementation status" directly below). Sections 0 to 6 are the discovery and design written before the build and are kept as the record of why. **Date:** 2026-12-03.
**Scope of the discovery pass (sections 0 to 6):** read-only on source. Scratch scripts and the extracted reference text live in `%TEMP%`, outside the repo.

## Implementation status: shadow mode (read this first)

**Sections 0 to 6 below are the discovery and design written BEFORE the build.** They describe the system as it was found and the options considered. This section says what was actually built, where the build differs from the proposal, and what is still open. Where a later section is now out of date, it carries an **Update** note.

### A. Current status

| Item | State |
|---|---|
| Controller | **Implemented and verified locally**: `backend/app/memory/controller.py`, 7 call sites routed through it with unchanged signatures, `ExecutiveMemory.status` added (migration `20261203100000_add_executive_memory_status`). |
| Mode | **shadow**, set explicitly in `render.yaml` (and also the default). The controller logs what it would have decided and changes nothing. |
| Applied where | The status migration is applied to the **local** `prisma dev` database only. The **production (Neon) database was not touched or inspected**. The code works without the column (it treats every row as active), so the migration can be applied before or after. |
| Committed and deployed | **Committed** on the branch `feat/memory-controller` (the commit that holds the controller, its tests, the report script, the `promote_memory` tool and this document). **`MEMORY_CONTROLLER_MODE=shadow` is set explicitly in `render.yaml`.** **NOT deployed anywhere, by me.** `render.yaml` now DEFINES a staging web service, `caip-backend-staging` (section K), but nothing was created from it: it exists only as text in the file. Production (`caip-backend`) has `autoDeploy: true` and, from the latest `render.yaml`, `branch: main`. Staging has `autoDeployTrigger: "commit"`. Nothing was pushed: **the branch exists only on this machine**, so a service created from it in the dashboard would have nothing to build until it is pushed. Two facts for whoever deploys: (1) the branch stands on a large amount of other uncommitted work in this working tree (the orchestrator, the kill-switch state, the donations pipeline, four migrations), which the controller **imports** and which is therefore committed together with it (see section I); (2) the status migration must be applied to the target database, although the code runs without it. **When it is deployed to staging, change this row to say so, with the date.** |
| Real traffic seen | **None.** The local database holds 0 `ExecutiveMemory` rows and 0 `memory_decision` rows outside tests. Every number the report could show today would come from tests, and tests clean up after themselves. |
| Decision pending | Whether and when to switch to `enforce`. It should rest on the report (section F), which needs real traffic first. |
| Promote path | **Built:** the COO's `promote_memory` tool (section H). It needs `COO_AUTO_APPROVAL` on, which is `"off"` in `render.yaml`. |

### B. The three modes

Set with the environment variable `MEMORY_CONTROLLER_MODE`, read at call time.

| Mode | What it does |
|---|---|
| `shadow` (default) | Every gate is evaluated and the verdict is logged. **Nothing is refused, filtered or held back** because of a gate: behaviour is exactly as before the controller existed. |
| `enforce` | The gates act. A write below the salience floor, or a near-duplicate of a recent memory, is refused with a plain reason. A borderline write is saved on **probation** (held back from readers). A read for an agent whose tier cannot use the store, or with too little to search on, is not run. Archived, probation, orphaned (no Postgres row), stale (over 365 days) and weak (score under 0.25) notes are not served. |
| `off` | No gates and no decision log. Only the kill switch still applies. |

**An unrecognised value means `shadow`, never `enforce`.** `enforce`, `ENFORCE` and ` enforce ` all work; `enforced`, `true`, `1`, `on` and an empty value are shadow. A typo can therefore never switch enforcement on (pinned by tests).

### C. The kill switch is not part of shadow mode

A killed agent (`AgentState.killedAt` set) has **no memory access at all, in every mode, including `off`**: no `save_memory`, no `search_memory`, and no past approved strategies injected into its prompt.

- **Fail closed.** If the kill state cannot be read (database error, or no answer within 3 seconds) the answer is NO: memory is refused with a message saying so. This matches how the Orchestrator's executor already treats an unreadable kill state.
- **One exception:** the `killedAt` column not existing yet (Postgres error 42703, the kill-state migration not applied) means nobody can have been killed, so memory works, as `kill_switch.killed_agents` already decides.
- **Where it lives:** `memory_tools.switched_off`, called at the top of `memory_tools.handle`. It holds even for a caller that bypasses the controller. `memory_tools.save()` and `search()` are the code-facing functions and are not gated.
- **Cost:** the kill state is read from the database on each memory-tool call (twice: once by the controller and once inside `memory_tools.handle`) and once per answer for the learning-loop read. Each is one short connection. Not measured; if it shows in latency the two reads can be collapsed into one.

**Update to section C4 and decision 8 below:** this resolves them as option (a). It is a behaviour change to a validated control (the old `memory_tools` docstring said the kill switch "does not clear them" and nothing checked it). One existing test, `test_cto_memory_conditional`, now stubs the kill-state read, because its database URL is deliberately unreachable and an unreadable kill state now refuses memory.

### D. CEO approvals are exempt from the kill switch

`save_approved_strategy` (called when the CEO approves a request) is **not** blocked for a killed agent. An approval is a recorded human decision, not the agent acting, and the learning loop has always saved it without blocking the approval. The controller's gates always accept it (logged as `accept`, reason `human_approved`). The agent's own reads and writes stay switched off.

### E. Known limits of what was built

1. **The probation bias was real and is fixed; a smaller limit remains.** The first build gave 0.10 to a title of 4 or more words, so the same rule scored 0.55 (active) under a 4-word title and 0.45 (probation) under a 2-word one. **The title's length is no longer scored.** The credit now goes to what the insight says: nothing for an insight under 3 words, otherwise 0.10 x min(1, words / 5), so a 5-word rule and a 40-word rule earn the same. The three numbers live in `POLICY["salience"]` (`min_word_count` 3, `full_credit_words` 5, `specificity_weight` 0.10). **The band thresholds (reject under 0.30, probation 0.30 to 0.50) and every other weight are unchanged.** The rest of the score is as before: base 0.10, up to 0.30 for rule words (must, never, always, because...), 0.20 for an insight of 80+ characters (0.10 for 30+), 0.20 for a quantity with a unit, 0.15 for a stated reason; minus 0.30 for routine-edit words and 0.15 for vague words.

   *How the requested fix was applied.* The request was to weight the score by `min(1.0, word_count / 5)` and to require 3 words. Applied to the whole score, or to the title, that would make short titles score LOWER, the opposite of the aim. So it is applied to the **insight**, to the one 0.10 specificity credit that the title bonus used to be, and the title no longer counts for length at all.

   Worked on hand-written examples (not real traffic):

   | Example | Before | After |
   |---|---|---|
   | "Always check the aerator belt tension weekly", 4-word title | 0.55 active | 0.55 active |
   | The same insight under a 2-word, 1-word or empty title | 0.45 probation | **0.55 active** |
   | "Never feed shrimp after dark in summer", 2-word title | 0.45 probation | **0.55 active** |
   | "Never feed shrimp after 6 hours of no aeration", 2-word title (has a number) | 0.65 active | 0.75 active |
   | "Never feed after dark.", 4-word title (insight under 30 characters) | 0.45 probation | 0.43 probation |
   | A 2-word insight, "Never overfeed", under the title "Pond feeding rule here" (the title also has a rule word) | 0.50 active | **0.40 probation** |
   | A rule with a number, a reason and a good title | 1.00 active | 1.00 active |
   | "Fixed a typo in a comment" | 0.00 reject | 0.00 reject |

   **The fix moves notes both ways.** A genuine short rule under a short title is no longer held. A very short insight (under 3 words) no longer borrows a long title's bonus and can drop from active to probation. That is the cost of making the score independent of the title.

   **What is still limited.** (a) The score still scans title and insight together for rule words, so a title that says "always" or "rule" earns the rule-word credit. A test pins this as a known limit, not as intended. (b) An insight under about 30 characters stays near the probation line. (c) It is still word patterns, not understanding, and the thresholds are untouched on purpose: set them from the report. In shadow mode none of this holds anything back. In enforce mode, a held memory of the CAO, CTO or CMO can be released with `promote_memory` (section H); **a held COO memory has no promotion path yet**.
2. **Salience cannot tell whether a lesson is true.** It measures wording, not content.
3. **Archived memories still have vectors in Pinecone.** `vector_db.py` can only upsert and query, so nothing can remove a vector. The read gate hides an archived memory by its Postgres `status`, **and only in `enforce` mode**. In shadow mode an archived memory is still served, and the report counts it as one enforcement would drop.
4. **Orphaned vectors** (a vector whose Postgres row is gone) are likewise served in shadow mode and dropped in enforce mode. Nothing yet repairs or reports them in bulk, and the live index has not been inspected (see section 1.3).
5. **The near-duplicate check is word overlap** (Jaccard 0.80 over the 200 most recent non-archived memories, any role). It misses a reworded duplicate that shares few words.
6. **Not built, on purpose:** arbitration between conflicting memories (the NovaCode document was read: it scopes conflict detection for NovaCode's own Corporate Board schema and says it cannot be built before that schema's memory tables exist; none of its tables, such as `executive_conversations` or `episodic_memory`, exist in this repository), a scheduler (nothing decays or is consolidated), multi-tenant keys, and any change to the CEO's CONTINUOUS LEARNING directive in the prompts.
7. **Differences from the proposal in section 4:** salience scoring was built as the deterministic option (decision 5a), where section 6 recommended (c) first. Probation is applied only in enforce mode. `status` uses `probation` where section 4.3 said `candidate`. The sync status, recall counters, provenance and confidence columns were not added.

### F. The decision report: `backend/scripts/memory_decision_report.py`

Summarises the controller's logged verdicts so the choice to enforce can rest on numbers. **Read-only** (SELECT statements only), standard library plus the existing `app/governance/db.py` helpers, no new dependency.

```
backend\venv\Scripts\python.exe backend\scripts\memory_decision_report.py
backend\venv\Scripts\python.exe backend\scripts\memory_decision_report.py --days 7
backend\venv\Scripts\python.exe backend\scripts\memory_decision_report.py --days 30 --output memory_report.txt
```

| Option | Meaning |
|---|---|
| `--days N` | Only decisions from the last N days (N of 1 or more). Default: all time. |
| `--output FILE` | Write the report to FILE instead of the screen. |

**Which database.** The one the backend uses: `GOVERNANCE_DATABASE_URL` (or `DATABASE_URL`) from the environment, else from `backend/.env`. The first lines of the report print the host, port and database name (never the user or password), so you can see whether you are looking at the local database or production. Pointing it at production means setting that variable for the run; the script does nothing else to choose.

**What it shows.** Total decisions; counts by mode (shadow, enforce, off); counts by decision (accept, allow, probation, reject, block) and by verdict group (allowed, probation, blocked); how many of the blocked were really blocked and how many only *would* have been; counts by kind of operation and by reason; salience min, max, mean and median with a 5-bucket histogram (0.0 to 1.0 in steps of 0.2); the 10 lowest-scoring allowed decisions; the 10 highest-scoring blocked decisions; and, when there are any, archive and promote changes in the same window.

**What it counts (important).** One row per decision the controller **persists** to `AdminAuditLog` with action `memory_decision`: every memory-tool save and search, each CEO approval's memory write, each learning-loop read that would be blocked, and each kill-switch refusal. An **allowed learning-loop read happens on every answer and is written to the console log only**, so it is not in this report; the controller's `memory controller [...]` console lines (Render's logs) hold it.

**How to read it.**
- **In shadow mode, "blocked" means "would have been blocked".** Nothing was refused. That count is exactly the number to look at before enforcing.
- **Salience exists only on scored writes.** Reads, and refusals for tier, unknown role or the kill switch, have no score and appear in the counts but not in the score statistics or the two lists.
- **Judge the thresholds from the two lists, by reading what was saved or refused**, not from the numbers alone. A clean split has the lowest allowed score above the `low_salience` blocks. A genuine rule near the top of the `low_salience` list means the thresholds are too strict. A high-scoring block for another reason (`near_duplicate`, `tier`, `unknown_role`) is not a threshold problem.
- The report holds no memory text (the log never does), so it shows audit ids, roles, scores and reasons. To see what a memory said, look up the row in `ExecutiveMemory`.

**Exit codes.** 0 success (including "no decisions found", which prints an explanation, not an error); 1 database not configured or unreadable, or the output file cannot be written; 2 a bad argument. Errors never print the database URL.

**Tested** by `backend/tests/test_memory_decision_report.py` (32 tests): hand-computed totals, breakdowns, median and histogram edges, list ordering and the cap of 10, the empty case, malformed rows, `--days` and `--output`, the error paths, that it never writes, and a test that drives the controller's real save and search path and reads the row it would log, so the report cannot drift from what the controller writes. It was also run against the local database with hand-seeded rows (numbers checked by hand, then removed) and with 0 rows.

### G. Tests added or changed by the build

- `backend/tests/test_memory_controller.py` (102 tests, including 11 for the title-length fix): salience, the policy table, the three modes, the read and write gates, the kill switch in every mode (real `kill_switch.py` on an in-memory stand-in for Postgres), the seven call sites, and the real local database (status column, soft delete, probation, orphans, the decision log).
- `backend/tests/test_memory_decision_report.py` (32 tests): section F.
- `backend/tests/test_promote_memory.py` (37 tests): section H.
- `backend/tests/test_memory_held_endpoint.py` (35 tests): section J.
- `backend/tests/test_render_yaml.py` (20 tests): section K.
- `backend/tests/test_memory_namespace.py` (33 tests): section L.
- Teardown or stub changes only, no assertion changed: `test_cto_memory_conditional` (stubs the kill-state read), and cleanup of `memory_decision` rows in `test_executive_memory`, `test_learning_loop`, `test_governance_db`, `test_cao_reasoning` and `test_mission_control_api`, so a full run leaves the local row counts where they were.


### H. The promote path: the COO's `promote_memory` tool

`promote_memory(signature)` in `backend/app/agents/coo_tools.py` lets the COO release one executive memory from **probation** to **active**, so the other executives can find it. It calls `controller.promote(..., by_vector_id=True)`, which sets `ExecutiveMemory.status` (never a delete) and writes the `memory_status_change` row in the same transaction. The tool then writes its own `AdminAuditLog` row, action `coo_memory_promotion`, actor `ai_coo`: the signature, the memory's role, the previous status and the outcome. **Neither row holds the memory's text.** `signature` is the memory's `vectorId` (`mem-` plus 32 hex characters).

**Rules, all in code:**
- **COO only.** It is in the COO's tool list (after `generate_audit_report`, before the memory tools) and in nobody else's; `coo_tools.handle` refuses every other role, and the router refuses the CAO and CMO before the tool is reached.
- **Only memories the COO reviews:** the CAO's, CTO's and CMO's (the controller's `POLICY["roles"]` names the reviewer). The **COO's own** memories are the CEO's to review (the COO never reviews itself), and the CEO's are never held back.
- **Only a memory on probation.** An active one is a no-op that says so. An **archived** one is refused and the refusal is logged: an archive is a deliberate soft delete, and restoring it is the CEO's.
- **Same off switch as approvals (`COO_AUTO_APPROVAL`).** While it is off, the tool refuses and says so. In `render.yaml` it is `"off"` today, so **the tool will refuse in a deployment until that is turned on.**
- **Kill switch.** A killed COO has no memory access, so it cannot promote; an unreadable kill state refuses (fail closed). This reuses `memory_tools.switched_off`.
- **Bounded:** 3 promotions per answer. A signature that is not exactly `mem-` plus 32 lower-case hex characters is rejected before the database is touched.
- A failed audit write never undoes or hides a promotion (logged, best-effort, the same policy as the other COO tools).

**Not changed:** which memories are held on probation, when, and the enforcement logic. The tool only moves a held memory to active.

**What it cannot do, and gaps you should know about:**
1. **It reviews blind.** It acts on the signature alone and never shows the memory's text, so the signature should come from a person who has read it. A model deciding what to promote from an id has nothing to judge by.
2. **The COO cannot list held memories itself.** A person can now list them with `GET /api/memory/held` (section J, admin key) and pass a signature to the COO. The COO has no tool that reads that list, because the endpoint needs a key a model never holds.
3. **No path for the COO's own held memories, for restoring an archived memory, or for the CEO.** `controller.promote` exists as a function; no endpoint or screen calls it.
4. **Prompt.** One line was added to the COO's tool prompt (about 60 tokens; the prompt is far under its size guard). The CEO's CONTINUOUS LEARNING directive is untouched and still appears exactly once.

**Tests.** `backend/tests/test_promote_memory.py` (the tool's rules; only the COO holds it, through the real router and bounded; the real `kill_switch.py` on an in-memory Postgres stand-in; and the real local database, where a memory held by the real enforce path is promoted by the real tool and then served, with the two audit rows checked). Two existing tests that pin the COO's exact tool list (`test_coo_approval`, `test_executive_capability`) were updated to include the new tool; no other assertion changed.

### I. What the `feat/memory-controller` commit contains, and what it depends on

The controller is not a standalone addition. At the time of the commit, **most of the backend's recent work was uncommitted** in the working tree (28 modified and about 40 new tracked-candidate files, on the branch `fix/cto-format-enforcement`, whose last commit is 2026-11-17). The memory work **imports** several of those files, so a commit that held only the memory files would not start. Verified: the controller imported against a clean checkout of the previous commit plus only the memory files fails with `memory_tools has no attribute 'Hooks'`, and `memory_tools.py` itself in that commit has no kill-switch hook, no `kill_switch.killed_agents` and no `registry.min_tier`.

The commit is therefore **the working tree's backend, frontend schema and migration state as it stood**, including work that is not the memory controller: the Orchestrator (`orchestrator_agent.py`, `llm_executor.py`), the kill-switch state, the negative-donation pipeline and its migrations, the CTO response validator, and their tests. It is committed together because they depend on each other, not because they were reviewed together. Reviewers should expect a large diff. Left out on purpose: scratch and generated files (`graphify-out/`, `backend/scratch_who.*`, root-level `test_*.py` scripts, `backend/tests/*_results.md`) and `.env` files (git-ignored).

**Nothing was pushed** and no pull request was opened.

### J. The held-memories endpoint: `GET /api/memory/held`

Lists the executive memories the controller has put on **probation** (saved, not served to anyone), so a person can read the list and give the COO's `promote_memory` tool a signature. Code: `backend/app/api/memory.py`, with `controller.list_held`.

| Answer | When |
|---|---|
| **200** `{items, total, returned}` | one or more memories are on probation. Each item: `signature` (the `vectorId`, the id `promote_memory` takes), `title`, `agent_name` (lower-case role), `created_at` (UTC, trailing Z), `salience_score`, plus `salience_band` and `review_by` (who may promote it: `coo`, `ceo` or `none`) |
| **404** `"No memories are on probation."` | nothing is on probation. This is by request: an empty queue is a 404, so a caller must treat it as "nothing held" and not as a missing route |
| **401** | the key is missing or wrong |
| **503** | `INTERNAL_ADMIN_KEY` is not set on the server, the database is not configured or cannot be read, **or the `status` column does not exist yet** |

- **Gate:** `INTERNAL_ADMIN_KEY` in the `X-Internal-Admin-Key` header, checked first, the same key and helper as the kill switch. No other internal key opens it (tested). It only reads, so it needs no `X-Admin-Id`.
- **Read-only:** SELECT statements only; it changes no status and writes no audit row (tested against the real local database). Oldest first; at most 500 rows (`HELD_LIMIT`), with `total` giving the true count.
- **A missing status column is a 503, never a 404.** Production has not had the migration applied, so until it is, this endpoint on a deployment that uses production's database says so and does **not** claim that nothing is held.
- **Shadow mode always gives 404.** In shadow mode nothing is ever put on probation (the controller only logs what it would do), so the list is empty until `MEMORY_CONTROLLER_MODE=enforce` has held something. **After a shadow-only deployment this endpoint will answer 404 whatever the traffic.** Use the decision report (section F) to see what enforcement would hold.
- **`salience_score` is recomputed now**, from the stored text, with the current policy. The score the gate saw when it held the memory is in that memory's `memory_decision` audit row and can differ if the policy changed since (the title-length fix changed scores).
- **What it does not show:** the memory's insight and context (title only, tested), and it does not log that it was read.

**Gaps.** The COO has **no tool** that reads this list (the endpoint needs the admin key, which a model never holds), so a person still passes the signature to the COO. There is no Mission Control screen: the frontend was not touched.

**Tests.** `backend/tests/test_memory_held_endpoint.py` (35 tests): the gate in every form, each status code, the body's shape and ordering, the cap, no leak of the error text or of the insight, read-only, and the real local database, where memories held by the real enforce path are listed and a promotion by the real tool takes one off the list.

### K. The staging service in `render.yaml`

**Defined, not created.** `render.yaml` now describes a second web service, `caip-backend-staging`. Nothing was created from it, nothing was deployed, nothing was pushed and no migration was applied anywhere but the local database.

| Setting | Staging | Notes |
|---|---|---|
| `branch` | `feat/memory-controller` | the branch of the repo that Render builds |
| `autoDeployTrigger` | `"commit"` | **every push to `feat/memory-controller` redeploys staging** (it was `off` in the first version; you asked for `commit`). Once the service exists, a push is a deploy. Production is locked to `main` and a push here does not touch it |
| `MEMORY_CONTROLLER_MODE` | `shadow`, explicit | also explicit on production |
| `COO_AUTO_APPROVAL` | `"off"` | on both. A test fails if either is anything else |
| Environment variables | a copy of production's 37, same order, with **one deliberate difference: `PINECONE_NAMESPACE`** (`executive_memory` on production, `executive_memory_staging` on staging) | every secret is `sync: false`: the values are entered in the dashboard. A test fails if the two lists drift in anything else |
| Build and plan | the same Dockerfile, context, health check and `plan: free` | nothing that would make it a different deployment |

**Before this is created, read the five points below. Three of them contradict what was asked or are not visible in the file.**

**1. It cannot be read-only on production's database, and the file cannot decide which database it uses.** You asked for production's database "read-only for shadow data". Neither is possible here. `GOVERNANCE_DATABASE_URL` is a dashboard secret, so the file cannot say which database it is, and an ordinary backend instance **writes**: a scan of `backend/app` finds `INSERT`, `UPDATE` or `DELETE` statements on `AdminAuditLog`, `AgentAuditLog`, `AgentState` (the kill switch), `ApprovedStrategies`, `CeoNotification`, `CouncilSessionLog` and `CouncilTurnLog`, `CrossValidationLog`, `ExecutiveMemory`, `FetchRequest` and `IngestedSource`. Pointed at production's database, staging would, in shadow mode:
- write `memory_decision` rows into production's `AdminAuditLog`, which is the data you want, but mixed with production's;
- write real `ExecutiveMemory` rows and Pinecone vectors whenever an executive saves a memory (shadow does not stop a save);
- **share the kill switch**: killing an agent on one kills it on both;
- fail on the `status` column, because production has not had that migration: the controller tolerates this (it treats every row as active) and the held-memories endpoint answers 503 with a message, but nothing can be held or archived there.

Three ways to give staging a database (your choice; the file is identical in all three):
- **(a) A Neon branch of production** (recommended). Per Neon's documentation a branch is isolated from its parent and starts with all of the parent's data up to the moment it is made, so staging's writes never reach production, the kill switch is separate, and the status migration can be applied to the branch without touching production. Cost: its data goes stale, and the shadow data it collects is not in production.
- **(b) Production's database itself** (what you asked). Everything above applies. Never set `enforce` on staging in this arrangement.
- **(c) A Neon read replica.** It rejects writes, which is "read-only", but the app writes on ordinary requests, so audit rows, agent state and saves would fail. Not recommended.

**2. Pinecone: the namespace is now separated; the index may still be shared.** The memory namespace is now a setting (section L): staging writes to `executive_memory_staging`, production to `executive_memory`, so on a shared index their memory vectors do not mix. `PINECONE_INDEX` is still a dashboard secret, so whether the two share an index is your choice; a different index isolates them completely. Nothing separates the document **library**, which lives in the index's default namespace and is read and, by the COO's fetch queue, written by whichever service uses that index.

**3. The staging service carries every production secret**: the Anthropic key (its calls are billed), `GITHUB_PAT`, every internal key. Anyone who can call staging with production's keys is calling something with production's powers. Enter different values for the secrets that do not need to match.

**4. Creating it could deploy production.** What Render's Blueprint reference says (read for this change; not tested against Render):
- A service with **no `branch:`** uses **the Blueprint's own branch** when it is in the same repo as the Blueprint file. **Production had no `branch:` line, so a Blueprint linked to `feat/memory-controller` would have pointed production at it too. It now has `branch: main`, so that can no longer happen through a Blueprint.**
- Render reads `render.yaml` from the Blueprint's **linked branch**. If your Blueprint is linked to `main`, this change is invisible to it until the file reaches `main`, and **merging to `main` auto-deploys production** (`autoDeploy: true`) with the whole controller in shadow mode.
- The repository does not say whether production was created from a Blueprint or by hand. **What `branch: main` changes:** if production is linked to a Blueprint, syncing that Blueprint sets production's branch to `main`; if production's dashboard branch is anything else today, that is a change. Check the dashboard before syncing. **Creating staging by hand in the dashboard (your plan) does not involve the Blueprint at all**, and the table's settings are what to enter. **Merging this to `main` still auto-deploys production** (`autoDeploy: true`), with the whole controller in shadow mode.

**5. The free plan's hours are shared.** Render gives each workspace 750 free instance hours a month, shared by all its free web services. If they run out, Render suspends **all** free web services until the next month, **production included**. A free service that has spun down (after 15 minutes without traffic) uses no hours. Staging is on `plan: free` like production; give it a paid plan to protect production's hours.

**Validation.**
- **Official schema.** `render.yaml` was checked against Render's published Blueprint JSON schema (`render.com/schema/render.yaml.json`): **0 problems before this change and 0 now**. Five deliberately broken copies (a misspelt field, an invalid `autoDeployTrigger`, a plan Render does not offer, a misspelt `value` key, an unknown top-level key) each fail. Render's own CLI was not installed, so Render's parser itself was not run.
- **How, and why it is not in the suite.** `jsonschema` was installed in a temporary folder only, not in the venv and not in `requirements.txt`, so no dependency was added. That check needs the network, so it is a manual step.
- **In the suite.** `backend/tests/test_render_yaml.py` (16 tests, needs PyYAML, which PyMuPDF already brings): the two services, the branch, production not pointed at the feature branch, identical environment variables, shadow and `"off"` on both, every secret a dashboard secret with no literal value, and this section's existence.

**Decisions that remain before staging is created:** which database it uses (point 1, a Neon branch recommended); whether it gets a paid plan (point 5); and whether it shares production's Pinecone **index** (the namespace is already separate). Settled since: it deploys on every commit, production is locked to `main`, and it will be created by hand in the dashboard. **The changes to `render.yaml` and the namespace setting described here are uncommitted until the next commit**, so the branch staging follows does not contain them yet, and **nothing has been pushed**: a staging service created now would have nothing to build until `feat/memory-controller` is pushed.

### L. The Pinecone namespace is a setting: `PINECONE_NAMESPACE`

Memories are stored in their own Pinecone namespace so a library search (the index's **default** namespace, no metadata filter) never returns one. The name used to be a constant in `memory_tools.py`. It is now read from the environment by `vector_db.memory_namespace()`, **per call, not at import**, so a deployment can have its own.

| Value of `PINECONE_NAMESPACE` | Result |
|---|---|
| unset, empty or spaces | `executive_memory` (the default, and what production uses: nothing moves for production) |
| a usable name | that name, surrounding spaces removed |
| anything else | **`VectorDBError`: memory is switched off with a plain message. It never falls back to `executive_memory`** |

**A bad value is refused, never defaulted.** A misspelt value on staging that quietly fell back to the default would write staging's memories into production's namespace on a shared index, which is the thing this setting exists to prevent. So `save` and `search` fail at the *environment* step, **before** the database row is claimed, anything is embedded, or a vector is written (tested: nothing is written). Fixing the value restores memory without a restart.

**What is accepted: this rule is mine, not Pinecone's.** 1 to 64 characters from letters, digits, `_`, `-` and `.`, starting with a letter or digit. That also rules out `__default__`, which Pinecone's documentation names as the default namespace (the library's), so memory can never be pointed at it. The Pinecone pages read for this change say that namespaces are created automatically on first upsert, that `__default__` names the default one, and that serverless indexes allow 100 (Starter) to 1,000,000 (Enterprise) namespaces; **they give no naming rule**. So a name Pinecone would accept can be refused here. The pattern is deliberately narrow and can be widened.

**Where it is set.** `render.yaml` sets it explicitly on both services: `executive_memory` on production, `executive_memory_staging` on staging (the one variable that differs between them; a test fails if any other differs). `backend/.env.example` documents it as optional.

**What it does and does not isolate.**
- **Isolated:** memory vectors. Staging's saves and searches use `executive_memory_staging`; production's use `executive_memory`. Two namespaces on one index never see each other (tested with a fake index that honours namespaces, and by mutation checks: each of five deliberate breakages of this code is caught).
- **Not isolated:** (1) the **Postgres** rows: `ExecutiveMemory` in whatever database each service uses (section K, point 1). A staging service on production's database writes its memory rows there, while its vectors go to a different namespace, so **a row and its vector can end up in different places**, and the memory search never reads Postgres, so it would not notice. (2) The **document library**: the default namespace, shared by any services that share an index. (3) Everything else in the database.
- **A fresh staging namespace starts empty.** Memories saved to production's namespace are not copied, so staging does not see them. There is no tool here to copy or delete vectors.
- **Cleaning up:** nothing in this code can delete a vector (`vector_db.py` only upserts and queries). Deleting `executive_memory_staging` later is a manual step in Pinecone, and Pinecone says deleting a namespace is irreversible.

**Not changed.** The library's calls (`upsert_chunks` and `query_vectors` with no namespace) are untouched and tested to use the default namespace whatever this is set to. The memory vectors' metadata (`type: executive_memory`) and the filter on every search are unchanged. The memory controller has no namespace of its own: it reaches Pinecone only through `memory_tools`, so it follows the setting (tested). The constant `memory_tools.NAMESPACE` remains as the **default** only.

**Tests.** `backend/tests/test_memory_namespace.py` (33 tests): the reader (default, override, blank, spaces, every refusal, read at call time, no network); end to end through the real save and search over the fake index (lands in and is found in the configured namespace only; two namespaces on one index; an unwritten namespace is empty; a bad value writes nothing; no fallback; fixing it restores memory); the controller follows the setting; the library is untouched. One existing test helper (`fake_world` in `test_executive_memory.py`) now sets `PINECONE_NAMESPACE` to empty so those tests do not depend on the machine's environment; no assertion changed.

### M. Three prerequisites for `enforce` (2026-12-18)

Built on the branch `docs/context-cost-tracking-verified`. **Nothing here is committed, pushed or deployed, and the new migration is applied to the LOCAL database only.** `MEMORY_CONTROLLER_MODE` is still `shadow` in `render.yaml`.

**1. The gates judge the END USER's tier.** Before, `_tier_ok` compared the agent's own registry `min_tier` with what a kind of memory needs. Every executive needs `pro` or more to be reached at all, so that check could never block a real call. Now `decide_read` and `decide_write` take a keyword-only `user_tier`:
- A tier **was given**: it is compared with `POLICY["tiers"]`. A free user gets no episodic memory, even through an enterprise agent. A tier that is given but unknown (`platinum`, a number) is `free`: it fails closed.
- **No tier** (None or blank): the agent's `min_tier` decides, exactly as before. The CTO and CMO endpoints pass a tier only for the internal tier and cross-checks pass none, so without this fallback enforce would silently blank their memory.
- `handle` reads `outcome.user_tier` (set by code, never by the model). `with_memory` keeps the signature of `strategy_store.with_memory` (a test pins it), so the agents call `memory_controller.set_user_tier(user_tier)` just before it; that is a `ContextVar`, so one request never sees another's tier. The CSO's direct `decide_read` call uses the same value.
- **Closed (2026-12-18, Phase 1C):** `POST /api/cmo` and `POST /api/cso` used to pass a tier to their agent only for `internal`, so a normal request fell back to the agent's own minimum. They now pass the caller's normalised tier for every tier (a missing tier is `pro`, an unknown one `free`, like the CAO and COO). `POST /api/cto` needed no change: it is internal-only, has no tier input, and passes the constant `internal` (a tier in the body is dropped, and a test pins that). A direct agent call with no tier still falls back to the agent's `min_tier`. This changed one existing test (`test_api_wiring`: the CMO "gets the plan but no tier"), which pinned the old behaviour.
- **Still true:** the tier is the CALLER's claim. These endpoints are internal and key-gated, so whoever holds the key can name any tier (`security.py` says the same).

**2. The CEO's review path.** `GET /api/memory/probation` (same items as `/api/memory/held`, but an empty queue is a 200 with an empty list) and `POST /api/memory/{signature}/promote`, both on `INTERNAL_CEO_KEY` (`X-Internal-CEO-Key`), the promote also needing `X-Admin-Id`. No schema change: `ExecutiveMemory.status` and the `memory_status_change` audit row already existed.
- `controller.review_promote` is **narrower than `promote`**: probation to active only. An active memory is a no-op (200, `changed: false`), an archived one is a 409 (an archive is a deliberate soft delete, and restoring it is not this endpoint's job), an unknown one a 404. The status check, the update and the audit row are one transaction on a locked row.
- This gives a held **COO** memory (whose reviewer is the CEO) a way out. The COO's `promote_memory` tool is unchanged.
- The old `/held` list stays on `INTERNAL_ADMIN_KEY` and still answers 404 when empty.

**3. Learned state in Postgres.** New tables `MemoryRule` and `SourceReliability` (migration `20261218100000_add_memory_rule_and_source_reliability`, applied to the LOCAL database only). `optimization_engine.PgParamStore` keeps the `ParamStore` interface: `rules` and `sources` come from Postgres (cached 15 s), everything else (`constraints`, `rag_config`, `memory_config`, `last_run`) stays in the JSON file.
- **Both writers had to move together.** The memory controller writes the *prediction* factor and the optimization engine writes the *reception* factor into the same source entry, and readers use their product. Moving only one would have split a single source across two places.
- **Fallback:** no database configured, tables missing (Postgres 42P01) or a failing database: the store works from the JSON file as before and does not ask the failing database again for 60 s. A write Postgres refused goes to the file, so it is not dropped. **Limit:** such file-only changes are invisible once Postgres is back, because Postgres is then the authority.
- It never deletes a row, and it leaves the file's own `rules` and `sources` untouched, so `scripts/migrate_json_learned_state.py` (dry run by default, `--allow-remote` for any non-local database, skips anything already in Postgres) can still import them.
- **Still ephemeral:** `constraints`, `rag_config`, `memory_config` and the Gaussian optimizer's own state file are on Render's disk and are lost on a redeploy. Not part of this change.

**Tests.** `test_memory_user_tier.py` (38), `test_memory_review_endpoints.py` (52, of which 6 run on the real local database), `test_learned_state_store.py` (55, of which 4 run on the real local tables), `test_migrate_json_learned_state.py` (15). The existing suites that touch these modules were rerun and pass.

**Before `enforce` in production.** Apply the migration to staging's database, then production's (the code runs without it, on the file). Run the decision report on real traffic first. Set `INTERNAL_CEO_KEY` where the review endpoints will be used.

### N. Two blocking fixes found in review (2026-12-18, Phase 1B and 1C)

**1B. The CTO endpoint no longer blocks the event loop on the rules lookup.** `api/cto.py::_with_distilled_rules` was synchronous and calls `rules_for`, which can now read Postgres (every 15 s, through `PgParamStore`). It is now `async`: the lookup runs in a worker thread under `RULES_TIMEOUT_SECONDS` (2 s). On a timeout or any error the plan comes back **unchanged** and ONE warning names the exception's **type** only (never its text: it can carry a connection string or the question).
- **Limit, stated plainly:** a thread cannot be cancelled. After a timeout the worker thread keeps waiting on the database until the driver gives up (at most its 10 s connect timeout). The store's own 60 s failure cooldown stops the next request from starting another while the database is known to be down, but a thread can still be left waiting. The request itself is no longer held. Measured with a stub, not with a real outage.
- Other callers of the same read need nothing: `chief_of_staff._gate_memory` already runs inside `asyncio.to_thread(orchestrate_request, ...)`, and the 24-hour learning job runs in a thread.
- Tests also pin the mutation: with the timeout wrapper replaced by a direct blocking call, six of them fail.

**1C. The tier gap.** See the "Closed" note under item 1 of section M above. `test_memory_endpoint_tiers.py` pins, per endpoint, what is handed to the agent, and, per agent, what the memory gate then does with it (a free user gets no episodic memory from the CMO, CSO or CTO in `enforce` mode; an enterprise user does; with no tier the agent's own minimum decides as before; in `shadow` mode a free user is still served and only logged). With the old "tier only when internal" behaviour put back, the endpoint tests fail.

**Not done, on purpose.** Epistemic and predictive memory are in the policy table but have no call site that applies them to an end user yet; the tests pin what the table MEANS for each tier, not a behaviour that is wired. The tier is still the caller's claim (see section M).

---

## 0. How this was produced, and what it cannot tell you

- **Reference docs.** `AI Orchestration for Memories.docx`, `AI Orchestration.docx` and `Century Aqua AI -SaaS Development.docx`, in `C:\Users\joeng\OneDrive\Desktop\Century Aquaculture\Admin\century-aqua website development\`. Text was extracted with the standard library (zipfile + XML) and read in full for the memory sections. They are **exports of chat discussions, not a specification**: figures such as "~200 tokens" or "40-50% savings" are illustrations, and the docs sometimes contradict each other (flagged in section 3).
- **Not run:** no tests, no database writes, no Pinecone or OpenAI calls. `backend/.env` holds only `INTERNAL_CAO_KEY`, `INTERNAL_COO_KEY` and `GOVERNANCE_DATABASE_URL` (names only were listed; no value was read), so **the live Pinecone index cannot be inspected from this machine.** Every claim about vectors below comes from reading code.
- **`frontend/prisma/schema.prisma` shows as modified in git** (uncommitted). I did not touch it and did not diff it. The schema quoted below is the working copy.
- **Marks:** "(code)" means I read it in the source. "(not verified)" means I could not confirm it and say so.

## Summary: what matters most

1. **There is no controller today.** "Memory" is two unconnected mechanisms plus the document library, and none of them is gated by tier, relevance, salience or review. The only code gates are per-answer counters (3 saves, 3 searches), length limits, secret masking and an exact-duplicate hash.
2. **Search never reads Postgres.** `search_memory` queries Pinecone and builds its answer from vector metadata. No SQL anywhere in `backend/app` selects from `"ExecutiveMemory"` (code, checked by search). So if a Postgres row disappears, its vector keeps being served. That is the orphaned-vector risk, and `vector_db.py` has no delete, fetch or list function to clean it up.
3. **A failed-save retry is a trap (code).** If the save fails after the row is claimed and the cleanup delete also fails, the message tells the agent to "save it again to retry". The retry hits the unique `vectorId`, reports `duplicate`, and never writes the vector. The same happens if the process dies between the claim and the upsert.
4. **The docs mean something different by "episodic".** The docs say per-user, per-farm, filtered by user ID, with tenants isolated. What was built is one company-wide pool of executive lessons with no user or tenant field. The Pro-tier episodic memory (Dr. Aqua) does not exist.
5. **Memory is invisible to the COO's audit report.** The only action filter I found in `audit_report.py` is `task_event`. Memory events are written as `executive_memory`. The doc says memory writes should be exactly what `generate_audit_report` can detect.
6. **No scheduler exists.** `render.yaml` has one web service, `requirements.txt` has no scheduler, and `.github/workflows` has only `pr-check.yml`. The docs' "scheduled consolidation" has no home yet.
7. **A validated test pins the opposite of write-gating.** `test_executive_memory.py` requires the CEO's "you MUST use the save_memory tool" directive, word for word, in every executive prompt. Gating has to live in code, not in that text.

## 1. Inventory of the current memory subsystem

### 1.1 Modules

| Module | What it is | Reads | Writes |
|---|---|---|---|
| `app/agents/memory_tools.py` | Executive **episodic** memory: tools `save_memory`, `search_memory` | Pinecone namespace `executive_memory` (metadata only) | `ExecutiveMemory` row, then Pinecone upsert; `AdminAuditLog` action `executive_memory` |
| `app/governance/strategy_store.py` | The **learning loop**: CEO-approved strategies, recalled by the proposing agent | `ApprovedStrategies` | `ApprovedStrategies` (append-only) |
| `app/agents/knowledge_queue.py`, `governance/fetch_queue.py` | COO knowledge queue (`manage_fetch_queue`) | `FetchRequest` | `FetchRequest`, and via `web_ingest` the library; `AdminAuditLog` action `executive_queue` |
| `app/rag/web_ingest.py` | Writes public pages to the **semantic** library | `IngestedSource` | `IngestedSource` + Pinecone default namespace |
| `app/rag/retrieval.py`, `vector_db.py`, `embeddings.py` | Semantic read path and the shared Pinecone/OpenAI clients | Pinecone default namespace, `DEFAULT_TOP_K = 5` | `upsert_chunks` only |
| `app/agents/exec_tools.py` | Tool loop for CAO, COO, CMO. Routes memory tool calls at line 300 | n/a | n/a |
| `app/agents/cto_agent.py` | The CTO's own tool loop. Routes memory tool calls at line 263 | n/a | n/a |
| `app/api/authorization.py` | On approve, calls `save_approved_strategy` (line 147) | n/a | n/a |
| `app/prompts/exec_tools_prompt.py` | `MEMORY_PROMPT` (all four) and `CTO_MEMORY_PROMPT` (narrowed) | n/a | n/a |
| `app/orchestration/orchestrator_agent.py`, `llm_executor.py` | Tier routing and cost tracking. **No memory use at all** (0 matches for memory, `strategy_store`, `memory_tools` or a `tools` parameter in `llm_executor.py`) | n/a | n/a |

`dr_aqua.py` has no memory and no history store beyond the messages the caller sends.

### 1.2 Prisma models backing memory (actual fields and indexes)

Source: `frontend/prisma/schema.prisma` working copy, plus the two migrations. Postgres is reached with raw SQL through `app/governance/db.py` (pg8000, one connection per call, `db.transaction()`, `db.run()` to move it off the event loop). Prisma owns schema and migrations only.

**`ExecutiveMemory`** (migration `20261118100000_add_executive_memory`: one table, one unique index, nothing else)

| Field | Type | Notes |
|---|---|---|
| `id` | `String` PK, `uuid()` | the backend supplies the uuid |
| `vectorId` | `String` **UNIQUE** | `"mem-" + sha256(ROLE, title, insight)[:32]`; also the Pinecone vector id |
| `role` | `String` | CAO, CTO, COO, CMO or CEO (checked in code, not by an enum) |
| `title`, `insight` | `String` | 3-120 and 10-1000 characters |
| `context` | `String?` | up to 1000 characters |
| `sourceChatId` | `String?` | **never set on the model path**: `handle()` calls `save()` without `source_chat_id` |
| `createdAt` | `DateTime` default now | |

Indexes: primary key on `id` and the unique `ExecutiveMemory_vectorId_key`. **No index on `role` or `createdAt`.** There is no status, confidence, source, supersedes, last-recalled, expiry, tenant or user column.

**`ApprovedStrategies`** (migration `20261114180000_add_approved_strategies`)

| Field | Type | Notes |
|---|---|---|
| `id` | `Int` PK autoincrement | |
| `agentRole` | `String` | cao, coo, cto or cmo |
| `strategySummary` | `String` | the request's `action_summary`, cleaned and cut to 500 |
| `context` | `String` | "Asked / Purpose / Problem / Impact", cut to 800 |
| `auditLogId` | `Int?` **UNIQUE** | the `AgentAuditLog` row it came from; deliberately not a foreign key |
| `approvedBy` | `String?` | the `X-Admin-Id` of the decision |
| `createdAt` | `DateTime` default now | |

Indexes: unique on `auditLogId`; `(agentRole, createdAt)`. **No vector, no outcome field.** The schema comment says rows are only ever added, never edited.

**Memory-adjacent tables**

| Table | Relevant fields | Indexes |
|---|---|---|
| `FetchRequest` | `requester` (CAO/CTO/CMO enum), `query`, `priority`, `status`, `fetchedUrls[]`, `summaryText`, `createdAt`, `processedAt` | `(status, priority, createdAt)` |
| `IngestedSource` | `urlKey` UNIQUE, `url`, `title`, `chunks`, `fetchRequestId`, `createdAt` | `fetchRequestId` |
| `AdminAuditLog` | `actorId`, `action`, `targetType`, `targetId`, `details` (json), `ipAddress`, `timestamp` | `timestamp`; `(actorId, timestamp)` |
| `AgentAuditLog` | `agentId`, `userId`, `query`, `response`, `constitutionalScore`, `sourcesCited[]`, `reasoningChain[]`, `scenarios` (json, holds `confidence_percentage`), `authorizationRequest`, `humanAction`, `humanActionAt/By`, `executionMeta` (tokens, cost), `timestamp` | `(agentId, timestamp)`, `(userId, timestamp)`, `humanAction` |
| `AgentState` | `conversationHistory`, `resetEpoch`, `killedAt`, `killedBy`, `constitutionalViolations` | unique `agentId` |
| `CouncilTurnLog` | `confidence` (0-100, the agent's own stated figure), `sourcesCited[]` | `(sessionId, round)`, `(agentId, timestamp)` |

Not in the schema at all: any prediction, calibration, source-reliability, conflict or consolidation table; any `tenantId` or per-user key on a memory table.

### 1.3 Pinecone and how it relates to Postgres

- One shared index (`PINECONE_INDEX`, dimension 1536, cosine, created outside the code). `vector_db.py` has exactly two operations: `upsert_chunks` and `query_vectors`. **There is no delete, fetch, list or stats call** (code; checked).
- The library lives in the default namespace. Memories live in namespace `executive_memory` with metadata `type`, `role`, `title`, `insight`, `context`, `memory_id`, `source_chat_id`, `created_at` (a full copy of the text is stored in the vector).
- `search()` embeds the question, queries that namespace with filter `type == executive_memory` (plus `role` if requested), and renders **only the vector metadata**. It also re-checks type and role in code in case a filter were ignored (tested with an index that ignores filters).
- **Sync today is write-time only, in one direction:**
  1. `INSERT ... ON CONFLICT ("vectorId") DO NOTHING RETURNING id` claims the row (before any embedding is paid for).
  2. Embed (15 s timeout), then upsert to Pinecone (15 s timeout).
  3. On failure after the claim, `_release()` deletes the Postgres row. If that delete fails, the row is left and the agent is told to "save it again to retry".
- **Failure windows that leave Postgres and Pinecone disagreeing (code):**

| Window | Result | Detected by anything? |
|---|---|---|
| Claim done, process killed or cancelled before the upsert finishes | Row with no vector. A retry returns `duplicate` and never writes the vector, so it is **permanently unfindable** | No |
| Upsert fails and `_release()` also fails | Same as above, and the message invites a retry that cannot help | Logged only |
| Upsert succeeded, then a row is deleted by hand, a reset script or a test cleanup | **Orphaned vector**: still returned by search with its full text, no Postgres record to explain or revoke it | No. Nothing reads the row back |
| Row edited in Postgres | The edit is invisible: search shows the Pinecone copy | No |
| Same lesson re-saved after its row was deleted | The vector id is a hash of the content, so the upsert overwrites the same vector. Self-healing, but only if someone re-saves it | n/a |

This is the orphaned-vector risk from the `ExecutiveMemory` incident: the table was found empty (the baseline had 6 rows) and **nothing in the code can tell whether the matching vectors still exist.** I cannot inspect the live index from this machine, so whether those vectors are being served right now is unverified. It is the first thing to check (section 6, question 1).

### 1.4 Who can read and who can write, and through what path

| Actor | Episodic (`ExecutiveMemory` + Pinecone) | Learning loop (`ApprovedStrategies`) | Library (semantic) |
|---|---|---|---|
| **CAO** | read + write via `exec_tools.handle_block` (line 300) | read own role only, automatically, into the system prompt (`with_memory`, `cao_agent.py` line 193) | read (`read_knowledge_base`, retrieval) |
| **COO** | read + write, same path | read own role only (`coo_agent.py` line 197) | read; **write** via `manage_fetch_queue` (COO only, off unless `KNOWLEDGE_INGEST` is on) |
| **CMO** | read + write, same path | read own role only (`cmo_agent.py` line 299) | read |
| **CTO** | read + write via its own loop (`cto_agent.py` line 263), narrowed prompt | read own role only (`cto_agent.py` line 502) | no knowledge-base tool |
| **CEO (a person)** | `MEMORY_ROLES` allows the role `CEO`, but **no code path writes as CEO** (the `save()` docstring mentions "a future CEO screen") | **approving is the write**: `POST /api/authorization/{id}/approve` calls `save_approved_strategy` (`authorization.py` line 147) | none |
| **Dr. Aqua** | none | none | read (public RAG) |
| **Orchestrator / `llm_executor`** | none (offers no tools) | none | none |

Observations:
- **Episodic reads are not role-scoped.** `search_memory` with no `role_filter` searches all roles, so every executive reads every other executive's lessons. The doc asks for sharing "with boundaries", but the only boundary between EXECUTIVES is the optional role filter, which the model chooses itself. (Boundaries between USERS are built since B-054: a search sees the caller's own memories and the shared pool, never another user's. The user comes from the request, not from the model.)
- **Learning-loop reads are role-scoped by SQL** (`WHERE "agentRole"=%s`). That is a strong boundary, unlike the model-chosen filter above.
- **The role on a write is code's, never the model's** (`handle()` passes `role.upper()`; tested).
- **Strategy writes are human-gated**: the approval is the gate, and only an `Approved` row is saved. **Episodic writes have no review of any kind.**
- **The `memory=False` flag** (used for cross-check reviews and for the plain-reply wrappers of the CAO and CMO) switches off learning-loop injection, so a verdict is not steered by memory. It does not switch off the episodic tools by itself: the CAO wrapper also passes `tools=False`.

### 1.5 Gating, scoring, consolidation and calibration that already exist

| Capability | Exists? | Where, and how strong |
|---|---|---|
| **Read gating by relevance** | Partial | Episodic: top 3 by cosine, **no score threshold** (a weak match is still returned, only labelled with its score). Strategy: word overlap, `MIN_SHARED_WORDS = 1`, so one shared word qualifies |
| **Read gating by recency** | Partial | Strategy: `MAX_AGE_DAYS = 365` hard cutoff plus recency tie-break. Episodic: none |
| **Read gating by tier** | **No** | Tier exists only in `orchestrator_agent.py` (agents withheld by `min_tier`). Neither memory path knows the caller's tier |
| **Read gating by need** ("is retrieval needed?") | **No** | The model decides. Prompt text only (`CTO_MEMORY_PROMPT`: "Do NOT call these tools for routine code edits"), which `exec_tools_prompt.py` itself says no test can prove is obeyed |
| **Read budget** | Yes | 3 searches per answer, `TOP_K = 3`; strategy block capped at 3 rows and 2,500 characters |
| **Write gating (salience)** | **No** | The model decides. Code checks length, strips control characters, masks secrets, caps 3 saves per answer |
| **Write gating (who)** | Partial | Role is code-set. No review, no approval, no kill-switch check |
| **Write dedup** | Exact only | Hash of role + normalised title + insight. A reworded lesson is stored again |
| **Consolidation (merge, supersede)** | **No** | Docstring: "Nothing here edits or deletes a memory once saved" |
| **Decay or archive** | Partial | Strategy recall ignores rows older than 365 days (never deleted). Episodic: none |
| **Confidence recorded on a memory** | **No** | Neither memory table has a confidence field. Confidence exists only in agent answers (`Confidence: NN%`, parsed by `scoring.extract_confidence`), `AgentAuditLog.scenarios.confidence_percentage`, and `CouncilTurnLog.confidence`; none is linked to a memory |
| **Calibration against outcomes** | **No** | `ApprovedStrategies` records that the CEO approved, never whether it worked. The recall prompt says so ("You do NOT know that a strategy worked") |
| **Conflict arbitration** | **No** | Two contradicting lessons can both be saved and both returned |
| **Source reliability weighting** | **No** | Library chunks carry `document_type` (e.g. `auto_sourced_literature`) but no reliability score |
| **Prompt-injection hygiene** | Yes | Retrieved text is framed as notes-not-orders and delimiters are neutralised (`_excerpt`, `<<<APPROVED_STRATEGIES`) |
| **Cost control** | Partial | Claim-before-embed avoids paying for duplicates. Memory embeddings are not recorded in `executionMeta` or `CostTracker` |
| **Failure honesty** | Yes (strong) | Step-tagged failures (environment, database, embedding, pinecone), scrubbed of secrets |

### 1.6 Audit that exists for memory

- `memory_tools._log` prints a line and writes best-effort to `AdminAuditLog`: `actorId = "ai_<role>"`, `action = "executive_memory"`, `targetType = "ExecutiveMemory"`, `targetId = vector_id[:60]`, `details = {tool, ok, status, vector_id, step?, reason?}`. **The memory text is deliberately not logged.**
- It is guarded by a 2-second timeout and a 60-second circuit breaker (module state), so a slow database drops audit rows rather than slowing the answer. **A dropped row is lost, not retried.**
- A search logs `vector_id = ""`, so **a read is not tied to which memories it returned** (no ids of hits, no scores, no hit count in the audit row).
- The learning loop (`strategy_store.py`) writes **no `AdminAuditLog` row of its own**: it uses the server logger only. A strategy row is traceable through `auditLogId`. I did not read the approval endpoint's own audit trail, so I do not claim what it records.
- The audit row uses a separate connection and transaction from the memory write, so **a memory write and its audit row are not atomic**.
- `governance/audit_report.py` (behind the COO's `generate_audit_report`) selects `task_event` rows; that is the only action filter I found there. Memory events use another action name, so **the COO's report appears unable to see them** (not exhaustively confirmed beyond that filter).

### 1.7 Tier, kill-switch and cost facts that bear on the design

- Tier ladder (code): `free 0, pro 1, enterprise 2, consultation 3, internal 4`. Registry `min_tier`: CAO `enterprise`, COO `pro`, CTO `internal`, CMO `consultation`, Dr. Aqua `free`.
- The memory tools are offered to the four executives **whatever the tier**, because the executive endpoints are internal-key-gated. Tier is checked only in the Orchestrator's planning step, which does not use memory.
- **Update (built): memory now checks the kill switch in every mode; see Implementation status, section C.** The paragraph below is the state found at discovery.
- Kill switch: `AgentState.killedAt` is read by `llm_executor` (fail closed when it cannot be read in time). `memory_tools` does not import `kill_switch`, so **a killed agent's memory tools are not blocked**; and the `memory_tools` docstring says the kill switch "does not clear them". Whether the direct `/api/<agent>` endpoints check `killedAt` I did not verify.
- Cost tracking: `CostTracker` (in memory, `OrchestrationCost`) and `executionMeta.cost_usd` cover model calls in `llm_executor` only. Memory embedding calls sit outside both.
- **Orchestrator status:** `orchestrator_agent.py` and `llm_executor.py` exist and are validated, with a registry in `app/agents/registry.py`. The docs' `shared_context.py`, `agent_registry.py` and `task_queue.py` do **not** exist as files; the registry exists under a different name and the others do not exist at all.

## 2. What the reference docs say (quoted, not paraphrased)

Abbreviations: **[MEM]** = `AI Orchestration for Memories.docx` (154 extracted lines), **[ORCH]** = `AI Orchestration.docx` (262 lines), **[SAAS]** = `Century Aqua AI -SaaS Development.docx` (358 lines). Quotes are verbatim from the extracted text (checked by script, see Appendix A). Where a doc is silent I say so; I have not filled gaps with assumptions.

### 2.1 The controller itself [MEM]

> "Think of it as a memory controller sitting between agents and storage:"

The diagram that follows lists six functions (verbatim, one per line):

- `read-gate:   is retrieval needed? which store? what budget?`
- `write-gate:  is this worth encoding? salience score?`
- `consolidate: scheduled summarisation + decay`
- `arbitrate:   resolve conflicting writes between agents`
- `calibrate:   resolve predictions, update source weights`
- `audit:       every read/write logged (your COO audit trail)`

On what the orchestrator decides about memory [MEM]: "What is worth encoding (write-gating)", "What is worth retrieving (read-gating)", "What gets consolidated or forgotten (lifecycle)", "What is shared across agents (permissions)", "Whether a stored belief turned out to be true (calibration)".

On the current state [MEM]: "Right now, memory in your system is agent-local and self-directed."

### 2.2 Read gating [MEM]

For semantic memory, the doc contrasts "Without Orchestration" and "With Orchestration":

- "Query classified first; chitchat skips RAG entirely"
- "Tier-aware parameters (your Gaussian sweep lives here)"
- "Semantic dedup before context assembly"
- "Embedding-level cache for repeat queries"

The read-gate questions in the controller diagram are the three above ("is retrieval needed? which store? what budget?"). **No numeric thresholds are given** for relevance, recency or top-k. [ORCH] adds a related cost rule: "Early termination: If a simple agent can answer, don't invoke expensive agents".

### 2.3 Write gating [MEM]

> "Write-gating in code: the orchestrator scores salience before allowing a write. Routine file edits never reach save_memory."

The doc frames this as converting a prompt rule into enforcement: "You already tried to fix episodic over-use with a prompt rule ("only save genuine lessons"). Cline correctly warned that no test can prove the model obeys it. Orchestration converts that suggestion into enforcement". **No salience formula, threshold or review step is specified.** The only review-like idea is the audit sentence quoted in 2.6.

### 2.4 Consolidation and decay [MEM]

> "Consolidation: 200 raw episodes about ammonia become one distilled rule — "Pond 3: ammonia spikes follow evening feeds; aeration fix resolved it twice." This is a scheduled orchestration job, not something an agent does mid-conversation."

- "Decay: old, unrecalled episodes get archived rather than competing for retrieval slots forever."
- "Episodic memory without consolidation grows linearly forever and gets worse with scale."
- Caveat: "Consolidation loses detail. Summarising 200 episodes into one rule discards specifics. Keep the raw episodes archived, not deleted."

[SAAS] adds for episodic recall: "Time-decayed (recent events weighted more heavily)". **No decay half-life, archive age or recall-count threshold is given.**

### 2.5 Calibration, epistemic and predictive [MEM], [SAAS]

[MEM] on why it needs a controller: "An individual agent cannot calibrate its own confidence — it has no visibility into whether its past claims held up." Also: "A recommendation was made at "High confidence" six months ago. Did it work? Who checks? Only a layer that tracks outcomes." And: "Source reliability weights (peer-reviewed > industry report > blog) should shift as evidence accumulates."

[MEM] on predictions:

- "Every prediction is stored with a resolution date and a measurable outcome"
- "A scheduled job resolves it against incoming farm data"
- "The error feeds back into calibration (were 70%-confidence predictions right 70% of the time?)"
- "Systematically wrong prediction patterns get demoted or retired"

[MEM] caveat: "Calibration needs outcome data. Epistemic and predictive memory can't self-improve until you're actually ingesting real farm results."

[SAAS] on epistemic memory, "Technical Implementation":

- "Each piece of knowledge tagged with metadata: source type, citation count, date, reliability score"
- "Confidence scoring algorithm weighs multiple factors"
- "Conflict detection identifies contradictory information"
- "Uncertainty quantification uses statistical methods"

[SAAS] confidence vocabulary: "Confidence levels (High/Medium/Low)". [SAAS] predictive: "Time-series forecasting models (ARIMA, LSTM networks)" and "Monte Carlo simulation for scenario modeling". **The docs never define how High/Medium/Low maps to a number, nor how a source's reliability score is set.**

### 2.6 Audit [MEM]

> "That last line matters for you specifically: memory writes become auditable events, which is exactly what your COO's generate_audit_report needs to detect unapproved or anomalous activity."

### 2.7 Tier rules [SAAS], [ORCH]

[SAAS] tier capabilities (verbatim lines):

- Tier 1: "No personalization or memory"; "No cross-session continuity"
- Tier 2: "Episodic Memory: remembers user's specific farm, past conversations, historical decisions"; "Cross-chat Memory: maintains context across multiple conversation sessions"
- Tier 3: "All Pro features, PLUS:"; "Epistemic Memory: confidence scoring, source reliability weighting, citation of scientific literature"; "Predictive Memory: trend forecasting, scenario modeling, risk probability assessment"

[SAAS] "The Memory Stack":

- `Tier 1 (Free):       Semantic Memory only`
- `Tier 2 (Pro):        Semantic + Episodic + Cross-chat`
- `Tier 3 (Enterprise): Semantic + Episodic + Epistemic + Predictive`
- `Tier 4 (Consultation): All memories + Multi-agent synthesis`

[SAAS] episodic implementation: "Stored in vector database with user-specific metadata", "Retrieved based on semantic similarity to current query", "Filtered by user ID to ensure privacy". [MEM] on sharing: "Cross-agent sharing with boundaries: the CAO can read a CTO episode about a schema change, but tenant A's farm episodes never leak to tenant B."

[ORCH] ties tier to routing: "Pro → Dr. Aqua + Episodic Memory", and gives a registry sketch with a `max_tier` per agent (for example CAO `"max_tier": "enterprise"`, Dr. Aqua `"max_tier": "pro"`).

### 2.8 Build order and scope [MEM]

> "Building epistemic and predictive memory before the controller means building two memory systems that cannot learn."

The order given: "Prompt caching + Graphify", "Orchestrator + memory controller — routing, read/write gating, budget", "CTO format enforcement", "Human-touch tone layer", "Epistemic memory — now has a calibration loop to live in", "Predictive memory — now has a resolution scheduler to learn from", "Gaussian RAG sweep — now has an applier". Caveats the doc itself lists: "Orchestration doesn't fix bad content", "It adds a hop. A Haiku classification call costs ~200 tokens and ~1 second.", "Consolidation loses detail."

### 2.9 What the docs do NOT specify (needed before building)

No salience scoring formula or threshold; no relevance score floor or top-k per tier; no decay function or archive rule; no conflict-resolution policy ("arbitrate" is named, never defined); no reliability scale for sources; no mapping from High/Medium/Low to a probability; no definition of "tenant" (no table I read has a tenant column); no scheduler technology; no statement of who reviews a memory write.

## 3. Gap analysis

Legend: **MISSING** = the docs assume it and it does not exist. **PARTIAL** = something exists but short of the doc. **CONTRADICTS** = built and validated, but different from, or opposed to, the doc. **OK** = matches.

### 3.1 Requirement, current state, gap

| # | Requirement (source) | Current state | Gap |
|---|---|---|---|
| 1 | A controller "between agents and storage" (MEM) | Each agent calls `save_memory` and `search_memory` directly, through two separate loops (`exec_tools.py` line 300, `cto_agent.py` line 263). The learning loop is called straight from four agent files and one API route | **MISSING.** No single choke point. There are 7 call sites (2 tool loops, 4 `with_memory` calls, 1 approval route); a gate has to be repeated in each unless a module is put in front |
| 2 | Read-gate: "is retrieval needed? which store? what budget?" (MEM) | Model decides *whether*; code bounds *how much* (3 searches, top 3). No store routing: episodic and strategy memory are separate, and the agent cannot ask for "the right one" | **PARTIAL.** Budget exists. "Needed?" and "which store?" do not |
| 3 | "Query classified first; chitchat skips RAG entirely" (MEM) | `orchestrator_agent.classify_query` is keyword-based and does not feed memory. The agent endpoints do not call it | **MISSING** for memory. The classifier exists but is not connected |
| 4 | "Tier-aware parameters" (MEM); Tier 1 "No personalization or memory" (SAAS) | Memory tools are offered to all four executives regardless of tier. Tier is checked only in orchestrator planning | **MISSING.** No memory path knows the tier |
| 5 | Episodic is per user: "Filtered by user ID to ensure privacy"; "tenant A's farm episodes never leak to tenant B" (SAAS, MEM) | `ExecutiveMemory` has no `userId`, `tenantId` or farm key. All executives share one pool. Vector metadata has none either | **CONTRADICTS.** What was built is a company-wide executive lesson book, not per-user episodic memory. Unless the platform is single-tenant for now, this cannot be retrofitted without a migration and a re-embed of the metadata |
| 6 | Write-gate: "the orchestrator scores salience before allowing a write" (MEM) | No scoring. Model chooses. Code checks only length, secrets, a 3-per-answer cap | **MISSING.** The CEO's directive is pinned word for word by `test_executive_memory.py` ("you MUST use the save_memory tool"): see conflict C1 |
| 7 | Write dedup (implied by consolidation) | Exact-hash dedup only | **PARTIAL.** A reworded duplicate is stored; a contradicting lesson is stored |
| 8 | "Semantic dedup before context assembly" (MEM) | None | **MISSING** |
| 9 | Consolidation: scheduled job, 200 episodes to one rule, raw kept "archived, not deleted" (MEM) | None. No scheduler anywhere. No archive state. The docstring says memories are never edited or deleted | **MISSING.** Also needs a place to run: `render.yaml` has one web service only |
| 10 | Decay: "old, unrecalled episodes get archived" (MEM); "Time-decayed" (SAAS) | Strategy recall has a hard 365-day cutoff. Episodic: none. Nothing records whether a memory was ever recalled | **PARTIAL.** "Unrecalled" cannot be computed: there is no recall counter or last-recalled field |
| 11 | Arbitrate: "resolve conflicting writes between agents" (MEM); "Conflict detection" (SAAS) | None. Contradicting lessons coexist. A separate NovaCode scope doc exists (`NovaCode_CrossExecutiveMemory_ConflictDetection_2026-09-13_v1.docx`) that I found by file search but **did not read**; it may already specify this | **MISSING** here. Worth reading before designing arbitration (question 9) |
| 12 | Calibrate: "resolve predictions, update source weights" (MEM) | No prediction store, no resolver, no source-weight store | **MISSING.** Also blocked by the docs' own caveat: calibration "needs outcome data", and `FarmRecord` is empty until imported |
| 13 | "Every prediction is stored with a resolution date and a measurable outcome" (MEM) | Predictions exist only as free text inside answers and as `scenarios.confidence_percentage` in `AgentAuditLog` | **MISSING.** No structured prediction anywhere |
| 14 | Confidence recorded: "Confidence levels (High/Medium/Low)", "reliability score" (SAAS) | Agents state "Confidence: NN%" (0-100) in text; `CouncilTurnLog.confidence` is 0-100. `ApprovedStrategies` and `ExecutiveMemory` hold none | **CONTRADICTS (scale).** The system uses a percentage; the docs use High/Medium/Low. Neither is attached to a memory |
| 15 | Source reliability weights that "shift as evidence accumulates" (MEM) | `document_type` on library chunks; no weight | **MISSING** |
| 16 | Audit: "every read/write logged (your COO audit trail)" (MEM) | Writes and reads are logged best-effort to `AdminAuditLog` (`executive_memory`). Reads do not record which memories came back. A dropped log row is lost. The learning loop logs nowhere in `AdminAuditLog` | **PARTIAL.** Not every read/write: breaker drops, search logs no hit ids, strategy recall is unlogged |
| 17 | Memory events visible to `generate_audit_report` (MEM) | The report filters `task_event` rows; memory uses `executive_memory` | **MISSING.** The doc's stated payoff does not work yet |
| 18 | Shared context store all agents "can read/write" (ORCH, `shared_context.py`) | No such module. `AgentState.conversationHistory` is a private rolling buffer, "Never fed back to the model" | **MISSING.** Out of scope for the controller unless you want it (question 10) |
| 19 | Kill switch, cost tracking (existing, validated) | Kill switch is enforced in `llm_executor` only; memory tools ignore it. Memory embedding spend is not in any cost record | **GAP in existing controls**, not a doc requirement. See conflicts C4 and C5 |

### 3.2 Things the docs assume that do not exist

| Doc assumption | Reality (code) |
|---|---|
| "Pro → Dr. Aqua + Episodic Memory ... This is what you already have." (ORCH, Pattern 1) | **Not true for memory.** Tier routing exists, but Dr. Aqua has no memory and no history store; the Pro-tier episodic memory does not exist |
| Per-user episodic memory "Filtered by user ID" (SAAS) | No user or tenant key on any memory table or vector |
| A tenant model ("tenant A's farm episodes never leak to tenant B") (MEM) | No table I read has a tenant column. The platform may be single-tenant today, which is a decision, not a fact I can confirm (question 3) |
| `shared_context.py`, `agent_registry.py`, `task_queue.py` (ORCH, the Cline prompt) | None exist. The registry exists as `app/agents/registry.py` with `min_tier`, `cost_per_query_usd`, `max_output_tokens`, `model_tier` |
| A scheduler for consolidation and prediction resolution (MEM) | None: one web service on Render, no scheduler library, one CI workflow (`pr-check.yml`) |
| Outcome data to calibrate against: "incoming farm data" (MEM) | `FarmRecord` exists but "An EMPTY table is normal until records are imported" (schema comment). Calibration has nothing to compare to yet |
| Knowledge "tagged with metadata: source type, citation count, date, reliability score" (SAAS) | The web-ingest chunk fields I read carry a document type, source API, title, URL and ingest date. No citation count and no reliability score |
| Memory is auditable by `generate_audit_report` (MEM) | The report reads `task_event` rows only (as far as I found); memory events are a different action |

### 3.3 Where the docs conflict with something already built and validated

These are stated rather than silently resolved. Each needs a decision (section 6).

**C1. The CEO's directive versus write-gating.** `test_executive_memory.py` pins the sentence "CONTINUOUS LEARNING: When a new operational rule ... you MUST use the save_memory tool" word for word, exactly once, in each executive prompt. The docs want salience-gated writes ("Routine file edits never reach save_memory"). If the controller refuses a save the prompt told the model it MUST make, the model gets a refusal and may retry or argue, and each extra round re-sends the whole system prompt (the cost the CTO incident showed). The CTO already has a narrowed version of the directive; the other three do not. **I have not touched the directive.** Options are in section 6.

**C2. "Episodic" means two different things.** The docs mean a customer's own farm history, per user, privacy-filtered. The built `ExecutiveMemory` is a shared pool of executive lessons with no user key. Building the controller over it as-is gives a controller for the executive pool only. Adding per-user scope later is a schema and metadata change, not a flag.

**C3. Consolidation versus the append-only rules.** The code states that memories are never edited or deleted (`memory_tools` docstring: "Nothing here edits or deletes a memory once saved"; `ApprovedStrategies` schema comment: rows are only ever added, never edited; audit rows are never deleted). The docs want merge, supersede and archive, though also "Keep the raw episodes archived, not deleted". The two can be reconciled (add a status and a `supersededBy` pointer, never delete), but that **is** a change to a validated invariant and needs a migration.

**C4. Kill switch.** *Update: resolved as option (a) in the build, see Implementation status, section C.* The `memory_tools` docstring said "the kill switch (Clause 15) does not clear them", `kill_switch.py` never mentions memory, and `memory_tools` never checks `killedAt`. The docs do not mention the kill switch at all. A controller is the natural place to make a killed agent unable to write memory. That would be a behaviour change to a validated control, so I am raising it rather than assuming it.

**C5. Cost tracking and the extra hop.** The docs price an LLM classification at "~200 tokens and ~1 second" and admit "It adds a hop". The validated cost model (`CostTracker`, `executionMeta.cost_usd`) counts model calls only; memory embeddings are uncounted. A controller that adds an LLM call per read or write adds spend that nothing records. My proposal below uses deterministic gates first for that reason.

**C6. Confidence scale.** The docs use High/Medium/Low. The validated system uses percentages (Constitution Clause 3 "state your confidence level (0-100%)", and Clause 11 escalates "when confidence <60%"). A calibration loop needs numbers, and Clause 11 already depends on 60. The docs' words would have to be a display layer over a stored number.

## 4. Proposed design

Guiding rules, taken from what is already validated: **Postgres is the record, Pinecone is a derived index**; every gate is **code, not prompt**; **nothing is deleted** (state changes instead); the controller **never raises and never blocks an answer** (same failure policy as `strategy_store` and `memory_tools`); no new dependency (pg8000 helpers in `app/governance/db.py`, Prisma for schema and migrations, the existing `vector_db` and `embeddings` modules).

### 4.1 Where the controller sits

**Recommended: one module, `app/memory/controller.py`, with a small policy table, and the existing entry points become thin callers.** Per-agent adapters are the alternative.

| | Option A: single module + policy table (recommended) | Option B: per-agent adapters |
|---|---|---|
| Shape | `controller.read(ctx, query, ...)`, `controller.write(ctx, memory, ...)`, `controller.audit(...)`. `ctx` carries role, tier, request id, per-answer counters, and the kill-switch state | One adapter per executive wrapping the same stores |
| Fit with today | The 7 call sites already funnel through 3 functions (`memory_tools.handle`, `strategy_store.with_memory`, `save_approved_strategy`) | Four adapters would copy the same rules four times and drift |
| Per-role differences (CTO narrowed prompt, COO review rights) | Rows in the policy table, tested once | Code in each adapter |
| Risk | A bug in one module affects every agent (mitigated: it is the only place to test) | Inconsistent gates between roles |

**How existing callers route through it, without changing what the model sees:**
- `memory_tools.handle(role, name, args, outcome)` keeps its signature and the tool names and specs (`save_memory`, `search_memory`). Tests pin those lists (`test_executive_memory.py`, `test_cto_plan_tool.py`), so they must not move. `handle` becomes: build `ctx`, call `controller.write` or `controller.read`, render the same text.
- `strategy_store.with_memory(system, role, query)` keeps its signature; its read goes through `controller.read(store="strategy")`.
- `save_approved_strategy(audit_id, actor)` goes through `controller.write(store="strategy", provenance="human_approved")`. It keeps its never-block behaviour.
- `memory_tools.save()` and `search()` stay as the store-level functions the controller calls, so their direct tests keep working.
- `exec_tools.ExecOutcome` already carries the per-answer counters (`memory_saves`, `memory_searches`); the controller reads and increments them (the CTO uses a `SimpleNamespace` with the same two fields).

### 4.2 Read gating

Gates run in this order and each outcome is audited (4.7). A refused read returns a short plain result to the model, never an exception.

1. **Kill switch.** If the caller's agent is killed, refuse. This reuses `kill_switch.killed_agents([role])`. It is a **behaviour change to a validated control** (conflict C4), so it is off until you decide (question 8).
2. **Tier.** `ctx.tier` selects the stores the caller may read, following the doc's Memory Stack (`free`: semantic only; `pro`: plus episodic; `enterprise`: plus epistemic and predictive). **Today every executive call is internal**, so the table resolves to "all stores" and nothing changes. The check exists so that when Dr. Aqua or a customer-facing path gets memory, the rule is already enforced in one place. Unknown tiers fail closed to `free`, as `normalize_tier` already does.
3. **Agent scope.** A policy table says which roles' episodic memories each role may read. The default keeps today's behaviour (all roles readable, optional `role_filter`). Strategy memory stays own-role-only, by SQL, as now.
4. **Need.** Deterministic first. If the Orchestrator's `ClassifiedQuery` is available and says `query_type` is `chitchat`, or `code_edit` with `risk_level` low, skip the read. **Direct executive endpoints do not call the classifier today**, so there this gate has no input and passes. I do not propose an LLM classifier: the docs themselves price it at about 200 tokens and one second per call, and nothing records that spend (conflict C5).
5. **Budget.** Keep the existing caps (3 searches per answer, top 3) and add a cap on total characters injected per answer, as `strategy_store` already does with `MAX_BLOCK_CHARS`.
6. **Relevance and recency, applied after retrieval.** Rank by `cosine x recency_weight x status_weight` and drop below a floor. **The floor and the decay half-life are deliberately not chosen here**: the docs give no numbers, and I have no real score distribution (the live index cannot be queried from this machine). Proposal: run the controller in **shadow mode** first, logging scores and what the floor would have dropped, then set the numbers from that (question 13).
7. **Hydrate from Postgres** (4.6): drop any hit with no active row, and serve the text from the row.
8. **Record the recall** (best-effort `recallCount`, `lastRecalledAt`), so "old, unrecalled" decay becomes computable.

### 4.3 Write gating

**What qualifies as a durable memory (proposed, all checked in code):**

| Test | Rule | Why |
|---|---|---|
| Provenance | The write must carry a provenance: `human_stated` (the CEO said it in this chat), `tool_observed` (a tool result in this answer showed it), `human_approved` (a CEO approval), or `model_inferred` | The tool description already limits saves to the first two, but nothing enforces it. Provenance becomes a stored field |
| Not routine | Refuse when the answer's own tool activity shows only routine work (file reads, a comment-only edit), using facts code already has (`ExecOutcome.reads`, the plan's `risk_level`) | This is the doc's "Routine file edits never reach save_memory", without a model call |
| Salience score | A deterministic score from: provenance weight, the novelty against existing memories (nearest-neighbour similarity, below), whether it states a measurable rule (a number with a unit), and whether it concerns a decision or an incident. Below the threshold: refuse and say why | The docs name "salience score" and give no formula, so this is mine and **is a proposal, not a requirement** (question 5) |
| Novelty | Embed once (already paid for on a save), query the role's nearest memories. Above a high similarity: treat as a duplicate and bump the existing row's evidence count instead of storing. In a middle band: store as a **candidate** for consolidation | Replaces exact-hash dedup with semantic dedup, at no extra embedding cost |
| Bounds | Keep today's length limits, secret masking and 3 saves per answer | Validated, keep |
| Kill switch | A killed agent cannot write | Behaviour change (C4), off until decided |

**Who may write.** Role is code's, never the model's (unchanged). Per policy row: the four executives may write `episodic` (as now); only a CEO approval writes `strategy` (as now); the CEO role has no write path today and I would not add one in this build. The Orchestrator and Dr. Aqua do not write.

**Review, in three levels, for you to choose between (question 4):**

| Level | Behaviour | Cost |
|---|---|---|
| **R0: none (today)** | Active immediately, audited | No new load. Garbage in stays in |
| **R1: probation (recommended)** | A new memory is written as `status = candidate` and is **returned to readers only when it carries a stronger signal**: it came from `human_stated` or `tool_observed`, or it was confirmed by a second, independent save, or the COO promoted it. A pure `model_inferred` memory stays invisible until reviewed | One column plus a COO review path that reuses the existing `review_executive_task` pattern and the same `COO_AUTO_APPROVAL` off switch |
| **R2: COO reviews every write** | Nothing is readable until the COO approves | Highest assurance, and an LLM or human review per memory. The CTO incident (6 rounds, 90 s) shows the cost of an extra hop. Not recommended before outcome data exists |

Whichever level is chosen, the doc's "Garbage in, garbage out" caveat stands: the controller cannot tell whether a lesson is true. R1 only keeps unconfirmed, model-only claims out of other agents' prompts.

### 4.4 Consolidation: dedup, merge, supersede, decay

**Inline versus scheduled.** The doc is explicit that merging is "a scheduled orchestration job, not something an agent does mid-conversation". My recommendation splits the work:

| Step | Where | Why |
|---|---|---|
| Exact and near-duplicate detection on write | **Inline**, in `controller.write`, using the one embedding already being made | It is cheap and prevents the pile-up in the first place |
| Merge ("200 episodes become one rule") | **Scheduled / on demand**, never inline | It needs an LLM summary (a cost) and discards detail |
| Supersede (a newer lesson replaces an older one) | Scheduled or by explicit COO action, never by an agent mid-answer | A wrong supersede silently hides a correct memory |
| Decay (archive old, unrecalled) | Scheduled, a pure SQL update, no LLM | Needs `lastRecalledAt` and `recallCount` (4.2 step 8) |

**There is no scheduler in the stack** (section 3.2). Three ways to run the scheduled part, all inside the "no new dependencies" rule (question 6):
- **S1: an admin-triggered endpoint** (`POST /api/admin/memory/consolidate`, same key and `X-Admin-Id` pattern as the kill endpoint), called by hand or by an external cron. No new infrastructure, and every run is attributable. **Recommended to start.**
- **S2: a GitHub Actions cron** that calls S1. `.github/workflows/` already exists. Needs a secret and a reachable backend URL.
- **S3: an in-process loop** started from the app. Rejected: a single small Render instance restarts, and a failed job would then be silent.

**Rules for any consolidation run:**
- **Never delete.** A merged or superseded memory gets `status = archived` and a `supersededBy` pointer. The raw rows stay, as the doc says: "Keep the raw episodes archived, not deleted."
- **The merged rule is itself a candidate** (4.3, R1) with provenance `consolidated`, and it lists the ids it came from. It is reviewed like any other write.
- **Dry-run first.** The job reports what it would merge and archive. Applying needs an explicit flag and is audited as one `AdminAuditLog` row with counts and ids.
- **Cost is bounded and recorded:** a cap on rows per run and on tokens per merge, and the spend is written to the audit row (closing the gap in 1.7).
- **Decay** archives rows older than N days with `recallCount = 0`, N to be set from data (question 13). An archived memory is not served but is kept and can be restored.
- **Pinecone follows Postgres** (4.6): archiving marks the vector's metadata inactive (an upsert of the same id), it does not delete.

### 4.5 Calibration: recording confidence and correcting it against outcomes

**Record at write time, correct at resolve time.** Both need new storage; nothing existing is altered.

**Recording.** Every memory and every prediction gets a stored `confidence` (a number from 0 to 1) and a `confidenceBasis` (`stated_by_agent`, `derived`, `human_set`). The agents already state confidence as a percentage (Constitution Clause 3), so the stored value is that number divided by 100, and **High/Medium/Low is a display label over the number** (conflict C6). The cut points for the labels are yours to set (question 12). I would not invent them here.

**Correcting.** This needs a table of claims that can be resolved. Proposed shape (names are placeholders):

| Table | Purpose | Key fields |
|---|---|---|
| `MemoryClaim` (or extend `ExecutiveMemory`) | A claim that can later be true or false | `memoryId`, `statedConfidence`, `claimType` (`rule`, `prediction`, `strategy`), `resolveBy` (date, required for a prediction), `measure` (what to read from `FarmRecord`: kind, parameter, comparison, threshold), `outcome` (`pending`, `held`, `failed`, `inconclusive`), `resolvedAt`, `resolvedBy` (`auto` or a person), `evidence` (record ids) |
| `CalibrationBucket` (or a view) | The scoreboard: of claims stated at about 70%, how many held | role, claim type, confidence band, count held, count failed |

**How a claim is resolved, and the honest limit.**
- A prediction with a machine-readable `measure` is resolved by the scheduled job (S1) against `FarmRecord`. **`FarmRecord` is empty until records are imported**, so today nothing can be auto-resolved. Until data exists the claims stay `pending`, which is the doc's own caveat ("Calibration needs outcome data").
- A `strategy` (an approved CEO decision) can be resolved by the CEO with one click ("worked / did not / unknown"). This is the cheapest real signal available now, and it fixes what `strategy_store.memory_instructions()` has to admit: "You do NOT know that a strategy worked."
- An `inconclusive` outcome is never counted as held or failed.

**How the correction is used (staged, so nothing silently changes behaviour):**
1. **Report only:** show the calibration table to the CEO and the COO. No effect on reads.
2. **Weight reads:** multiply a memory's rank by a reliability weight from its role's and type's track record, only once a bucket has a minimum sample size (a number to choose from data; with 5 results the weight must stay 1.0).
3. **Demote or retire:** a pattern that is systematically wrong is archived (never deleted), with an audit row. This is the doc's "Systematically wrong prediction patterns get demoted or retired".

**Out of scope for this build, and why:** forecasting models (the docs mention ARIMA, LSTM and Monte Carlo) and source-reliability weighting for the library. Both need a calibration loop to exist first, which is the point of the controller. This design builds the loop's storage and resolver, not the models.

### 4.6 Postgres and the vector store: staying consistent

**Principle: Postgres is the single source of truth; Pinecone holds only an index, and every hit is checked against Postgres before it is served.** This closes the orphan problem at read time, which is the only place it can be closed with the current `vector_db` (it has no delete or list).

**Read path (closes the orphan hole).** After Pinecone returns ids, the controller runs one query: `SELECT ... FROM "ExecutiveMemory" WHERE "vectorId" = ANY(...) AND status = 'active'`. Hits with no active row are **dropped** and counted in the audit row (`orphans_dropped`). The text served comes from Postgres, not from vector metadata, so an edit or archive in Postgres takes effect at once. Cost: one indexed lookup (the unique `vectorId` index already exists).

**Write path: make the order recoverable instead of hoping.** Today the order is claim row, embed, upsert, release on failure. Proposed: add `syncStatus` (`pending`, `synced`, `failed`) and `syncedAt` to the row.
1. Claim the row with `syncStatus = pending` (as now).
2. Embed and upsert. On success, set `synced`.
3. On failure, set `failed` **instead of trying to delete the row** (the delete that can itself fail). A retry of the same lesson then finds a `failed` or `pending` row and **re-runs the upsert** rather than reporting `duplicate`. This fixes the "permanently unfindable" window in 1.3, including the process-killed case.
4. A row stuck in `pending` longer than a few minutes is treated as `failed` by the reconciler.

**Reconciler (scheduled or admin-triggered, S1).** Reports, and with an explicit flag repairs:

| Finding | Detection | Repair |
|---|---|---|
| Row `pending` or `failed` | `syncStatus` | Re-embed and upsert, then mark `synced` |
| Active row, vector missing | Needs a Pinecone `fetch` by id | Re-upsert from the row |
| Vector with no row (the orphan) | Needs Pinecone `list` for the namespace | Mark inactive by upserting the same id with `active = false` metadata (the read path already ignores it), and report it for a human to delete |
| Row and vector disagree on content | Compare a content hash stored in both | Re-upsert from the row |

**Honest limit:** the last three need `fetch` and `list` calls that `vector_db.py` does not have. Adding them means extending `vector_db.py` (two small read-only functions on the `pinecone` package already in `requirements.txt`; no new dependency), and they cannot be tested here without a live index. Until they exist, the read-path check is the only protection, and it is enough to stop an orphan being served. Deleting a vector is not proposed at all in this build.

**Strategy memory** has no vector, so none of this applies; its consistency is already one transaction (`ON CONFLICT DO NOTHING`).

**Tests today use a fake index** (`FakeIndex` in `test_executive_memory.py`), which has no fetch or list either, so the fake would need the same two methods.

### 4.7 Audit

Reuse the existing pattern exactly: `AdminAuditLog`, `actorId = "ai_<role>"`, JSON `details`, the same best-effort timeout and circuit breaker, the same rule that **memory text is never logged**. Changes:

| Gap today (1.6) | Proposed |
|---|---|
| One action name for everything | Distinct actions: `memory_read`, `memory_write`, `memory_refused`, `memory_review`, `memory_consolidate`, `memory_reconcile`. Existing `executive_memory` rows stay valid and readable |
| A search logs no ids | `details` carries `returned_ids` (max 3), `scores`, `orphans_dropped`, `gates_applied` and which gate refused, never text |
| Refusals are invisible | A refused read or write is logged with its gate and reason. This is the "anomalous activity" signal the doc wants |
| Dropped rows are lost when the breaker is open | Keep the breaker (it protects latency), but add a **counter of dropped audit rows** per process and log it, so a loss is visible. A durable outbox is a bigger change and is not proposed here |
| Memory and its audit row are not atomic | For writes that matter (a review decision, a consolidation apply), write the audit row **in the same transaction** as the change. Reads and ordinary saves stay best-effort |
| COO report cannot see memory | Add the new actions to what `audit_report.py` reads, as a **separate, counted section** ("memory writes, refusals, reviews"). This touches a validated module, so it is its own small, tested change |
| Cost of memory embeddings is unrecorded | Put an embedding call count (or tokens) in `details`, so spend is at least countable |

## 5. What would change, and what would not

### 5.1 Schema (additive only, one Prisma migration per phase)

Nothing is dropped or renamed. Every new column is nullable or has a default, so the backend stays compatible if it is deployed before the migration, the same approach `audit.py` already takes for `authorizationRequest`. Names are placeholders.

| Table | Change | Used by |
|---|---|---|
| `ExecutiveMemory` | add `status` (`active` default, `candidate`, `archived`), `supersededBy`, `provenance`, `confidence`, `confidenceBasis`, `syncStatus` (`synced` default for existing rows), `syncedAt`, `recallCount` (0), `lastRecalledAt`, `evidenceCount` (1), `contentHash`; index `(role, status, createdAt)` | 4.2, 4.3, 4.4, 4.5, 4.6 |
| `ExecutiveMemory` (decision) | `tenantId` / `userId`, only if question 3 says the platform is multi-tenant | 3.1 row 5 |
| `MemoryClaim`, `CalibrationBucket` | new tables | 4.5 |
| `ApprovedStrategies` | add nullable `outcome`, `outcomeAt`, `outcomeBy` (the CEO's "worked / did not / unknown"). **This edits a table whose schema comment says rows are only ever added**, so it needs your sign-off (question 11) | 4.5 |
| `AdminAuditLog` | no change (new action names only) | 4.7 |

Existing rows in `ExecutiveMemory` (zero right now on the local database) would take the defaults: `active`, `synced`, `provenance` null. **The production Neon database was not inspected**; its row count is unknown to me.

### 5.2 Code (new module, thin edits to callers)

| File | Change |
|---|---|
| `app/memory/controller.py` (new) | read and write pipelines, policy table, `MemoryContext`, audit builder |
| `app/agents/memory_tools.py` | `handle()` delegates to the controller; `save()`/`search()` stay as store-level functions; `_claim_sync` gains the pending/failed retry logic |
| `app/governance/strategy_store.py` | `with_memory`, `save_approved_strategy` route through the controller; behaviour and signatures unchanged |
| `app/rag/vector_db.py` | add `fetch_vectors` and `list_ids` (read-only) in the reconciler phase |
| `app/governance/audit_report.py` | a separate memory section (its own change) |
| `app/api/admin/memory/*` (new) | consolidate, reconcile and review endpoints, same key + `X-Admin-Id` pattern as the kill endpoint |
| `app/prompts/exec_tools_prompt.py` | **no change** unless you decide C1 |

### 5.3 Validated behaviour that must not change (each is pinned by tests)

- The tool names and order: `save_memory`, `search_memory`; the per-role tool lists (`test_executive_memory.py`, `test_cto_plan_tool.py`).
- The CEO directive, word for word, once per executive prompt (conflict C1).
- The never-raise and never-block rules, and the secret scrubbing in failure messages.
- Role is code's, never the model's.
- Memories live in their own namespace and never appear in library searches.
- The learning loop never blocks an approval, saves only an `Approved` entry, and a role recalls only its own past.
- The audit log never contains memory text.
- Tool-round, save and search caps per answer.

### 5.4 Proposed phasing (each phase shippable on its own)

*Update: **P1 is built** (shadow mode), with the kill switch from P2 and the `status` column added early, and with decision 5a's salience heuristic. P0 (verify the live Pinecone namespace) is **not done**. P2 onward is not built.*

| Phase | Content | Needs the live index? | Behaviour change for users |
|---|---|---|---|
| **P0** | Verify the live Pinecone namespace against Postgres (read only) | Yes | none |
| **P1** | Controller module in **shadow mode**: routes calls, computes gates, logs what it would have refused, changes nothing. Distinct audit actions. Read-path Postgres check logs orphans but still serves them | No | none |
| **P2** | Enforce: orphan drop, kill switch (if approved), recoverable write path (`syncStatus`), read caps by characters | Fake index in tests | orphans stop being served |
| **P3** | Write gating and probation (R1), semantic dedup | No | some saves are refused or held as candidates |
| **P4** | Admin endpoints: consolidate (dry-run), reconcile, review; COO report section | Reconcile: yes | none until run |
| **P5** | Calibration storage, CEO outcome click, report-only scoreboard | No | a new CEO action |
| **Later** | Weighting by track record, epistemic and predictive memory, per-user scope | Needs outcome data | |

I am not proposing to build P1 to P5 in one change. The first two are low risk and give the numbers that the thresholds in P3 depend on.

## 6. Decisions I need from you

Ordered by how much they block. Each has my recommendation; none is assumed in the design above.

| # | Decision | Options | My recommendation |
|---|---|---|---|
| 1 | **Are orphaned vectors being served now?** The `ExecutiveMemory` table is empty (baseline was 6). The live index cannot be reached from this machine (`backend/.env` has no Pinecone key) | (a) you run a one-off read-only check of the `executive_memory` namespace, or give me a way to; (b) skip and rely on the P2 read-path check | (a), before P2. It tells us whether the incident left visible damage |
| 2 | **The CEO directive vs write-gating (C1).** "you MUST use the save_memory tool" is pinned word for word by a test | (a) keep it and let code refuse saves quietly with a short reason; (b) narrow it for all four roles the way the CTO's already is, and update the test; (c) remove it | (a) now. If the model argues with refusals in logs, move to (b). The directive is your wording, so I will not change it without your say-so |
| 3 | **Single-tenant or multi-tenant?** The docs require per-user and per-tenant isolation; no table has a user or tenant key | (a) single-tenant for now, executive pool only, add scope later; (b) add `tenantId` now to `ExecutiveMemory` and vector metadata | (a), and say so explicitly in the code. Adding it later costs a migration and a re-upsert of metadata |
| 4 | **Review level for writes (4.3).** | R0 none; R1 probation; R2 COO reviews every write | R1 |
| 5 | **Salience scoring.** The docs name it and give no formula | (a) my deterministic proposal in 4.3; (b) you supply the rules; (c) skip scoring, keep only provenance and novelty | (c) for P3, then (a) once shadow data exists |
| 6 | **Where scheduled jobs run (4.4).** | S1 admin endpoint by hand; S2 GitHub Actions cron calling S1; S3 in-process (rejected) | S1 now, S2 later |
| 7 | **First build scope.** | P0 and P1 only; through P2; through P3 | P0 and P1, then re-decide with real numbers |
| 8 | **Kill switch on memory (C4).** *Built as (a) and not yet confirmed by you: see Implementation status, sections C and D.* A killed agent could, at discovery, still read and write memory | (a) enforce (refuse read and write for a killed agent); (b) leave as is | (a). It is a new behaviour on a validated control, so I want your approval |
| 9 | **Read `NovaCode_CrossExecutiveMemory_ConflictDetection_2026-09-13_v1.docx`?** Found by file search in `Desktop\Novacode Analytic\Scopes`, not read, not one of the three you named | yes / no | Yes before designing arbitration. It may already contain the answer |
| 10 | **Shared context store** (`shared_context.py` in the orchestration doc): in scope? | in; out (a separate orchestration task) | Out |
| 11 | **Record outcomes on `ApprovedStrategies`** (a CEO "worked / did not / unknown" click)? It edits a table documented as add-only | yes; no (use the separate claim table only) | Yes, but via the claim table row for the strategy, so `ApprovedStrategies` itself stays add-only |
| 12 | **High/Medium/Low cut points** over the stored 0-1 confidence | your numbers; or I propose them | You choose. They also interact with Clause 11's 60% |
| 13 | **Thresholds** (relevance floor, decay age, recall minimum, sample size) | set now; set from shadow-mode data | From shadow-mode data. I have no score distribution |

## Appendix A. Verification notes

- **Quotes in section 2** were checked by script against the three extracted reference texts: 79 candidate quotes, 77 matched verbatim after whitespace and typographic-quote normalisation. The 2 flagged were artefacts of my own checking pattern pairing quote marks across ordinary sentences, not quotes from a document. The script and the extracted text are in `%TEMP%` (`check_quotes.py`, `memdocs\`).
- **Code claims** were read directly from: `memory_tools.py`, `strategy_store.py`, `vector_db.py`, `knowledge_queue.py`, `web_ingest.py`, `db.py`, `audit.py` (lines 1-330), `kill_switch.py`, `model_tiers.py`, `registry.py`, `orchestrator_agent.py`, `exec_tools_prompt.py`, `schema.prisma` (the models listed in 1.2) and the two migrations. Other files were checked by targeted search only (`exec_tools.py`, `cto_agent.py`, the three other agent files, `authorization.py`, `llm_executor.py`, `audit_report.py`, `task_events.py`, `retrieval.py`): I report only what the matching lines showed.
- **Not verified, stated where it matters:** the live Pinecone index and production database; whether the direct agent endpoints check `killedAt`; what the approval endpoint writes to `AdminAuditLog`; the full contents of `audit_report.py` beyond its `task_event` filter; the uncommitted diff in `schema.prisma`; the NovaCode scope document.
- **What I did not do:** no code, schema, test or database change; no test run; no network call. The only repository changes are this file and the empty `backend/docs/` folder that holds it.
