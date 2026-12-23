# Capability audit: orchestration, optimizer, risk boundaries, fetcher and RAG

Read-only audit of the repository at commit `e529702` (branch `feat/task-decomposition`). Method: file reads and text searches only. **No test was run, no model was called, no database was touched, no source file was changed.** The only file written is this one.

How to read it. Every claim names a file and a function or constant. Where I could not verify something it says **UNVERIFIED** and why. "Active" means a route or a caller reaches it in `backend/app`; "shadow" means it judges and logs but does not act; "dormant" means built but nothing in `backend/app` calls it.

Evidence limits that apply throughout: I can see `render.yaml` but not the Render or Vercel dashboards, so a variable that is absent from `render.yaml` may still be set there. I can see code, not production traffic or the production database.

---

## 0. Verdicts

| Area | Verdict | Biggest gap |
|---|---|---|
| 1. Orchestration / Chief-of-Staff + Memory Controller | **Partial.** Routing, tier gating, a Council and a decomposition pipeline are built. There is no model-driven Chief-of-Staff. The memory controller is built but in shadow mode. | The pieces are not connected: `consultation.run_consultation` has no caller, the execute path does no synthesis, and `required_approver` is advisory everywhere except `consultation._plan_problem`. |
| 2. Optimizer Control Plane | **Absent.** Cost is recorded, nothing optimises it. | No cost signal to optimise against (a flat price per call, no token prices, the tracker is in memory) and every tunable is a hard-coded constant with no applier. |
| 3. Risk boundaries | **Partial.** Most boundaries are enforced in code on the paths that were governed. Several are enforced on some paths only. Two are absent. | The kill switch is not checked on the direct executive endpoints (`/api/cao`, `/api/coo`, `/api/cto`, `/api/cmo`) or on `/api/chat`. |
| 4. Fetcher and RAG | **Partial.** A fetcher exists but only on demand (a COO tool that ships off, and a manual CLI). The RAG path works end to end with fixed parameters. No "Discovery Exec" exists. | Nothing runs unattended: no scheduler, no discovery agent. |

Section 6 lists the places where this audit qualifies statements made earlier in this project.

---

## 1. Orchestration / Chief-of-Staff and Memory Controller

### 1.1 File by file

| File | Status | Active or gated | What exists (names) | What does not |
|---|---|---|---|---|
| `backend/app/orchestration/orchestrator_agent.py` | **Built, partial** | **Active.** `OrchestratorV1.plan_orchestration` (line 398) is called by `POST /api/orchestrate/execute` (`backend/app/api/orchestrate.py`, line 51). | Keyword classifier `classify_query` (208) with whole-word regexes (`_keyword_pattern`, 128). Tier gate `enforce_tier_limits` (232) against `TIER_HIERARCHY` (28) and the registry `min_tier`. `APPROVER_BY_RISK` (53). `check_graphify_egress`. In-memory `CostTracker` (308). | Not model-driven: no model call plans anything. No memory read. No shared context store. No critic loop. No plan caching. `required_approver` is returned in the plan but the execute path does not act on it. |
| `backend/app/orchestration/llm_executor.py` | **Built** | **Active** via `execute_plan` (340). | One independent, concurrent call per agent (`asyncio.gather`). Registry output cap per agent (`run_agent`, 194). Retries up to `MAX_RETRIES_CEILING` = 5 with `reduce_tokens` (115). Kill-switch read before any call (`_killed_among`, 278; public name `killed_among`, 292). One `AgentAuditLog` row per agent (`_audit`, 295). Model by query type (`select_model_tier`, 110). | No synthesis (the code comment at line 383 says "labelled, NOT synthesised"). No prompt caching. Flat price per call (line 258). The kill state is read once per plan, not per stage. |
| `backend/app/agents/council.py` | **Built** | **Active** via `POST /api/council` (`backend/app/api/council.py`, line 62; own key `INTERNAL_COUNCIL_KEY`; background task, returns 202). | Rounds: initial positions, cross-response, moderation, revisions, synthesis, red team. `Budget` (148) with `MAX_CALLS` 16 (70), `MAX_INPUT_TOKENS` 80000 (73), `MAX_OUTPUT_TOKENS` 28000 (74), `DEADLINE_SECONDS` 240 (84), `MAX_CONCURRENT_SESSIONS` 3 (85). `call_model` (278) is the one model-call point. | Never touches executive memory (a test pins it, per the `council_governance.py` docstring). No secret masking: a search for `redact`, `secret` and `mask` in `council.py` found nothing. |
| `backend/app/agents/council_governance.py` | **Built** | **Active** (imported by `council.py` and `consultation.py`). The default tier is `internal`, which reaches every seat, so a plain session behaves as before. | `gate_stage` (83): tier gate (`tier_allows`, 59), then a fresh kill-switch read per stage through `executor.killed_among`. `record_session` (109) writes one `AdminAuditLog` row, action `council_governance`. `record_agent_run` (124) writes `AgentAuditLog` rows. `session_details` (141) carries no question or answer text. | No memory access (by design). No dollar budget. |
| `backend/app/agents/decomposer.py` | **Built** | **Dormant.** Only `consultation.py` calls `decompose` (57). | A fixed four-domain template (the docstring's "WHY NOT A MODEL" explains the choice). `MIN_COVERED` = 2 (44). A domain the tier cannot reach becomes a gap. | No model decomposition, no dependencies, no ordering. |
| `backend/app/agents/consultation.py` | **Built, partial** | **Dormant.** A search for `run_consultation(` found its definition (line 156), a docstring example and tests only. No module in `backend/app/api` imports it. | `_plan_problem` (53): strategic only, and a plan whose `required_approver` is `ceo` is declined (line 60). Gate, parallel sub-tasks through `council.call_model`, gaps, `labelled_join` (69), `_record_actual` (142). | No synthesis (its docstring says "NOT yet a synthesis"). No route. |
| `backend/app/memory/controller.py` | **Built** | **Shadow by default.** `MODES` = off / shadow / enforce (docstring, line 13). `render.yaml` sets `MEMORY_CONTROLLER_MODE` to `shadow` for both services (lines 70-71 and 172-173). The kill-switch check applies in every mode. | `with_memory` (398) and `handle` (467) gate the learning-loop read and the executive memory tools. `decide_read` (190), `decide_write` (236), `POLICY` (64), `set_status` (539), `list_held` (588). In enforce mode it refuses, holds on probation and filters. | It routes only episodic memory tools and the learning loop (`approved_strategies`). The document library RAG is not routed through it (section 4). **UNVERIFIED:** whether any shadow-mode data exists in production, and nothing has run in enforce mode. |

### 1.2 Is there a "Chief-of-Staff"?

**No agent by that name exists.** A search for `Chief.of.Staff`, `chief_of_staff` and `Discovery` in the repository finds only the word "discovery" in the titles of two design documents (`backend/docs/memory_controller_design.md`, `backend/docs/task_decomposition_design.md`). The registry (`backend/app/agents/registry.py`, `AGENTS`) holds cao, coo, cto, cmo, plus `dr_aqua` in `PUBLIC_AGENTS`.

What does the Chief-of-Staff job today, in code:

| Job | Where | Model-driven? |
|---|---|---|
| Classify and route a question | `orchestrator_agent.classify_query` | No: keyword regexes. |
| Gate by tier, fail closed | `orchestrator_agent.enforce_tier_limits`; `council_governance.tier_allows` | No. |
| Chair a multi-agent discussion | `council.py`, with the COO as chair and the CAO as synthesizer | Yes (model calls). |
| Decompose a strategic question into domains | `decomposer.decompose` | No: fixed template. |
| Combine the answers | `consultation.labelled_join`, `llm_executor` ("labelled, NOT synthesised") | No synthesis. Only the Council synthesises. |
| Hold shared context for one request | `consult_context.ConsultContext` | In-memory, one request, written by code only. |

### 1.3 Summary

**Exists:** a deterministic planner and tier gate; a concurrent executor with retries, a kill switch and per-agent audit rows; a full Council protocol with call, token and time ceilings; a governed decomposition pipeline; a memory controller with read and write gates, probation and promotion.

**Partial:** `consultation.py` (no synthesis, no route); the memory controller (shadow only, routes two of the three memory stores).

**Absent:** a model-driven Chief-of-Staff or orchestrator; a synthesis step on the execute path; a critic or quality-threshold loop (the task decomposition design notes that "no quality threshold exists to loop against"); a shared context store across requests; any enforcement of `required_approver` by the execute path.

**Single biggest gap: nothing connects the pieces.** The route that clients can reach (`POST /api/orchestrate/execute`) plans with keywords and runs agents in parallel with no synthesis. The pipeline that decomposes and gates (`consultation.run_consultation`) has no caller. The Council needs a separate call and a human to read it. `required_approver` is computed for every plan but only `consultation._plan_problem` reads it, and `consultation` is dormant.

---

## 2. Optimizer Control Plane

### 2.1 What was searched, and what it found

All searches covered the repository (the code under `backend/`, plus `frontend/` and the docs). Hits in `frontend/src/generated/prisma` (generated Prisma client text), `graphify-out/` (a code-graph cache) and `backend/docs` are not code and are excluded from the "found" column.

| Capability | Search terms | Found in code under `backend/app` | Verdict |
|---|---|---|---|
| Prompt caching | `cache_control`, `ephemeral`, `prompt.?cach`, `anthropic-beta`, `prompt_caching`, `lru_cache`, `functools.cache` | **Nothing.** Every `messages.create(` call (list in 2.3) passes no `cache_control`. | **Absent** |
| Orchestration-plan caching | `plan.?cache`, `_cache` | **Nothing.** `plan_orchestration` builds a fresh plan every call; each plan gets a new `orchestration_id` from `sha256(query + datetime.now())` (`orchestrator_agent.py`, `log_orchestration`). | **Absent** |
| Embedding or retrieval cache | `_cache`, `lru_cache` | **Nothing.** `retrieval._search` embeds the query on every call. | **Absent** |
| Early termination on confidence | `early.?stop`, `early.?term`, `converge`, `short.?circuit` | Only a Council *convergence* check on a disagreement (`council.py`, the comment at line 901: the agent "moved" its stance), which ends a conflict, not a cost saving. | **Absent** (as a cost feature) |
| Batching of model calls | `batch`, `message_batches`, `batches.create` | **No use of the Anthropic Batches API** (no match for `message_batches`, `batches.`). Batching exists only for embeddings and upserts: `embeddings.MAX_BATCH_SIZE` = 100 (`embeddings.py`, line 21) and `vector_db.UPSERT_BATCH_SIZE` = 100 (line 27). | **Absent** for LLM calls |
| Model-tier selection by cost | `select_model_tier`, `model_tier`, `resolve_model`, `tier_model` | `llm_executor.select_model_tier` (110) picks `haiku` for `factual`, `chitchat`, `routing`, and `sonnet` for everything else. `model_tiers.resolve_model` lets a caller pick a tier by name (`api/cao.py`, `model: ModelTier | None`). | **Exists, but it is a fixed rule by query type, not selection by cost.** |
| Cost-aware use of `registry.model_tier` | `\.model_tier` (searched `backend/app/*.py`, `*/*.py`; then `api/admin/agents/status.py` read directly) | `AgentSpec.model_tier` is defined (`registry.py`, line 33). No routing code reads it: the matches in the two-level search were only imports of `model_tiers`, and `llm_executor` picks its tier with `select_model_tier(query_type)` instead. The one reader is `api/admin/agents/status.py` (`"model_tier": spec.model_tier`), which only **displays** it. The task decomposition design records the same finding. | **Metadata that does not drive routing** |
| Opus | `opus`, `OPUS_MODEL` | `model_tiers._TIER_MODELS` maps `opus` to `claude-opus-5-5`. `llm_executor.THINKING_BY_TIER` has no `opus` entry. Nothing calls it. | **Defined, never used** |
| Gaussian process / Bayesian optimisation | `Gaussian`, `GaussianProcess`, `scipy`, `sklearn`, `skopt`, `optuna`, `bayesopt`, `hyperopt` | **Nothing.** `backend/requirements.txt` has no numerical or optimisation library (fastapi, uvicorn, anthropic, python-dotenv, pydantic, pinecone, openai, PyMuPDF, pdfplumber, pg8000, requests, vercel-blob, python-docx, openpyxl). | **Absent** |
| Parameter sweep or grid search | `param.?sweep`, `grid.?search`, `sweep` | **Nothing.** The only matches are two lines in `backend/docs/memory_controller_design.md` quoting a brief ("Tier-aware parameters (your Gaussian sweep lives here)" and "Gaussian RAG sweep: now has an applier"). | **Absent** |
| A runtime applier for sweep results | `applier`, then every place a tunable is read | **Nothing.** There is no table, file or endpoint that stores a sweep result, and no code that reads one. Every tunable is a module constant or an environment variable read at start or per call. See 2.4. | **Absent** |

### 2.2 Cost recording is not cost optimisation

**What is recorded:**

- `AgentAuditLog.executionMeta` (written by `audit.execution_meta` and `audit.record_execution`): `input_tokens`, `output_tokens`, `thinking_tokens`, `cost_usd`, `attempts`, `model`, `user_tier`, `status`. One row per executor or Council model call.
- `orchestrator_agent.CostTracker` (line 308): `OrchestrationCost` with an estimate and, after a run, `actual_*` fields via `record_actual` (340). **In process memory only; lost on restart.**
- `GET /api/admin/token-ledger` (`backend/app/api/admin/token_ledger.py`): sums `executionMeta` for a period, grouped by agent, day, model or tier. A report; it changes no behaviour.
- `backend/scripts/measure_consultation_run.py`: one real Council run, timed and counted, by hand.

**Why it cannot optimise anything yet:**

1. **The price is a flat number per call.** `llm_executor.run_agent` line 258: `entry["cost_usd"] = round(api_calls * agent_spec.cost_per_query_usd, 6)`. The registry has one `cost_per_query_usd` per agent and no per-token price anywhere in the repo (stated in the `llm_executor` docstring and in `council_governance.flat_cost`). A cheaper prompt or a cached prefix would not change `cost_usd`. An optimiser would see no improvement from caching.
2. **Quality is not measured.** `backend/app/governance/scoring.py` is a surface check; its own schema comment calls it "NOT a real evaluation" (quoted in `prisma/schema.prisma`, `AgentAuditLog.constitutionalScore`). A cost optimiser needs a quality signal to trade against; none exists.
3. **No budget limit acts on money.** The only ceilings are call counts, token counts and wall-clock (section 3), never dollars.

### 2.3 Every model call site (none sets `cache_control`)

`messages.create(` appears at: `agents/cao_agent.py:202`, `agents/coo_agent.py:209`, `agents/cmo_agent.py:159, 182, 189, 310`, `agents/cto_agent.py:197`, `agents/dr_aqua.py:71`, `agents/exec_tools.py:350, 355, 370, 375` (the CAO, COO and CMO tool loop), `agents/gatekeeper.py:40`, `agents/council.py:295` (`call_model`), `orchestration/llm_executor.py:228` (`run_agent`). Also `backend/test_api.py:22` (a manual check) and scripts under `backend/scripts/`. None passes `cache_control`; none uses `messages.stream`.

The long, repeated parts of these prompts are the Executive Constitution (`base_constitution.build_system_prompt`) and each agent's role prompt. They are sent in full on every call and in every retry and every tool round (`exec_tools.tool_loop` re-sends `system` on each of up to `MAX_TOOL_ROUNDS` = 6 rounds). That is where prompt caching would apply. **I cannot say how much it would save**: the repo records tokens but prices calls flat, so the saving is not measurable from the data it keeps.

### 2.4 Where the tunables live (this is what an applier would have to write to)

| Tunable | Where | Form |
|---|---|---|
| Council caps, deadline, concurrency | `council.py` lines 66-85 (`TURN_MAX_TOKENS`, `CROSS_MAX_TOKENS`, `CHAIR_MAX_TOKENS`, `MAX_CALLS`, `MAX_INPUT_TOKENS`, `MAX_OUTPUT_TOKENS`, `DEADLINE_SECONDS`, `MAX_CONCURRENT_SESSIONS`) | `_int_env("COUNCIL_...")`, read **once at import** |
| Executive output caps | `CAO_MAX_TOKENS`, `COO_MAX_TOKENS`, `CMO_MAX_TOKENS` (env, via `_int_env`); `CTO_MAX_TOKENS` is clamped to `CTO_MAX_TOKENS_CEILING` = 4000 (`cto_agent.py`, line 94) | env at import |
| Per-agent executor cap, price, tier | `registry.AgentSpec` (`max_output_tokens`, `cost_per_query_usd`, `min_tier`, `model_tier`) | Python literals in `registry.AGENTS` |
| Model ids | `model_tiers._TIER_MODELS` (`HAIKU_MODEL`, `SONNET_MODEL`, `OPUS_MODEL`) | env, read per call |
| RAG retrieval | `retrieval.DEFAULT_TOP_K` = 5 (line 24); `RAG_TIMEOUT_SECONDS` = 20.0 (line 25) | constants |
| Chunking | `document_processor.DEFAULT_CHUNK_SIZE` = 500, `DEFAULT_OVERLAP` = 50 | constants (also function parameters of `chunk_text` and `process_document`) |
| Memory gates | `memory.controller.POLICY` (line 64): `read.min_hit_score` 0.25, `read.min_query_words` 2, `read.max_age_days` 365, `write.reject_below` 0.30, `write.probation_below` 0.50, `write.near_duplicate_jaccard` 0.80 | one dict literal; its comment calls the numbers "PROVISIONAL" |
| Memory tool limits | `memory_tools.TOP_K` = 3, `MAX_SAVES_PER_TURN` = 3, `MAX_SEARCHES_PER_TURN` = 3 | constants |

All of these are changed by editing code or setting an environment variable and redeploying. **No database table, file or endpoint holds a tunable value that the running process reads and a tool can change.** That is what "a runtime applier" would mean, and it does not exist.

### 2.5 Summary

**Exists:** cost and token recording per call (`executionMeta`), an in-memory tracker, a cost report endpoint, a fixed haiku-or-sonnet rule by query type, per-agent output caps, retries that lower the cap.

**Partial:** model-tier selection (rule-based, not cost-driven; `registry.model_tier` and `opus` are defined but do not drive routing).

**Absent:** prompt caching; plan caching; embedding caching; early termination as a cost control; Batches API use; Gaussian-process or any optimisation code; parameter sweeps; a store for sweep results; an applier; a per-token price; a dollar budget; a quality metric to trade against cost.

**Single biggest gap: there is no cost signal worth optimising.** Cost is a flat constant per call, so caching, shorter prompts or a cheaper model change nothing in the numbers the system keeps, and quality is not measured. Until `cost_usd` is computed from tokens and a price table, and an outcome score exists, a sweep would have nothing true to optimise.

---

## 3. Risk boundaries

Legend. **Code** = enforced in code on the path named; it holds whatever a model says. **Prompt** = only an instruction to a model; it shapes behaviour and cannot guarantee it (`PROJECT_CONTEXT.md`, "Honest limits", says the same of the constitution). **Absent** = nothing found. "Path" matters: most boundaries here were built for one path and are not on the others.

### 3.1 The requested eight

| Boundary | Where it is enforced (file: function or constant) | Status | What it does not cover |
|---|---|---|---|
| **Tier caps** | `orchestrator_agent.enforce_tier_limits` (232) against `TIER_HIERARCHY` (28); an unknown tier is `free` (`normalize_tier`, 69); an unknown `min_tier` is unreachable (`_UNREACHABLE_LEVEL`). `council_governance.tier_allows` (59) and `gate_stage` (83), before every Council or consultation stage. `memory/controller._tier_ok` (180) for memory, **shadow-gated**. | **Code** on the orchestrate, Council and consultation paths | **The tier is asserted by the caller, not derived.** `ExecuteRequest.user_tier` is a free string in the request body (`api/orchestrate.py`, line 39); the only protection is `INTERNAL_ORCHESTRATION_KEY`. No tier check exists on `/api/cao`, `/api/coo`, `/api/cto`, `/api/cmo` (a search for `tier` in those four routers finds only `model_tier`): their gate is the internal key alone. No frontend route in `frontend/src/app` calls `/api/orchestrate/execute`, so **UNVERIFIED** who the real callers are. |
| **Kill switch** | Read from `AgentState.killedAt` through `kill_switch.killed_agents` (220), fail closed (`KillSwitchUnavailable`). Callers: `llm_executor._killed_among` (278), once per plan, 8 s timeout; `council_governance.read_kill_state` (71), fresh per stage; `memory_tools.switched_off` (67), used by `memory/controller.with_memory` and `handle` and by `coo_tools` promote, **in every controller mode**. | **Code** on the executor, the Council, consultation and memory | **Not checked by the direct endpoints.** A search for `killed`, `killedAt` and `killed_agents` across `backend/app/api/*.py`, `cao_agent.py`, `coo_agent.py`, `cto_agent.py`, `cmo_agent.py`, `dr_aqua.py` and `main.py` finds nothing. A search for the four reader functions (`killed_agents(`, `killed_among(`, `switched_off(`, `read_kill_state(`) across `backend/app` matches only `coo_tools.py`, `council_governance.py`, `memory_tools.py`, `kill_switch.py` (the definition), `memory/controller.py` and `llm_executor.py`; none of those is a direct endpoint or one of the four agent modules. So a "killed" CAO still answers `POST /api/cao`; only its memory tools refuse. `cross_validation.py` and `/api/agents/cross-check` do not check it. `/api/chat` does not either. The `kill_switch.py` header describes the switch as turning an agent off "for the Orchestrator's LLM executor". The older `reset_agent` path works through a history epoch, not a block. |
| **COO approval** | `authorization.apply_decision` (96): atomic, final, plan re-validated, run once, a pull request that is never merged (`tools.py` has no merge, delete, force-push or workflow tool; its docstring says so). The CEO gate: `exec_approval.ceo_gate` makes the delegated actor `operational_approval.ACTOR` get a 403 on animals, chemicals, statutory reporting and money above `EXEC_MONEY_THRESHOLD`, recomputed from the stored text (line 113-116). Switch: `operational_approval.enabled()` needs `COO_AUTO_APPROVAL` on; `render.yaml` sets `"off"` on both services. | **Code** | With the switch off (as shipped) the COO can escalate and notify but cannot approve, so today every approval is a person's. `required_approver` on a plan (`APPROVER_BY_RISK`, 53) is **advisory**: only `consultation._plan_problem` reads it and consultation is dormant (section 1). Approver identity is `X-Admin-Id`, trusted from whoever holds `INTERNAL_COUNCIL_KEY` (`security.py` docstring says a shared key identifies the system, not a person). |
| **Token caps** (output) | Per agent in the executor: `registry.AgentSpec.max_output_tokens`, lowered 20% per retry (`reduce_tokens`, floor `MIN_OUTPUT_TOKENS` 64). Direct endpoints: `CAO_MAX_TOKENS` (8192 default), `COO_MAX_TOKENS`, `CMO_MAX_TOKENS` (16384), `CTO_MAX_TOKENS` clamped by `CTO_MAX_TOKENS_CEILING` = 4000. Council: `TURN_MAX_TOKENS` 2048, `CROSS_MAX_TOKENS` 3072, `CHAIR_MAX_TOKENS` 1200, plus `Budget.max_output` 28000. Per answer: `exec_tools.MAX_READS_PER_TURN` 6, `MAX_TOOL_ROUNDS` 6; `memory_tools.MAX_SAVES_PER_TURN` 3. | **Code** | `dr_aqua.py` sends a literal `max_tokens=4096`; `gatekeeper.py` sends 5. **Input** tokens are capped only in the Council (`Budget.max_input` 80000). The direct endpoints cap characters: `/api/chat` message 4000 (`main.py`, line 119), `/api/cao` message 8000 (`api/cao.py`, line 38). **UNVERIFIED:** the message limit on `/api/coo`, `/api/cto`, `/api/cmo`, and any limit on `history` length in the backend (the frontend `chat` route trims history to 20, `MAX_HISTORY`; the backend `ChatRequest.history` has no `max_length`, `main.py` line 120). |

| **Budget limits** | **Counts, tokens and time, not money.** Council: `Budget` (148) with `reserve` (162) and `charge` (172), `MAX_CALLS` 16, `MAX_INPUT_TOKENS` 80000, `MAX_OUTPUT_TOKENS` 28000, `DEADLINE_SECONDS` 240 (`_check_deadline`, 622), `MAX_CONCURRENT_SESSIONS` 3 (85), `RESERVED_CALLS` 2 so synthesis and red team are never starved (95). Executor: `MAX_RETRIES_CEILING` 5. Knowledge queue: `MAX_QUEUE_ACTIONS_PER_TURN` 8, `MAX_FETCHES_PER_TURN` 2, `fetch_queue.MAX_PENDING` 50. Cross-check: `rate_limit.PairRateLimiter`, 5 per 60 s per ordered pair, **in memory, per process** (its docstring says so). Public chat: `frontend/src/lib/usage.ts` `consumeMessage`, an atomic SQL counter with `FREE_PLAN` 10 messages per 4 h and `PAID_PLAN` 100 per 2 h (`plans.ts`). | **Code**, per path | **No dollar budget anywhere** (searched `budget_usd`, `spend_limit`, `daily_limit`, `monthly_limit`, `max_spend`, `cost_cap`: no code match). `CostTracker.get_total_spend` only reports. No daily or monthly ceiling on the executor, `/api/cao` and friends, or the Council beyond three concurrent sessions. The metering is in the **frontend** route `frontend/src/app/api/chat/route.ts`; anonymous visitors are "NOT metered yet" (its own header comment); `internal` staff are unmetered (`plans.ts`). The backend's own `POST /api/chat` has no key check and no limit (`main.py`, lines 130-167); **UNVERIFIED** whether the Render URL is reachable by the public (I cannot test it), but nothing in the backend would stop a direct caller. |
| **Secret masking** | `execution_plan.redact_secrets` (134) with the `_SECRET` regex (59-62): `github_pat_`, `gh[pousr]_`, `sk-ant-`, `sk-` followed by 32+ letters or digits, `AKIA...`, and PEM private-key headers. Applied to: tool results returned to a model (`exec_tools._result`, 184), files read from GitHub (`tools.github_read_file`, 250), memory text before it is stored (`memory_tools`, 172), memory error text (`memory_tools._scrub` also masks database URL credentials and the live key values in `SECRET_ENV`), the COO's reasoning (`coo_tools.clean_reasoning`), CEO notifications (`ceo_notifications.clean`), authorization requests (`exec_requests`), the escalations titles (`api/admin/escalations._title`). Writing a secret into a file is refused (`execution_plan`, line 151). | **Code**, on those paths | **Not applied to the audit tables.** A search for `redact`, `secret` and `mask` in `governance/audit.py`, `scoring.py` and `council_store.py` finds nothing, so `AgentAuditLog.query` and `.response` and the Council turn text are stored as written (up to 20000 characters, `audit.MAX_FIELD_CHARS`). Not applied in `council.py` or `llm_executor.py`. **By reading the regex (not by testing it)**, key formats such as `sk-proj-...`, Tavily `tvly-...` and Pinecone `pcsk_...` do not match it. `main.py` returns `f"... {exc}"` in the 502 detail of `/api/chat` (lines 137 and 166): raw exception text goes to the caller; **UNVERIFIED** whether any provider error can carry a secret. |
| **Zero-egress** | **Only one narrow rule.** `graphify_safeguards.validate_graphify_command`: `GRAPHIFY_BACKEND` must be exactly `none` in the environment or inline, and `--code-only` is added. Used by `orchestrator_agent.check_graphify_egress` inside `plan_orchestration`: a violating plan is `blocked`, has no agents and costs nothing (`GRAPHIFY_BLOCK_REASON`). URL safety for fetching: `web_ingest.url_key` (rejects credentials, `localhost`, hosts without a dot, IP literals); `web_search._hit` keeps only https URLs; `scripts/auto_fetch_literature.is_safe_url` (https only, host must resolve only to public addresses) with `_SafeRedirect`. | **Code**, narrow | **There is no general zero-egress.** By design the backend sends data out to: Anthropic (every `messages.create`), OpenAI (`embeddings.generate_embedding*`, `image_tool.IMAGES_URL`), Pinecone (`vector_db`), Tavily or Wikipedia (`web_search`), GitHub (`tools.API`), Vercel Blob. The Graphify rule only checks a command string; nothing I found in `backend/app` runs Graphify (**UNVERIFIED**: I read the module docstring, not every caller). The question and the knowledge-base excerpts therefore leave the machine on every call. |
| **Tenant isolation** | **Not present in the backend.** The only separations are (a) one key per surface (`security.py`: `INTERNAL_CAO_KEY`, `..._COO_`, `..._CTO_`, `..._CMO_`, `..._COUNCIL_`, `..._DONATIONS_`, `..._ORCHESTRATION_`, `..._ADMIN_`, compared with `secrets.compare_digest`, 503 when unset) and (b) Pinecone namespaces that keep executive memory out of the document library (`vector_db.memory_namespace`, default `executive_memory`, overridable with `PINECONE_NAMESPACE` so staging cannot write into production's). | **Absent** (tenants); **Code** (keys and memory-versus-library separation) | `ExecutiveMemory` has no user or tenant column (`prisma/schema.prisma`; `memory_controller_design.md` says "no user or tenant field"). `AgentState` is one row per agent shared by everyone. `AgentAuditLog.userId` is a label, not a filter anything reads. The document library is one shared default namespace with no metadata filter on `retrieve_context_with_sources`. Frontend per-user data (`MeetingRoom`, `InternalProject`, `QueryLog`) uses Clerk ids as columns; **I did not audit the frontend's isolation**. |

### 3.2 Other boundaries found

| Boundary | Where | Status |
|---|---|---|
| One key per surface, constant-time compare, fail closed (503 when unset), checked before anything else | `api/security.py`: `require_internal_key`, `require_admin_key`, `require_council_key`, etc.; the new `/api/admin/*` reads use `require_admin_key` | **Code** |
| An agent cannot write to the default branch, merge, delete, force-push, tag or dispatch a workflow | `agents/tools.py` (docstring lines 10-11: no such tool exists); only a pull request is opened, after a recorded approval | **Code** (by absence of any tool) |
| Protected files an agent may never write: CI, env and key files, governance code, `security.py`, `render.yaml`, others | `execution_plan.PROTECTED_PREFIXES` (46) and `_PROTECTED_NAME` (57); `check_path` is also used by the file tool; `MAX_FILES` = 8 | **Code** |
| Tool scope by role, the role passed by code and never by a tool argument | `exec_tools` docstring; `exec_tools.SPECS` per role; `knowledge_queue.handle` refuses any role except `coo` | **Code** |
| Read-before-write for executive requests | `exec_checks.enforce_read_before_write` (named in `PROJECT_CONTEXT.md`; **UNVERIFIED** by me beyond that reference) | **Code** (per the project's own record) |
| Knowledge fetching off by default | `knowledge_queue.enabled()` needs `KNOWLEDGE_INGEST` on; `start`, `fetch`, `complete`, `process` refuse otherwise. **I did not find `KNOWLEDGE_INGEST` in `render.yaml`**, so it is unset, hence off, in the two services that file defines | **Code**, switch off |
| Memory controller gates (salience, near-duplicate, tier, probation, read relevance) | `memory/controller.POLICY` and `decide_read` and `decide_write` | **Code, shadow:** they log and do not refuse (`MEMORY_CONTROLLER_MODE` = `shadow` in `render.yaml`). Only the kill-switch part acts. |
| Audit trail written by code, never deleted by the kill switch | `audit.record_response`, `audit.record_execution`, `kill_switch` docstring ("never deletes AgentAuditLog"); `AdminAuditLog` rows from every state change | **Code** |
| `AdminAuditLog` and Council audit carry no question or answer text | `council_governance.session_details`, `consultation.governance_details`; `api/admin/audit` allowlist `admin_store.DETAIL_KEYS` | **Code** (this commit's tests pin the allowlist) |
| Constitution Clauses 0 to 15 (human in the loop, anti-hallucination, privacy, kill-switch compliance and others) and Council Clause 17 | `base_constitution.EXECUTIVE_CONSTITUTION`, `COUNCIL_CONSTITUTION`, prepended by `build_system_prompt` | **Prompt only.** The file's own header and `PROJECT_CONTEXT.md` say the constitution is "instructions to the model" and "cannot guarantee" behaviour. |
| Surface scoring of answers (`REVIEW_THRESHOLD` 70, `needs_review`) | `governance/scoring.py` | **Code that flags**, not a gate: a low score is recorded and counted, the answer is still returned. Its own schema comment says it is "NOT a real evaluation". |
| In-scope check for the public chat | `gatekeeper.is_aquaculture_related`: a Haiku call, `max_tokens=5` | **Model-based**, not a hard boundary |

### 3.3 Summary

**Enforced in code (on the path named):** tier caps (orchestrate, Council, consultation); kill switch (executor, Council, consultation, memory); the approval path and the CEO gate; output token caps and Council input and call ceilings; the protected-file list; secret masking on the paths listed; one key per surface.

**Prompt only:** the Executive Constitution and the Council clause; the CAO's instruction not to cite a regulation it has not read (`exec_tools_prompt.CAO_TOOLS_PROMPT`).

**Shadow:** every memory-controller gate except the kill switch.

**Absent:** a dollar budget; tenant isolation; general zero-egress; secret masking of the audit tables; any tier check on the direct executive endpoints; a kill-switch check on the direct endpoints, `/api/agents/cross-check` and `/api/chat`.

**Single biggest gap: the kill switch does not stop the agent endpoints people actually call.** It is fail closed and well built, but it is read only by the executor, the Council, consultation and memory. `POST /api/cao`, `/api/coo`, `/api/cto`, `/api/cmo`, `/api/agents/cross-check` and `/api/chat` never read `killedAt`. An operator who kills an agent from Mission Control sees `state: killed` and still gets answers from that agent through its own route. This is a finding, not a speculation, but it rests on a text search and not on running the endpoints: the only files that call `killed_agents`, `killed_among`, `switched_off` or `read_kill_state` are the six listed in section 3.1, and none is one of those routers or the four agent modules.

---

## 4. Fetcher and RAG

### 4.1 Is there a "Discovery Exec"?

**No.** There is no agent, job or module by that name, and no agent whose job is to find literature or data. A search for `Discovery Exec`, `discovery_exec`, `Discovery Agent` and `literature discovery` returned no results; the registry has no such agent. What exists instead:

| Fetcher | File | Trigger | Status |
|---|---|---|---|
| COO knowledge queue (the COO "acts as Chief Information Officer") | `backend/app/agents/knowledge_queue.py` (`TOOL_NAME` = `manage_fetch_queue`, `handle`, `_run_fetch`), `backend/app/governance/fetch_queue.py` (`create_request`, `claim`, `finish`, `reset_stale`) | **On demand, by a model inside a chat turn.** Only the COO has the tool (`handle` returns an error for any other role). `add` and `list` always work; `start`, `fetch`, `complete`, `process` need `KNOWLEDGE_INGEST` on. | **Active but off.** `render.yaml` has no `KNOWLEDGE_INGEST` entry (a search for it in that file finds nothing), so it is unset on both services it defines. **UNVERIFIED** whether it is set in the Render dashboard. |
| Web search then ingest | `backend/app/rag/web_search.py` (`web_search`, Tavily when `TAVILY_API_KEY` is set, otherwise a Wikipedia fallback; `SEARCH_BACKEND=off` disables), `backend/app/rag/web_ingest.py` (`ingest_to_rag`) | Called only from `knowledge_queue._run_fetch`. Not offered to any model directly (the `web_ingest` docstring says so). | Same switch. Uses the search **snippet** as the page text (`ingest_to_rag(hit.title, hit.snippet, hit.url, ...)`, `knowledge_queue.py` line 111), capped at `MAX_SNIPPET_CHARS` 4000; the page itself is not downloaded. |
| Open-access literature fetcher | `backend/scripts/auto_fetch_literature.py` (`search_crossref`, `search_pubmed`, `verify_pubmed_paper`, `select_papers`, `download_pdf`, `ingest_papers`, `main`) | **A person runs it by hand**, with `--limit` (default 3, hard maximum 20) and a y/n prompt unless `--yes`. Remembers papers in `temp_literature/manifest.json`. | **Active, manual.** Nothing in `backend/app` imports it (a search for `auto_fetch_literature` outside the script finds one comment in `document_processor.py`). |
| PDF ingestion | `backend/scripts/ingest_document.py`, `ingest_directory.py` calling `rag/ingestion.ingest_file` | By hand | **Active, manual** |

**No schedule.** `render.yaml` defines two `type: web` services and no cron or worker; `.github/workflows/pr-check.yml` runs only a frontend lint and build on pull requests; `frontend/vercel.json` has no `crons` key (it contains `$schema` and `framework` only); `backend/requirements.txt` has no scheduler library; the frontend `package.json` scripts are `dev` and `build`. So nothing in the repo runs a fetch, a consolidation or a memory review on a timer. (`memory_controller_design.md` reaches the same conclusion: "No scheduler exists.")

**What a Discovery Exec would need that is missing:** an agent or job that decides what to look for without being asked; a trigger (a schedule or an event); a source list beyond a search snippet (the manual script does fetch real open-access PDFs, but only by hand); and a gate between "found" and "added to the library". Today the only gate is the dedup claim on `IngestedSource` (`web_ingest._claim_sync`) and a minimum of 200 characters of text (`MIN_TEXT_CHARS`); nothing checks that a snippet is true or relevant.

### 4.2 The RAG path, end to end

Two paths share one Pinecone index and one OpenAI embedding model. They are kept apart by namespace.

**Write path (ingestion).** Two entry points, both leading to the same embed-and-upsert:

| Step | Where | Parameters (fixed or tunable) |
|---|---|---|
| Entry A: a PDF | `rag/ingestion.ingest_file` (31), called by `scripts/ingest_document.py`, `ingest_directory.py` and `auto_fetch_literature.ingest_papers` | The scripts take `--dry-run`, `--document-type` and a file. **No script exposes chunk size or overlap.** |
| Entry B: a web page | `rag/web_ingest.ingest_to_rag` (132), called only by `knowledge_queue._run_fetch` | `MIN_TEXT_CHARS` 200, `MAX_TEXT_CHARS` 40000, `MAX_TITLE_CHARS` 200, `MAX_URL_CHARS` 500 (constants). The text is the search snippet. |
| Extract | `document_processor.extract_text_from_pdf` (164): PyMuPDF first, `pdfplumber` as a fallback | n/a |
| Chunk | `document_processor.chunk_text` (323) and `process_document` (391). Structure-aware (paragraphs, whole sentences, a new chunk at a detected heading), never across pages. The module docstring says "No model calls". | `DEFAULT_CHUNK_SIZE` = 500 and `DEFAULT_OVERLAP` = 50, in **estimated** tokens (0.75 words per token, `_WORDS_PER_TOKEN`). They are function parameters (`_validate_chunk_params` checks them) but **every caller uses the defaults**. The docstring warns that tables and numbers tokenise denser, so real counts can run above the estimate. |
| Embed | `rag/embeddings.generate_embeddings_batch` (50) | `EMBEDDING_MODEL` = `text-embedding-3-small`, `EMBEDDING_DIMENSIONS` = 1536, `MAX_BATCH_SIZE` = 100, batches sent one after another; `AsyncOpenAI(max_retries=3, timeout=30.0)`. Constants. |
| Store | `rag/vector_db.upsert_chunks` (130); `_to_metadata` (118) keeps every chunk field except the vector as metadata, including the full chunk `text` | `UPSERT_BATCH_SIZE` = 100. Default namespace for the library. The index must be dimension 1536, cosine (`vector_db` docstring, line 5). |
| Dedup | Web pages: `web_ingest._claim_sync` on the unique `IngestedSource.urlKey`; chunk ids derive from the URL key. PDFs: a `document_id` per document. | n/a |

**Read path (retrieval).**

| Step | Where | Parameters |
|---|---|---|
| Who calls it | `cao_agent._build_system_prompt` (line 98), `coo_agent` (105), `cmo_agent` (about 116), `cto_agent` (155, and only when `needs_domain_knowledge(query)` matches the `_DOMAIN_RE` term list); and the tool `read_knowledge_base` (`exec_tools.run_read`, line 258), which only the **CAO** has. All go through `retrieval.retrieve_context_with_sources`. | The per-agent `use_rag` flag is a boolean. |
| Who does **not** | `council.py`, `llm_executor.py`, `consultation.py`, `decomposer.py` and `dr_aqua.py`: a search for `retriev`, `app.rag`, `read_knowledge`, `vector_db` and `embeddings` in those five files found nothing. So the Council, the orchestrate executor and the public agent answer **without** the library. | n/a |
| Embed the query | `retrieval._search` (131): `generate_embedding(query)` on every call, no cache | the embedding constants above |
| Search | `vector_db.query_vectors` (179): `top_k`, `include_metadata=True`, optional `namespace` and `metadata_filter`, passed to Pinecone only when given | **`top_k` = `retrieval.DEFAULT_TOP_K` = 5 (line 24).** No caller passes another value. No similarity threshold, re-ranking, recency filter or diversity step on the library read (a search for `min_score`, `score_threshold` and `rerank` found only the memory path). The query is cut to 500 characters in the tool path (`query[:500]`). |
| Timeout | `RAG_TIMEOUT_SECONDS` = 20.0 (line 25) | Constant. On timeout or any error it returns an empty result and the agent answers without context (it never raises). |
| Format | `_format_matches` (55): label, file, type, page, section, relevance score; `_clean_excerpt` stops text forging the `<<<` and `>>>` delimiters; auto-sourced pages are labelled "PUBLIC LITERATURE, not Century Aqua data"; `format_sources_note` lists what was retrieved | n/a |

**Memory path (kept separate).** Executive memory uses the same index in its own namespace (`vector_db.memory_namespace`, default `executive_memory`) with `top_k` = `memory_tools.TOP_K` = 3 and a metadata filter built by `memory_tools.memory_filter`: `type` = `executive_memory`, an optional `role`, and (B-054) `user_id` in the caller's id and `pool`, or no `user_id` at all (memories saved before per-user isolation, which are the shared pool's). Another user's memory is never returned (`memory_tools.search`). The memory controller adds `read.min_hit_score` 0.25 and `max_age_days` 365 (`judge_hit`, 301), shadow-gated.

### 4.3 Are the retrieval parameters fixed or tunable?

**Fixed.** `top_k`, chunk size and overlap, the embedding model and dimensions, the timeout and every ingestion limit are module constants. `retrieve_context_with_sources` and `chunk_text` accept `top_k`, `chunk_size` and `overlap` as arguments, so the **capability to vary them exists at function level**, but no caller, route, environment variable, table or setting passes anything other than the default (in `backend/app` the only `top_k` values are `DEFAULT_TOP_K` = 5 and `memory_tools.TOP_K` = 3; tests pass others). Changing them means editing code and redeploying. This is the same "no applier" finding as section 2.4.

### 4.4 Does the memory controller gate RAG?

**No, not the document library.** `memory/controller.py` routes two stores: executive memory (`handle`, 467) and the learning loop's approved strategies (`with_memory`, 398). `POLICY["tiers"]` lists `"semantic": "free"` (line 67), but the comment above it says only "episodic" is wired today, and a search of `controller.py` for `semantic`, `retrieve_context`, `retrieval` and `read_knowledge` found only that policy entry and its comment. The library reads (`cao_agent.py:109`, `coo_agent.py:115`, `cmo_agent.py:120`, `cto_agent.py:165`, `exec_tools.py:262`) call `retrieve_context_with_sources` directly. The controller therefore cannot refuse, filter, budget or log a library read, and the kill switch does not apply to it (section 3). `backend/docs/memory_controller_design.md` lists the semantic read path as a separate module from the controller.

### 4.5 Summary

**Exists:** a complete write path (extract, structure-aware chunk, embed, upsert, dedup) and read path (embed, top-5 search, formatted and labelled, never raises); a manual open-access literature fetcher with licence checks and a count limit; a COO fetch queue with a switch, per-turn bounds and an audit log; namespace separation between the library and executive memory.

**Partial:** the on-demand fetcher (built, bounded, off by default, and it ingests search snippets rather than pages); retrieval metadata (source, type, page, heading and score are kept and shown).

**Absent:** a Discovery Exec or any autonomous fetcher; any scheduler; tunable retrieval; a similarity threshold, re-ranking or recency filter on the library read; an embedding or retrieval cache; memory-controller gating of the library; retrieval in the Council, the executor and the public agent; any measure of retrieval quality (no recall or precision code found).

**Single biggest gap: nothing runs unattended, and what runs on demand is off.** The library grows only when a person runs a script, or when `KNOWLEDGE_INGEST` is switched on and the COO chooses to use its fetch tool. No job watches for new literature, so the knowledge base is as fresh as the last manual ingest.

---

## 5. What does not exist, stated plainly

Verified by search (the terms are in sections 1 to 4), not inferred:

1. A model-driven Chief-of-Staff, orchestrator or planner.
2. Synthesis on the `POST /api/orchestrate/execute` path.
3. Any caller of `consultation.run_consultation`.
4. Prompt caching (`cache_control`), plan caching, embedding caching.
5. The Anthropic Batches API.
6. Early termination as a cost control.
7. Gaussian-process, Bayesian or any optimisation code; a parameter sweep; a store for sweep results; a runtime applier.
8. A per-token price; a dollar budget; a quality measure to trade against cost.
9. A kill-switch check on `/api/cao`, `/api/coo`, `/api/cto`, `/api/cmo`, `/api/agents/cross-check` and `/api/chat`.
10. Tenant isolation in the backend.
11. General zero-egress.
12. Secret masking of `AgentAuditLog` and Council text.
13. A Discovery Exec; a scheduler of any kind.
14. Retrieval in the Council, the executor and Dr. Aqua; any gate on library retrieval.

## 6. Where this audit qualifies earlier statements in this project

- **"Memory routing: all Council memory access goes through the memory controller" (the Step C governance report).** True, but vacuously: the Council has no memory access at all (the `council_governance.py` docstring; no import of `memory_tools`, `strategy_store`, `vector_db` or the controller in `council.py` or `council_governance.py`). Nothing connects the Council to memory.
- **The kill switch in the Mission Control status endpoint.** `GET /api/admin/agents/status` reports `state: killed` correctly from `AgentState.killedAt`, but that state is enforced on fewer paths than the page implies (section 3.1). The dashboard shows the switch; it does not by itself stop the direct endpoints.
- **Tier gates (Step C).** Real and tested on the Council and consultation paths. The tier itself is supplied by the caller (`ExecuteRequest.user_tier`; `council_governance.DEFAULT_TIER` = `internal`), not derived from an account.
- **`AgentSpec.model_tier`.** Present in the registry and shown in the status endpoint, but it does not choose a model for any call.

## 7. Not verified (said once, in one place)

- Production state: whether `KNOWLEDGE_INGEST`, `TAVILY_API_KEY`, `SEARCH_BACKEND` or any other variable is set in the Render dashboard; whether any shadow-mode data exists; whether the backend URL is publicly reachable.
- The frontend's own isolation and rate limiting beyond `usage.ts` and `api/chat/route.ts`; which clients call `/api/orchestrate/execute`.
- Behaviour at run time. Nothing was executed. Where I describe what a regex matches (`_SECRET`), I read the pattern; I did not run it.
- `exec_checks.enforce_read_before_write`, `exec_approval.ceo_gate` and `safe_to_implement.classify` beyond what their callers and docstrings say.
- The message-size limits on `/api/coo`, `/api/cto`, `/api/cmo`, and any backend limit on `history` length.
- Whether any caller of Graphify exists in `backend/app`; I read the safeguard module and its caller in `plan_orchestration`.
- `backend/tests`: tests were not read for this audit except where a search surfaced a line.











