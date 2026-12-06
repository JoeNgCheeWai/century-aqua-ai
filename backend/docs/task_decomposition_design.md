# Task Decomposition and Synthesis for the Orchestrator: discovery and design

**Status: design only, for your decisions (section 5).** Nothing under `backend/app` was changed. No test was run, no model was called, no database was written. This file is uncommitted on `feat/memory-controller`.

## Summary: what matters most

1. **None of the three things Phase 2 asks for exists.** No task decomposition, no shared context store, no synthesis. Every agent in a plan is sent the *same raw query*, and the answers are joined under `## CAO Analysis`-style headings. Two test files pin that exact output, including "no synthesis call".
2. **A multi-agent flow for the same Tier-4 work already exists under another name: the Council** (`app/agents/council.py`, 990 lines). It runs parallel proposals, a cross-response round, COO moderation, CAO synthesis, a COO red team, a call/token budget and its own audit tables. **None of the three reference docs mentions it** (0 hits). It differs in what it produces (2-3 options for the CEO, never one report), in who may call it (its own key, internal), and in what it skips (tiers, and the kill switch). How Phase 2 relates to it is the first decision.
3. **The doc's examples break rules we already built.** The CTO is `internal`-only and the CMO `consultation`-only, so the doc's enterprise plan (with CMO) and consultation plan (with CTO) cannot be produced. The four agents' output caps add up to 10,800 tokens, so a "50-page report" cannot be written under them.
4. **The kill switch is read once, before any call.** Only `llm_executor` and `memory_tools` read it. A pipeline with several stages needs a check per stage. The Council never reads it.
5. **The planner misroutes strategic questions.** Its code-edit check is a substring match, so "Write a description of the 5-year strategic market plan" is classified `code_edit` (shown by running it, section 1.1). Decomposition only triggers on `strategic`.
6. **Your brief and the roadmap differ.** The roadmap puts decomposition, parallel execution and the context store in Phase 2, and synthesis, quality gates and self-reflection in Phase 3. You asked for decomposition *and* synthesis.
7. **The memory controller is not a place for orchestration state.** Its store is for durable lessons, gated by a salience score, role-private, and its vectors cannot be deleted. What it offers for reuse is its *patterns* (section 1.5).

**Recommended shape (detail in section 4):** a separate, off-by-default Tier-4 path beside `execute_plan`, which stays byte-identical. Deterministic decomposition into one sub-task per reachable domain agent. A request-scoped, orchestrator-written context store, snapshotted to the audit log. Synthesis written by an existing agent in a seat (as the Council does), checked by code. Code gates first, a COO review second, fail closed, never delivered silently. Per-stage kill-switch checks, a hard call and token ceiling, and audit rows in `AdminAuditLog` (no migration).

## 0. How this was produced, and what it cannot tell you

- **Read in full:** `orchestrator_agent.py`, `llm_executor.py`, `registry.py`, `model_tiers.py`, `api/orchestrate.py`, `council.py`, `api/council.py`, `memory/controller.py` (surface and the parts that matter here), `governance/audit.py`, `governance/kill_switch.py` (state half), `coo_review.py`, `base_constitution.py`. **Searched, not read in full:** `cross_validation.py`, `scoring.py`, `council_store.py`, the Prisma models.
- **Reference docs:** `AI Orchestration.docx` (source last modified 2026-11-18), `AI Orchestration for Memories.docx` and `Century Aqua AI -SaaS Development.docx`, read as extracted text. Line numbers (`L25`) refer to the extracted `AI Orchestration` text. **They are exports of chat discussions, not a specification**: the figures are illustrations, and they contradict each other (section 2.3).
- **Run, read-only:** the real classifier and planner on seven sample questions (in-memory only, no model, no database). Nothing else.
- **Not known from here:** the end-to-end latency of a decomposed run (no model call was made); Render's request timeout (the Council's own docstring says a session would time out a single request, with no figure); whether `claude-opus-5-5`, the id configured in `model_tiers.py`, is callable on your account (not probed); current vendor prices (none are in the code, and I have not asserted any).

## 1. Inventory of what exists

### 1.1 `orchestrator_agent.py` (403 lines): the planner

- **Plain code, synchronous, no model call.** `plan_orchestration(query, user_tier)` classifies, enforces tiers, checks Graphify egress, logs an estimate and returns a plan dict. The doc asks for a Haiku-based orchestrator (L71); what exists is keyword rules.
- **Classifier** (`_classify_by_type`, L116-164): first match wins, in order `code_edit`, `strategic`, `analytical`, `factual`. Each test is `any(word in query_lower ...)`, a **substring** test, not a word test.
- **Multi-agent plans today** exist for two query types only. `strategic` suggests `cao, cmo, coo, cto` (L137); `analytical` suggests `cao, coo` (L149). `enforce_tier_limits` (L190-246) then removes agents above the caller's tier. Run in memory against the real planner:

| Tier | Strategic plan's agents | Planner's estimate |
|---|---|---|
| enterprise | `cao, coo` (cmo and cto withheld) | 6,000 tokens, $0.015 |
| consultation | `cao, cmo, coo` (cto withheld) | 10,000 tokens, $0.025 |
| internal | `cao, cmo, coo, cto` | 10,800 tokens, $0.035 |
| free | refused, not downgraded (from the code and `test_orchestrator.py:56`; not re-run) | 0 |

- **No decomposition.** The plan has no sub-task and no per-agent instruction. `execution_plan` holds `agents_in_order`, `route`, `llm_inference`, `constraints` (`max_tool_rounds`, `max_output_tokens`, `max_retries: 2`) and `escalation_rules`.
- **Published but never enforced:** `required_approver` (`coo` for strategic) and `escalation_rules` are only labels in the plan. `max_tool_rounds` is set and never read (8 matches, all in this file). `max_output_tokens` is ignored by the executor, which uses each agent's registry cap.
- **`CostTracker`** (L266): an in-memory list per process (lost on restart, never trimmed). The estimate is the sum of `min(plan cap, agent cap)` tokens and a **flat price per agent**. `record_actual` replaces it. `status` is a closed `Literal` of seven values. `by_agent` is keyed by agent name.
- **The classifier misroutes, shown by running it** (type only; consultation tier unless noted):

| Question | Classified as |
|---|---|
| "Should we invest in RAS technology?" (doc Example 2, **enterprise**) | `factual`, so **Dr. Aqua** |
| "Improve platform retention by 20%" (doc Pattern 3) | `factual`, so Dr. Aqua |
| "Should we expand biofloc shrimp farming to Vietnam?" (doc Pattern 2) | `strategic` |
| "Assess viability of expanding to Vietnam over 5 years" (doc Example 3) | `strategic` |
| "Write a description of the 5-year strategic market plan" | **`code_edit`** ("descri**ption**" contains "script") |
| "What is the market viability of our barcode traceability product?" | **`code_edit`** ("bar**code**") |
| "Assess the viability of expanding; ... decode the market first" | **`code_edit`** |

### 1.2 `llm_executor.py` (399 lines): the executor

- **Flow** (`execute_plan`, L336-399): a refused, blocked or agentless plan returns at once with zero calls. Otherwise the kill state is read **once** (L362), then every agent runs in `asyncio.gather` (L365).
- **Each agent is independent.** Its only message is the **raw query** (L220), with its own registry cap (L202), its own retries (default 2, ceiling 5) and no knowledge of the others. `test_the_agents_really_run_independently_not_chained` pins this.
- **No timeout** wraps the API call (L228); only the SDK's default applies. The Council, by contrast, has per-call timeouts and a session deadline.
- **One model for every agent.** `select_model_tier` (L110) returns `haiku` for factual, chitchat and routing, else `sonnet`. `registry.model_tier` is **never read** outside `registry.py`. Thinking is `disabled` on Haiku and `between_tools` on Sonnet; **Opus has no entry, so it would get no thinking parameter** (L86-97). On the first live smoke run, thinking ate a Haiku cap; Opus is untested.
- **No tools, no RAG, no memory.** The executor calls the model directly with each agent's prompt (`app.prompts.{agent}_prompt` plus the constitution). It does **not** call the agents' own answer functions (`get_cao_answer` and friends), so an orchestrated "CAO" has no knowledge-base retrieval, which the CAO endpoint has.
- **Synthesis today** is a join (L379): `"## CAO Analysis\n..."` per agent, labelled and **not synthesised** (the module docstring says so at L7). A failed agent shows as `Agent failed after retries`. `test_llm_executor.py` (L225-228, L598 and the "no synthesis call" check) and `test_llm_executor_governance.py:275` pin this exact output.
- **Cost:** the registry's flat price **per API call** (L258), real token counts. No per-token price exists anywhere in `backend/app`.
- **Audit:** one `AgentAuditLog` row per agent via `audit.record_execution` (never raises, 5 s timeout). Its `executionMeta` carries `orchestration_id`, status, tokens, cost, attempts and `attempt_log`. The status set is closed: `success | failed | blocked_by_kill_switch`. Execution rows do not enter the agent's conversation buffer, and a failed or blocked run scores 0.
- **Endpoint:** `POST /api/orchestrate/execute` is synchronous, behind its own `INTERNAL_ORCHESTRATION_KEY` (503 when unset), 502 only if every agent failed. **No frontend file calls it.**

### 1.3 `registry.py` (97 lines): agent capabilities

| Agent | `min_tier` | `max_output_tokens` | Flat $/call | `model_tier` |
|---|---|---|---|---|
| `cao` | enterprise | 4000 | 0.01 | sonnet |
| `coo` | pro | 2000 | 0.005 | haiku |
| `cto` | **internal** | 800 | 0.01 | sonnet |
| `cmo` | **consultation** | 4000 | 0.01 | sonnet |
| `dr_aqua` (public) | free | 1000 | 0.001 | haiku |

- The registry is **code, not a database**, and its field is a **floor** (`min_tier`). The doc's registry sketch (L80-106) calls the field `max_tier`, and its values do not agree with each other: `dr_aqua` is `pro` (reads as a ceiling, matching Pattern 1's "Free -> Dr. Aqua"), `coo` is `all`, and the rest read as floors. Code has no ceiling concept.
- It holds **no capability descriptions** (the doc lists `biological_analysis`, `market_analysis`, ...), so nothing says which domain an agent covers. A decomposer would need that map.
- Each `answer_path` points at the agent's own answer function. The executor does not use it. Those functions accept `use_rag`, `audit`, `user_id`, `model_tier`, `memory` and `tools` (CMO: `images`; CTO: `reader`), and `coo_review.py` already calls `get_coo_result(..., audit=False, memory=False, tools=False)` as a precedent. I read the signatures, **not** the bodies.

### 1.4 The Council (`agents/council.py`, `api/council.py`): already built, not in the docs

A boardroom session for the same kind of question. **None of the three reference docs mentions it.**

| Phase 2/3 need | Council today |
|---|---|
| Parallel fan-out | Round 1: every participant answers at once; round 1b: each answers the others |
| Moderation, conflicts | COO chairs, builds a conflict matrix, rules hard-constraint vetoes, names missing CEO data |
| Synthesis | The CAO writes **exactly 2-3 options** with dissent; code rejects any other count |
| Quality gate | Mandatory COO red team per option (code rejects an option without a failure mode); confidence-collapse, drift and loop guards escalate to the CEO |
| Budget and time | `Budget` (16 calls, 80k input, 28k output tokens), a 240 s deadline, 3 concurrent sessions (in memory, per process) |
| Long runs | `POST` returns 202 and a background task; `CouncilSessionLog` row; a RUNNING row older than 5 minutes is reported FAILED |
| Audit | `CouncilSessionLog` and `CouncilTurnLog` (tokens per turn; **no dollar column**) |
| Tier gate | **None.** Internal key only; the caller or a keyword rule picks 2-4 seats |
| Kill switch | **None.** 0 mentions in `council.py` and `api/council.py` |
| Models | One fixed `COUNCIL_MODEL` (Sonnet) for every seat; compact role cards, no RAG, no tools |

It produces options for the CEO, not a unified report for a consultation client.

### 1.5 `memory/controller.py`: what it exposes, and what is reusable

| Exposes | Reusable here? |
|---|---|
| `mode()`: off, shadow or enforce; default shadow; a typo means shadow | **The pattern, yes.** A shadow mode for decomposition (compute and log the plan, run the old path) is cheap and measurable |
| `_log`: console line, then a best-effort `AdminAuditLog` write with a 2 s timeout and a 60 s breaker | **The pattern.** It is private and tied to memory target types, so copy the idea |
| Kill check in `memory_tools.switched_off` | Memory-specific wording. The right thing to reuse is the executor's `_killed_among` |
| `TIER_LEVELS` (a test pins that it equals the orchestrator's ladder) | Import the orchestrator's, do not add a fourth copy |
| `POLICY` table of thresholds in one place | The pattern, for decomposition and gate numbers |
| `salience`, `jaccard` | **No.** Surface heuristics; Jaccard cannot detect a contradiction |

**What it does not expose:** any request-scoped store, any cross-role read (memories are role-private), any awareness of the **end user's** tier (its read gate compares the *agent's* `min_tier`; its own comment says call sites carry no end-user tier), or any conflict arbitration (its docstring defers that to the NovaCode review). **It is the wrong home for a shared context store:** it holds durable lessons gated by a salience score, its vectors cannot be deleted, and writes need a role.

### 1.6 Kill switch, audit and cost facts that bear on the design

- **The kill state (`AgentState.killedAt`) is read in exactly two places:** `llm_executor._killed_among` and `memory_tools.switched_off` (found by searching every `killed_agents(` call in `backend/app`). It is **not** read by the Council, and **not** by the agents' own endpoints or answer functions: the "Kill switch (Clause 15)" comments in `api/cao.py`, `coo.py`, `cmo.py` and `cto.py` are about the *reset epoch* (a conversation reset), not `killedAt`. **So if a new pipeline calls `get_cao_answer` and friends instead of the executor's direct model call, nothing in that call checks the kill switch, and the pipeline must.** Fail-closed semantics to copy: an unreadable state blocks everything (8 s timeout).
- **Tier ladder:** `TIER_HIERARCHY` in `orchestrator_agent.py` (free 0, pro 1, enterprise 2, consultation 3, internal 4) is enforced at planning time only. The executor trusts the plan's agent list and does not re-check tiers, so a new stage that adds an agent must go through the same `enforce_tier_limits`, not around it.
- **Audit tables:** `AgentAuditLog` (a row per agent run; closed execution-status set; `executionMeta` is JSON), `AdminAuditLog` (`actorId`, `action`, `targetType`, `targetId`, `details` JSON; used by memory decisions, kill and restore), `CouncilSessionLog` and `CouncilTurnLog`. A new action in `AdminAuditLog` needs **no migration**; a new column does.
- **Cost:** flat per call, per agent, from the registry. No per-token price in the code, no dollar column in the Council tables. The doc's price table ($0.25, $3 and $15 per million tokens, L187-189) is **not in the repo** and is an illustration, so any dollar figure for synthesis would be invented unless you supply prices.
- **Models:** `model_tiers.py` maps haiku, sonnet and opus to model ids (opus defaults to `claude-opus-5-5`), overridable by environment variable. Nothing calls opus today.

## 2. What the reference docs say

Tags: **[ORCH]** = `AI Orchestration.docx` (line numbers are in its extracted text); **[MEM]** = `AI Orchestration for Memories.docx`; **[SAAS]** = `Century Aqua AI -SaaS Development.docx`. Quotes are short; the rest is paraphrase.

### 2.1 Pattern 2: Task Decomposition [ORCH L25-41]

The flow: a query is decomposed by the orchestrator into sub-tasks, each assigned to a specialist (the example: biological feasibility to the CAO, market demand to the CMO, operational workflow to the COO, technology infrastructure to the CTO). They run **in parallel**, a **Synthesizer** combines the outputs "into unified strategic report", a **Quality Gate** has the COO review before delivery, and then it goes to the user. The pattern is labelled "Tier 4 consultation work".

### 2.2 Pattern 3: Hierarchical Delegation [ORCH L42-55]

The CEO gives a directive (the example is "Improve platform retention by 20%"). The orchestrator assigns it to the relevant executives (CMO on churn, CAO on product gaps, COO on onboarding), each proposes solutions in its domain, **the orchestrator synthesizes** a unified strategy document, and the CEO reviews and approves. It is a different audience (the CEO, not a paying client) and a different trigger (a directive, not a customer question). **The orchestrator itself, not a separate synthesizer, does the synthesis here.**

### 2.3 Pattern 4: Self-Reflection and Refinement [ORCH L56-64]

Agent A answers, a **Critic Agent** evaluates, a good answer is delivered, a poor one goes back to Agent A with feedback, repeating "until quality threshold met (max 3 iterations)". It says the orchestrator "acts as a quality gate". **No quality threshold, scale or rubric is defined anywhere in the three docs.**

### 2.4 Roadmap, Phase 2 (Month 3-4) [ORCH L206-210]

- Build task decomposition logic (break complex queries into sub-tasks).
- Implement parallel execution for independent sub-tasks.
- Add shared context store.
- **Goal: enable Tier 4 consultation work.**

### 2.5 Roadmap, Phase 3 (Month 5-6) [ORCH L211-215]

- Build the synthesis layer (combine outputs from multiple agents).
- Implement quality gates (COO reviews before delivery).
- Add self-reflection (a critic agent evaluates outputs).
- Goal: deliver high-quality, multi-agent synthesized responses.

**Your brief and the roadmap differ:** you asked for decomposition *and* synthesis in this phase, while the roadmap puts synthesis, the COO gate and the critic in Phase 3. This design covers both, and the build can be cut at the seam (section 6).

### 2.6 What the docs say about the four components you named

| Component | Stated requirements | Where |
|---|---|---|
| **Task decomposition logic** | A tool `decompose_task`. In the Cline prompt: `decompose_task(query, agents) -> list of sub-tasks`. Output of the orchestrator is "which agents, what order, what parameters". Sub-tasks run "parallel or sequential" | ORCH L8, L68-76, L228 |
| **Shared context store** | "A memory layer that all agents can read/write": the **query context** (original query, tier, history), **intermediate results** (each agent's output), **synthesis state** ("how to combine results") and **cost tracking** (token spend per orchestration). A file `shared_context.py`, "All agents can read/write to this store". Also: share context "so they don't duplicate work" | ORCH L10, L113-118, L245-250 |
| **Synthesis layer** | A tool `synthesize_outputs(results) -> unified response`. A Synthesizer that combines "into unified report with citations". Opus for synthesis (model tiering) | ORCH L76, L177, L229 |
| **Quality gates** | "COO reviews before delivery" for strategic work; "COO reviews, CEO (you) approves" for the full boardroom; the COO's registry capabilities include `quality_review`. A critic agent with up to 3 iterations | ORCH L38, L152, L172, L213-214 |

Also stated: a **Task Queue** with a priority queue, parallel execution, **dependency tracking** and timeout handling (L107-112, L238-244); **failure handling** ("if one agent fails, reroute or retry", L12); and **cost optimization** (early termination on a confidence score, plan caching, batching; L184-199).

### 2.7 Where the docs are silent, inconsistent or illustrative

1. **Tier names disagree.** "Tier 4" is the Consultation tier in [SAAS] and [ORCH], but the code's ladder has five tiers (free 0 ... consultation 3, internal 4), and the doc's Pattern 1 maps Consultation to "CAO + CMO + COO" while its Example 3 adds the CTO. In the code, "consultation" is level **3**, not 4.
2. **The agent list for the same tier differs inside [ORCH]:** Pattern 1 says CAO + CMO + COO; Pattern 2 and Example 3 say all four.
3. **Sequential vs parallel:** Pattern 2 and Example 3 say parallel; the roadmap and the task-queue section also mention dependency tracking. Nothing in the examples has a dependency (every agent works from the same question).
4. **No quality threshold.** Early termination cites "90% confidence" for a *Dr. Aqua* answer; the critic loop cites an undefined "quality threshold".
5. **Sizes are illustrations:** "50-page strategic report", "~50,000 tokens", "$10,000-50,000 consultation fee", "95%+ margin". The [SAAS] doc says a "50-page strategic report" in "PDF, presentations, executive summaries"; no spec for the format exists.
6. **No spec for conflicts.** The docs never say what the synthesizer does when two agents disagree, or how a "citation" is to be checked.
7. **The docs predate the Council.** None mentions it (0 hits for council in all three).

## 3. Gap analysis

### 3.1 Requirement, current state, gap

| # | Requirement (source) | Current state | Gap |
|---|---|---|---|
| 1 | Decompose a complex query into sub-tasks (ORCH L8, L75, L207) | None. Zero matches for decompose, subtask or shared_context in `backend/app`. Every agent gets the **same raw query** | **Whole feature.** Also needs a domain map (the registry has none) |
| 2 | Parallel execution of independent sub-tasks (L110, L208) | **Exists.** `asyncio.gather` over agents (`llm_executor` L365), one failure never stops the rest | Small: it runs identical queries, not distinct sub-tasks. Reusable as-is |
| 3 | Task queue: priority, dependencies, timeouts (L107-112, L238-244) | None. The executor has **no timeout** on its API call; the Council has per-call timeouts and a session deadline | Dependencies and priorities are **not needed** by any example in the docs (section 2.7, point 3). Timeouts are needed |
| 4 | Shared context store: query context, intermediate results, synthesis state, cost (L113-118) | None. Nearest: the Council's in-memory `Session` object (per run, per process), and each agent's private `AgentState` history | **Whole feature.** The memory controller is not a home for it (section 1.5) |
| 5 | Synthesis layer with citations (L76, L177, L212) | A **join** with `## AGENT Analysis` headings, deliberately "not synthesised", pinned by tests. The Council has a CAO synthesis, but of 2-3 options | **Whole feature**, plus a **conflict** with the pinned join (section 3.3) |
| 6 | Quality gate: COO reviews before delivery (L38, L152, L213) | `required_approver: coo` is published in the plan and **enforced by nothing**. `coo_review.py` is a COO gate for a different object (a safe-to-implement task). The Council has a COO red team | **Whole feature** for this object. The *pattern* in `coo_review` (three layers, strict JSON, fail closed) is reusable |
| 7 | CEO approves before delivery (L172) | Approval flows exist for an *executive's own request or recommendation* (for example the CTO and CMO requests stored on `AgentAuditLog.authorizationRequest`, and `/api/authorization/{id}/approve`). Nothing for an orchestration's output | A defined hold state and an approval path |
| 8 | Self-reflection: a critic, up to 3 iterations (L56-64, L214) | None. Nearest: `cross_validation` (one reviewer, a verdict, no loop) and `scoring.py` (regex surface checks; its own schema comment calls it "NOT a real evaluation") | **Whole feature**, and **no quality threshold exists to loop against** (section 2.3) |
| 9 | Cost tracking per orchestration, including synthesis (L118) | `CostTracker`: in memory, lost on restart; a flat price per call from the registry; `by_agent` is a free-form dict; `status` is a closed set of seven | A stage ledger. Dollar figures for a long synthesis would be understated by a flat price |
| 10 | Model tiering: Haiku route, Sonnet reason, **Opus synthesise** (L121, L186-189) | The executor picks Haiku or Sonnet **by query type**; `registry.model_tier` is unused; Opus has no thinking setting and has never been called | Opus is unverified (id, access, thinking parameter) |
| 11 | Failure handling: retry **or reroute** (L12) | Retry exists (per agent, ceiling 5). Reroute does not | A rule for a failed or killed domain agent. Rerouting to another agent would answer outside its domain, so I propose to **report the gap instead** |
| 12 | Orchestrator is a Haiku model with tools `decompose_task` and `synthesize_outputs` (L67-76) | The planner is **keyword rules in plain code**, no model call | Not required for correctness. Decision 6 |
| 13 | Early termination, plan caching, batching (L184-199) | None | **Out of scope** (roadmap Phase 4) |
| 14 | A run that takes minutes | `/api/orchestrate/execute` is synchronous. The Council is a 202 plus background task plus a database row, because its authors said a session would time out one request | Whether this needs the async pattern (decision 4) |

### 3.2 Things the docs assume that do not exist

1. **Agent capability descriptions** (`biological_analysis`, `market_analysis`, ...): the registry has none.
2. **A critic agent and a quality threshold:** neither exists or is defined.
3. **Opus access:** `model_tiers` names a default id, nothing has called it, and it has no thinking entry.
4. **Per-token prices:** none in the repo. The doc's table is an illustration.
5. **A "history" in the query context** (L115): the planner and `/execute` take only a query and a tier. There is no conversation or user history on this path.
6. **"Pro -> Dr. Aqua + Episodic Memory"** (Pattern 1, "what you already have"): the executor offers no memory or tools, and the memory controller's tier gate compares the *agent's* tier, not the user's.
7. **A "CEO approves" step for client deliverables:** nothing exists, and it is not clear who "the CEO" is when the requester is a paying client (decision 8).
8. **The tool-calling orchestrator** (`classify_query_type`, `select_agents`, ...): the planner has the equivalents as plain functions (`classify_query`, `enforce_tier_limits`), not as model tools, and no function with the doc's names exists.

### 3.3 Where a doc requirement conflicts with something already built

Each is flagged, not resolved. The "I would" column is a proposal for you to accept or change.

| # | Doc says | Already built | Conflict | I would |
|---|---|---|---|---|
| C1 | **Tier-4 plan has all four agents** (Pattern 2, Example 3); enterprise gets CAO + CMO + COO (Example 2) | Tier caps in the registry: **CTO is `internal`-only, CMO `consultation`-only**. Enforced in `enforce_tier_limits`; `test_orchestrator.py` and `test_orchestrator_e2e.py` pin it (the e2e suite asserts consultation gets no CTO) | The doc's own examples cannot be produced for the tier they name: a **consultation** user never reaches the CTO, an **enterprise** user never reaches the CMO | **Keep the caps.** A decomposition covers only the domains whose agent the tier may reach, and the report **says which domains were not covered and why** (a gap, never a silent omission). Decision 2 asks whether to raise the CTO's tier |
| C2 | A synthesizer that combines outputs into one report | The executor's response is a **labelled join, deliberately "not synthesised"**, pinned by `test_llm_executor.py` (L225-228, L598, "no synthesis call", L257) and `test_llm_executor_governance.py:275` | Changing `execute_plan`'s output breaks about 5 assertions and changes what any caller reads | **Do not touch `execute_plan`.** Add a separate path (section 4.1) |
| C3 | Parallel agents all "work simultaneously" on sub-tasks | `test_the_agents_really_run_independently_not_chained` asserts every agent's only message is the **raw query** | A sub-task prompt is not the raw query | Same: separate path. The old tests keep describing the old path |
| C4 | A shared store that "all agents can read/write" | Memory is **role-private** by design (the controller and `memory_tools` scope reads by role); the constitution gives agents **no agency** over anything (Clause 0) | An agent writing into a store another agent reads is an agent-to-agent channel with no human in it | **The orchestrator, in code, is the only writer.** Agents get a prompt built from the store, and have no write tool. The store is request-scoped and is **not** the memory controller |
| C5 | "Cost tracking" in the store; Opus for synthesis ($15/M tokens) | Flat price per call; no per-token price; `CostTracker` is in memory; Opus has never run | A flat price makes a long synthesis look as cheap as a one-line routing call, and a dollar ceiling cannot be enforced honestly | **Enforce a call and token ceiling** (those are real), report cost **with its basis stated**, and treat a dollar ceiling as a decision (6) |
| C6 | COO reviews before delivery | **`required_approver: coo` is published and enforced by nothing**, and the COO is `haiku` at **2,000** output tokens | The gate the doc wants does not exist yet, and a Haiku COO with a 2,000-token cap reviewing a long, multi-domain report is a weak reviewer | Code gates first (checkable facts), the COO second, fail closed. Be explicit that **a COO verdict is a model's opinion** (the `coo_review.py` docstring says the same of itself) |
| C7 | A 50-page report (~50,000 tokens) | Agent caps total **10,800** output tokens (CAO 4000, COO 2000, CTO 800, CMO 4000); the Council's `CHAIR_MAX_TOKENS` is 1,200 | The report size in the doc cannot be produced under the current caps, and raising a cap is a change to the registry that the executor and its tests depend on | **Do not raise caps.** The first deliverable is a structured memo that fits in them. Decision 5 asks what the deliverable is |
| C8 | The consultation flow | **The Council already exists** and covers parallel turns, moderation, synthesis, a red team, budgets and audit (section 1.4) | Two parallel boardroom machines would drift: two budgets, two audit shapes, two definitions of "synthesis" | Decision 1 |
| C9 | The orchestrator runs the agents | **The kill switch is read once in the executor** and **never** in the Council or the agents' own answer functions | A multi-stage pipeline that reads it once at the start can run a stage for an agent killed mid-run | **Re-read before every stage that makes a model call**, fail closed (section 4.6) |
| C10 | Shared context holds "history" and the user's tier | The memory controller's own comment says call sites carry **no end-user tier**; the planner takes a tier and no history | The store would hold the user's tier, and the controller still cannot see it | The store carries the tier; **the memory controller is not involved** in this path (see 4.2) |
| C11 | Strategic work is detected by the planner | **The classifier is substring-based** and misroutes strategic questions containing "script", "code", "bug", "prompt" or "comment" to `code_edit` (section 1.1) | Decomposition only triggers on `strategic`, so a real strategic question can silently not decompose | Fix as a small, separate, test-first change **before** relying on it (decision 7). It changes routing for existing queries, so it is not free |
| C12 | `max_tool_rounds`, `required_approver` and `escalation_rules` are in every plan | None is read by the executor | The plan advertises limits nothing enforces. A reader of a decomposed plan would assume the gate is live | Say so in the plan's own fields; enforce what the new path enforces |

## 4. Proposed design

Everything below is a **proposal**. Where a choice is yours, it is marked **(Decision n)** and listed in section 5. Nothing here has been built.

### 4.1 Where decomposition fits: a separate path beside the executor

Two real options:

| | A. Inside `plan_orchestration` (planning phase) | B. A separate module and entry point (recommended) |
|---|---|---|
| Shape | The plan gains a `subtasks` list; `execute_plan` runs them | New modules under `app/orchestration/`; `plan_orchestration` and `execute_plan` stay as they are |
| Existing tests | `execute_plan` would have to send different prompts and return a different `response`, which breaks the join and "independent, raw query" assertions (C2, C3) | **Untouched.** The old tests keep describing the old path |
| Rollback | A flag inside shared code | The flag guards a new endpoint; off means the new code never runs |
| Cost | The planner is sync and model-free; adding a model step there changes its character | The planner stays model-free; the new path owns its model calls |

**Recommendation: B.** A strategic plan from the existing planner is the *input*: its `agents_in_order` (already tier-filtered) is the only set of agents the new path may use. It never adds an agent the tier cannot reach.

Proposed files (names are suggestions):

| File | Job | Model call? |
|---|---|---|
| `decomposer.py` | Domain map and sub-task builder (4.2) | No (v1) |
| `consult_context.py` | The request-scoped store and the stage ledger (4.3) | No |
| `synthesizer.py` | Builds the synthesis prompt, parses and checks the result (4.4) | One |
| `quality_gate.py` | Code checks, then the COO review (4.5) | One |
| `consultation.py` | The pipeline: decompose, run, synthesise, gate, report; budget; per-stage kill checks; audit | Calls the above |
| `api/consult.py` | `POST /api/orchestrate/consult`, behind the orchestration key (503 when unset) and a mode flag (4.9) | n/a |

**Reuse, not rewrite.** `llm_executor.run_agent` already does one agent call with retries, thinking settings, token counts and the flat cost. `_killed_among` is the fail-closed kill read. `_run_governed` and `_audit` write the per-agent audit row. Those last three are underscore-private, so either the new path imports them and a test pins their signatures, or a small **additive** change makes public aliases (the old behaviour and tests unchanged). I lean to the second, as one tiny reviewed edit (Decision 14).

### 4.2 Decomposition logic

**Proposal: deterministic in v1.** For a `strategic` plan, one sub-task per agent in the plan, each with a fixed domain brief from a table in code:

| Agent | Domain brief (what its sub-task asks) | Source |
|---|---|---|
| `cao` | Biological and technical feasibility, risks, evidence | ORCH L29, L167 |
| `cmo` | Market demand, competition, pricing | ORCH L30, L168 |
| `coo` | Operational workflow, supply chain, regulatory compliance | ORCH L31, L169 |
| `cto` | Technology infrastructure, data requirements | ORCH L32, L170 |

- **The sub-task prompt** = the domain brief + the user's question wrapped as data (the Council's `<<<QUESTION ... QUESTION>>>` convention) + shared rules (be concise, state confidence, name assumptions and missing data). The agent's own system prompt and the constitution apply as today.
- **Parallel**, with `asyncio.gather` as the executor does. **No dependencies in v1:** none of the doc's examples has one, so the task queue (priorities, dependency tracking) is not built. A sequential stage can be added later without changing the store.
- **Why not a model decomposer:** the doc's own decomposition is a fixed four-domain template. A model adds a call, a cost, an injection surface (the question is untrusted text) and nondeterminism, for a gain I cannot measure from here. **Option for Decision 3:** a Haiku call that may only *choose or drop* from the table (never invent a sub-task or an agent), so a pure market question does not get a biology memo. The cost of the deterministic version is exactly that: **every reachable domain is asked, relevant or not.**
- **Gaps are first-class.** A domain whose agent the tier cannot reach (C1), or which is killed, or whose call failed, is recorded as a **gap with a reason**, and the report must say so. There is **no rerouting** to another agent (it would answer outside its domain; gap row 11).
- **A minimum of 2 covered domains**, else the path declines and the caller gets the existing `execute_plan` result. One agent is not a decomposition.
- **Safe defaults in one policy table** (as the memory controller does): which query types decompose (`strategic` only), the minimum domains, and every cap.

### 4.3 Shared context store

**Request-scoped, in memory, written only by the orchestrator's code, snapshotted to the audit log.** A dataclass (like the Council's `Session`), not a table.

| Section | Holds | Written by | Read by |
|---|---|---|---|
| `query` | The question (wrapped as data), the user's tier, the orchestration id | Pipeline, once | Every prompt builder |
| `plan` | The planner's plan (agents, risk, required approver) | Pipeline, once | Gate |
| `subtasks` | Per sub-task: agent, domain, status (`completed`, `failed`, `blocked_by_kill_switch`, `not_run`), text (clipped), tokens, audit id | Pipeline, as each finishes | Synthesizer, gate |
| `gaps` | Domain and reason (tier, killed, failed, budget) | Pipeline | Synthesizer (must state them), report |
| `ledger` | Every model call: stage, agent, model, input, output and thinking tokens, flat cost | Pipeline | Report, budget, cost tracker |
| `synthesis` | The parsed synthesis and which agent wrote it | Synthesizer | Gate |
| `gate` | Code findings and the COO verdict | Gate | Report |

- **Agents cannot write to it** (C4). They receive a prompt built *from* it. There is no agent-to-agent channel, and no agent output is ever treated as an instruction: another agent's text goes only inside delimited data blocks, as the Council does with its turns.
- **In memory, because** it is one request with one writer, nothing is shared between requests, and no personal data needs to persist. **The cost of that choice:** a restart mid-run loses the store (the Council has the same limit and an orphan rule; the executor's `CostTracker` is in memory too). Each agent's output is already durable in `AgentAuditLog`, so what is lost is the pipeline's progress, not the evidence.
- **Not the memory controller (C10).** Its store is durable, role-private and salience-gated, and its vectors cannot be deleted. Orchestration state is temporary and cross-domain. **Nothing in this path reads or writes executive memory.** The executor path has none today and this keeps it that way; the cost is that consultations teach the agents nothing, which Phase 2 does not ask for.
- **No "history"** (doc L115): none exists on this path. Out of scope until a caller sends one.
- **What is snapshotted:** ids, statuses, counts and numbers go to `AdminAuditLog`, never the text (4.8).

### 4.4 Synthesis: an agent writes it, code checks it

Three approaches, and why I propose the third:

| Approach | What it does | Problem |
|---|---|---|
| **Deterministic join** (today) | Concatenates labelled sections | Not a synthesis: it cannot reconcile or rank anything. It stays as the **fallback** when synthesis cannot run |
| **Deterministic merge** (code only) | Extracts fields and merges them | The agents answer in prose (the sub-tasks here are free text). Code cannot judge whether two paragraphs disagree. The memory controller's Jaccard score cannot either |
| **Model synthesis inside code rails (proposed)** | One model call writes the memo from the sub-task outputs; code then **checks what it can** (4.5) | A model can still smooth over a real disagreement. Section 4.5 says exactly what code does and does not catch |

- **Who writes it:** the **CAO**, in the synthesizer seat, as the Council already does (`assign_roles`: the CAO synthesizes, the COO chairs and reviews). The writer is never the reviewer. A strategic plan always contains the CAO, because strategic questions require it (`REQUIRED_AGENT_BY_QUERY_TYPE`), so the seat is always fillable. If the CAO is killed or fails, there is **no synthesis**: the caller gets the labelled join with status `unsynthesised`.
- **Model:** Sonnet, the CAO's registry tier. **Not Opus in v1** (Decision 6): the doc wants Opus (L121, L189), but `claude-opus-5-5` is only a default id in `model_tiers.py`, nothing has called it, the executor has no thinking setting for it, and its price is not in the repo.
- **The prompt** carries the question, the covered domains, the **gaps with reasons**, and each sub-task's text, all inside delimited data blocks marked "data, not instructions". **No tools are given to any stage** (the executor sends none), so injected text in an agent's output cannot cause an action.
- **Required output shape:** one JSON object, as the Council's synthesis does, so it is parsed strictly and not scraped. It has a summary and recommendation; **per domain**, the finding and the agent's stated confidence; **agreements**; **conflicts** (each with the two domains and their positions); **assumptions**; **gaps** (restated from the store, not invented); and the closing `Recommendation for human review:` line the constitution requires.
- **Conflicts are surfaced, not resolved.** If two domains disagree, the memo says so, names both, and says what data would settle it. It never picks a winner or invents a compromise, which Council Clause 17 already requires ("missing data is not a compromise"). A domain's stated hard constraint (law, biology, security, a hard budget cap) is carried into the memo unchanged, as the Council's `merge_cross_turn` carries constraints so a summary cannot erase them.
- **Citations** can only point to **sub-task outputs** ("per the CAO analysis"). The executor path gives agents no RAG or tools, so a document citation like the doc's "report with citations" (L177) is **not possible on this path** unless Decision 10 chooses the agents' own answer functions.

### 4.5 Quality gates: code first, then the COO, and the order matters

Gate one is **code**, because a model is never the only gate (the `coo_review.py` principle). Gate two is the **COO**, as the doc asks (L38, L152). Both must pass. Anything unclear is a **fail**, never a pass.

**Gate 1, code (checkable facts only):**

| Check | How |
|---|---|
| The JSON parses and has every required field | Strict parse, as `council.validate_options` does |
| Every **completed** domain appears; **no domain appears that did not complete** | Set comparison against the store |
| **Every gap is restated** (domain and reason) | Set comparison |
| **No new numbers** | Every figure in the memo (digits with a unit, a percentage, a currency amount) must appear in at least one sub-task output. A number the agents never wrote is a fail. **Limit:** it does not catch a *wrong* use of a real number, and a number rewritten as words slips past |
| Confidence is consistent | The memo's overall confidence (via `scoring.extract_confidence`) may not exceed the **highest** domain confidence. If any domain stated below 60%, the memo must open with `Recommendation for CEO review:` (Clause 11, already scored by `scoring.py`). The 60 comes from the constitution; the "may not exceed" rule is **mine and provisional** |
| No claim of having acted | `scoring.claims_action` (Clause 0) |
| The closing "Recommendation for human review:" line | `scoring.score_response` against `REVIEW_THRESHOLD` (70). **A surface check:** the schema's own comment calls it "NOT a real evaluation" |
| It was not cut off | A `max_tokens` stop reason is a fail, as the executor already treats it |

**Gate 2, the COO review.** A strict-JSON verdict in the shape of `coo_review.py`: each question has `ok` and a one-sentence reason, approval needs every question ok **and** an explicit `approve: true`, and an empty, malformed or timed-out reply is a decline. The questions (provisional): does the memo **represent every domain's position fairly**; **are real conflicts stated rather than smoothed over**; **is anything stated more confidently than the domains stated it**; **does it stay within what the sub-task outputs support**. The COO sees the sub-task texts and the memo, **not** the code gate's verdict, so its judgement is independent.

- **What this cannot do:** the COO is a model, and here it is **Haiku with a 2,000-token cap** (the registry's `model_tier` and `max_output_tokens`), reading a memo built from three or four long analyses. On the real smoke run the COO's own analysis already hit that cap and retried (smoke notes, discrepancy 2). A weak reviewer is the realistic risk (C6). **Option in Decision 6:** run the gate on Sonnet. The COO can be wrong or persuaded, and a clean verdict is **not** evidence the memo is right.
- **On a fail:** **one** bounded revision (the synthesizer is given the failed checks and the COO's reasons and writes once more), then re-gate. If it still fails, the memo is **held**, not delivered (4.6). The doc's critic loop allows 3 iterations (L63) and the Council allows 2 revisions. **I propose 1 in v1**, because each loop is a Sonnet call plus a gate call and **no quality threshold is defined to loop against** (section 2.3). It is a one-number setting (Decision 11).
- **Self-reflection (Pattern 4, a separate critic agent)** is **not** in v1: it duplicates the COO gate, adds a third reviewer with no defined standard, and is a roadmap Phase 3 item.

### 4.6 Integration with the orchestrator and executor, and the rules that hold on every stage

**Flow of `POST /api/orchestrate/consult` (proposed):**

1. Key check first (`INTERNAL_ORCHESTRATION_KEY`, 503 when unset), exactly as `/execute` does, so an unauthenticated caller can never cause a model call.
2. `oa.orchestrator.plan_orchestration(query, tier)`, unchanged. A plan that is refused, blocked, not `strategic`, or whose `required_approver` is `ceo` (a destructive phrase) is **declined with its reason and zero model calls**. That last rule enforces something the plan only advertises today (C12): a CEO-gated request is not run on a COO's say-so.
3. Build sub-tasks from the plan's agents (4.2). Fewer than two covered domains: decline.
4. **Kill check, then run the sub-tasks in parallel** with `run_agent`, each audited like an executor run.
5. **Kill check, then synthesis** (CAO). **Kill check, then gate 1 (code), then the COO gate.** One revision at most, with a kill check before it.
6. Report: the memo, per-domain status, gaps, the gate result and the ledger. Delivered, or held (4.8).

**What does not change:** `plan_orchestration`, `classify_query`, `enforce_tier_limits`, `execute_plan`, `run_agent`, the registry, and `/api/orchestrate/execute`. Their tests keep passing as they are. The new code only imports them.

**Kill switch (C9).** The executor reads it once. This path **re-reads it before every stage that makes a model call**, with the same rules as `_killed_among`: asked through `kill_switch.killed_agents`, an 8 s timeout, and **an unreadable state means every agent is blocked**. Each case is a rule:

| Who is killed, and when | What happens |
|---|---|
| A domain agent, before its sub-task | A gap `blocked_by_kill_switch`: no call, no cost |
| The CAO, before synthesis | No synthesis. The caller gets the labelled join, status `unsynthesised` |
| The COO, before the gate | **No gate means no delivery**: the memo is held |
| Anyone, mid-call | The call in flight finishes (as in the executor today) and its output is kept, but no later stage uses that agent |
| The state cannot be read | Every remaining stage is blocked (fail closed) |

**Tier caps (C1).** The path never widens the plan. It uses only the plan's agents, so a consultation user gets no CTO and an enterprise user no CMO. The synthesizer (CAO) and the gate (COO) are always reachable once a strategic plan exists: the CAO is the required agent and needs `enterprise`, and the COO needs `pro`. One consequence: at **enterprise** the plan is just CAO + COO, so the COO writes a domain analysis **and** reviews the memo. The Council has the same overlap when only those two sit. The proposal accepts it and records it in the report. (Free and pro users are already refused for strategic questions, because the CAO needs enterprise.)

**Budget and time (the executor has neither).** Each stage reserves a call before it is made, as the Council's `Budget` does, and the path stops with a clear reason instead of overspending. **The Council's numbers do not fit.** From the real smoke run, three agents alone used 27,414 input and 7,634 output tokens. Adding synthesis, a gate (the COO's own ~5,000-token prompt plus the memo and the sub-task texts) and one revision gives **roughly 55,000 to 90,000 input tokens. That is my estimate, not a measurement.** Provisional ceilings: **20 calls, 120,000 input tokens, 30,000 output tokens, and a deadline**, all in one policy table, to be calibrated on real runs (Decision 12). Every stage gets a `wait_for` timeout. A call that times out may still be billed, so the ledger records it as `timed_out` with the tokens unknown, not as zero.

**Prompt size (measured as characters divided by 4).** The executor's system prompts are about 3,800 tokens (CAO), 5,100 (COO), 4,800 (CTO) and 5,800 (CMO). Four parallel sub-tasks therefore cost about 20,000 input tokens before the question is added. The Council's compact CAO prompt is about 1,650. That is the price of using the agents' full prompts, and part of Decision 10.

**One more fact from that measurement:** the executor's prompts for the CAO, CMO, COO and CTO do **not** tell the model to answer in JSON (I checked for the phrase and for `reasoning_chain`). The CAO and COO get their JSON format from their own agent modules, which the executor does not use. So on this path each domain answers in **prose**, which is what 4.4 assumes.

**Duration and delivery (Decision 4).** What is on record: the three-agent run took 29.8 s (smoke notes); the Council's notes say one call can take 50 to 70 s and a whole session would time out a single request; the CMO notes say the console allows 170 s. Sub-tasks run in parallel (about the slowest one), then synthesis, then the gate, then possibly a revision and a second gate. **My estimate is 70 to 130 s with no revision and up to about 240 s with one. I have not measured it, and Render's request limit is not stated anywhere I read.** Options: **(a)** keep it synchronous with a hard deadline well under the platform limit, falling back to the labelled join; **(b)** the Council's pattern, a 202 and a background task, which needs somewhere durable for the result, so **a new table and a migration**. I recommend measuring one real run first, and building (a) unless it is routinely over about 100 s.

### 4.7 Cost tracking

- **A stage ledger in the store (4.3):** one entry per model call with stage (`subtask`, `synthesis`, `revision`, `gate`), agent, model, input, output and thinking tokens, attempts, and status (`ok`, `failed`, `timed_out`, `blocked`). Totals are sums of the ledger, never a separate counter that can drift.
- **Dollars use the registry's flat price per call**, exactly as the executor does, and the report **says so**: "flat registry price per call, not token pricing". For a long synthesis that understates the real cost. **I will not invent a dollar figure for synthesis** (C5). Decision 6 asks whether to add per-token prices to the registry.
- **`CostTracker` stays the system of record for the orchestration**, by `orchestration_id`: the plan is already logged there, and the path calls `record_actual` once at the end with the totals and a `by_agent` map that adds the stage rows. The `status` field is a closed set of seven, so a held memo is recorded as `completed` or `partial`, with the hold shown in the report and the audit. A new status would touch a shared model and its tests.
- **Ceilings are enforced in code before each call** (4.6), so cost cannot silently exceed the budget. A stage refused for budget is a gap, not an error.
- **Restart behaviour:** `CostTracker` is in memory and resets on restart (the smoke notes record this). The durable cost record is the audit rows' `executionMeta.cost_usd` and the new `AdminAuditLog` summary (4.8), which is why the summary carries the totals.

### 4.8 Audit logging

**No migration and no new column.** Everything uses existing tables.

| What | Where | Content |
|---|---|---|
| Each sub-task, and the synthesis and revision calls | `AgentAuditLog`, through `audit.record_execution` | The same `executionMeta` as an executor run, with the **same `orchestration_id`**, so one orchestration's rows join. The `status` set is closed (`success`, `failed`, `blocked_by_kill_switch`), so a stage fits one of those and the stage name goes in an added key, not a new status. The response column holds the model's text, as it does today, clipped at 20,000 characters |
| The COO's gate verdict | `AgentAuditLog`, agent `coo`, same `orchestration_id` | Verdict and reasons (clipped). Scored 0 when it failed, like any failed execution |
| The pipeline's decisions | `AdminAuditLog`, action `consultation_run`, one row per run, best-effort with the memory controller's 2 s timeout and 60 s breaker pattern | **Ids, statuses, counts and numbers, never text:** orchestration id, user tier, agents planned and covered, gaps and reasons, stages run, calls, tokens in and out, flat cost, code-gate findings by name, the COO verdict, the revision count, the final status (`delivered`, `held`, `unsynthesised`, `declined`, `failed`) and the reason |

- **The question and the memo text never go into `AdminAuditLog`.** The executor keeps a 50-character preview in `executionMeta`, and the full texts live in `AgentAuditLog` only, as they do for every run today.
- **Audit is non-blocking** (5 s timeout, never raises), exactly as the executor treats it, **with one exception:** a memo is **not delivered unless its summary row was written**, because a delivery with no record would defeat the accountability the audit exists for. If the write fails, the memo is held and the failure is reported. This is stricter than the executor, and it is a Decision (13).
- **Reuse:** sub-tasks run through the executor's own governed runner, so the per-agent audit rows, kill statuses and flat costs come out identical to an executor run, and any screen that reads `AgentAuditLog` shows them unchanged. A new `AdminAuditLog` action is shown by no existing screen that I know of. **I did not check whether the frontend filters that table by a fixed list of actions**, so I do not know that an unknown action is harmless.

**Held memos and CEO approval (Decision 8).** A memo that fails a gate, or whose COO could not run, is **held**: the response says `held`, gives the reasons and the labelled join of the raw analyses, and **does not present a memo as final.** For the doc's "CEO approves before delivery" (L172) I need to know **who approves** a client's report before designing a path. The requester is a paying client, not the CEO, and **the only approval flows that exist are for an executive's own requests, not for an output.** v1 proposes a `held` state only, with no approval endpoint, and a person reviews held rows by hand. A real approval flow is a separate decision.

### 4.9 Rollout and safety

- **A mode setting, off by default**, in the memory controller's style: `CONSULT_MODE` = `off` (default: the endpoint answers 503 and **nothing else changes**), `shadow` (decompose and **log the plan only**, with no model call for sub-tasks, so it costs nothing and shows what *would* be asked) or `on`. A typo means `off`, never `on`. **This is the opposite default from the memory controller** (a typo there means shadow), because here a typo that switched it on would spend money.
- **Its own key:** reuse `INTERNAL_ORCHESTRATION_KEY` (one new endpoint, same trust boundary), or add `INTERNAL_CONSULT_KEY`, since this endpoint spends far more per call. I lean to the new key (Decision 9). A new key is a `render.yaml` addition, and that file has a test comparing production and staging.
- **Render:** a mode setting and a key would go in `render.yaml` on both services. I have not touched it.
- **Staging first**, in `shadow`, then `on` on staging only, with real runs to calibrate the budget, the timing and the gates, before production.
- **No frontend** in v1: nothing calls `/api/orchestrate` today, so there is no screen to change.

## 5. Decisions I need from you

Each has my recommendation. Nothing is built until you answer 1 to 6 at least; the rest have safe defaults I will use if you say "your call".

| # | Decision | Options | My recommendation, and the cost of it |
|---|---|---|---|
| **1** | **How does this relate to the Council?** It already does Tier-4-style multi-agent work (section 1.4), and the docs do not know it exists | (a) **Separate path**, as designed here. (b) **Extend the Council**: add a client-report output and a tier gate to it. (c) **Do not build; use the Council** for strategic work and only fix the classifier and the join | **(a)**. The Council answers a different question (2-3 options for the CEO, internal only, no tier gate, no kill check) and its protocol is pinned by 90 tests in `test_council_protocol.py` (I did not work out how many a change would break). **Cost:** two boardroom machines with different budgets and audit shapes. If the answer is (c), most of this document is unneeded |
| **2** | **Tier caps.** The doc's examples need the CTO at consultation and the CMO at enterprise; the code says CTO internal, CMO consultation | (a) **Keep the caps**; the report names uncovered domains. (b) Lower the CTO to `consultation`. (c) Lower the CMO to `enterprise` | **(a)**. Caps are a business and safety rule, not mine to move. **Cost:** a consultation client gets no technology analysis, which the SaaS doc lists as part of Tier 4. Changing a tier moves existing tests and the memory controller's tier comparison |
| **3** | **Decomposer** | (a) **Deterministic**: every reachable domain gets its fixed brief. (b) A Haiku call that may only choose or drop from that table | **(a)** for v1. **Cost:** a narrow question still asks every domain. (b) adds a call, an injection surface and nondeterminism |
| **4** | **Synchronous or background** | (a) **Synchronous with a hard deadline**, falling back to the labelled join. (b) **202 plus a background task** like the Council | **Measure one real run, then (a)** unless it is over about 100 s. (b) needs a table, a migration and polling, and I do not know Render's request limit |
| **5** | **What is the deliverable?** The doc says a 50-page report; caps allow about 10,800 output tokens in all | (a) A **structured memo** that fits the caps. (b) Raise caps for this path (a separate setting, not the registry). (c) A multi-part report built section by section | **(a)**. **Cost:** it is not the product the SaaS doc describes. (b) and (c) are possible but multiply the cost and the review surface, and I would need a size target |
| **6** | **Models and prices:** Opus for synthesis? A stronger COO gate? Per-token prices? | (a) **Sonnet for synthesis and the gate; no per-token prices**; report flat cost, labelled. (b) Opus for synthesis (needs a probe that the id works and a thinking setting). (c) Add per-token prices to the registry so cost is honest | **(a) for v1**, then (c) when you give me the prices. **Cost:** the gate is stronger than a Haiku COO, but the dollar figures stay approximate. I will not guess prices |
| **7** | **Fix the classifier first?** It sends strategic questions containing "script", "code", "bug", "prompt" or "comment" to `code_edit` (section 1.1) | (a) **Yes: a small test-first change** to whole-word matching, **before** this work. (b) Later. (c) Never | **(a).** **Cost:** it changes routing for existing queries (a "descriptions" question stops being a code edit), so it needs its own review, and existing classifier tests may pin the old behaviour. I have not run them |
| **8** | **Who approves a held or delivered consultation?** | (a) **`held` state only**; a person reviews by hand. (b) The requester's account manager (a person you name) approves. (c) The CEO approves every one | **(a)** for v1. The only approval flows today are for an executive's own requests, and I do not know who the "CEO" is for a client engagement |
| **9** | **Key** | (a) **A new `INTERNAL_CONSULT_KEY`.** (b) Reuse the orchestration key | **(a)**. **Cost:** one more secret to set on both services |
| **10** | **How agents are called** | (a) **The executor's direct call** (`run_agent`): no tools, no RAG, no memory; kill-switch and audit already wired; prose answers. (b) **The agents' own answer functions**: RAG, tools, memory, richer answers, real citations | **(a)**. **Cost:** an orchestrated CAO has no knowledge-base retrieval, so the memo has no document citations. (b) means each call needs its own kill check (the functions have none), runs tools, writes to memory and audit through other paths, and its output is JSON to parse |
| **11** | **Revisions before holding** | 0, **1**, 2 or 3 | **1**. The doc says 3; the Council uses 2; no quality threshold exists. One setting |
| **12** | **Ceilings** (calls, tokens, deadline) | The provisional 20 calls, 120k in, 30k out | Accept as **provisional**, calibrate on one real run |
| **13** | **Hold a memo when its summary audit row could not be written?** | (a) **Yes.** (b) No, same as the executor | **(a).** **Cost:** a database blip holds a good memo |
| **14** | **Public aliases for the executor's private helpers** (`_killed_among`, `_run_governed`, `_audit`) | (a) **A tiny additive edit**, old names and tests unchanged. (b) Import the private names, pinned by a test | **(a).** It touches `llm_executor.py`, so it needs your OK |
| **15** | **Scope of the first build** | (a) **Phase 2 only**: decomposition, parallel sub-tasks, the context store, the ledger and the audit. The response is the labelled join plus per-domain status and gaps. (b) **Everything here** (synthesis and gates too) | See section 6. **(a) then (b)** in two commits is the safer order, and it matches the roadmap |

## 6. Proposed build order (after your decisions)

Each step is its own commit, test-first, with the full suite run at the end of each. Nothing is pushed.

| Step | Contents | Touches existing code? |
|---|---|---|
| 0 (Decision 7) | Whole-word matching in the classifier, with tests for the misrouted questions in section 1.1 | **Yes**, `orchestrator_agent.py`. Check which existing classifier tests pin the old behaviour first |
| 1 (Decision 14) | Public aliases for `_killed_among`, `_run_governed`, `_audit` | **Yes**, additive, in `llm_executor.py` |
| 2 | Policy table, `CONSULT_MODE`, the context store and ledger, the decomposer, the domain briefs. **Shadow mode only**: it plans and logs, with no model call | No |
| 3 | The parallel sub-task stage with a per-stage kill check, the budget, the timeouts, the audit rows, `CostTracker.record_actual`, and the `/consult` endpoint (labelled join, per-domain status, gaps). **This is the roadmap's Phase 2** | No |
| 4 | Synthesis, then gate 1 (code), then gate 2 (COO), then the one revision and the `held` state. **This is the roadmap's Phase 3 minus the separate critic** | No |
| 5 | `render.yaml` (mode and key on both services), design-doc status, one real staging run to measure duration, cost and gate behaviour | `render.yaml`, and the test that compares the two services |

**What the tests would cover** (so the review is about behaviour, not trust): tier caps never widened; a killed agent, a killed synthesizer, a killed gate and an unreadable kill state each behave as in 4.6; no agent output can reach a tool or another agent's instructions; a number the agents never wrote fails gate 1; a missing gap fails gate 1; the budget stops a stage before the call; a failed audit write holds the memo; `execute_plan` and its tests are unchanged; `CONSULT_MODE` typos mean off.

## 7. What this design does not do, and what could still go wrong

- **It does not make the memo correct.** Gate 1 checks form and provenance of numbers; the COO gate is a model's opinion. Neither can tell that a domain's analysis is wrong. The memo is a recommendation for a human, as Clause 0 requires.
- **A conflict can still be smoothed over** by the synthesizer in wording the checks do not catch. The COO question about conflicts is the only defence, and it is a model.
- **Every reachable domain is always asked** in v1 (Decision 3), so a narrow question costs a full run.
- **The deliverable is a memo, not a 50-page report** (Decision 5), and has **no document citations** (Decision 10).
- **A restart mid-run loses the pipeline's progress.** The per-agent outputs survive in `AgentAuditLog`.
- **Cost figures are the flat registry price**, labelled as such, and understate a long synthesis (Decision 6).
- **The numbers in 4.6 are estimates** (55k to 90k input tokens; 70 to 240 s). Neither has been measured, and one real run should set them before anything is switched on.
- **Not covered:** early termination, plan caching and batching (roadmap Phase 4); the doc's task queue with priorities and dependencies; hierarchical delegation from the CEO (Pattern 3), which has a different trigger and audience and is not designed here; a client-facing approval flow; a frontend.
- **Unchecked:** whether Opus is callable; Render's request limit; whether the frontend breaks on an unknown `AdminAuditLog` action; which existing classifier tests pin the substring behaviour.

