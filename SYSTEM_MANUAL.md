# DeepAqua System Manual

## 0. Preamble

- **Purpose:** This is the living constitution of the DeepAqua system. AI agents reference it during reasoning. Humans reference it to understand operations.
- **Version:** 1.26
- **Date:** December 25, 2026
- **Last-Verified Commit:** `4de48cb8283646383ea6c773167b155d9d894384` (`origin/main`, PR #94). Every code claim below was checked against the tree at this commit unless it is marked `TODO: verify`.
- **Replaces:** `PROJECT_CONTEXT.md` (renamed with `git mv`). The old phase-by-phase record is at `git show 4de48cb:PROJECT_CONTEXT.md`.
- **Merged from:** DeepAqua Doctrine v1.0 (Dec 17, 2026), the Doctrine v1.0 Review (Dec 18, 2026), the Century Aqua AI SaaS Development Brief (Nov 17, 2026), and the code.
- **Precedence:** code > this manual > Doctrine. Where they disagree this manual states the code and flags the difference (section 14.4).

### 0.1 Legend

| Mark | Meaning |
|---|---|
| ✅ | Built and verified in code |
| 🚧 | Built but partial, gated off, or not yet proven on real traffic |
| 📋 | Not built |
| `TODO: verify` | Could not be verified from the repository |
| owner-only | Lives in a dashboard (Render, Vercel, Neon, GitHub settings) that the repository cannot show |

### 0.2 System in one table

| Item | Value | Verified in |
|---|---|---|
| Backend | FastAPI, Python 3.12 (Docker), pg8000 to Postgres (Neon) | `backend/Dockerfile`, `backend/requirements.txt` |
| Pinned libraries | fastapi 0.162.0, uvicorn 0.54.0, anthropic 2.6.0, pinecone 10.3.0, openai 3.46.0, pg8000 1.31.6, matplotlib 3.11.2, pandas 3.1.2, reportlab 5.2.0 (the last three for DeepAqua Studio) | `backend/requirements.txt` |
| Vector store | Pinecone, one index, several namespaces (section 6) | `backend/app/rag/vector_db.py` |
| Frontend | Next.js with Prisma 7 and Clerk, hosted on Vercel | `frontend/next.config.ts`, `frontend/prisma/schema.prisma` |
| Backend host | Render web service `caip-backend` (production), `caip-backend-staging`, cron `caip-sustainable-fetcher` | `render.yaml` |
| Models (code defaults) | `claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5` | `backend/app/agents/model_tiers.py` |
| Test runner | `python -m unittest` from `backend/` (pytest is not installed) | `backend/tests/` (177 `test_*.py` files) |
| Entry point | `uvicorn app.main:app` | `backend/Dockerfile`, `backend/app/main.py` |

### 0.3 Operating rules for any agent that edits this repository

- Audit before build: search the tree for an existing implementation first (Doctrine 12.8). Two memory controllers already exist because this was skipped once.
- Flag-gate every new behaviour, default off. Read the flag on every call so Render can switch it without a deploy.
- Never import a new module at the top of `backend/app/main.py`. Use a lazy import inside `try/except`, as the existing startup hooks do.
- Log with `print(..., flush=True)` or `logger.warning`. `logger.info` is dropped (section 12.6).
- No secrets in code, tests, docs or logs. Log exception types only, never exception text (it can carry request data).
- Line endings: working tree CRLF on Windows (git `core.autocrlf=true`; the committed blob is LF, same as every other file).
- One change per pull request. Open a PR; a person merges. Update this manual in the same PR (section 14.5).

Sources: `render.yaml`, `backend/Dockerfile`, `backend/requirements.txt`, `backend/app/main.py`, `backend/app/agents/model_tiers.py`, `frontend/prisma/schema.prisma`, `git config core.autocrlf`.

## 1. The 7 Laws (Executable Constraints)

Source of the laws: Doctrine 1.3. "Enforced by" lists code that exists. "Gap" says where the code is weaker than the law.

| # | Law | Enforced by (file and function) | Kill switch | Gap (code vs law) |
|---|---|---|---|---|
| 1 | Walled Garden: answer only inside the aquaculture domain | `backend/app/agents/gatekeeper.py::is_aquaculture_related` (one Haiku call, YES or NO), called by `main.py::chat` (`POST /api/chat`) and by `api/dr_aqua.py` step 5. Free-tier memory lock: `agents/dr_aqua_guards.py::lock_memory_for_free`. Proprietary IP: `governance/internal_rag_access.py`, `governance/internal_rag_ingestor.py` (namespace `century_internal_rag`, internal tier only) | `ENABLE_INTERNAL_RAG` (internal knowledge only). None for the gatekeeper | A gatekeeper outage returns 502 on `/api/chat`. Whether each executive endpoint calls the gatekeeper: `TODO: verify` |
| 2 | Citation-First: every factual claim cites a verified source | Prompt rules: `agents/base_constitution.py` Clauses 3 and 4. Surface score 1 to 100: `governance/scoring.py`. Role check "the CAO shows a source": `governance/immune_guardrails.py::validate_agent_output` (flags, never rewrites). Memory citation handles `[M#]`: `memory/handles.py`, `memory/controller.py::record_citations` | `ENABLE_IMMUNE_SYSTEM` (output check only) | Mostly prompt-enforced. The score is a surface check, not an evaluation (`AgentAuditLog.constitutionalScore` comment in `schema.prisma`). Dr. Aqua replaces "I don't know" with a redirect (`dr_aqua_guards.py::intercept_unknown`), which sits uneasily with this law |
| 3 | Cost Governance: meter every LLM call | `governance/cost_governance.py` (immune screen tiers), `orchestration/orchestration_ledger.py` (per-run ledger), per-agent caps (`agents/registry.py::AgentSpec.max_output_tokens`, `*_MAX_TOKENS`), `governance/immune_guardrails.py` spend meter (3x expected tokens) | `COST_DISABLE_ON_EXCEEDED`, `ENABLE_ORCHESTRATION_COST_TRACKING` | Not every call is metered. The ledger does not record the conflict detector, scenario modeller, conscious layer or immune screen calls (`orchestration_ledger.py` docstring). `cost_governance` meters only the immune screen |
| 4 | Audit-First: every agent action is logged | `governance/audit.py` (`AgentAuditLog`, `AgentState`), `AdminAuditLog` writers in `governance/*.py` and `agents/*_tools.py`, read API `api/admin/audit.py` | None (no flag disables auditing) | Most writes are best effort with a short timeout and a breaker (`memory/controller.py::_log`: 2 s timeout, 60 s cooldown). Fail-closed where it matters: no audit row, no decision (`agents/coo_emergency_tools.py`, `agents/cto_code_tools.py`, `agents/cos_cost_tools.py`) |
| 5 | Governance-First: the COO is the sole approver | A person decides authorization requests: `api/authorization.py` (key `INTERNAL_COUNCIL_KEY` plus `X-Admin-Id`). COO delegation: `agents/operational_approval.py`. CEO-only triggers: `agents/exec_approval.py::ceo_gate`. Hotfix gate: `agents/coo_emergency_tools.py`. Documents: `governance/internal_rag_approval.py`. Boardroom reports and probation memories: CEO key (`api/boardroom.py`, `api/memory.py`) | `COO_AUTO_APPROVAL` (shipped `off`) | The COO is not the sole approver in code. With `COO_AUTO_APPROVAL` off the COO cannot approve or reject a task or a hotfix. A person (council key) decides, and a person merges every pull request. Detail in section 8 |
| 6 | Graceful Degradation: a broken part must not crash the app | Startup hooks wrapped in `try/except` with lazy imports (`main.py::_start_scheduled_fetch_job`, `_start_proposal_automator`). "NEVER RAISES" helpers in `orchestration/*`, `governance/*`. Fail-closed security: `api/security.py::require_agent_active`, `require_internal_key` | `ENABLE_*` flags, `MEMORY_CONTROLLER_MODE=off`, `ORCHESTRATION_MEMORY=off` | Not uniform. `main.py::_start_optimization_job` has no `try/except`. The immune screen fails OPEN (a failed Haiku check lets the message through): `immune_guardrails.py::_ask_model` |
| 7 | Learning: improve from every interaction | `orchestration/optimization_engine.py::run_learning_job` (24 h), `orchestration/memory_controller.py` (predictions, source weights, rules), `governance/immune_threshold_tuner.py` (immune thresholds), `memory/controller.py::calibrate` | `ORCHESTRATION_OPTIMIZER` (off, shadow, on), `ORCHESTRATION_OPTIMIZER_SCHEDULE`, `ORCHESTRATION_MEMORY`, `MEMORY_CONTROLLER_MODE` | The loop needs measured outcomes; with none, predictions stay open and expire after 60 days. Immune thresholds are per process and reset on restart |

### 1.1 The Executive Constitution (what the code really injects)

- Location: `backend/app/agents/base_constitution.py` (`EXECUTIVE_CONSTITUTION`, `build_system_prompt`). Prepended to every executive prompt under a header that says the constitution wins over any later instruction.
- Clauses 0 to 15: 0 Human-in-the-loop (prime directive), 1 Forward-looking, 2 Detail-oriented, 3 Anti-hallucination, 4 Transparency, 5 Collaborative cross-validation, 6 Accountability, 7 Ethical compliance, 8 Data privacy, 9 Regulatory compliance, 10 Resource efficiency, 11 Human oversight and escalation, 12 Stakeholder alignment, 13 Continuous learning, 14 Version control, 15 Kill-switch compliance.
- Clause 17 (Council Protocol) binds only inside a council session (`include_council=True`). There is no Clause 16 by design.
- The Doctrine's `BaseConstitution.PILLARS` and `ROLE_SPECIFIC` dictionaries do not exist. Role voice lives in `prompts/role_protocols.py` (CAO, COO, CMO), `prompts/persona.py` (CTO) and `prompts/communication_protocol.py` (all).
- Clause 15 is enforced by `governance/kill_switch.py` and `api/security.py::require_agent_active` (section 11.5).

Sources: `agents/gatekeeper.py`, `agents/base_constitution.py`, `agents/dr_aqua_guards.py`, `governance/cost_governance.py`, `governance/audit.py`, `governance/scoring.py`, `governance/immune_guardrails.py`, `orchestration/orchestration_ledger.py`, `orchestration/optimization_engine.py`, `memory/controller.py`, `api/security.py`, `api/authorization.py`, `agents/operational_approval.py`, `agents/exec_approval.py`, `agents/coo_emergency_tools.py`, `main.py`, `frontend/prisma/schema.prisma`.

### 1.2 Engine and domain plugin architecture (Phase 1, scaffolding)

**Status: Phase 1 only. The aquaculture application still runs through `app.main:app`, exactly as before.** Phase 2 will migrate the remaining hybrid files and wire aquaculture through the engine.

- **The split.** `backend/engine/` is a portable core with no field-specific wording: the request pipeline (`AgentOrchestrator`), a tool loop, a four-tier immune screen, cost and tier governance, an audit log, episodic, semantic and executive memory, retrieval and confidence scoring, the JIT fetch core with PubMed and arXiv adapters, and the tone polisher with citation rules. `backend/domains/<name>/` is a domain plugin made of plain files: `config.yaml`, `prompts/*.md`, `tools/tools.yaml`, `rag/namespace_config.yaml`, `jit/sources.yaml`. `engine/plugin.py` is the only place the engine learns what a domain is.
- **`DOMAIN` environment variable.** `backend/main.py` reads `DOMAIN` (or `--domain`); the default is `aquaculture`. With it unset, `main.py` serves the production app (`app.main:app`). `DOMAIN=ironwall_mock` serves a generic engine app (`GET /health`, `POST /api/agent`; set `ENGINE_API_KEY` to require an `X-Engine-Key` header). Production is not changed: `backend/Dockerfile` still starts `uvicorn app.main:app` and `render.yaml` sets no `DOMAIN`. A bad or hostile `DOMAIN` value is refused (lower-case letters, digits and underscores only).
- **What moved out of code.** The prompt text of the CAO, COO, CTO, CoS, CSO and Dr. Aqua (now `domains/aquaculture/prompts/*.md`; the Python modules load it and still append the shared style and protocol blocks), the plain read-tool definitions and the JIT tool (`tools.yaml`), the PubMed scope clauses, the arXiv domains and the JIT agent map (`jit/sources.yaml`, `config.yaml`), and the RAG namespace. `tests/test_engine_plugin.py` pins every full prompt byte for byte against its value before the move.
- **What did not move.** 87 files are classified HYBRID in `docs/engine_domain_audit.md` and are untouched (only 22 of the 262 rows were read in full or in part; the rest are a first pass from names and import graphs). Tools that another module defines in code (plan submission, COO approval, emergency tools, queue manager, memory tools) are still defined there. The aquaculture host does not read the tier ladder or budget numbers in `config.yaml`: it keeps its own constants (`shared/constants.py`, `governance/cost_governance.py`, environment variables). A test pins that the tier ladder in `config.yaml` equals the code's; the budget numbers there are documentation for aquaculture. The engine's immune tiers 2 to 4, memory and audit log are portable versions with in-memory defaults; the richer aquaculture ones in `app/` are not replaced.
- **Validation: the IronWall mock.** `domains/ironwall_mock/` is a second, unrelated plugin (its own tiers, `$5.00` budget, agents, tool and RAG namespace) run by a deterministic rule model, so it needs no API key. `tests/test_ironwall_mock.py` checks that it starts, answers "Scan the asset 192.168.1.100" through its own tool, refuses a lower tier, blocks an injection attempt at tier 1, stops at its budget, stores only hashes in the audit log, and that nothing aquaculture-specific appears in any reply, prompt or audit entry. `tests/test_engine_plugin.py` fails if `engine/` starts to name a domain or import from `app/`. The mock shows the engine can run a second domain; it does not show that a real model, vector store or database port cleanly.
- **Prompt edits and the two guards that follow them.** The prompt wording now lives in `domains/aquaculture/prompts/*.md`; `app/prompts/*.py` hold loaders. Two code guards used to recognise a prompt only as `backend/app/prompts/*.py`: `agents/plan_checks.py` (refuses wording the real model refused in the Boardroom) and `agents/safe_to_implement.py` (the "prompt wording" kind on the small-change allow-list). Both were extended in this change to cover `backend/domains/<domain>/prompts/*.md`, and `tests/test_engine_plugin.py` pins that. Without that, a CTO plan editing the markdown would have skipped the refused-wording check. `engine/` and `domains/` are outside `hotfix_support.ALLOWED_PREFIXES`, so a hotfix cannot touch them.
- **Infrastructure.** `PyYAML==6.0.3` is a new dependency. `backend/Dockerfile` copies `engine/` and `domains/` (the image imports both at startup; a `docker build` and an in-container import check passed on 2027-01-02). `hotfix_io.COPY_DIRS` includes both for the sandbox.
- **Where to read more.** Creating a new domain: `docs/porting_guide.md`. The file classification: `docs/engine_domain_audit.md`. Test failures found while validating this work, with root causes: `docs/test_failure_audit.md`.

Sources: `backend/engine/plugin.py`, `backend/engine/system.py`, `backend/main.py`, `backend/domains/`, `backend/tests/test_engine_plugin.py`, `backend/tests/test_engine_core.py`, `backend/tests/test_ironwall_mock.py`, `docs/engine_domain_audit.md`, `docs/porting_guide.md`.

### 1.3 Trajectory Exporter (training-data capture, off by default)

**Status: built and tested; ships OFF and is not enabled anywhere.** It is the first piece of the Agent Foundry's data path: it writes finished, high-quality runs as fine-tuning examples. It does not train anything, and nothing reads what it writes. **Turning it on costs more tokens, on purpose:** while `ENABLE_TRAJECTORY_EXPORT` is on, the captured Sonnet calls are sent with thinking ON so there is reasoning to export (section "The thinking trade-off" below). That is the price of the distillation data (Law 7, Learning) and the switch is the control (Law 3, Cost Governance): off, nothing changes and nothing extra is spent.

- **What it does.** A finished run is offered to `app/orchestration/trajectory_capture.py`, which builds one example and hands it to the engine's `TrajectoryExporter` (`engine/governance/trajectory_exporter.py`). Two entry points: **multi-agent** (`chief_of_staff.orchestrate_request` calls `capture_synthesis` once the synthesis is final; `run_type` `multi-agent`) and **single-agent** (the CAO, COO, CMO and CSO endpoints call `trajectory_run.offer_single` after their agent answers; `run_type` `single-agent`). The CTO, Dr. Aqua and the Chief of Staff's own endpoint are not captured. If the run passes the quality gate, the example is redacted and written to the configured sink.
- **Switches.** Read on every call, so the Render dashboard changes them at once: `ENABLE_TRAJECTORY_EXPORT` (off unless exactly on/true/1/yes) and `TRAJECTORY_MIN_CONFIDENCE` (0 to 1, default `0.8`; anything else is the default, with a warning). Read when the exporter is first used, so a change needs a restart: `TRAJECTORY_SINK` (`file` default, `s3`, `postgres`; anything else is `file`, with a warning). `TRAJECTORY_THINKING_EFFORT` (read on every call: `medium` default, `high`, or `off` to keep the cheap setting while exporting). Optional: `TRAJECTORY_EXPORT_PATH`, `TRAJECTORY_HASH_SALT` (keeps one user's hashed id stable across restarts; otherwise the salt is random per process), `S3_TRAJECTORY_BUCKET`, `S3_TRAJECTORY_PREFIX` (default `trajectories`), `S3_TRAJECTORY_SSE` (`off` leaves out the encryption header), and the standard `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_REGION` that boto3 reads. `render.yaml` sets none of them, so production is off.
- **The thinking trade-off (read before turning it on).** Today every Sonnet call is sent `thinking: {"type": "between_tools"}` (`llm_executor.THINKING_BY_TIER`), which measured 0 thinking tokens: cheap, and nothing to export. While a collector is bound (ONLY while `ENABLE_TRAJECTORY_EXPORT` is on, and only on a captured path: the four single-agent endpoints' specialist calls, and the synthesizer inside `orchestrate_request`) `trajectory_run.for_capture` swaps that one setting for `{"type": "adaptive", "display": "summarized"}` with `output_config.effort` `medium`, and adds 2,000 to `max_tokens` (thinking is paid out of the cap). Every other call, and every call with the switch off, is byte for byte what it was. **Measured on the real `claude-sonnet-5-5` (2027-01-02):** the `{"type": "enabled", "budget_tokens": N}` form is REJECTED (HTTP 400: use adaptive and `output_config.effort`); adaptive WITHOUT `display: summarized` bills thinking tokens but returns EMPTY thinking text; effort `low` does not think at all; `medium` and `high` do. **Cost:** on the same three prompts, two samples each, no tools: output tokens 1,177 -> 1,507 (+28%), of which about 475 were hidden thinking, so about **1.28x the cost per call** ($0.0119 -> $0.0152 at the ledger's Sonnet price); only 3 of 6 capture calls produced thinking text. Whole CAO requests (tools, a 20,000-token cached prompt) are NOT a clean comparison: the model makes a different number of tool rounds on every run, and in three live pairs the capture run cost between about 0.4x and 1.5x of the exporter-off run for that reason alone. So use the controlled 1.3x as the per-call estimate and expect the real bill to move with the number of tool rounds. **This increase is intentional and required for the distillation pipeline (Law 7, Learning);** it applies only while the switch is on, and Law 3 (Cost Governance) is kept by leaving it off by default and by the `medium` effort. Set `TRAJECTORY_THINKING_EFFORT=off` to export without paying for thinking (records then fall back to `stated_reasoning_chain` or `none`).
- **The line.** `{"messages": [{"role": "system", ...}, {"role": "user", ...}, {"role": "assistant", ...}], "metadata": {"domain", "agent_id", "user_id", "user_tier", "run_type", "quality_score", "epistemic_confidence", "approved_by_coo", "immune_checked", "token_count", "cost_usd", "timestamp", "input_kind", "source", "reasoning_source", "cost_basis", "contributing_agents" (multi-agent only)}}`. UTF-8, LF line endings on every platform; U+0085, U+2028 and U+2029 are written as escapes so one record is always one line. `user_id` is `usr_` plus 12 hex characters of a KEYED hash, never the id. `quality_score` and `epistemic_confidence` are fractions (0 to 1).
- **What each turn holds (the honest version).** `system`: for a multi-agent run the synthesizer's prompt, for a single-agent run that agent's STATIC prompt (`BASE_SYSTEM_PROMPT`: constitution and role). `user`: the question plus the specialists' findings (multi-agent), or the question with up to 6 earlier turns (single-agent). It holds NO retrieved-library, memory or JIT text: those are per-request and memory holds other people's notes. `assistant`: the answer exactly as delivered, and when there is reasoning, `<thinking>` + the reasoning + `</thinking>`, a blank line, then `Final answer: ...`. **Where the reasoning comes from, in order** (`metadata.reasoning_source`): `model_thinking` (the model's own thinking, copied by `app/orchestration/trajectory_run.py` while the answer is made; for a multi-agent run only the synthesizer's); `stated_reasoning_chain` (single-agent only: the `reasoning_chain` steps the answer itself stated); `none` (the turn is the answer alone, with no empty tag). With the exporter on, `model_thinking` is the normal case, **but it is a SUMMARY** (the API does not return the raw chain of thought) **and the model decides per turn whether to think**: in live runs about half of the answers had thinking text, and a turn that goes straight to a tool call or a short reply has none. `metadata.thinking_tokens` is what the API billed for hidden thinking (already inside `token_count`). A thinking tag inside the reasoning is defused. `approved_by_coo` is `null` (the COO's gate runs later, in the boardroom).
- **The gate (code only, fails closed).** Multi-agent: every sub-task completed with no gap; a model synthesis (not the labelled-join fallback); a confidence stated by EVERY contributor, the weakest being at least the threshold; `ENABLE_IMMUNE_SYSTEM` was on, with no flag and no spend trip; not high-risk and not refused; a constitutional surface score of at least 70. **Single-agent adds:** a model call was made (a CSO redirect has none), no format findings, a score of at least the review threshold, a confidence stated in the answer text, `ENABLE_IMMUNE_SYSTEM` on (the endpoint's prompt-injection screen is the only screen a single answer gets), and no authorization request (a recommendation awaiting approval is high-stakes and nobody has approved it, so it is never exported). All runs: all three texts non-empty and under 60,000 characters, the reasoning under 60,000. Anything else is counted in `stats()` and silently dropped. Because no approval is known, **a high-risk multi-agent request is never exported by this hook.** A plain-text CAO answer is a format deviation and is skipped.
- **Not blocking.** `submit()` does a few checks and a `put_nowait` on a bounded queue (256); a daemon thread does the redaction and the write. A full queue drops the example (counted) and never waits. A thread and a queue were used instead of `asyncio.create_task` because the caller is synchronous code in a worker thread with no event loop, where `create_task` raises. An example still queued when the process is killed is lost. A test hangs the store and shows that a whole `orchestrate_request` returns without waiting for it.
- **Privacy (Law 4).** Every text passes the engine's redactor (keys, tokens, Stripe-style tokens, emails, phone numbers, Luhn-valid card numbers, valid IBANs, private keys, credentials in URLs), then `plan_rules.redact_secrets`, then the patterns of `scripts/audit_secrets.py` (the whole value is replaced, and the auditor's allow-marker does not exempt a line here). The result is redacted again and the record is dropped if the second pass changes anything. A user or assistant text that talks about payment details (billing address, card number, CVV, IBAN, bank account and similar words) is dropped whole, because an address or a name cannot be found by pattern. **It cannot find a person's name, a street address, or a secret in an unusual format.** The file is real conversations: review it before anyone trains on it. The folder is in `.gitignore` and `backend/.dockerignore`.
- **Storage (`TRAJECTORY_SINK`).** A sink that fails is counted (`sink_errors`), logged by exception TYPE only, and never reaches the caller; nothing is retried, so that record is lost. **`file`** (default): `LocalJsonlSink`, one append-only file, a 200 MB cap, then it stops and counts. **On Render the container disk is ephemeral** (lost on a restart or deploy); the Dockerfile creates `/app/training_data` for the non-root user, because without that every export fails with a permission error. **`s3`**: `S3Sink`; S3 cannot append, so EACH record is its own one-line object `<prefix>/yyyy/mm/dd/HHMMSS-<random>.jsonl` in `S3_TRAJECTORY_BUCKET`, with server-side encryption (AES256) unless `S3_TRAJECTORY_SSE=off`. Compact the small objects before training. boto3 (pinned in `requirements.txt`) is imported only when this sink writes. **`postgres`**: `PostgresSink`, one row per record in the `trajectories` table (Prisma model `Trajectory`, migration `20270102120000_add_trajectories`, which only ADDS the table; apply it with the `Prisma migrate` workflow BEFORE selecting this sink). The whole line is kept in a `jsonb` column and the queryable facts are also columns; `userHash` is the keyed hash. The engine imports no driver: the host passes `app.governance.db.transaction`.
- **Recommended production sink: `postgres`.** Render's disk is ephemeral and S3 needs a bucket and credentials nobody has set up, so `TRAJECTORY_SINK=postgres` is the recommended path: it uses the database the backend already has (`app.governance.db.transaction`, the same pg8000 connection the audit log uses), needs no new dependency or credential, and the training set can be queried and exported with SQL. **To enable it: (1)** run the `Prisma migrate` workflow to apply `20270102120000_add_trajectories` (it only ADDS the `trajectories` table and two indexes; it changes nothing that exists); **(2)** set `TRAJECTORY_SINK=postgres` and `ENABLE_TRAJECTORY_EXPORT=true` in the Render environment. Until the migration is applied every write fails, is counted as `sink_errors` and is lost, and the answer the user sees is unaffected. **Verified live:** a real `claude-sonnet-5-5` answer through the real `/api/cao` endpoint was written to a real PostgreSQL 16 by `db.transaction` about 0.1 s AFTER the HTTP response had returned (the write is on the exporter's own thread, so the response never waits for it). Privacy: the table holds real conversations in `record` (jsonb); treat it as sensitive, keep it out of analytics tools, and export rows for training rather than reading them in place. There is no retention job: delete rows with SQL when they are no longer needed.
- **How it feeds the Agent Foundry (Law 7).** It is the capture step only. The example format is the common chat-messages format that supervised fine-tuning and distillation tools read, so a later step can load the file directly. Selection beyond the gate above, de-duplication, an approval step for high-risk runs, and the training itself do not exist yet.
- **Is it on? (the status route and the boot line).** `GET /api/internal/exporter_status` (header `X-Internal-Admin-Key`, `INTERNAL_ADMIN_KEY`, checked first: 401 for a missing or wrong key, 503 when the server has no admin key; no agent key opens it; GET only) returns the LIVE state: `enabled` and the raw `enabled_setting` (so a near-miss such as `enabled`, which is NOT on, is visible), `sink` (what `TRAJECTORY_SINK` resolves to; an unknown value shows as `file`, next to the raw `sink_setting`), `sink_configured` (s3: a bucket is set; postgres: a database URL is set; it does NOT prove the table exists or the credentials work), `sink_in_use` and `restart_needed` (the exporter is built once and reads `TRAJECTORY_SINK` then, so a sink changed after boot needs a restart), `min_confidence`, `thinking_effort`, `immune_system_on` (single-agent capture needs it) and `stats` (the counters: queued, exported, `rejected:<why>`, `sink_errors`; `null` until the first capture builds the exporter). It holds no secret (no bucket name, path, URL or key) and no conversation text, and asking never builds the exporter. At boot `app/main.py` prints ONE line to stdout: `Trajectory Exporter: ENABLED (sink=..., min_confidence=..., thinking_effort=...)` (with a WARNING when the sink is not configured or the immune switch is off), `Trajectory Exporter: DISABLED (...)` with the reason, or `UNKNOWN`. It is PRINTED, not `logger.info`: the app configures no root logger, so `logger.info` never reaches Render's log. The line is a snapshot of the boot (the switch is read on every call); the route is the live answer. `tests/test_exporter_status.py` (23 tests). To check a deployment: `Invoke-RestMethod https://<backend>/api/internal/exporter_status -Headers @{ "X-Internal-Admin-Key" = $env:INTERNAL_ADMIN_KEY }`.
- **Tests.** `tests/test_trajectory_exporter.py` (124): the line format, the gate, the switches, non-blocking behaviour against a hung store and a hung bucket, redaction with planted secrets and PII (also inside the reasoning), the auditor-pattern redactor, the thinking format, each sink (S3 against a fake client, Postgres against a fake transaction), the collector, cost, and whole runs through the real `/api/cao` endpoint and `orchestrate_request`. The Postgres sink and the migration were also run once against a real PostgreSQL 16 (insert and read back). Not proven: that the redaction finds names or addresses, a real S3 bucket or real AWS credentials, the speed of a real disk, bucket or database, or anything on a live deployment. The COO, CMO and CSO endpoints are wired the same way as the CAO's but only the CAO's is run end to end.

Sources: `backend/engine/governance/trajectory_exporter.py`, `backend/app/orchestration/trajectory_capture.py`, `backend/app/orchestration/trajectory_run.py`, `backend/app/api/exporter_status.py`, `backend/tests/test_exporter_status.py`, `backend/app/orchestration/chief_of_staff.py` (`_offer_trajectory`, the collector in `orchestrate_request`), `backend/app/agents/llm_cache.py` and `backend/app/orchestration/synthesizer.py` (they report each response to the collector), `backend/app/api/cao.py`, `coo.py`, `cmo.py` and `cso.py`, `frontend/prisma/schema.prisma` (model `Trajectory`) and `frontend/prisma/migrations/20270102120000_add_trajectories/`, `backend/tests/test_trajectory_exporter.py`, `backend/scripts/audit_secrets.py`.

## 2. Biological Metaphor Map

| Biological System | DeepAqua Component | Primary File(s) | Owner Agent |
|---|---|---|---|
| Brain | ✅ Agent team: Dr. Aqua, CAO, COO, CTO, CMO, CSO, CoS | `agents/registry.py`, `agents/{cao,coo,cto,cmo,cso,cos}_agent.py`, `agents/dr_aqua.py`, `agents/base_constitution.py` | Each executive for its own domain |
| Heart | ✅ CTO Emergency Response Team (triage, hotfix, sandbox, COO gate, PR, rollback). Approval needs `COO_AUTO_APPROVAL` on (shipped off) | `agents/cto_emergency_tools.py`, `agents/hotfix_support.py`, `agents/hotfix_io.py`, `agents/hotfix_git.py`, `agents/sandbox_runner.py`, `agents/coo_emergency_tools.py` | CTO (COO decides) |
| Digestive system / Metabolism | ✅ Knowledge fetchers, RAG ingestion, tech literature | `rag/*.py`, `orchestration/fetch_scheduler.py`, `orchestration/fetch_orchestrator.py`, `backend/scripts/sustainable_fetcher.py`, `governance/tech_literature_ingest.py`, `agents/knowledge_queue.py` | COO (fetch queue and prioritizer), CTO (tech literature) |
| Immune system | 🚧 Hybrid defense, built. Baseline (Tier 1 regex + Tier 4 Haiku fail-safe) declared ON in `render.yaml` (`ENABLE_IMMUNE_SYSTEM=true`); Qwen and Claude tiers declared off | `governance/immune_guardrails.py`, `governance/immune_routing.py`, `governance/immune_normalize.py`, `governance/qwen_client.py`, `governance/claude_client.py`, `governance/immune_threshold_tuner.py`, `governance/cost_governance.py`, `governance/immune_review.py` | CTO (Cyber Defender), COO (oversight tools), CoS (cost tools, not offered to a model) |
| Nervous system | ✅ Chief of Staff orchestrator plus the two memory controllers | `orchestration/chief_of_staff.py`, `orchestration/parallel_executor.py`, `orchestration/shared_context.py`, `orchestration/synthesizer.py`, `orchestration/llm_executor.py`, `orchestration/memory_controller.py`, `memory/controller.py`, `orchestration/optimization_engine.py` | CoS |
| Consciousness layer | 🚧 Tone and audience adaptation (flags off), language guard (always on for CAO, COO, CMO, CTO) | `orchestration/conscious_layer.py`, `orchestration/sentiment_detector.py`, `orchestration/tone_adjuster.py`, `orchestration/feedback_tracker.py`, `governance/tone_polisher.py`, `agents/language_guard.py`, `prompts/communication_protocol.py` | CoS (layer), all executives (guard) |
| Memory | 🚧 Four layers, partly wired (section 6) | `memory/controller.py`, `orchestration/memory_controller.py`, `agents/memory_tools.py`, `agents/prediction_tools.py`, `governance/prediction_store.py`, `governance/learned_state_store.py`, `rag/knowledge_retriever.py` | COO reviews and promotes, CoS governs |
| Conscience (not in the Doctrine table) | ✅ Audit trail and kill switch | `governance/audit.py`, `governance/kill_switch.py`, `api/security.py`, `api/admin/agents/kill.py` | COO reads, CEO or admin key acts |
| Body (VIM) | 📋 Not built. Only the CMO's image tool exists | `agents/image_tool.py` (OpenAI image model, Vercel Blob) | CMO |
| Voice | 📋 Not built. No speech-to-text or text-to-speech code in the repository | none | none |

- The Doctrine names DALL-E 3 and Runway ML for the Body. DALL-E 3 was shut down (`backend/.env.example`); the default image model is `gpt-image-1-mini` (`agents/image_tool.py`). No Runway code exists.
- The Doctrine's Golden Rule (the nervous system makes the organs work together) maps to one rule here: nothing calls an executive's model directly from another module except through `chief_of_staff` or `llm_executor`, and a test pins that only the API layer imports `chief_of_staff` (docstring of `orchestration/chief_of_staff.py`).

Sources: `agents/registry.py`, `agents/image_tool.py`, `backend/.env.example`, `orchestration/chief_of_staff.py`, `governance/fetch_queue.py`, `render.yaml`. Repository search for speech, VIM and billing code returned nothing.

## 3. Agent Registry

Two registries exist and must agree. `agents/registry.py` is the live roster (endpoints, kill switch, council). `orchestration/agent_registry.py` is the router's table (read only by `chief_of_staff.py`). A test (`tests/test_chief_of_staff.py`) compares them.

| Agent | Role | Tier access (live `min_tier`) | Default model | Tools | Constitution pillars | MUST NEVER |
|---|---|---|---|---|---|---|
| `dr_aqua` | Public gateway, first contact | `free` and up. Public endpoint `POST /api/dr_aqua` | `claude-haiku-5-5`, hardcoded in `agents/dr_aqua.py::DR_AQUA_MODEL`. The legacy `POST /api/chat` uses `SPECIALIST_MODEL` | None | Neutral, educational tone. Confidence line `NN%` read and removed by `dr_aqua_guards.parse_confidence` | Read a tier from the request body (the server decides). Run on Sonnet or Opus. Use tools. Use marketing or sales language. Say "I don't know" (replaced by `intercept_unknown`) |
| `cao` | Chief Aquaculture Officer: biology, water quality, farm analysis | `enterprise` (`POST /api/cao`, key `INTERNAL_CAO_KEY`) | `CAO_MODEL` default `claude-sonnet-5-5`, cap `CAO_MAX_TOKENS` 8192 | `read_farm_records`, `read_knowledge_base`, `diagnose_recommendation`, `submit_plan_for_approval`, `save_memory`, `search_memory`, plus `record_prediction` (enterprise and consultation only) | Leads with biological risk and observable evidence (`prompts/role_protocols.py`). Clauses 0 to 15 | Hand routine work to a vet or consultant. Hide a statutory duty (notifiable disease is stated plainly). Set `executed` true (forced false). Decide a recommendation involving animals, chemicals, statutory reporting or money at or above `EXEC_MONEY_THRESHOLD` (CEO only, `exec_requests.sensitivity`) |
| `coo` | Chief Operating Officer: operations, cost, compliance, approvals | `pro` in the live registry. Direct endpoint `POST /api/coo`, key `INTERNAL_COO_KEY` | `COO_MODEL` default `claude-sonnet-5-5`, cap 16384. Router table says `haiku` (executor path) | `read_farm_records`, `read_audit_log`, `read_operations_summary`, `review_executive_task`, `notify_ceo_of_critical_decision`, `generate_audit_report`, `promote_memory`, `consolidate_memories`, `review_immune_flags`, `recommend_immune_tuning`, `coo_approve_hotfix`, `review_documentation_draft` (section 8.7), `review_internal_document`, `record_prediction`, `manage_fetch_queue`, `diagnose_operational_routing` | Leads with the operational constraint and a costed plan. Approval tools refuse unless `COO_AUTO_APPROVAL` is on | Review its own recommendations (`exec_approval.ROUTABLE_ORIGINATORS` is `cao` only). Approve a CEO-only task (`ceo_gate`, 403 for the delegated actor). Approve a hotfix without a passing sandbox run on the exact patch. Decide other executives' tasks inside an orchestrated run (`WITHHELD_IN_ORCHESTRATED_RUNS`) |
| `cto` | Chief Technology Officer: code, architecture, security, devops, emergency response | `consultation` in the live registry since 1.20 (it was `internal`): Tier 4 is the full executive team. `POST /api/cto` itself is still reached only by the founder console, key `INTERNAL_CTO_KEY`. Router table says `enterprise` (known difference, documented in `orchestration/agent_registry.py`). In a consultation or boardroom run the CTO answers through `get_cto_answer`: a NO-TOOLS review (`reader=False`, `memory=False`), so no file read, hotfix, pull request or plan submission | `CTO_MODEL` default `claude-sonnet-5-5`, cap `CTO_MAX_TOKENS`: never above `CTO_MAX_TOKENS_CEILING` 4000 on a direct answer (`POST /api/cto`), and never above `CTO_REVIEW_MAX_TOKENS_CEILING` 16384 on the no-tools review the boardroom and a consultation run (1.24, B-098). The review also sends the same `thinking` setting as the CAO, COO, CMO and CSO | `github_read_file`, `diagnose_boardroom_session`, `submit_plan_for_approval`, `get_rejection_feedback`, `research_tech_literature`, `emergency_fetch`, `propose_hotfix`, `run_sandbox_tests`, `create_emergency_pr`, `rollback_hotfix`, `save_memory`, `search_memory`, plus `query_internal_rag` at internal tier | Leads with a concrete artifact. Golden Rule: no plan may overwrite an existing file it did not read (`cto_agent._enforce_read_before_write`) | Merge a pull request (no merge call exists in `agents/tools.py`). In a hotfix: touch core infrastructure (`hotfix_support.CORE_INFRASTRUCTURE`), or any file outside `backend/app/` and `backend/scripts/`, or any non-`.py` file (`hotfix_support.ALLOWED_PREFIXES`). Exceed 6 tool rounds (3 for a routine edit). Use `draft_code_fix` (`agents/cto_code_tools.py` is not wired into `cto_agent.py`; a test pins that) |
| `cmo` | Chief Marketing and Media Officer: brand, content, media | `consultation` (`POST /api/cmo`, key `INTERNAL_CMO_KEY`) | `CMO_MODEL` default `claude-sonnet-5-5`, cap 16384 | `generate_image`, `read_brand_file`, `diagnose_asset_request`, `submit_plan_for_approval`, `save_memory`, `search_memory` | Leads with audience and message. Claims discipline: no unlabelled performance claim (`exec_checks.check_cmo`) | Publish or send anything (it returns an authorization request). Generate more than 2 images per answer (`MAX_IMAGES_PER_ANSWER`). Read Mission Control or staff files (`exec_tools.BRAND_REFUSED`). Invent a customer, quote, result or certification |
| `cso` | Chief Science Officer: fish health, pathology, vaccines, biosecurity | `enterprise` (`POST /api/cso`, key `INTERNAL_CSO_KEY`, strict 64-hex key rule) | `CSO_MODEL` default `claude-sonnet-5-5`, cap 8000 | None for answers. Internal tier only: `propose_internal_document`, `receive_human_document`, `query_internal_rag` | Scientific synthesis with sources. Reached by the router through the `scientific` query type (`chief_of_staff._ROUTES`) | Ingest a document directly (a proposal enters `pending_co_review`). Be asked for a tool loop (the router budget for `scientific` is 0 rounds) |
| `cos` | Chief of Staff: router and founder advisor | `internal` (`POST /api/cos`, key `INTERNAL_COS_KEY`, strict) | Model tier chosen per request, registry default `sonnet`, `COS_MAX_TOKENS` 4000 | `get_routing_cost_report`, `estimate_plan_cost`, `get_query_cost` (all read-only; flag `ENABLE_ORCHESTRATION_COST_TRACKING`; section 10.5). `adjust_routing_budget` and `disable_routing_tier` exist but are NOT offered to the model | Router never one of the routed: `answer_path` is `None` on purpose | Run as a specialist (cross-check, parallel executor and planner cannot call it). Change a budget or switch a tier through a model call (not wired) |

### 3.1 Facts that differ from the Doctrine

- Registry location: Doctrine 2.2 says `backend/app/orchestration/agent_registry.py` holds the roster. True for the router table. The live roster is `backend/app/agents/registry.py` (Doctrine Appendix B lists it correctly).
- Doctrine fields `agent_id`, `capabilities`, `default_model`, `max_tier`, `cost_weight`, `tools` match `RegisteredAgent`. `default_model` is a tier name (`haiku` or `sonnet`), never a model id; ids come from `agents/model_tiers.py`.
- Doctrine tool names `diagnose_disease` and `recommend_protocol` do not exist. The CAO's tools are in the CAO row.
- Doctrine says the COO is the ONLY agent that approves hotfixes, memory writes and deployments. In code the COO approves hotfixes (`coo_approve_hotfix`) and promotes probation memory (`promote_memory`), both only with `COO_AUTO_APPROVAL` on. Nothing in the COO's reach deploys anything.
- Doctrine says the CTO always gives copy-pasteable commands. `prompts/persona.py` (`CTO_ENGINEER_PROMPT`, ZERO FRICTION block) says to give a high-level summary first and copy-pasteable steps when asked.
- Doctrine 2.3 lists the CEO as an agent. `agents/ceo_agent.py` is a tool surface only (`approve_internal_document`); nothing imports it, so no route or model reaches it.

### 3.2 Per-request routing ladder (code)

- Tier order: `free < pro < enterprise < consultation < internal`, defined once in `shared/constants.py::TIER_HIERARCHY`. `orchestration/agent_registry.py::TIERS`, `orchestration/orchestrator_agent.py::TIER_HIERARCHY` and `memory/controller.py::TIER_LEVELS` are that same object under their old names (section 6.6).
- Unknown tier name fails closed to `free` (`normalize_tier`).
- Router `max_tier` per agent: `dr_aqua` free, `coo` pro, `cao` enterprise, `cto` enterprise, `cso` enterprise, `cmo` consultation.

Sources: `agents/registry.py`, `orchestration/agent_registry.py`, `agents/dr_aqua.py`, `agents/dr_aqua_guards.py`, `agents/cao_agent.py`, `agents/coo_agent.py`, `agents/cto_agent.py`, `agents/cmo_agent.py`, `agents/cso_agent.py`, `agents/cos_agent.py`, `agents/cos_cost_tools.py`, `agents/exec_tools.py`, `agents/exec_approval.py`, `agents/exec_requests.py`, `agents/hotfix_support.py`, `agents/cto_code_tools.py`, `agents/ceo_agent.py`, `agents/prediction_tools.py`, `agents/internal_rag_tools.py`, `agents/operational_approval.py`, `prompts/persona.py`, `prompts/role_protocols.py`.

## 4. Commercial Context (SaaS Tiers)

Source: SaaS Development Brief section 2 (dated Nov 17, 2026) and Doctrine 1.4. Prices are the brief's "suggested" figures. No billing code exists (section 4.4).

### 4.1 Tier table

| Tier | Price (brief) | Access (brief) | Access in code | Memory layers enabled (policy) |
|---|---|---|---|---|
| Free | $0 | Dr. Aqua only, public knowledge, no memory, 10 messages per 5 hours | Dr. Aqua only (`api/dr_aqua.py`). Limit: 10 per 5 h in the backend (`governance/rate_limit.py`) and 10 per 4 h in the frontend (`frontend/src/lib/plans.ts::FREE_PLAN`) | Semantic only. `lock_memory_for_free` strips `save_memory` and `search_memory` |
| Pro | $49 to $99 per month | Dr. Aqua plus episodic memory, cross-chat context | Dr. Aqua. Backend limit is also 10 per 5 h for Pro (`RATE_LIMITED_TIERS = {free, pro}`); frontend paid limit is 100 per 2 h (`PAID_PLAN`). The COO is gated at `pro` in the live registry but its endpoint is key-gated internal | Semantic and episodic |
| Enterprise | $499 to $999 per month | Direct CAO, epistemic and predictive memory, audit trail | CAO and CSO (`min_tier` enterprise). Decomposition, synthesis, conflict detection and scenario modelling apply here and above | Semantic, episodic, epistemic, predictive |
| Consultation (Tier 4 in the brief) | $5,000 to $50,000 or more per project | Full boardroom, multi-agent synthesis, strategic report | `POST /api/boardroom` accepts `consultation` and `internal` (403 otherwise); a consultation report is delivered when the COO gate passes, with NO CEO approval (an internal one is still held for the CEO: section 5.8). A consultation question sent to `POST /api/cos` is handed to the same boardroom (202, no report in the answer). The CMO and the CTO are gated at `consultation` | All four, plus multi-agent synthesis, a trade-off table and forecasts dated up to 10 years (section 5.6) |
| Internal (staff, not sold) | none | Staff and the executives' own tools | `internal` is the top rung. Adds the Century Internal RAG tools. Frontend role `internal` is unmetered | All four plus the internal knowledge base |

- The frontend `Role` enum has `free`, `pro`, `research`, `enterprise`, `internal`. There is no `consultation` role: Consultation is reached by the platform's own server naming the tier on a key-gated call. `research` maps to backend `pro` (`api/dr_aqua.py::ROLE_TO_TIER`).
- Tier names in code: `free`, `pro`, `enterprise`, `consultation`, `internal`. "Tier 4" means three different things in the docs: Consultation (brief and Doctrine 7.1), internal-only (Doctrine 4.5 and the internal RAG, `internal_rag_tools.TIER_NUMBERS`), and the fail-safe immune stage (Doctrine 5.1). In code comments "Tier 4" usually means the internal tier. Use the names, not the numbers.

### 4.2 Memory layers per tier (policy table: what the gate would allow)

| Layer | Free | Pro | Enterprise | Consultation | Internal | Policy source |
|---|---|---|---|---|---|---|
| Semantic | ✅ | ✅ | ✅ | ✅ | ✅ | `memory/controller.py::POLICY["tiers"]["semantic"]` = free |
| Episodic | ❌ | ✅ | ✅ | ✅ | ✅ | `POLICY["tiers"]["episodic"]` = pro |
| Epistemic | ❌ | ❌ | ✅ | ✅ | ✅ | `POLICY["tiers"]["epistemic"]` = enterprise |
| Predictive | ❌ | ❌ | ✅ | ✅ | ✅ | `POLICY["tiers"]["predictive"]` = enterprise |

### 4.3 What an end user can actually reach today (code reality)

| Layer | Wired to a user request? | Evidence | Gap against the brief |
|---|---|---|---|
| Semantic | ✅ Yes | `rag/knowledge_retriever.py::with_knowledge`, called by every executive and `agents/dr_aqua.py` | None for retrieval itself. The chitchat skip and per-tier Gaussian parameters are in the plan and applied only when the optimizer is `on` and has learned entries. Since B-088 the five executives also size the `knowledge_base` search by the end user's tier and the plan's query type (section 5.5, Part 3). Dr. Aqua does not yet (B-089) |
| Episodic | 🚧 Executives only, per ROLE not per USER | `ExecutiveMemory` has `role` and no user or tenant column (`schema.prisma`) | The brief promises a per-user "digital twin". Not built. Rules from `orchestration/memory_controller.py` are filed per owner, but the shared executive pool (`POOL_USER_ID`) is the only owner with an episode source |
| Epistemic | 🚧 Partly | `memory/controller.py::confidence` scores notes served by `search_memory`. Conflict detection: `orchestration/conflict_detector.py` (`ENABLE_CONFLICT_DETECTION`, off) | Only `episodic` is wired in the gate (`POLICY` comment). No end-user call site for epistemic or predictive policy |
| Predictive | 🚧 Partly | `agents/prediction_tools.py::record_prediction` (CAO and COO; enterprise, consultation and the founder's `internal` console, B-084), `Prediction` table, 24 h job resolves | Resolution needs measured outcomes (`FarmRecord` rows). The CEO supplies them with `POST /api/cso/upload_outcome` (section 6.5), the one writer of that table (`governance/farm_outcome_store.py`; `governance/farm_records.py` and `orchestration/memory_controller.py::_farm_outcome_sync` only READ it). Nothing sends outcomes by itself yet (IoT is backlog B-052), and no real upload has been made (`TODO: verify`). Unresolved predictions expire after 60 days (`EXPIRE_AFTER_DAYS`) |

- User tier on memory calls: since PR #94 each executive calls `memory_controller.set_user_tier(user_tier)` before `with_memory` (`cao_agent.py`, `coo_agent.py`, `cmo_agent.py`, `cto_agent.py`, `cso_agent.py`). With no tier given, the agent's own `min_tier` decides (`memory/controller.py::_tier_ok`). A tier that is given but unknown counts as `free`.
- The tier is the caller's claim on key-gated endpoints: the platform's server holds the key and names the tier. Dr. Aqua resolves the tier on the server from the `User` table (`api/dr_aqua.py::resolve_tier_from_auth`).

### 4.4 Brief claims with no code behind them

- Stripe or any billing: none. The only repository hit is a path rule in `agents/coo_escalation.py` that escalates billing-related edits to the CEO.
- ARIMA or LSTM forecasting: none. A consultation or internal prediction may now be DATED up to 10 years out (section 5.6), but nothing forecasts. (Per-user isolation of executive episodic memory exists since B-054; the `ownerId` migration must be applied to a database before user-owned memories can be saved there.) The forecasting code is Monte Carlo scenario modelling (`orchestration/scenario_modeler.py`) and threshold or target tracking (`agents/prediction_tools.py`).
- Mobile app, third-party API, white label, multi-language, IoT sensors, speech input: none.
- GDPR or CCPA compliance: `TODO: verify` (no code or document in the repository states or tests it).

Sources: `memory/controller.py`, `agents/dr_aqua_guards.py`, `api/dr_aqua.py`, `governance/rate_limit.py`, `frontend/src/lib/plans.ts`, `frontend/prisma/schema.prisma`, `api/boardroom.py`, `agents/registry.py`, `agents/internal_rag_tools.py`, `orchestration/memory_controller.py`, `agents/prediction_tools.py`, `rag/knowledge_retriever.py`, `agents/coo_escalation.py`, Doctrine 1.4 and 7, SaaS Brief 2 to 4.

## 5. Orchestration Flow

Entry point: `backend/app/orchestration/chief_of_staff.py::orchestrate_request(query, user_tier, history=None, user_id=None, execute=True)`. It is SYNCHRONOUS (callers use `asyncio.to_thread`) and the Doctrine's `async def` pseudo-code (13.2.1) is not the real signature. It returns a plan dict.

Callers (only the API layer imports it): `api/cto.py` (CTO pilot), `api/cos_gateway.py` (CAO, COO, CMO, CSO, Dr. Aqua, CoS: plan only, `execute=False`), `api/cos.py` and `api/boardroom.py` (full run, `execute=True`). `api/cos_gateway.py::immune_blocked` also imports its `_immune_screen` (section 7.4).

Master switches (all read on every request): `ENABLE_CHIEF_OF_STAFF` plus the endpoint flag `ENABLE_CHIEF_OF_STAFF_{CAO,COO,CMO,CSO,DR_AQUA,COS}`. The CTO pilot uses the master switch only. Production values in `render.yaml`: master, CAO, COO, CMO, CSO `true`; DR_AQUA `false`; COS not set (default off).

### 5.1 Steps in execution order

| # | Step | Input | Output | File and function | Failure mode | Graceful degradation |
|---|---|---|---|---|---|---|
| 0 | Cost ledger (only when `ENABLE_ORCHESTRATION_COST_TRACKING`) | the call arguments | a bound `OrchestrationLedger`; plan later gains `cost` and `kill_switch`. For a multi-agent run, ONE `plan_created` audit row is written BEFORE the specialists run (section 10.5) | `chief_of_staff._orchestrate_tracked`, `chief_of_staff._log_plan_created`, `orchestration_ledger.run_ledger` | Ledger or audit row fails | Plan returned without those two keys. `record_call` never raises. A `plan_created` row that cannot be written is a note on the plan and the run goes ahead |
| 1 | Normalise tier | raw `user_tier` | one of the five tier names | `agent_registry.normalize_tier` | Unknown or non-text tier | Fails closed to `free`, with a note on the plan |
| 2 | Immune screen (only when `execute=True` and `ENABLE_IMMUNE_SYSTEM`) | query, tier | `None` (go on) or a refused plan with `immune.blocked` | `chief_of_staff._immune_screen` then `immune_guardrails.injection_report` (section 7) | Haiku check fails | FAILS OPEN: the request goes on. A strong regex rule blocks with no model call. A blocked query writes one `immune_system_triggered` row |
| 3 | Conscious layer start (only when `ENABLE_CONSCIOUS_LAYER`) | query, user id | background handle | `conscious_layer.start` | Thread fails or times out (6 s `CONSCIOUS_COLLECT_TIMEOUT_SECONDS`) | Answer goes without a tone block. Routing is never delayed |
| 4 | Decompose (Enterprise and Consultation only, request of 40 characters or more, not destructive) | query, tier | list of sub-tasks (one item when simple) | `chief_of_staff._decompose` (Sonnet, 3000 tokens, 45 s) | Model error, bad JSON, circular dependency | Returns the single-item fallback (the original request as one task) |
| 5 | Classify | query, last user message if the query is 60 characters or less | one of `factual`, `analytical`, `strategic`, `routine_code`, `chitchat`, `scientific` | `chief_of_staff.classify` (Haiku, 20 tokens, thinking disabled, 8 s timeout) | No key, timeout, error, unreadable label | Keyword classifier `_rule_based_label`. A destructive request can never be `routine_code` (code rule). Source recorded in `classification_source` |
| 6 | Route to agents | query type, tier | agent list, notes, `refused` flag | `chief_of_staff._route` using `_ROUTES` | Tier cannot reach a REQUIRED first agent (`routine_code`, `strategic`) | Refused, not downgraded. Others downgrade to `dr_aqua` with a note |
| 7 | Gaussian parameters | query type, tier, agents | `rag_config` (`top_k`, `similarity_threshold`) and `memory_config` (`salience_threshold`) | `chief_of_staff._gaussian_config`, `optimization_engine.get_engine().gaussian_for` | No entry, entry expired, store unreadable | Baseline parameters. Applied only for Pro, Enterprise, Consultation and optimizer mode `on`; `shadow` only logs |
| 8 | Execution constraints | query type, agents | `max_tool_rounds`, `max_output_tokens`, `allowed_tools`, `disabled_tools`, `tools_by_agent`, `model_override` | `chief_of_staff.generate_execution_constraints`, limits in `_LIMITS` | Unknown query type or unregistered agent | Raises `ValueError` (a programming error, never a user error) |
| 9 | Self-optimization | constraints | tightened constraints and a `confidence_score` | `chief_of_staff._optimize`, `optimization_engine.tighten` | Any error | Baseline constraints, `decision: skipped`. Only ever TIGHTENS, Enterprise and Consultation only |
| 10 | Memory write gate | query type, tier, agents, constraints | constraints with `save_memory` removed for each agent the controller refuses, plus distilled `rules` (Enterprise and Consultation) | `chief_of_staff._gate_memory`, `orchestration/memory_controller.py::should_save_memory` and `rules_for` | Any error | Constraints unchanged. In `shadow` the decision is recorded and the tools are left alone |
| 11 | Conscious layer collect | handle | tone profile or `{status: timed_out}` | `conscious_layer.collect` | Not ready | No tone, routing goes on |
| 12 | Parallel execute (only `execute=True`, two or more sub-tasks, not refused) | sub-tasks, tier, user id | executor result with per-task status | `parallel_executor.execute_plan` on a fresh `SharedContext` | A specialist fails | That task is marked failed, the others finish. A bug in the executor produces a `failed` result, never an exception |
| 13 | Immune review (only `ENABLE_IMMUNE_SYSTEM`) | specialist answers | flags and a spend report | `chief_of_staff._immune_review`, `immune_guardrails.validate_agent_output` | Haiku fails | Answers kept, flagged never rewritten. A spend meter stops the NEXT specialist call after 3x the tier's expected tokens |
| 14 | Conflict detection (only `ENABLE_CONFLICT_DETECTION`, two or more answers) | answers | `conflict_report`, audit row `epistemic_conflict_detected` | `chief_of_staff._detect_and_log_conflicts`, `conflict_detector.detect_conflicts` | Any error | No report. It flags, never blocks |
| 15 | Scenario modelling (only `ENABLE_SCENARIO_MODELING`, Enterprise and Consultation, a "what if" request) | query | `scenario_report`, audit row `scenario_model_run` | `chief_of_staff._model_and_log_scenarios`, `scenario_modeler.run_scenarios` | No key or bad proposal | No report. Runs in parallel with the specialists |
| 16 | Synthesis (Enterprise and Consultation, more than one sub-task) | shared context, conflicts, scenarios | `final_response` text with a Confidence and Evidence section | `synthesizer.synthesize` (Sonnet, 4096 tokens) | Model fails or no key | Labelled join of the findings (`fallback_join`) |
| 17 | Tone and audience | answer | styled answer | Tone block appended to each specialist prompt (`tone_adjuster.apply_tone`) | Layer off or failed | Unstyled answer |
| 18 | Plan audit (only with cost tracking) | plan | `AdminAuditLog` row `orchestration_plan`, plan gains `cost` | `chief_of_staff._record_plan_audit` (3 s timeout) | No database or timeout | No row, plan still returned |

### 5.2 Differences from Doctrine 13.2.1

- Order: the Doctrine puts classify before decompose. The code runs `_decompose` first, then `classify`, then routes.
- No "memory read" step lives in this function. Reads happen inside each agent through `memory_controller.with_memory` and `memory_tools` (section 6).
- The COO quality gate (Doctrine step 10) is not part of `orchestrate_request`. It exists for consultations: `agents/consult_quality_gate.py` (used by `agents/consultation.py`, `POST /api/orchestrate/consult`) and as the report gate in `api/boardroom.py`. Since 1.20 every consultation-tier question on `POST /api/cos` reaches that same gate, because it is handed to the boardroom (section 5.6). Since 1.22 a consultation report is delivered when the gate passes and only an internal one waits for the CEO (section 5.8).
- `memory_controller.plan_writes` does not exist. The call is `should_save_memory`.
- Plan-only runs (`execute=False`) classify, route, limit, optimize and gate memory, and decompose, but run no specialist, make no synthesis and skip the immune screen (a plan-only call cannot stop the endpoint's own agent).
- The direct endpoints (`/api/cao`, `/api/coo`, `/api/cmo`, `/api/cso`, `/api/cos`) and `POST /api/boardroom` now screen the query before any model call (`cos_gateway.immune_blocked`, section 7.4; a block is a 400). Before the endpoint-screening change (`9b68a7d` on `feat/immune-system-screening`) they were not screened (the 2026-12-13 note). Still not screened: `/api/dr_aqua`, `/api/cto`, `/api/orchestrate/*`, `/api/council`, and the history and context of every endpoint.

### 5.3 Plan keys (what a caller can rely on)

`execution_mode` (`single`, `plan_only`, `parallel`), `decomposition`, `parallel_execution`, `synthesis`, `final_response`, `status` (`ready` or `refused`), `query_type`, `classification_source` (`llm`, `fallback_rules`, `empty_query`, `immune_system`), `user_tier`, `selected_agents`, `constraints`, `confidence_score`, `optimization`, `rag_config`, `memory_config`, `gaussian`, `memory_gate`, `estimated_cost_weight`, `high_risk`, `router`, `notes`. Optional: `conscious`, `immune`, `cost`, `kill_switch`.

### 5.4 Per-query-type limits (`chief_of_staff._LIMITS`: rounds, output tokens)

| Query type | Agents (preferred order) | First agent required | Rounds | Tokens | Model tier |
|---|---|---|---|---|---|
| chitchat | `dr_aqua` | no | 0 | 300 | haiku |
| factual | `dr_aqua` | no | 2 | 1000 | haiku |
| routine_code | `cto` | yes (refused below the CTO's router tier `enterprise`) | 3 | 800 | haiku |
| analytical | `cao` (else `dr_aqua`) | no | 4 | 2500 | sonnet |
| strategic | `cao`, `coo` | yes | 6 | 4000 | sonnet |
| scientific | `cso` (else `dr_aqua`) | no | 0 | 4000 | sonnet |

- `dr_aqua` alone is capped at 1000 output tokens whatever the type (`FALLBACK_MAX_OUTPUT_TOKENS`).
- Memory tools are off for `routine_code`, `chitchat`, `factual`. `analytical` and `scientific` may recall but not save. Only `strategic` may save.
- Withheld in every orchestrated run: `review_executive_task`, `notify_ceo_of_critical_decision`, `promote_memory`, `consolidate_memories`, `review_immune_flags`, `recommend_immune_tuning`, `coo_approve_hotfix` (`WITHHELD_IN_ORCHESTRATED_RUNS`).

Sources: `orchestration/chief_of_staff.py`, `orchestration/agent_registry.py`, `orchestration/parallel_executor.py`, `orchestration/synthesizer.py`, `orchestration/conscious_layer.py`, `orchestration/orchestration_ledger.py`, `api/cos_gateway.py`, `api/cto.py`, `api/boardroom.py`, `governance/immune_guardrails.py`, `render.yaml`, `backend/docs` capability notes.

### 5.5 Gaussian RAG optimization (`ENABLE_GAUSSIAN_RAG_OPTIMIZATION`, Parts 1 and 2 of the sweep, B-071)

- **What exists already (unchanged):** `orchestration/gaussian_optimizer.py` tunes `top_k`, `chunk_size`, `similarity_threshold`, `salience_threshold` and `decay_rate` per tier and query type. `chief_of_staff._gaussian_config` reads the tuned values into the plan (`rag_config`, `memory_config`) and only the CTO applies them (`cto_agent.tuned_retrieval`). Section 5.1, step 7.
- **What Part 1 adds:** a durable Postgres home for that state, and a way for the CTO's own `internal` tier to be learned from. Both sit behind one new flag. Nothing else changes.
- **The flag:** `ENABLE_GAUSSIAN_RAG_OPTIMIZATION`. Default off. Truthy values are exactly `on`, `true`, `1`, `yes` (case and spaces ignored); anything else, unset included, is off. Read on every call.
- **It is an additional gate on top of `ORCHESTRATION_OPTIMIZER`, never a replacement:**
  - `ORCHESTRATION_OPTIMIZER` off (or a typo, which means off): everything stays off, whatever the new flag says.
  - `ORCHESTRATION_OPTIMIZER` on or shadow, new flag off: behaviour is exactly what it was. The JSON files are the state and the tuned tiers are pro, enterprise and consultation.
  - `ORCHESTRATION_OPTIMIZER` on or shadow, new flag on: the state moves to Postgres and `internal` is tuned too. In `shadow` nothing is recorded, saved or applied, as before.
- **Effective optimized tiers:** `optimization_engine.effective_optimized_tiers()` (which is `gaussian_optimizer.active_tiers()`). Flag off: `pro`, `enterprise`, `consultation`. Flag on: those plus `internal`. The module constants `OPTIMIZED_TIERS` and `TIER_POLICY` are NOT changed, so the flag-off tiers cannot drift. `OPTIMIZATION_TIERS` (the tiers whose constraints are tightened, enterprise and consultation) is a different list and is untouched.
- **Why `internal`:** the CTO is internal-only (`api/cto.py::COS_PILOT_TIER = "internal"`) and is the only agent that writes retrieval records. Before this, its records were discarded at the harvest (`retrieval_observation`) and its plan was skipped at `_gaussian_config`, so nothing could ever be learned from real traffic. No tier is mapped to another: `internal` is `internal`.
- **The `internal` policy (`INTERNAL_TIER_POLICY`, used only with the flag on):** cost weight 0.20 and `top_k` cap 8 as for enterprise, but `may_spend_more` is false, so it can only tighten until real data says otherwise.
- **New Postgres tables (migration `20261219120000_add_gaussian_rag_state`):**
  - `GaussianState`: one row per tier and query type, unique on the pair. Columns: the newest observations (JSON), `ragConfig` and `memoryConfig` (JSON, the entry the daily job adopted), timestamps.
  - `GaussianHarvestState`: one row, key `audit_log`, holding the harvest watermark (the newest `AgentAuditLog` time already turned into observations).
- **What goes through them (`governance/gaussian_state_store.py`):** the optimizer's observations and watermark (`GaussianOptimizer(durable=...)`), and `rag_config` and `memory_config` (`PgParamStore`). `constraints`, `last_run`, predictions, rules and sources are unchanged.
- **No text is stored.** Every observation and every config entry goes through an allow-list on the way in and the way out: numbers, short status words and ISO timestamps only. No query, answer or excerpt can reach the tables.
- **Fallback to the JSON files:** `backend/var/gaussian_optimizer.json` and `backend/var/orchestration_params.json` stay as the fallback. With no database, the migration not applied, or the database failing, every read and write uses them exactly as before. A write Postgres refuses goes to the file, so nothing is dropped.
- **Failure cooldown:** after a database failure the store does not ask again for 60 seconds (`FAILURE_COOLDOWN_SECONDS`), so a down database never adds its connect timeout to a request. Reads are cached for 15 seconds. A missing table logs one warning naming the migration. The store never raises into a request.
- **The watermark:** it is written in the same transaction as the observations it covers, so it never runs ahead of them. If that write fails, neither is stored in Postgres, the file carries both together, and nothing is counted twice.
- **Turning the flag on does not import an existing JSON file.** Postgres starts empty, which reads as "nothing learned yet". Turning it off again serves whatever the files hold. A change made while only the file was in use stays invisible once Postgres is back (Postgres is the authority).
- **Not done in Part 1, on purpose:** `chunk_size` (acts at ingestion) and `decay_rate` (acts in consolidation) are tuned and stored but still not applied per request. Dr. Aqua and CSO outcome intake are untouched. `governance/immune_threshold_tuner.py` (immune thresholds, section 7.2) stays a separate optimizer.
- **Rollback:** set the flag to `false` (or unset it). No deploy, no data change. The tables can stay.
- **Tests (Part 1):** `tests/test_gaussian_state_store.py` (88 tests, 5 of them on the real LOCAL database only), plus the existing `tests.test_gaussian_optimizer` and `tests.test_optimization_engine`.

**Part 2: the CAO, COO and CMO join (same flag, no new variable, no migration).**

- **What changes with the flag ON:** the three agents' own library search (`_build_system_prompt` in `cao_agent.py`, `coo_agent.py`, `cmo_agent.py`) receives the plan's tuned `top_k` and `similarity_threshold`, and each answer leaves a retrieval record under `executionMeta.chief_of_staff.applied.retrieval`, which the daily harvest (`optimization_engine.retrieval_observation`) already knows how to read. All the logic is in one shared helper, `agents/exec_retrieval.py`, so the three cannot drift apart. It copies the CTO's logic and imports nothing from `cto_agent.py`; the CTO's own path is untouched.
- **What stays exactly as it was with the flag OFF (or `ORCHESTRATION_OPTIMIZER` off):** the three agents call `retrieve_context_with_sources(query)` with no other argument, nothing is added to `executionMeta`, and `cited_ratio` is never computed. `exec_tools.cos_meta` and `plan_execution_meta` take a new optional `retrieval` argument, default `None`; with `None` the stored record is byte-identical to before (a test pins it).
- **Tuned arguments:** only from a plan whose `status` is `ready`, re-checked in the helper: `top_k` a whole number from 1 to `MAX_TUNED_TOP_K` = 10 (one shared ceiling: the CTO's own, and the optimizer's widest tier cap; tests pin both), `similarity_threshold` above 0 and at most 1. Anything else is dropped and the call is the old one.
- **Not tuned, on purpose:** `read_knowledge_base` (the model's own tool call, with its own query string, in `exec_tools.py`). Tuning a tool call's retrieval is a separate question (backlog B-072).
- **When a record is written:** all of: the flag is on, a plan exists, its status is `ready`, its `user_tier` and `query_type` are known, the search returned excerpts, and a mean similarity could be computed. Otherwise no record, never a made-up one.
- **What the record holds (numbers only):** `params` (the `top_k` and threshold really used, else the defaults 5 and 0.0), `relevance_score`, `token_cost` (prompt characters / 4), `mean_similarity` and `cited_ratio`. No query, answer, excerpt or `model_text`. The record builder is handed only the sources (their numeric scores), the prompt's character COUNT and the computed ratio; the helper has no logger.
- **Relevance score:** the base is always the mean similarity of the excerpts returned. When `cited_ratio` is known the score is 0.5 x mean similarity + 0.5 x `cited_ratio` (`CITED_RATIO_WEIGHT`), clamped to 0..1. When it is `null` the score is the mean similarity alone. With no mean similarity there is no record: the ratio never replaces it.
- **`cited_ratio`:** distinct `[n]` the answer cites, with n from 1 to the number of excerpts retrieved, divided by that number. `null`, not 0, when no valid citation is found or the text is not available: citations are optional in the prompts, so 0 would mix "retrieved and not cited" with "the model did not cite", "post-processing removed them" and "the extractor could not tell". Conservative on purpose: `[K1]`, `[M1]`, `[1](url)`, `a[1]`, `[1, 2]` and any number outside 1..N are not counted.
- **Which text:** the model's own `model_text` (the same text `extract_sources` and `score_response` read), before the language guard and the strategic layer rewrite the answer. Never the polished text.
- **Limits:** relevance still means how well the excerpts matched the question and, when cited, how many the answer used; it is not a measure of whether the answer was good (the engine blends a reviewer's verdict in later). The real model is only asked to cite as `[n]`; whether it does is not proven here. The token cost is an estimate. No real traffic has produced such a record yet: this is verified only on a scripted model, and the flag is off until Joe turns it on.
- **Tests (Part 2):** `tests/test_exec_retrieval.py` (35 tests, no database, no network): extractor, blend, record, flag gating, the three agents end to end on a scripted model (flag off is the old call and the old audit row), and that the engine reads an agent's record back as an observation.

**Part 3: dynamic RAG parameters per tier and query type (B-088, Doctrine 4.4 and 7.2; same flag, no new variable, no migration).**

- **The gap it closes:** the `knowledge_base` search (`rag/knowledge_retriever.py::with_knowledge`, which every executive calls) used a fixed `top_k` of 3, one score floor (`KNOWLEDGE_MIN_SCORE`, 0.25) and one excerpt cap (4000 characters) for every tier, and never read the optimizer. Parts 1 and 2 tuned a different search (the agent's own library search, `rag/retrieval.py`), which is unchanged.
- **The function:** `knowledge_retriever.get_dynamic_rag_params(tier, query_type)` returns `{tier, query_type, top_k, chunk_size, similarity_threshold, max_excerpt_chars, source}`. `source` is `optimized` or `static_default`. `with_knowledge(system, agent, query, tier=, query_type=)` calls it and uses `top_k`, the floor and the excerpt cap. The agents build those two arguments with `knowledge_args_for(user_tier, execution_plan)`: the END USER's tier (never the plan's) and the Chief of Staff's own `query_type` from a `ready` plan (never guessed; `None` just means no tuned lookup).
- **Static defaults (`TIER_RAG_POLICY`):** used with the flag off, with the optimizer in `shadow` or `off`, for a tier or query type with nothing tuned, for an expired or inactive entry, and whenever the state store fails.

| Tier | Default `top_k` | Ceiling `top_k` | Floor (min) | Excerpt cap |
|---|---|---|---|---|
| free | 2 | 3 | 0.35 | 1500 characters |
| pro | 3 | 5 | `KNOWLEDGE_MIN_SCORE` (0.25) | 4000 |
| enterprise | 3 | 8 | 0.25 | 4000 |
| consultation | 3 | 10 | 0.25 | 4000 |
| internal | 3 | 8 | 0.25 | 4000 |

- **What did not change for paid tiers:** their defaults are exactly what the code did before (3 excerpts, the 0.25 floor, 4000 characters). Only Free is made smaller. The ceilings are the optimizer's own tier caps (`gaussian_optimizer.TIER_POLICY`, `INTERNAL_TIER_POLICY`); a test pins that they agree. An unknown or missing tier is treated as Free, never higher.
- **Optimized values:** only with `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` on AND `ORCHESTRATION_OPTIMIZER` `on` (not `shadow`), for a tier and query type that has an ACTIVE entry younger than 30 days (`OptimizationEngine.gaussian_for`: Postgres when the flag is on, else the JSON file). The tuned `top_k` is clamped to 1..the tier's ceiling, the tuned threshold can only RAISE the floor (never below the tier's own, never above 0.6), and the excerpt cap is always the tier's. A junk value is ignored value by value.
- **Failure behaviour:** the lookup runs in a worker thread with a 2 s limit. A timeout, a raising store or a corrupt file gives the static defaults and one log line carrying only the exception type. It never raises and never blocks an answer.
- **With no tier given:** `with_knowledge` is exactly the old call (the caller's `top_k`, the `KNOWLEDGE_MIN_SCORE` floor, 4000 characters) and the store is never read. Every existing caller that passes no tier is unchanged.
- **Wired:** CAO, COO, CMO, CTO, CSO (`knowledge_args_for(user_tier, execution_plan)`). The CTO and CSO pass their own `user_tier`. **Not wired: Dr. Aqua and the CoS.** Dr. Aqua is the only agent the Free tier reaches, and a pinned test (`test_agent_memory_tool_usage`, B-080) says her answer function takes no user and no tier, so the Free clamp is built, tested and NOT yet live for real Free users. Owner decision B-089. The CoS keeps `with_cross_domain_knowledge` unchanged.
- **`chunk_size`:** tuned and stored, reported in the result, but a request cannot change a chunk that was cut at ingestion. The per-request equivalent is the excerpt cap above. Applying `chunk_size` means re-ingesting; it is not done.
- **The agent's own library search (Parts 1 and 2):** unchanged. It still takes `top_k` and the threshold from the plan's `rag_config` through `exec_retrieval`.
- **Limits:** no real traffic has produced a tuned entry (the flag ships off), so the optimized path is proven on a temporary store only. The Free floor of 0.35 comes from the measured scores in `knowledge_retriever.py` (real matches 0.41 to 0.45), not from an A/B test. Rollback: unset the flag; nothing else changes.
- **Tests (Part 3):** `tests/test_rag_parameter_wiring.py` (38 tests, no network, no database: Pinecone is a fake index or a mock): the policy agrees with the optimizer's caps; Enterprise + analytical receives the optimizer's exact values and Pinecone is asked for them; Free is clamped whatever the store holds; an empty, expired, corrupt, raising or switched-off store falls back; the agents pass the right tier and query type.

Sources: `rag/knowledge_retriever.py`, `shared/constants.py`, `orchestration/gaussian_optimizer.py`, `orchestration/optimization_engine.py`, `orchestration/chief_of_staff.py`, `governance/gaussian_state_store.py`, `agents/exec_retrieval.py`, `agents/exec_tools.py`, `agents/cao_agent.py`, `agents/coo_agent.py`, `agents/cmo_agent.py`, `agents/cto_agent.py`, `agents/cso_agent.py`, `tests/test_rag_parameter_wiring.py`, `api/cto.py`, `frontend/prisma/schema.prisma`, `backend/.env.example`.

### 5.6 Tier 4 boardroom: what is wired (1.20, the last gaps the boardroom audit found)

| # | Piece | What it does | Where | Switch |
|---|---|---|---|---|
| 1 | Full executive team | The CTO's registry gate is `consultation`, so a consultation run seats the CAO, COO, CMO, CTO and CSO (five, not four with a gap). Enterprise still reaches CAO, COO and CSO and reports the CMO and CTO as tier gaps | `agents/registry.py` (`cto`), read by `council_governance.tier_allows`, `parallel_executor.can_execute`, `chief_of_staff._decomposer_agents` and `orchestrator_agent.enforce_tier_limits` | none |
| 2 | Forecast horizon | A prediction may be resolved up to 3,650 days (10 years) away for `consultation` and `internal`; every other tier, an unknown tier and no tier keep 730 days | `memory_controller.max_resolution_days(tier)`, `MAX_RESOLUTION_DAYS_LONG`, `LONG_HORIZON_TIERS`; `prediction_tools.parse_date(..., tier)` | none |
| 3 | One governed path | A consultation-tier question that `POST /api/cos` would have escalated is NOT run inline. It is queued as a boardroom session (`boardroom.launch_session`) and answered 202 `{status, job_id, governed_by, poll}`: no report in the answer. The COO quality gate follows in `api/boardroom.py`, and (since 1.22) the report is the subscriber's as soon as it passes: no CEO approval (section 5.8). Enterprise keeps the inline escalation. A 402 (over budget), 429 (busy) or 422 (over the boardroom's 4000 characters) reaches the caller as it is, not as a 502 | `api/cos.py::_hand_to_boardroom`, `GOVERNED_TIER`; `api/boardroom.py::launch_session`, `enqueue_session` | `ENABLE_CHIEF_OF_STAFF` and `ENABLE_CHIEF_OF_STAFF_COS` (unchanged) |
| 4 | Pre-launch cost check | Before a boardroom job is made, `check_launch_cost` prices the FULL consultation team plus a synthesis from the ledger's provisional allowances (`session_estimate`, no model call), compares it with `BOARDROOM_MAX_COST` (default $5.00) and refuses with HTTP 402 and the estimate when it is over. Every attempt writes ONE `AdminAuditLog` row, action `boardroom_cost_estimate` (numbers, decision, the question as a length and a short hash; no text). Applies to `POST /api/boardroom` and to the hand-off from `POST /api/cos` | `api/boardroom.py::check_launch_cost`, `max_cost_usd`, `session_estimate` | `ENABLE_ORCHESTRATION_COST_TRACKING` (off: no check, no row) |
| 5 | Trade-off table | The synthesizer prompt asks, for a decision question, for a `## Trade-Off Analysis` table with the columns Factor, Biological Risk, Market Reward, Operational Cost and 3 to 5 rows, each cell only from the findings or `not stated`. Code CHECKS the shape (`trade_off_table`) and, when it is missing or malformed, adds a visible note under the heading instead of writing cells itself. The result carries `trade_off: {present, rows}` | `orchestration/synthesizer.py` | none (the synthesis tiers only) |
| 6 | Dormant layers declared | `render.yaml` (both services) and `.env.example` declare `ENABLE_CONFLICT_DETECTION`, `ENABLE_SCENARIO_MODELING`, `ENABLE_CONSCIOUS_LAYER`, `ENABLE_STRATEGIC_LAYER` and `ENABLE_ORCHESTRATION_COST_TRACKING` as `false`, and `BOARDROOM_MAX_COST` as `5.00`. All five behave as before: they were off by being unset | `render.yaml`, `backend/.env.example` | each its own |

What this does NOT do, and what is still open (section 14.2 and `docs/BACKLOG.md` B-092 and B-093):

- **Nothing here ran on a real model.** Every number and every test uses scripted clients. Whether the model returns the table, whether the five-agent estimate is close to real spend, and whether the CTO's no-tools answer adds value are unmeasured.
- **The CTO answers as a review, with no tools.** It cannot read the repository or the farm's systems inside a boardroom run, so its technology view comes from the model's own knowledge and the question text.
- **The estimate is a planning figure.** It prices every specialist the tier reaches at the limits a sub-task gets by default; the decomposer may pick fewer. It is not a ceiling on spend: nothing stops a run that was allowed from costing more.
- **The forecast cap is a date limit, not forecasting.** A consultation prediction may now be dated up to 10 years out, but there is still no time-series model (ARIMA or LSTM), no market-data source and no competitor feed. The 60-day expiry after the resolution date is unchanged.
- **The scenario modeller still does not run for the example question.** Its trigger is a "what if" phrase (`scenario_modeler.is_what_if`); "Assess the viability of ... over the next 5 years" is not one. Its switch is also off.
- **No 50-page report.** The synthesis is capped at 4096 output tokens (`SYNTH_MAX_TOKENS`).
- **A consultation caller of `POST /api/cos` now gets a job id, not an answer.** A client that expects `reply` for that tier must poll `GET /api/boardroom/{job_id}` with the boardroom key and the same `X-User-Id`. No client in this repository was changed (`TODO: verify` that the founder console's proxy never sends `user_tier: consultation` to `/api/cos`).
- **A failed estimate does not stop a launch.** If the estimate itself cannot be computed (a bug), the failure is logged and the session goes ahead. Whether it should refuse instead is an owner decision (B-091).
- **The boardroom job store is still in process memory,** so a restart loses every job, and a consultation request handed over from `POST /api/cos` is lost the same way.

Sources: `agents/registry.py`, `api/cos.py`, `api/boardroom.py`, `orchestration/orchestration_ledger.py`, `orchestration/synthesizer.py`, `orchestration/memory_controller.py`, `agents/prediction_tools.py`, `render.yaml`, `backend/.env.example`, `tests/test_orchestration_audit_wiring.py`.

### 5.7 DeepAqua Studio: the multi-pass report generator (1.23, Track 2A, B-094)

**What it is.** A new package (`app/studio/`) and three routes (`api/studio.py`) that turn a RELEASED boardroom report into a branded Word and PDF report of many pages. It exists because the synthesizer is
capped at 4096 output tokens (about 3,000 words), far short of the 30 to 60 page report a Tier 4 engagement is sold on. It is OFF by default (`ENABLE_DEEPAQUA_STUDIO`).

**The pipeline** (`studio/pipeline.py`, all under ONE orchestration ledger):

| # | Phase | What it does | Where | Cost |
|---|---|---|---|---|
| 1 | Plan | One Sonnet call returns a JSON outline: chapters (title, target words, key points), assets (a chart or table tied to a chapter) and metadata. Code validates every field; an unusable reply falls back to the report type's STANDARD outline | `document_planner.py`, `outline_schema.py`, `report_types.py` | 1 call |
| 2 | Chapters | One Sonnet call PER chapter, in order, each given the boardroom report, the outline and a short code-made summary of the chapters before it. Each is saved to `chapters/<nn>_<slug>.md` | `chapter_generator.py`, `chapter_prompt.py`, `chapter_loop.py` | 1 call each, metered by sub-task `chapter-NN` |
| 3 | Assets | Charts (matplotlib, PNG) and tables (pandas, markdown) drawn ONLY from numbers and tables found in the boardroom report. No match, no asset: it is skipped and the reason is listed | `asset_generator.py`, `asset_data.py`, `asset_render.py` | local, $0 |
| 4 | Assemble | `final/report.docx` (python-docx) and `final/report.pdf` (ReportLab): cover, contents, header and footer with page numbers, chapters, assets where the writer marked them, an Appendix of what is missing. One markdown reader feeds both | `document_assembler.py`, `docx_builder.py`, `pdf_builder.py`, `markdown_blocks.py`, `template.py` | local, $0 |
| 5 | Deliver | The job becomes `completed` (everything written) or `partial`; one `report_generated` audit row; download links | `report_delivery.py` | none |

**Routes** (key `INTERNAL_STUDIO_KEY` in `X-Internal-Studio-Key`; the platform's own server holds it and makes the tier and user claims, as for the boardroom; each is 503 until the flag and the key are set):
`POST /api/studio/generate-report {query, boardroom_session_id, report_type?, user_tier, user_id}` answers 202 `{report_id, status: "queued", estimated_cost_usd}`; `GET /api/studio/reports/{id}` polls (owner only,
`X-User-Id`); `GET /api/studio/reports/{id}/download/{docx|pdf}`. Tier `consultation` or `internal` only (403). `report_type`: `investment`, `feasibility`, `market_analysis`, `strategic_brief` (the default). At most 2 reports run at once (429).

**Cost governance (Law 3).** Before anything runs the report is ESTIMATED from the ledger's own price table (`studio/cost.py`) and refused with 402 when it is over `STUDIO_MAX_COST` (default 5.00); the estimate prices
the type's maximum chapter count, so it is on the high side (about $0.50 to $0.85 on the allowances typed there). During the run each call is a ledger entry and a chapter is written only while the ledger says one more
fits: the rest become labelled placeholders. After the run the ledger's breakdown is the report's cost record. All dollars are ESTIMATES from the provisional `PRICING` table, not an invoice. The studio's switch and budget are
its own: they do not depend on `ENABLE_ORCHESTRATION_COST_TRACKING`.

**Audit (Law 1).** `AdminAuditLog` rows, actor `ai_studio`, target `StudioReport`: `studio_cost_estimate` (every launch attempt), `studio_outline`, `studio_chapter` (one each, with its tokens and cost), `studio_assets`,
`studio_assembly`, `report_generated` or `report_failed`. Rows hold ids, numbers and statuses; the question appears only as a length and a short hash, and no report text is stored.

**Graceful degradation (Law 4).** A chapter whose call fails, is cut off, comes back empty or is over budget is a labelled placeholder and the report still delivers. A skipped asset is dropped and listed. If one file format
fails the other is still delivered. Only a report with NO written chapter, or neither file, is a failure.

**The approval model.** The studio adds NO approval step: no staff gate, no CEO gate. The user is their own CEO. It reads ONLY a boardroom report the boardroom has already released, never a draft, because reading a draft
would route around the boardroom's own gate. "Released" means a boardroom job in status `delivered` (a subscriber's report: the COO gate passed, no CEO step, since the boardroom's 1.22 fix, section 5.8) or `approved` (an internal
report the CEO released). `api/studio.py::RELEASED_STATUSES` holds those two as plain strings, not as `boardroom.DELIVERED`, so this branch works whichever of the two branches merges first. **Merge order matters for what
works:** without the 1.22 boardroom fix no job is ever `delivered`, so a subscriber's report is not usable here until that fix is merged.

**What it does NOT do, and what is open** (backlog B-094 and B-093):

- **It has never run on a real model.** Every test uses a scripted client. Whether a real Sonnet returns an outline in the shape the validator wants, writes good chapters, stays inside the source and keeps to length is unmeasured. Run ONE report in staging and read it end to end before anyone is told this works.
- **Nothing checks a chapter's facts.** The prompts forbid invented figures and every chapter is told to say "the boardroom analysis does not establish this" where the source is silent, and charts and tables come only from the source's own numbers. But no gate reads the chapters, and there is no human review. The report carries an "AI-generated, not verified" notice.
- **It is only as rich as the boardroom report.** The boardroom keeps the synthesis (about 3,000 words), not the five executives' separate analyses, so 30 pages are elaboration of that synthesis. A thin source gives a padded or a short report; there is no market-data source, so no new facts enter.
- **Files are not durable.** Reports are written under `STUDIO_REPORTS_DIR` (default: the system temp folder) and the job registry is in memory, so a Render restart or deploy loses both. A download after that answers 410. Durable storage (the blob store) is a later step.
- **The Word contents page is a field.** Word fills the real table on open; a plain list is shown until then. The PDF's contents has page numbers.
- **The estimate is a planning figure.** The brief guessed $0.50 to $2.00 a report; this code's allowances give about $0.61 for a strategic brief and $0.85 for the largest investment report. A real chapter may use more or fewer tokens than the allowances.
- **Not built, on purpose** (the brief defers them): no image or video model (Track 2B), no PowerPoint (2C), no weekly token quotas (2D), no multilingual prompts (B-093; the PDF font does draw Vietnamese).
- **No client exists.** Nothing in `frontend/` calls these routes yet. They were exercised through the real FastAPI app with a scripted model, never from a browser.

Sources: `app/studio/*`, `api/studio.py`, `api/security.py` (the studio key), `tests/test_studio.py`, `tests/studio_support.py`, `tests/studio_sample.py`.

### 5.8 Boardroom approval model: a subscriber is their own CEO (1.22, a Track 1 fix, B-097)

**The founder's directive.** The CEO is the CEO of Century Aqua and DeepAqua only. A commercial subscriber (Pro, Enterprise, Consultation) is their own CEO: they decide whether a report satisfies them, and DeepAqua
assists and empowers them rather than acting as a gatekeeper. Before 1.22 the boardroom held EVERY finished report for our CEO, subscribers included. That contradicted the directive, and it also meant a subscriber
could not get a report at all unless staff released it.

| | Consultation (a subscriber) | Internal (our own staff) |
|---|---|---|
| Who may call `POST /api/boardroom` | yes (`user_tier` `consultation`) | yes (`user_tier` `internal`; 1.22 makes it an accepted caller so the held flow can be run and tested) |
| Pre-launch cost check | yes | yes (the same) |
| Immune screen | yes | yes |
| Pipeline | runs at the `consultation` tier (CAO, COO, CMO, CTO, CSO) | the same: the caller's tier changes the approval, not the team |
| COO quality gate | yes, fail closed | yes, the same gate, the same fail-closed rule |
| After the gate passes | status **`delivered`**: `final_report` is returned at once | status `pending_approval`: no report until our CEO releases it (`POST /api/boardroom/{id}/approve`, `INTERNAL_CEO_KEY` plus `X-Admin-Id`), then `approved` |
| After the gate fails | `failed`, no report | `failed`, no report |
| Audit rows | `boardroom_session`, then `boardroom_delivered` | `boardroom_session`, then `boardroom_awaiting_ceo_approval`, then `boardroom_approval` |
| On the CEO's pending list (`GET /api/boardroom/pending`) | never | yes |

**One decision, in one place.** `boardroom.needs_ceo_approval(tier)` decides, and it FAILS CLOSED: only a tier named in `COMMERCIAL_TIERS` (`pro`, `enterprise`, `consultation`) skips the CEO. `internal`, an unknown tier, a blank
tier or a non-text tier is held. A `Job` made without a tier defaults to `internal`, so forgetting to pass a tier holds the report, it never releases one. The job records the CALLER's tier (`Job.tier`) and the session audit row now
says it (it used to say `consultation` for every job).

**`POST /api/cos`.** It has no approval logic of its own: it hands a consultation caller's question to `boardroom.launch_session`, which queues a `consultation` job, so the same rule applies. Only its wording changed.

**What did NOT change.** The COO quality gate (its prompt, its code check, its fail-closed rule), cost governance (the pre-launch estimate, the budget, the 402), the immune screen, the 429 busy limit, the tier ladder, and every key.
`POST /api/boardroom/{id}/approve` still exists and still needs the CEO's key; it answers 409 for a delivered job.

**Honest limits and consequences.**
- **A subscriber now gets a report that no person at Century Aqua AI has read.** The COO gate is a model reading a model's report, and it catches unsupported figures and undisclosed gaps, not every error. That is what the founder's directive asks for; it is stated here so nobody assumes a human saw it.
- **Pro and Enterprise are named as commercial but cannot use the boardroom today** (it accepts `consultation` and `internal` only). They are listed so the rule is right if that ever changes.
- **`GET /api/boardroom/pending` and the founder console's `approved_today` count no longer see subscriber reports.** Staff have no queue for them and no visibility of them except the audit rows. Whether staff should be able to LOOK at delivered reports (not approve them) is an open question for the owner.
- **DeepAqua Studio** (a separate branch, not merged) reads only `approved` boardroom reports, so it cannot yet build from a subscriber's `delivered` one. That is a one-line change in that branch (accept `delivered` as well), deliberately not made here.
- **Nothing here ran against a real model.** The tests use a scripted Chief of Staff and a scripted gate.
- **Existing clients:** a client that waited for `approved` on a consultation job will wait for ever: the status is now `delivered`. No client in this repository does (the founder console reads `pending_approval` and `approved`, which still exist).

Sources: `api/boardroom.py`, `api/cos.py`, `tests/test_boardroom_approval.py`, `tests/test_boardroom.py`.

## 6. Memory System Operations

### 6.0 Current state (read this first)

| Item | Value | Where set |
|---|---|---|
| Executives' controller `backend/app/memory/controller.py` (`ctl`) | **ENFORCE** in `render.yaml` (production and staging), set by the B-005 pull request. It reaches a running service only if Render applies `render.yaml` to it (`TODO: verify`, owner-only: whether the services are Blueprint-linked); if not, set the variable in the Render dashboard. Staging follows a branch that is not on `origin` (section 11.4), so this merge does not change it. The code default is still **shadow** (an unset or unrecognised value means shadow, never enforce). The gates act (list below) and every decision is still logged (`AdminAuditLog` action `memory_decision`). A killed agent has no memory access in EVERY mode | `MEMORY_CONTROLLER_MODE` (`memory/controller.py::mode`; anything unrecognised means shadow) |
| Orchestration policy layer `backend/app/orchestration/memory_controller.py` | Code default **`on`**; `render.yaml` does not set `ORCHESTRATION_MEMORY`, so the dashboard value is owner-only. Archiving raw episodes is a second switch, default off | `ORCHESTRATION_MEMORY` (off, shadow, on; a typo means off), `ORCHESTRATION_MEMORY_ARCHIVE` |
| Which is definitive | `ctl` is the definitive controller (read and write gates on executives' memory). The orchestration module is its policy layer: it imports `ctl` and reuses its salience, clustering, tier table and soft archive. Do not merge them | `orchestration/memory_controller.py` docstring |
| Learned state storage | Postgres tables `MemoryRule` and `SourceReliability` (PR #94), falling back to the JSON file `backend/var/orchestration_params.json` when no database, the migration is missing or the database fails. Migration `20261218100000_add_memory_rule_and_source_reliability` | `optimization_engine.PgParamStore`, `governance/learned_state_store.py` |
| Production migration status | `TODO: verify` (owner-only). The owner states (2026-12-19) that the migrations are applied and shadow mode was monitored; the repository can show neither. Before that statement it was known to be applied to the LOCAL database only. Apply with the manual workflow `.github/workflows/prisma-migrate.yml` | owner-only |
| Review path for held memories | `GET /api/memory/probation` and `POST /api/memory/{signature}/promote`, key `INTERNAL_CEO_KEY` plus `X-Admin-Id` | `api/memory.py`, `memory/controller.py::review_promote` |
| While `enforce` is live | Read the report each week: `backend\venv\Scripts\python.exe backend\scripts\memory_decision_report.py` on real traffic | `render.yaml` comment, `scripts/memory_decision_report.py` |

- What to expect now that `enforce` is set: refused or held writes (reasons `low_salience`, `near_duplicate`, `tier`, `unknown_role`), notes waiting on probation for the CEO (`GET /api/memory/probation`, which needs `INTERNAL_CEO_KEY`: `TODO: verify` it is set in Render), and no episodic memory for free-tier users (the gate judges the end user's tier when the request carries one). The salience thresholds are PROVISIONAL (`memory/controller.py` docstring). Roll back by setting `MEMORY_CONTROLLER_MODE=shadow` (sections 11.5 and 12.3). Follow-up: backlog B-069.
- `enforce` effects (`memory/controller.py` docstring): a write below the salience floor or a near-duplicate is refused; a borderline write is saved on PROBATION (held back from readers); a read for an agent whose tier cannot use the store, or with too few words to search on, is not run; archived, probation, orphaned, stale or low-score notes are not served.
- Doctrine 16.6 says `MEMORY_CONTROLLER_SHADOW_MODE=false` exits shadow mode. That variable does not exist. The variable is `MEMORY_CONTROLLER_MODE` (values `off`, `shadow`, `enforce`). Shadow mode never blocks, so it cannot be why writes are missing (section 12.3).

### 6.1 Layer table

| | Semantic | Episodic | Epistemic | Predictive |
|---|---|---|---|---|
| Stores | Public knowledge chunks (papers, guides). Pinecone namespace `knowledge_base`, chunks tagged with `agent_access_list` | Lessons an executive saved: Postgres `ExecutiveMemory` row plus a Pinecone vector in namespace `executive_memory` (`PINECONE_NAMESPACE`). Also `ApprovedStrategies` (what the CEO approved) | Confidence of a note: `ExecutiveMemory.sourceType`, `reliability`, `lastVerifiedAt`, `recallCount`, `citationCount`, `calibrationScore`. Source weights: `SourceReliability` | Forecasts: Postgres `Prediction` table (threshold or target, resolution date, measured outcome, accuracy) |
| Tier access (policy) | free and up | pro and up | enterprise and up | enterprise and up |
| Tier access (wired) | All tiers, all executives | Executives, gate checks the caller's tier since PR #94 | Confidence is computed for every note the search returns, whatever the tier | Only the CAO and COO may log one, only for enterprise and consultation (`prediction_tools`) |
| Read gate (file and function) | `rag/knowledge_retriever.py::retrieve_knowledge` filters by `agent_access_list` in Pinecone and again in code; `with_knowledge` adds excerpts above `KNOWLEDGE_MIN_SCORE` (0.25) | Before the search: `memory/controller.py::decide_read` (tier, then at least 2 meaningful words). After: `_Hooks.on_hits` with `judge_hit` (status, score at least 0.25, age at most 365 days). Entry points: `with_memory`, `handle` | `memory/controller.py::confidence` (source weight x recency x verification x usage, cap 0.99), shown with a handle `[M#]` | `orchestration/memory_controller.py::source_factor`, `downgrade_claim`; scenario modelling reads `Prediction` but never writes it |
| Write gate (file and function) | Ingestion scripts only (`scripts/ingest_documents.py`, `sustainable_fetcher.py`). Web content is NOT routed through COO review | `memory/controller.py::decide_write`: known role, tier, a signed-in user on a per-user tier (`no_user`, B-054), salience (reject below 0.30, probation below 0.50), near-duplicate by Jaccard 0.80 over the last 200 rows of the same owner (`ownerId`). Plan level: `orchestration/memory_controller.py::should_save_memory` (only `strategic` may write) | Only a person sets `verified` or `disputed` (`schema.prisma` comment). The model path always writes `user_interaction` | `orchestration/memory_controller.py::record_prediction`: enterprise or consultation, resolution at least an hour ahead and within 730 days, at most 200 open |
| Consolidation schedule | None (documents are added, not merged) | `ctl.consolidate` merges similar PROBATION memories of one role into one active memory (Jaccard 0.50, cluster of 2 or more, at most 5 per run). Runs when the COO writes its audit report or calls `consolidate_memories`; applies only with `COO_AUTO_APPROVAL` on. Separately `orchestration/memory_controller.py::consolidate_episodes` turns clusters of 3 or more raw episodes into a rule (`MemoryRule`) inside the 24 h learning job; archiving raw episodes needs `ORCHESTRATION_MEMORY_ARCHIVE`. Old raw episodes are decayed by `decay_stale_episodes` in the same job (365 days, needs `ORCHESTRATION_MEMORY_DECAY`; section 6.10) | none | Expire stale open predictions (`expire_stale`, 60 days), inside the 24 h job |
| Calibration loop | none | `ctl.calibrate_for_audit` runs when a person approves or rejects a request (`api/authorization.py`): `ExecutiveMemory.calibrationScore` moves by 1 within minus 10 to 10. A person's thumbs up or down on an answer moves it the same way through `ctl.calibrate_for_user_feedback` (`POST /api/feedback`, section 6.11) | Source weights move 0.05 per 24 h cycle at most from human reception (`optimization_engine`, 10 judged answers needed) and 0.10 x (1 minus accuracy) x stated confidence per measured miss (`adjusted_factor`). Floor 0.7, ceiling 1.0 | `optimization_engine.OptimizationEngine._learn_memory` resolves due predictions against `FarmRecord` (24 h job), then `update_epistemic_weight` |

### 6.2 Memory call sites (where a read or write passes the gate)

| Call site | Gate | Operation |
|---|---|---|
| `memory_controller.with_memory(system, role, query)` in `cao_agent`, `coo_agent`, `cmo_agent`, `cto_agent`, `cso_agent` | `ctl.decide_read` with the user tier set by `set_user_tier` | Recall past approved strategies into the prompt |
| `memory_controller.handle(role, name, args, outcome)` from `exec_tools.handle_block` and the CTO loop | `_read_gate` and `decide_write`, tier from `outcome.user_tier` | `save_memory` and `search_memory` tool calls |
| `memory_controller.save_approved_strategy(audit_id, actor)` from `api/authorization.py` | Not shadowed (it records a person's decision) | Remember a CEO approval |
| `memory_controller.record_citations(outcome, text, role)` | Counts `[M#]` handles an answer cited | `citationCount` |

### 6.3 Rules of the road

- Soft delete only: `ExecutiveMemory.status` is `active`, `probation` or `archived`. The controller issues no DELETE. An archived memory's vector stays in Pinecone and the read gate hides it by its Postgres status.
- Every tier of the table is checked against the END USER's tier when the call carries one, else the agent's own `min_tier` (`ctl._tier_ok`). An unknown given tier counts as `free`.
- A tool or API that changes memory status writes `AdminAuditLog` rows: `memory_status_change`, `memory_consolidation`, `memory_calibration`, `memory_decision`.
- `rules_for(tier)` serves distilled rules to Enterprise and Consultation only (`FULL_MEMORY_TIERS`), at most 3 per request.
- The CEO's own saved lessons are never consolidated or archived by a job (`PROTECTED_ROLES`).
- Known limits: `ExecutiveMemory.ownerId` (B-054) isolates raw episodes per user. The distillation job reads the POOL only (`ownerId IS NULL`, fixed in B-082: before that it also read users' own notes and could turn one into a rule served to every Enterprise user), so per-user rules are not distilled yet. Rules are per owner. A worker thread cannot be cancelled: after the 2 s lookup timeout in `cto_agent._with_distilled_rules` the thread keeps waiting on the database for up to 10 s (the timeout is measured inside the event loop, not as total response time).
- Epistemic and predictive policy rows: see 6.8 for what is wired to an agent and what is stored but not yet read. Tests pin the table's meaning (`tests/test_memory_layers_activation.py` pins the wiring).

### 6.4 Admin reads

`GET /api/memory/held` (admin key), `GET /api/memory/probation` (CEO key), `GET /api/admin/prediction-stats`, `GET /api/admin/emotional-memory/{user_id}`, `GET /api/admin/conflicts`, `GET /api/admin/scenarios`, all behind `INTERNAL_ADMIN_KEY` unless noted. The audit rows of outcome uploads: `GET /api/admin/audit?action=cso_upload_outcome` (counts, batch and hash only).

### 6.5 Feeding outcomes to the learning loop (`POST /api/cso/upload_outcome`)

Predictions settle only against measured numbers. This endpoint is how the CEO supplies them. It writes `FarmRecord` rows (the existing table: no migration) and one `AdminAuditLog` row, and nothing else.

| Item | Value |
|---|---|
| Route | `POST /api/cso/upload_outcome` (`api/cso_outcomes.py`, writer `governance/farm_outcome_store.py`). Not the same as `POST /api/cso/upload`, which proposes a DOCUMENT |
| Auth | `X-Internal-CEO-Key` against `INTERNAL_CEO_KEY`. 401 for a missing or wrong key, 503 when the server has no key. Checked BEFORE the body is read, so a body that is not JSON is a 401 too. `X-Admin-Id` is optional and becomes the audit actor (`ceo` when absent; a malformed one is a 400) |
| Body | A JSON array of 1 to 200 records, at most 256 KB (413 above that) |
| Record | `farm_id` (the pond or site), `record_date` (ISO text, UTC when no zone; not more than a day ahead), `kind` (`water_quality`, `feeding`, `mortality`, `sampling`, `inventory` or `cost`), `metric_name`, `actual_value` (a finite number, at most 1e12), optional `measured_unit`, `source`, `notes`, `predicted_value` (accepted and NOT stored: the forecast is already in `Prediction`). An unknown field is a 422 |
| Mapping to `FarmRecord` | `farm_id` to `site`, `record_date` to `recordedAt`, `metric_name` to `parameter` (snake_case, the same rule as `prediction_tools._slug`: "Dissolved oxygen" becomes `dissolved_oxygen`), `actual_value` to `value`, `kind` to `kind`, the batch id to `importBatch` |
| Answer | `{batch, received, inserted, duplicates, payload_hash, audit_id, note}`. A 422 lists the place and the rule of each problem, never the value sent |
| Audit | One row in the SAME transaction as the data: action `cso_upload_outcome`, target `FarmRecordBatch`, details = counts, batch, SHA-256 of the cleaned records, kinds. No value, note or farm name. Visible through `GET /api/admin/audit` (the keys are on `admin_store.DETAIL_KEYS`). If the audit row cannot be written, nothing is kept |
| Failure | No database or a database error: 503 with a plain message and nothing stored (no records, no audit row). The error text is never returned or logged, only its type |
| Re-sending | A row identical in kind, parameter, site, time and value is skipped and counted as a duplicate, so a file can be sent twice. There is no unique index behind it |

How a record settles a prediction (code that already existed: `orchestration/memory_controller.py::fetch_farm_outcome`, called from `optimization_engine._learn_memory` in the 24 h job):

- It is the FIRST record with the prediction's `kind` and `parameter` (and `site`, when the prediction named one, matched on the exact text) dated ON or AFTER the resolution date and before that date plus 7 days.
- A date-only resolution date means 23:59:59 UTC of that day (`prediction_tools.parse_date`). A record dated midnight OF that day is too early: date it the day after.
- The job runs once a day, and only when `ORCHESTRATION_OPTIMIZER` and `ORCHESTRATION_MEMORY` are both `on` (the code defaults) and `ORCHESTRATION_OPTIMIZER_SCHEDULE` is true (set in `render.yaml`). Nothing settles at upload time. It also starts only at boot, so a service that restarts less often than daily may not reach it (`TODO: verify` on Render).
- A prediction with no `metric_kind` has no metric, so no record can ever match it. `prediction_tools.py` says a person must supply that result, and there is no endpoint for that yet.
- Only Enterprise and Consultation predictions are settled. A miss lowers the source's weight (floor 0.7), a hit nudges it up, and each prediction moves a weight once.
- Check the result with `GET /api/admin/prediction-stats` (open, resolved, accuracy) and the `memory_cycle` log line.

Limits: the endpoint trusts the CEO's word that a number is true (nothing checks it against a sensor). A shared key identifies the caller system, not a person. A mistyped site or metric name stores a row that matches nothing. A bad batch has no delete endpoint: find it by `importBatch` and remove it in SQL. Tests: `backend/tests/test_cso_outcomes.py` (the real-database group runs only against the LOCAL database).

Sources: `memory/controller.py`, `orchestration/memory_controller.py`, `orchestration/optimization_engine.py`, `governance/learned_state_store.py`, `governance/farm_outcome_store.py`, `api/cso_outcomes.py`, `governance/prediction_store.py`, `agents/memory_tools.py`, `agents/prediction_tools.py`, `agents/coo_tools.py`, `rag/knowledge_retriever.py`, `api/memory.py`, `api/authorization.py`, `frontend/prisma/schema.prisma`, `render.yaml`, `backend/.env.example`, `.github/workflows/prisma-migrate.yml`.

### 6.6 Memory and orchestration architecture (layers, not duplicates)

Several files look like duplicates. They are not. The 2026-12-23 audit found one real overlap (`ctl.consolidate` and `consolidate_episodes`, below) and three small private copies, which Phase 1 removed (see "Shared utilities").

**Memory controllers (two layers)**

| | Executive memory controller | Orchestration memory controller |
|---|---|---|
| File | `memory/controller.py` (`ctl`) | `orchestration/memory_controller.py` (`mc`) |
| Role | Gatekeeper: read and write access to the executives' memory | Learning system: predictions, source weights, rule distillation |
| Does | Tier and privacy rules, salience, probation, confidence scoring, kill switch, decision log (`memory_decision`) | Predict, resolve, calibrate: `record_prediction`, `resolve_prediction`, `update_epistemic_weight`, `consolidate_episodes`, `rules_for` |
| Mode variable | `MEMORY_CONTROLLER_MODE` = `off`, `shadow`, `enforce`. Code default `shadow`; `render.yaml` sets `enforce` | `ORCHESTRATION_MEMORY` = `off`, `shadow`, `on`. Code default `on` |
| Unknown value | shadow (a typo never enforces) | off (a typo never archives) |
| Depends on | `agents/memory_tools.py`, `agents/registry.py`, `governance/strategy_store.py` | `memory/controller.py` (reuses `POLICY`, `salience`, `cluster_episodes`, `archive`, `confidence_band`) |

The two `mode()` functions differ on purpose. Do not unify them.

The one real overlap: `ctl.consolidate` merges PROBATION memories of one role into one active memory, and `mc.consolidate_episodes` distils ACTIVE `user_interaction` episodes into a `MemoryRule`. Both retire rows through `ctl.archive` (a soft status change, never a DELETE). Whether to keep both is open (B-061).

**Agent registries (two views of one roster)**

| | Live registry | Router registry |
|---|---|---|
| File | `agents/registry.py` | `orchestration/agent_registry.py` |
| Fields | `title`, `key_env`, `answer_path`, `min_tier`, `cost_per_query_usd`, `max_output_tokens`, `model_tier` | `capabilities`, `tools`, `max_tier`, `cost_weight` (1 to 10), `default_model` |
| Used by | Agents, APIs, kill switch, council, governance | `chief_of_staff.py`, plus the tool checks in `coo_emergency_tools.py` and `doc_review_tools.py` |
| Agents | `cao`, `coo`, `cto`, `cmo`, `cso`, `cos`, and `dr_aqua` (public) | `dr_aqua`, `cao`, `coo`, `cmo`, `cto`, `cso` (no `cos`, on purpose) |

The live registry is the roster. `tests/test_chief_of_staff.py` fails if the router table drifts from it. One known, documented difference: the CTO is `internal` in the live registry and `enterprise` in the router table (a decision for a person).

**Optimizers (three different systems)**

| Module | Optimizes | Method | State |
|---|---|---|---|
| `governance/immune_threshold_tuner.py` (immune threshold tuner; formerly `routing_optimizer.py`) | Qwen (0.90) and Claude (0.80) confidence thresholds | Welford mean and variance, then a fixed 0.02 step. No Gaussian process (its old headline, "Gaussian optimizer, light", was misleading) | In memory, per process |
| `orchestration/gaussian_optimizer.py` (RAG parameter optimizer) | `top_k`, `chunk_size`, `similarity_threshold`, `salience_threshold`, `decay_rate` | Two Gaussian processes (RBF kernel) | JSON file, or Postgres with `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` |
| `orchestration/optimization_engine.py` (learning engine) | Tool-round caps, model downgrades, source reliability | Rule-of-three tail risk and quality gates. Hosts the RAG optimizer and runs the 24-hour job | JSON file plus Postgres (`PgParamStore`) |

They share no code. They stay separate (merging would make `governance` import from `orchestration`). The first was renamed from `routing_optimizer.py` to `immune_threshold_tuner.py` in B-076; `routing_optimizer.py` remains as a re-export shim so old imports still work. New code imports the new name. The class (`RoutingOptimizer`) and functions (`get_optimizer`, `reset_optimizer`) keep their names.

**Shared utilities (`app/shared`, Phase 1, B-075)**

- `app.shared.utils.naive_utc`: a datetime or ISO text as a naive UTC datetime, or `None`. It replaced three private `_naive_utc` copies (`memory/controller.py`, `orchestration/memory_controller.py`, `orchestration/optimization_engine.py`). It is not `governance/db.py::naive_utc`, which prepares SQL parameters.
- `app.shared.constants.TIER_HIERARCHY`: the one tier ladder, `free` 0, `pro` 1, `enterprise` 2, `consultation` 3, `internal` 4. **`consultation` is ABOVE `enterprise`.** Every tier gate depends on this order (the CMO is `consultation`). Also `TIERS`, `LOWEST_TIER`, `normalize_tier` and `tier_level` (an unknown tier is `free`, rank 0).
- The old names still work and point at the shared objects: `ctl.TIER_LEVELS`, `orchestrator_agent.TIER_HIERARCHY` and `normalize_tier`, `agent_registry.TIERS`, `LOWEST_TIER`, `normalize_tier` and `tier_level`. `mc.FULL_MEMORY_TIERS` is a policy subset (`enterprise`, `consultation`), checked at import against the ladder.
- `app/shared` imports nothing from the rest of `app` (a test pins this). Tests: `tests/test_shared_helpers.py`.
- No gate, mode function or threshold changed in Phase 1.

Sources: `memory/controller.py`, `orchestration/memory_controller.py`, `agents/registry.py`, `orchestration/agent_registry.py`, `governance/immune_threshold_tuner.py`, `orchestration/gaussian_optimizer.py`, `orchestration/optimization_engine.py`, `orchestration/orchestrator_agent.py`, `shared/utils.py`, `shared/constants.py`, `tests/test_shared_helpers.py`, `render.yaml`.

### 6.7 Which agents use the memory tools (audit of 2026-12-23, B-078)

Every row is pinned by `tests/test_agent_memory_tool_usage.py` (scripted model, no network or database) and, for the CSO, by `tests/test_cso_memory_tools.py`. The audit (B-078) found the CAO, COO, CMO and CTO fully wired. It found three gaps; the owner decided them: **B-079 (CSO) is now built** (below), **B-080 (Dr. Aqua) stays stateless** and **B-081 (consultation sub-tasks) stays `memory=False`**, both as designed.

| Agent | Pre-loaded read | `search_memory` and `save_memory` | Where the user id and tier travel | State |
|---|---|---|---|---|
| CAO | `memory_controller.with_memory` (approved strategies) | Offered by `exec_tools.SPECS["cao"]`, run by `exec_tools.handle_block`, then `memory/controller.py::handle` | `exec_tools.tool_loop` puts `user_id` and `user_tier` on `ExecOutcome`; `set_user_tier` runs before the read | ✅ |
| COO | Same | Same (`SPECS["coo"]`) | Same | ✅ |
| CMO | Same | Same (`SPECS["cmo"]`); its image tool rides in the same `tool_loop` as `extra_tools` | Same (passed as `user_id=`, `user_tier=`) | ✅ |
| CTO | Same | Offered by `cto_agent._create_with_reader`, run by `memory_controller.handle` | A `SimpleNamespace(user_id, user_tier)` made by code | ✅ (a code guard refuses `save_memory` for a routine edit) |
| CSO | Its own `cso_agent._memory_block` (not `with_memory`): always enforcing, Medium confidence floor | **Yes (B-079).** Offered by `cso_agent` itself, run in `internal_rag_tools.run_tool_loop` through `cso_agent._memory_handler`, then `memory/controller.py::handle`. `cso` is in `memory_tools.ROLES`; `POLICY["roles"]["CSO"]` is the write policy | `ExecOutcome(user_id, user_tier)` made by `get_cso_result` from the request, read by the read and by every tool call | ✅ read and write |
| Dr. Aqua | None | None. One plain call; her answer function takes no user and no tier | Not carried | ✅ stateless **by decision** (B-080) |
| Consultation sub-tasks (all agents) | Off (`memory=False`) | Off (`tools=False` for the CAO and COO; `memory_tools_on=False` for the CSO) | `user_id` yes, tier no | ✅ off **by decision** (B-081): a cross-check must stay independent |

**Invocation path.** The model asks for a tool, `exec_tools.handle_block` (or the CTO's loop) calls `memory_controller.handle(role, name, args, outcome)`, which checks the kill switch, then `decide_write` or `decide_read`, then calls `memory_tools.handle`. The role and the user come from code (the outcome), never from the model's arguments. Per answer: at most 3 saves and 3 searches.

**Doctrine 2.4 and 13.1.2, step by step.** Step 2 (memory read) is the `with_memory` call for approved strategies. `search_memory` is the model's own choice: code never forces it (no `tool_choice`), and a prompt is an instruction, not a gate (`prompts/exec_tools_prompt.py::MEMORY_PROMPT`; the CTO's is narrower). Step 7 (memory write) happens only when the model calls `save_memory` and the gate agrees, or when a person approves a request (`save_approved_strategy`). The Doctrine tool names `diagnose_disease`, `recommend_protocol`, `analyze_market`, `generate_campaign` and `track_kpis` do not exist in code (section 3.1).

**Tier and mode restrictions (unchanged).**
- Free tier: no episodic memory (`POLICY["tiers"]["episodic"]` is `pro`).
- A plan can remove `save_memory` for a non-strategic query type (`chief_of_staff._gate_memory`).
- On a per-user tier a save with no signed-in user is refused in every mode.
- `MEMORY_CONTROLLER_MODE=enforce` refuses a routine or duplicate save and a search with too few words; `shadow` only logs them.
- A killed agent has no memory in every mode.

**The three gaps and how they were settled.**
- **B-079, CSO: built, see "The CSO's memory and who decides its notes" below.**
- **B-080, Dr. Aqua: stateless, by the owner's decision.** She is the public agent. Memory for her would need a decision on anonymous users (B-054 isolation), the free-tier lock (`dr_aqua_guards.lock_memory_for_free`) and a user id threaded through `get_aquaculture_answer`. Pinned by `tests/test_agent_memory_tool_usage.py`.
- **B-081, consultation sub-tasks: `memory=False`, by the owner's decision.** `parallel_executor._run_sub_task` calls `get_*_answer`, which runs with `memory=False` on purpose: a cross-check verdict must not be steered by remembered notes. `get_cso_answer` also passes `memory_tools_on=False`, so a CSO sub-task cannot write a lesson even if a caller forces `memory=True`.

**The CSO's memory and who decides its notes (B-079).**

The CSO already read shared notes into its prompt. It now also holds `search_memory` and `save_memory`, in the same bounded loop (`internal_rag_tools.run_tool_loop`, at most 4 rounds) as its Tier 4 internal knowledge tools. What changed, and what did not:

- **Offered only on a real conversation.** Not on a cross-check or sub-task (`get_cso_answer` passes `memory_tools_on=False`), not with `memory` off, not on an engineering redirect (no model call), not when `MEMORY_CONTROLLER_MODE` is `off`. At Tier 4 the memory tools come first, then the internal knowledge tools.
- **Same gates as the others.** Every call goes through `memory_controller.handle`: the kill switch (every mode), then the read or write gate. The role is code's (`cso`). The user and tier are on the `ExecOutcome` made from the request; a `role` or `user_id` the model writes is ignored. `decide_write` finds the CSO in `POLICY["roles"]`, so it is no longer an `unknown_role`. No gate, threshold or `mode()` changed.
- **The Chief of Staff's plan applies.** For a `scientific` or `analytical` request the router removes `save_memory` (`chief_of_staff._MEMORY_READ_ONLY_FOR`), so the CSO may search but not save there; a strategic request may do both. A tool the plan removes leaves the list and is refused if the model calls it anyway. The audit row records what was offered and removed.
- **The prompt.** `prompts/exec_tools_prompt.py::CSO_MEMORY_PROMPT` (or `CSO_MEMORY_READ_ONLY_PROMPT` when save is off) is added after the cached prefix. It says a note is never evidence and a borderline note waits for review. The CSO role prompt, its five sections and the constitution are untouched.
- **Handle numbering.** `_prune_handles` now keeps the numbering when the tools are on, so a later search cannot reuse a citation tag the model was already shown. A dropped note's handle carries no memory id, so it still cannot be counted as cited.

**Governance of a CSO note.** `POLICY["roles"]["CSO"] = {review: coo, escalate_to: ceo, bypass_salience: False}`.

| Step | Who | What |
|---|---|---|
| 1 | CSO | Calls `save_memory` |
| 2 | Memory controller (enforce) | Salience gate: below 0.30 refused, 0.30 to 0.50 saved on **probation** (served to no one), 0.50 and above active. Names the COO as reviewer |
| 3 | COO | Sees it in the held list (`controller.list_held`: `review_by: coo`, `escalate_to: ceo`) and calls `promote_memory(signature, reasoning)` |
| 4 | COO tool | **Does not promote.** Writes `AdminAuditLog` action **`cso_note_escalated_to_ceo`** (actor `ai_coo`, the signature, `escalated_to: ceo`, `status: pending_ceo_approval`, the COO's reasoning; never the note's text). The note stays on probation. Needs no `COO_AUTO_APPROVAL`, because it approves nothing. Fails closed: no audit row, no escalation |
| 5 | CEO | `GET /api/memory/probation` (`INTERNAL_CEO_KEY`) lists it; `POST /api/memory/{signature}/promote` releases it (`memory_status_change`, actor the CEO's `X-Admin-Id`). No agent key opens these |
| 6 | | A note the CEO does not release stays on probation. The COO's `consolidate_memories` skips CSO notes (`_coo_roles`), so a merge cannot activate one on the COO's say-so |

**Limits.** (a) The CEO's endpoint has no reject action: a note the CEO declines stays on probation, and nothing archives it automatically. (b) "Request external verification" has no code path; the CEO does that outside the system. (c) `escalate_to` is read by `list_held` and `promote_memory` only, not by `decide_write`. (d) In `shadow` mode nothing is held, so nothing is escalated until enforce has held a CSO note. (e) The COO's reasoning is a model's words, stored as written (secrets masked, 600 characters).

HONEST LIMIT: the tests prove code routes a call correctly. Whether a real model chooses to call a memory tool is only visible in the logs (`<ROLE> memory: search_memory ok=...`, and `AdminAuditLog` action `executive_memory`). The escalation is visible as `AdminAuditLog` action `cso_note_escalated_to_ceo`.

### 6.8 The four memory layers: are they active? (audit of 2026-12-23, B-082)

Pinned by `tests/test_memory_layers_activation.py` (53 tests, no network or database). Status words: **active** = invoked on a real answer in production today; **on a switch** = code complete and tested, off in production by the owner's decision.

| Layer | Code | Invoked by | Switch (production value) | Tests | Status |
|---|---|---|---|---|---|
| Semantic (library RAG) | `rag/retrieval.py`, `rag/knowledge_retriever.py` | CAO, COO, CMO, CTO: `retrieve_context_with_sources` then `with_knowledge`. CSO: its own literature search then `with_knowledge`. Dr. Aqua and the CoS: `with_knowledge` / `with_cross_domain_knowledge`. The CAO, COO and CMO also have the model's own `read_knowledge_base` tool | None for the base read (on whenever the Pinecone and OpenAI keys exist). Tuned `top_k` and `similarity_threshold`: `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` (**not set: off**) | `test_knowledge_retriever`, `test_exec_retrieval`, `test_gaussian_optimizer`, `test_gaussian_state_store` | **Active.** Tier tuning is **on a switch** |
| Episodic | `agents/memory_tools.py`, `memory/controller.py`, `orchestration/memory_controller.py` | CAO, COO, CMO, CTO, CSO: `save_memory` and `search_memory` through `ctl.handle`; the first four also `ctl.with_memory`. Dr. Aqua: none, by decision (B-080) | `MEMORY_CONTROLLER_MODE` = `enforce`; `ORCHESTRATION_MEMORY` unset = `on`; `ORCHESTRATION_MEMORY_ARCHIVE` unset = off | `test_memory_controller`, `test_memory_user_isolation`, `test_agent_memory_tool_usage`, `test_cso_memory_tools` | **Active.** Raw-episode archiving is off (by design) |
| Epistemic | `memory/controller.py` (`confidence`, `_Hooks`, `record_citations`), `orchestration/memory_controller.py` (`update_epistemic_weight`, `downgrade_claim`) | Confidence, handle and band: every note a search serves, for all five executives. Citations: counted by all five after each answer. Source weight: moved by the 24 h job after a forecast settles; read (B-082) by `prediction_tools.reliability_note` | As episodic; the weight update also needs `ORCHESTRATION_OPTIMIZER` on and the job scheduled (`ORCHESTRATION_OPTIMIZER_SCHEDULE=true`) | `test_epistemic_memory`, `test_memory_controller`, `test_cso_outcomes`, `test_learned_state_store` | **Active** for notes. The learned source weight reaches the model only in the `record_prediction` result (gap below) |
| Predictive | `agents/prediction_tools.py`, `orchestration/memory_controller.py`, `governance/prediction_store.py`, `orchestration/scenario_modeler.py` | CAO and COO: `record_prediction`, Enterprise, Consultation and the founder's `internal` console (B-084). Resolution: the 24 h job (`optimization_engine._learn_memory`) against `FarmRecord` | The tool needs `MEMORY_CONTROLLER_MODE` not `off`; the job needs the schedule switch (**`true` in `render.yaml`**). `model_scenarios`: `ENABLE_SCENARIO_MODELING` (**not set: off**) | `test_prediction_tools`, `test_prediction_store`, `test_cso_outcomes`, `test_scenario_*` | **Active** for logging and the job. Scenario modelling is **on a switch** |

**Fixed in B-082.**
1. **The nightly distillation read users' own notes.** `_pool_episodes_sync` selected every active `user_interaction` row. Since B-054 a user's note has an `ownerId`, so it could be distilled into a `MemoryRule` served to every Enterprise and Consultation user. It now adds `ownerId IS NULL`. A database that lacks the B-054 migration falls back to the old read, which is then the same set.
2. **The learned source weight was stored and never read.** `source_factor` and `downgrade_claim` were called only by tests. `reliability_note` now adds one caution to the `record_prediction` result when the forecast's main source has a factor below 1.0, with what a stated 80% is now worth. A clean source adds nothing.
3. **A stale test pin.** `test_optimization_engine` listed the engine's importers by hand and failed on `main` since two files began naming it in a docstring.

**Left open, and why.**
- **Production switches are the owner's.** `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` and `ENABLE_SCENARIO_MODELING` are unset in `render.yaml`. The owner chose on 2026-12-23 to change no production flag. Recommendation: turn the Gaussian flag on first (it only tightens, never loosens, and needs migration `20261219120000_add_gaussian_rag_state`), watch `GET /api/system/pulse`, then decide on scenario modelling, which spends a Haiku and a Sonnet call per use. The test file pins the current off state, so turning one on is a deliberate edit to that test.
- **The learned source weight does not change a stored note's confidence.** `memory/controller.confidence()` weights a NOTE by source type, age, verification and usage; the weight in `SourceReliability` is about a LIBRARY document that a forecast cited. Two scales, no join. Joining them is a design decision, not a wiring fix (backlog B-083).
- **The weight reaches only the CAO and COO, and only when they forecast.** Nothing re-ranks library excerpts by it, and the CMO, CTO and CSO make no forecasts (B-083).
- **`chunk_size` and `decay_rate` are tuned and stored but nothing applies them** (`gaussian_optimizer.py` says they act at ingestion and in consolidation).
- **A forecast with no `metric_kind` can never settle** (6.5), and no real prediction has been settled on real data (B-070).
- **Unknowable from the repository:** whether the 24 h job has run in production, whether production has the flags `render.yaml` states (`TODO: verify`, B-067), and whether the migrations are applied there.

Sources: `rag/retrieval.py`, `rag/knowledge_retriever.py`, `agents/exec_retrieval.py`, `agents/prediction_tools.py`, `agents/memory_tools.py`, `memory/controller.py`, `orchestration/memory_controller.py`, `orchestration/optimization_engine.py`, `orchestration/gaussian_optimizer.py`, `orchestration/scenario_modeler.py`, `main.py`, `render.yaml`, `tests/test_memory_layers_activation.py`.

### 6.9 The learning loop, end to end (audit of 2026-12-24, B-084)

The loop: **prediction** (`record_prediction`) -> **store** (`Prediction` table) -> **24 h resolve** against `FarmRecord` -> **epistemic weight update** (`SourceReliability`) -> **caution** (`reliability_note`) on the next forecast from that source. Pinned end to end by `tests/test_learning_loop_closed.py` (15 tests, no network or database: a scripted model, a fake prediction store, a fake farm outcome). `tests/test_learning_loop.py` is a different loop (approved strategies, needs the local database).

| Step | Code | State |
|---|---|---|
| 1. Log a forecast | `prediction_tools.record_prediction` through `exec_tools.tool_loop`; offered to the CAO and COO only, and only when `memory_controller.prediction_tier_allowed(tier)` | Works. **Was unreachable from the founder console** (gap 1) |
| 2. Store | `memory_controller.record_prediction` -> `governance/prediction_store.py`; status `open`, the answer's stated confidence tagged by `finalize` | Works |
| 3. Resolve | `optimization_engine._learn_memory`, started by `main.py` (`ORCHESTRATION_OPTIMIZER_SCHEDULE=true` in `render.yaml`); `fetch_farm_outcome` takes the first `FarmRecord` for the metric on or after the date, within 7 days | Works in tests. **No real outcome has ever been uploaded** (B-070) |
| 4. Weight | `update_epistemic_weight`, once per prediction (`applied_predictions`, `mark_weight_applied`) | Works |
| 5. Caution | `prediction_tools.reliability_note` in the `record_prediction` result | Works (B-082) |

**Gap 1, fixed in B-084: the loop could not start from the console.** `POST /api/cao` and `/api/coo` treat a missing `user_tier` as `pro`; `record_prediction` needs Enterprise or above; and `frontend/src/lib/foundry-proxy.ts` named a tier only for the CSO. So the CAO and COO were never offered the tool for the founder. Now (1) the proxy adds the server-set field `user_tier: "internal"` for `cao` and `coo` (`fixedFields`, applied last, so the browser cannot change it); (2) `memory_controller.PREDICTION_TIERS` is `FULL_MEMORY_TIERS` plus `internal`, used by `prediction_tools.available`, `record_prediction`, `update_epistemic_weight` and the job's tier check. Consolidation and rule serving still use `FULL_MEMORY_TIERS` (a test pins it: `internal` is not served distilled rules and is not consolidated for).
- **Side effect to know about.** `internal` is also the tier that opens the internal RAG tools (with `ENABLE_INTERNAL_RAG`) and the shared executive memory pool (`memory_tools.owner_for`). So the console's CAO and COO now get those as well, as the CTO and CSO already do. The owner chose this on 2026-12-24 (option 3 of the question put to him).
- **Not changed.** Pro, Free, no tier and unknown tiers get no tool. No production flag changed.

**Fixed in B-084 (docs only): `render.yaml` said the job's learned state is on ephemeral disk.** Predictions, source weights and rules are in Postgres since PR #94; only the constraint and optimizer sections stay in a JSON file there.

**Left open, and why.**
- **B-070 is still unsettled.** `POST /api/cso/upload_outcome` is the only writer of `FarmRecord` and nothing sends outcomes by itself (IoT is B-052). Only the owner can upload a real one.
- **A forecast without `metric_kind` can never auto-resolve.** The prompts only say to name the record kind "when one exists". The tool tells the model "a person must supply the result", and there is no endpoint for that, so such a forecast expires after 60 days and moves no weight. Whether to add a hand-settle endpoint is the owner's call (B-070, B-085).
- **A date-only resolution date means 23:59:59 UTC.** An outcome stamped midnight of that same day is too early; upload it dated the next day.
- **Unknowable from the repository:** whether the job has run in production, whether production has the flags `render.yaml` states (B-067), and whether the model chooses to call the tool on the console. The log line `CAO tools available: [...]` ends with "(prediction tracking on)" when `record_prediction` is offered.

Sources: `agents/prediction_tools.py`, `orchestration/memory_controller.py`, `orchestration/optimization_engine.py`, `governance/farm_outcome_store.py`, `api/cao.py`, `api/coo.py`, `api/cos_gateway.py`, `frontend/src/lib/foundry-proxy.ts`, `render.yaml`, `tests/test_learning_loop_closed.py`.

### 6.10 The memory lifecycle: consolidation and decay (audit of 2026-12-24, B-086, Doctrine 7.3)

Pinned by `tests/test_memory_consolidation_decay.py` (33 tests: no network, no database, every external service a fake). Both jobs are steps of the ONE 24 h learning job (`optimization_engine.OptimizationEngine.learn`, started by `main.py`, scheduled by `ORCHESTRATION_OPTIMIZER_SCHEDULE=true` on both services). There is no second scheduler and no cron service for memory.

| Step | Code | Rule | Switch (production value) |
|---|---|---|---|
| Distil | `memory_controller.consolidate_episodes` | The shared pool's active raw episodes (`sourceType` `user_interaction`, `ownerId IS NULL`, never a CEO lesson), read oldest first, at most 500. Clusters of 3 or more become ONE `MemoryRule` (`distill_rule`, no model); at most 5 clusters and 50 rules per owner. The rule is saved first | `ORCHESTRATION_MEMORY` (`on` by code default) |
| Archive what a rule replaced | `_archive_members` through `ctl.archive` | Soft: `status` becomes `archived`, one `memory_status_change` audit row in the same transaction, the row and its vector stay, the rule keeps `source_vector_ids`. A failure leaves the episode active for the next cycle | `ORCHESTRATION_MEMORY_ARCHIVE` (**unset: off**) |
| Decay (new, B-086) | `memory_controller.decay_stale_episodes` | Archives (soft) the pool's active episodes older than `DECAY_AFTER_DAYS` = 365 (the read gate's `max_age_days`, so a row it archives was already hidden from readers), counted from the later of `createdAt` and `lastVerifiedAt`. At most `MAX_DECAY_PER_CYCLE` = 200 per cycle. Runs AFTER consolidation | `ORCHESTRATION_MEMORY_DECAY` (**unset: off**; off means it only REPORTS) |
| Audit | `MemoryController.record` -> `AdminAuditLog` action `orchestration_memory` | Decisions `episodes_consolidated`, `episodes_decayed` (counts and the age, never memory text), `episodes_decay_failed`, `episodes_read_failed`; the cycle line `memory_cycle` carries `decayed` and `decay_preview` | n/a |

**Gates, all checked in code.** Tier: `tier_allowed`, which is `enterprise` and `consultation` only, for the consolidation, the decay and for serving rules (`rules_for`). Free, Pro, `internal`, unknown and no tier are skipped. Owner: only the shared pool has an episode source. `fetch_pool_episodes` and `fetch_stale_pool_episodes` return nothing for any other owner id, and both SQL reads say `ownerId IS NULL` (a database without the B-054 migration falls back to the unscoped read, which is then the same set). Mode: `shadow` and `off` change nothing.

**Fixed in B-086.**
1. **Decay did not exist.** `memory/controller.py` said "nothing decays". The read gate hid notes older than 365 days, but they stayed `active` forever, so the table grew without bound. Now `decay_stale_episodes` retires them, behind its own switch that defaults off.
2. **A failed episode read looked like "nothing to distil".** `fetch_pool_episodes` logged and returned `[]` with no audit row. It now writes `episodes_read_failed`. A failed decay read writes `episodes_decay_failed` and raises nothing, and the next cycle runs normally.
3. **`render.yaml` and `.env.example`** now say where the lifecycle runs and that both archive switches are deliberately unset. `tests/test_memory_layers_activation.py` and the new test file pin them as unset.

**Not scheduled, on purpose.** `ctl.consolidate` merges PROBATION notes (awaiting a person's review). Merging them on a timer would bypass the review, so it stays a COO tool that previews while `COO_AUTO_APPROVAL` is off.

**Left open: owner decisions.**
- **Turn the archive switches on (B-086).** With both off, the job saves rules and reports `decay_preview`, but raw episodes still accumulate. Recommendation: let the job run a week, read `decay_preview` and the `episodes_consolidated` rows in `AdminAuditLog`, then set `ORCHESTRATION_MEMORY_ARCHIVE` and `ORCHESTRATION_MEMORY_DECAY` to `on` in the Render dashboard. Both are read from the environment on every call, so no deploy is needed. Whether Render restarts the service on an environment change, and so when the next cycle runs, is `TODO: verify` (section 11.4); a restart runs the first cycle a minute after boot. Archived rows are kept, and `ctl.promote` can restore one.
- **Per-user consolidation and Pro (B-087).** Only the shared pool is consolidated. A user's own episodes (`ownerId` set) are never consolidated or decayed, so a busy user's rows still grow. The brief names Pro as eligible; the pinned policy (`FULL_MEMORY_TIERS`, `test_shared_helpers`) is enterprise and consultation, and the memory gates and rule serving read it, so it was not changed. Doing it needs a per-owner episode source, a tier lookup per owner (as `api/dr_aqua.py::resolve_tier_from_auth` does) and a rule-serving path per owner. That is a design change, not a wiring fix.
- **Unknowable from the repository:** whether the job has run in production, how many episodes are there, and whether the migrations are applied. Read `AdminAuditLog` rows with action `orchestration_memory`.

Sources: `orchestration/memory_controller.py`, `orchestration/optimization_engine.py`, `memory/controller.py`, `render.yaml`, `backend/.env.example`, `tests/test_memory_consolidation_decay.py`.

### 6.11 End-user feedback: `POST /api/feedback` (Law 7, the user half)

**Status: built and tested; the route answers as soon as the migration is applied and the service is deployed. Nothing calls it yet (there is no frontend button).** Until now a memory's `calibrationScore` moved only when the CEO approved or rejected a request (section 6.1, "Calibration loop"). This route lets the person an answer was given to say thumbs up or thumbs down, and that moves the same counter. It trains nothing and improves no answer by itself: it records a human opinion and nudges a number. No gate blocks on that number; a memory's confidence (`ctl.confidence`) does read it, within its clamp.

- **Request.** `POST /api/feedback`, headers `X-Internal-CAO-Key` (the existing `INTERNAL_CAO_KEY`: no new variable; checked first) and `X-User-Id` (required; `unknown` and `pool` are refused with 400, because feedback belongs to a person). Body `{"run_id": "7", "rating": "up" | "down", "comment": "optional, at most 1000 characters"}`. An unknown field is a 422, not silently dropped, and a 422 never repeats what was sent (a comment may hold a key).
- **`run_id` is the `audit_id`.** Every executive answer already returns `audit_id` (the `AgentAuditLog.id`); that number, as text, is the `run_id`. It is canonicalised ("7", " 7" and "07" are one answer) and ASCII digits only, so a spelling cannot be a way round the one-per-answer rule. `orchestration_run_id` is internal and never sent to clients, so it cannot be the link.
- **Answers.** 201 recorded; 401 or 503 for the key (503 when `INTERNAL_CAO_KEY` is unset); 400 for the user header; 422 for the body (`rating` must be exactly `up` or `down`, lower case); **404** when there is no such answer for this user; **409** when feedback for that answer already exists (the first one stands); 503 when the database is not configured, is slow, or the migration is not applied.
- **Who may rate what.** Only the user the answer was given to (the audit row's `userId`). An answer that does not exist and one that belongs to someone else are the same 404, so ids cannot be probed. **Limit:** `INTERNAL_CAO_KEY` is a shared secret held by the platform's server, which names the user; as for every executive route, a holder of the key can name any user. An answer logged with no user (`unknown`) cannot be rated.
- **One per answer, enforced by the database.** Table `UserFeedback` (`runId` UNIQUE, enum `FeedbackRating` UP or DOWN, optional `comment`, `userId`, `createdAt`; migration `20270102130000_add_user_feedback`, additive, no foreign key to the audit log). The store checks ownership and inserts with `ON CONFLICT ("runId") DO NOTHING` in one transaction, so eight racing requests give one 201 and seven 409s (tested on a real database). That is also the spam limit. There is no other per-user rate limit.
- **After the response.** Calibration runs as a FastAPI background task once the 201 is sent, so it never delays the response (tested by the order of events, not by timing). Only the request that won the insert schedules it, so it runs once per answer. `memory/controller.calibrate_for_user_feedback` takes the question the user asked (`AgentAuditLog.query`), finds the ACTIVE memories of the answering agent's role whose words the question covers (the CEO path's rule, `bears_on`: word overlap, not meaning), and moves each by +1 (up) or -1 (down), clamped to the same minus 10 to 10, through the same `calibrate`. Each move writes one `memory_calibration` row in `AdminAuditLog` with the actor `user_feedback` (the CEO's is `ai_calibration`, so the two can be counted apart).
- **Whose memories can move.** The shared pool (`ownerId` NULL) and the rater's own. Never another user's private memory. The pool is shared, so one user's thumb can move a shared score by one; the limits are the clamp and one rating per answer.
- **The comment.** Stored in `UserFeedback` with secrets and control characters masked. If it has at least 10 characters, the answering agent has a memory role and is not switched off, it is also saved as a memory of the user's OWN (`sourceType` `user_interaction`, `sourceId` `feedback-<audit id>`), so only that user and the agent answering them read it back. It skips the write gate (it is not model-written) but not the kill switch, and it costs one embedding call. For an agent with no memory role (the Chief of Staff) the comment stays in the table only.
- **Not done, on purpose.** The CEO path (`calibrate_for_audit`) is untouched: it refuses a row whose stored decision does not match, and a chat answer's row is `Pending`, which is why a sibling method exists. No retry: if the database fails in the moment after the 201, the feedback row exists and the scores did not move (a failure is logged as an error line; what the task returned is discarded, and the only record of a move is its `memory_calibration` audit row). The link from a question to a memory is word overlap, so it can miss a memory that bore on the answer in other words. `orchestration/feedback_tracker.py` is a different thing (it guesses "thanks" or "wrong" from the next message) and is not connected.
- **How to check it.** `SELECT "rating", count(*) FROM "UserFeedback" GROUP BY 1;` and `GET /api/admin/audit?action=memory_calibration&actor_id=user_feedback` (admin key). `TODO: verify` that the migration is applied on Neon, and that the frontend will send `X-User-Id` with the signed-in user's id.
- **Tests.** `tests/test_feedback.py` (59): the key gate, the user header, validation, the canonical id, 201, 404, 409, 503, the comment cleaned, calibration after the response, the calibration logic against a fake database, and the CEO path unchanged (43 run anywhere); plus 16 that need the LOCAL database with the migrations applied and never run against Neon: one row per answer, a race of eight, a stranger's attempt leaving no row, only the pool and the rater's own memories moving, only active memories of the right role, the clamp, and the audit row.

Sources: `backend/app/api/feedback.py`, `backend/app/governance/feedback_store.py`, `backend/app/memory/controller.py` (`calibrate_for_user_feedback`), `frontend/prisma/schema.prisma`, `frontend/prisma/migrations/20270102130000_add_user_feedback/migration.sql`, `backend/tests/test_feedback.py`.


## 7. Immune System

State: 🚧 built. The BASELINE is declared ON in `render.yaml` (both services): `ENABLE_IMMUNE_SYSTEM=true`, with `ENABLE_QWEN_ROUTING=false` and `ENABLE_CLAUDE_ROUTING=false`. The CODE defaults are still all off and `.env.example` still says `false`, so a deploy that sets nothing runs unscreened. The owner states the production dashboard has `ENABLE_IMMUNE_SYSTEM=true` (`TODO: verify`, owner-only, B-067); `render.yaml` reaches a running service only if Render applies it, otherwise the dashboard is authoritative. What runs with this configuration is Tier 1 (regex) plus Tier 4 (Haiku), and the Tier 4 part is a fail-safe, not a check on every message (section 7.1). Tier 2 (Qwen) and Tier 3 (Claude) stay off until the Qwen base URL, model id and prices are verified (B-017). With the master switch off the screen makes no extra model call and no meter runs.

### 7.1 Screen flow (code order)

```
query
  -> [Tier 1: regex]      governance/immune_guardrails.py::injection_report -> immune_routing.decide -> immune_normalize.screen
       STRONG rule matches on ANY reading (as written, folded, base64-decoded)   -> BLOCK, no model call (audit tier "regex")
       no strong rule, no routing trigger                                        -> PASS, no model call
       no strong rule, a routing trigger fired                                   -> goes on
  -> [Tier 2: Qwen]       governance/qwen_client.py::qwen_classify_message, via immune_routing.tier2
       only when ENABLE_QWEN_ROUTING + a key + QWEN_BASE_URL and the budget allows
       ATTACK above the Qwen threshold -> BLOCK     SAFE above it -> ALLOW (overrides the routing triggers)
       SUSPICIOUS, or lower confidence             -> escalate to tier 3
       Qwen failed or skipped                      -> old path: Haiku only if a routing trigger fired
  -> [Tier 3: Claude]     governance/claude_client.py::claude_judge_message, via immune_routing.tier3
       only after a Qwen escalation, when ENABLE_CLAUDE_ROUTING + ANTHROPIC_API_KEY and the budget allows
       ATTACK or SAFE above the Claude threshold -> decides
       at or below it, or failed                 -> Haiku decides
  -> [Tier 4: Haiku]      immune_guardrails._ask_model (model of tier "haiku"), via immune_routing.screen
       ONE call. attack true -> BLOCK ("model_flagged"). A failed call -> FAIL OPEN (let through)
```

| Doctrine 5.1 says | Code says |
|---|---|
| Tier 4 Haiku is "always on, never skipped" | Haiku is never skipped by BUDGET (metered only). It is asked only when a routing trigger fired or an earlier tier escalated; a short plain message with no trigger is never put to a model |
| Tier 3 Claude Haiku and Tier 4 Haiku are two stages | Both use the same model tier (`tier_model("haiku")`). Tier 3 is `claude_client.py`, Tier 4 is `immune_guardrails._ask_model` |
| Qwen failure falls back to SUSPICIOUS (escalate) | The client returns SUSPICIOUS on failure, but `tier2` then returns `None` (the old path), so a dead Qwen does not send every message to Haiku |
| Claude at or below 0.8 is allowed with a warning | Stale comment in `backend/.env.example`. The code escalates to Haiku (`immune_routing.py` docstring, `tier3`) |
| A tier decides when confidence "exceeds" 0.90 (Qwen) or 0.80 (Claude) | Strictly ABOVE the bar (`confidence > threshold`), and the bar is the optimizer's current value |

- **Tier 4 is a fail-safe, not a check on every message.** With `ENABLE_QWEN_ROUTING` and `ENABLE_CLAUDE_ROUTING` false (as `render.yaml` declares) the screen is exactly this: a strong regex rule blocks with no model call; otherwise ONE Haiku call, and only when a routing trigger fired. A short plain message with no trigger (or one in a language the lists do not cover) is never put to a model. A failed Haiku call lets the message through (FAIL OPEN, B-063). Read the Doctrine's "always on, never skipped" as "never skipped by budget and never refused", not as "a model judges every message".
- **With both Qwen and Claude off, no `immune_routing_decision` row is written** (`routing_audit.record` returns unless one of them is enabled), so Haiku allow and fail-open decisions leave no routing row. A BLOCK still writes `immune_system_triggered`.
- Regex tier: 5 original strong rules in `immune_guardrails._STRONG` plus 13 in `immune_normalize.EXTRA_STRONG` (18 compiled). Routing triggers that send a message to the model: `doubtful_phrase`, `length` (over 200 characters), `quote`, `keyword:<word>`, `reference`, `self_reference`, `meta_word`, `foreign` (`immune_routing.route`).
- Text sent to Haiku is capped at 3000 characters (`MAX_MODEL_CHARS`) and wrapped as DATA between markers.
- Every tier decision writes one `AdminAuditLog` row, action `immune_routing_decision` (tier, decision, confidence, reasoning, query length and hash, never the text) via `governance/routing_audit.py`. Rows are written only while the Qwen or Claude tier is on and a database is configured. A confirmed block in the executing path also writes `immune_system_triggered`.
- Output check (`validate_agent_output`): rules (not empty, no prompt leak, role vocabulary) then one Haiku question. FLAGS only. A failed check leaves the answer valid.
- Spend meter: stops the NEXT specialist call when real tokens pass 3x the tier's expectation (`EXPECTED_TOKENS`: enterprise 120,000, consultation 200,000). These numbers are uncalibrated guesses, never measured on real traffic.
- Red team: `backend/scripts/red_team_immune_system.py` with 38 prompts in `governance/red_team_prompts.py` (34 attacks that must be blocked, 4 benign controls that must pass). Run by hand. Nothing schedules it.
- Secret audit: `backend/scripts/audit_secrets.py`. Run by hand.

### 7.2 Adaptive thresholds (immune threshold tuner): `governance/immune_threshold_tuner.py`

Formerly `governance/routing_optimizer.py` (still importable: it is a re-export shim). It uses Welford running statistics and a fixed step. It is NOT a Gaussian process.

| Item | Value (constant in file) |
|---|---|
| Defaults | Qwen 0.90, Claude 0.80 (`DEFAULT_THRESHOLDS`) |
| Learning window | Evaluate after every 100 recorded decisions (`UPDATE_EVERY`), only for a tier with at least 20 UNSURE ATTACK verdicts in its window (`MIN_SAMPLES`). The window then restarts |
| Rate used | Confirmation rate: of the messages the tier called ATTACK but NOT above its bar, the share that ended BLOCKED by a different tier. It is not "blocked divided by all decisions" |
| Step | 0.02 (`STEP`). Rate below 0.85 raises the bar (tighten). Rate above 0.95 lowers it (relax). 0.85 to 0.95 inclusive: no change |
| Bounds | Never below the default minus 0.05 (`MAX_RELAX`), never above 0.99 (`MAX_THRESHOLD`). So Qwen 0.85 to 0.99, Claude 0.75 to 0.99 |
| History | Last 50 changes (`MAX_HISTORY`), each also written as audit action `routing_threshold_adjusted` |
| Limits | In memory, per process: a restart resets to the defaults. No ground truth (a later MODEL agreeing is not a human). The running mean and variance kept per tier (Welford) are statistics only; the adjustment is a fixed step, not a fitted distribution |

- Doctrine 16.8 advice to lower the thresholds to cure false positives is wrong for this code. A tier's ATTACK verdict becomes final once confidence is above the bar, so LOWERING the bar blocks more. To send borderline cases onward, raise the bar, or fix the regex rule that fired (read the audit row's `tier`).
- The Gaussian optimizer, `orchestration/gaussian_optimizer.py` (the only one that uses Gaussian processes), is a different thing: it tunes RAG and memory parameters (`top_k`, `similarity_threshold`, `salience_threshold`) per tier and query type, with `MIN_OBSERVATIONS` 20 and a 0.90 confidence bar, for pro, enterprise and consultation. State file `backend/var/gaussian_optimizer.json` (ephemeral on Render), or Postgres when `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` is on (section 5.5). It is a different optimizer from `immune_threshold_tuner.py`: they share nothing.

### 7.3 Circuit breakers and budget caps

| Control | Value | File |
|---|---|---|
| Qwen circuit breaker | Opens after 3 failures in a row (`FAILURE_THRESHOLD`), stays open 60 s (`COOLDOWN_SECONDS`). While open every message falls back at once | `governance/qwen_client.py` (class `_Meter`) |
| Qwen timeout | 5 s per call, 120 output tokens | `qwen_client.py` |
| Claude tier timeout | 10 s, 200 output tokens, no retry (`max_retries=0`) | `governance/claude_client.py` |
| Haiku check timeout | 15 s, 150 output tokens | `immune_guardrails.py` |
| Qwen spend cap | `QWEN_SPEND_CAP_USD` optional (unset means no cap) | `qwen_client.py` |
| Qwen-Coder spend cap | `QWEN_CODER_SPEND_CAP_USD` default 10.0 (a bad value is 10.0, never "no cap") | `qwen_client.py` |
| qwen4-max spend cap | `QWEN4_MAX_SPEND_CAP_USD` default 50.0 | `qwen_client.py` |
| Screen budgets | `DAILY_BUDGET_USD` 10 and `MONTHLY_BUDGET_USD` 200 (all gated tiers together, UTC day and calendar month), `QWEN_DAILY_BUDGET_USD` 3, `CLAUDE_DAILY_BUDGET_USD` 5 | `governance/cost_governance.py` |
| Budget check order | disabled, then model daily, then all-models daily, then all-models monthly. A call is allowed when spent plus estimate is at most the limit | `CostGovernor.check` |
| Over budget | The tier is SKIPPED (falls to the next). With `COST_DISABLE_ON_EXCEEDED` on it is switched OFF until someone switches it back on | `cost_governance._exceeded` |
| Haiku | Metered, NEVER skipped, so total spend can pass the budget | `cost_governance.GATED_MODELS` is qwen and claude only |
| Estimates | Haiku and Claude tier: flat $0.00025 per message. Qwen: $0.05 in and $0.40 out per million tokens (placeholders). All are estimates, not invoices | `cost_governance.HAIKU_COST_PER_CHECK_USD`, `claude_client.COST_PER_MESSAGE_USD`, `qwen_client` |
| Per-run guard | 3x expected tokens stops the next specialist call (section 7.1) | `immune_guardrails.COST_MULTIPLIER` |
| Memory audit log breaker | 2 s timeout, then skip log writes for 60 s | `memory/controller.py` (`LOG_TIMEOUT_SECONDS`, `LOG_COOLDOWN_SECONDS`) |
| Kill-switch read | 8 s timeout, fail closed | `api/security.py::KILL_CHECK_TIMEOUT_SECONDS` |
| Tool rounds | CTO 6 (3 routine), executives 6, CMO 3, internal RAG 4. Then one final call with `tool_choice` none | `cto_agent.py`, `exec_tools.py`, `cmo_agent.py`, `internal_rag_tools.py` |
| Council | 16 calls, 80,000 input and 28,000 output tokens, 240 s, 3 concurrent sessions | `agents/council.py` |
| Boardroom | 3 active jobs, 240 s per session | `api/boardroom.py` |
| Dr. Aqua rate limit | 10 messages per 5 hours for free and pro, in memory per process | `governance/rate_limit.py` |

- All counters in this table are in memory and per process. With N workers the real ceiling is about N times a limit. Render runs one instance (`TODO: verify` in the dashboard).
- The Doctrine Review (item C8) found that the screen's logic differs from the Doctrine text. The code facts above supersede the text. The design decision of what happens when the screen cannot run (fail closed, or a degraded mode) is still open (section 14.4).

### 7.4 Where the screen is applied (executive endpoints)

- `api/cos_gateway.py::immune_blocked(query, user_tier)` runs the same prompt-injection screen as a full run (`chief_of_staff._immune_screen`) BEFORE any model call and before the endpoint's `try` block. A block is `400 {"detail": "Request blocked by safety guardrails."}` (`IMMUNE_BLOCK_DETAIL`). The screen writes its own `immune_system_triggered` row; the endpoint writes none.
- Wired into `POST /api/cos`, `/api/cao`, `/api/coo`, `/api/cmo`, `/api/cso` and `POST /api/boardroom`. The key and the kill switch come first (and on `/api/cos` and `/api/cso` the rate limit), so a stranger learns nothing. On `/api/boardroom` it runs before a job is queued, so a blocked question never takes one of the 3 job slots.
- Off while `ENABLE_IMMUNE_SYSTEM` is off (checked first, so the Chief of Staff is not even imported). Fails OPEN: an error in the screen is logged by type only and the request goes on. It runs in a worker thread (`asyncio.to_thread`) because the screen is synchronous.
- A blocked request on `/api/cos` or `/api/cso` still uses its rate-limit slot, on purpose, so probing the screen is not free. `/api/cao`, `/api/coo` and `/api/cmo` have no rate limit.
- LIMITS: it reads the QUERY only, not the history or the caller's context. NOT wired: `/api/dr_aqua` (public), `/api/cto`, `/api/orchestrate/execute`, `/api/orchestrate/consult`, `/api/council`. A full run (`execute=True`) screens again, so `/api/boardroom` and an escalated `/api/cos` are looked at twice. Tests: `tests/test_immune_endpoint_screen.py`.

Sources: `api/cos_gateway.py`, `governance/immune_guardrails.py`, `governance/immune_routing.py`, `governance/immune_normalize.py`, `governance/qwen_client.py`, `governance/claude_client.py`, `governance/immune_threshold_tuner.py`, `governance/cost_governance.py`, `governance/routing_audit.py`, `governance/red_team_prompts.py`, `orchestration/gaussian_optimizer.py`, `api/security.py`, `agents/council.py`, `api/boardroom.py`, `governance/rate_limit.py`, `backend/.env.example`.

## 8. Governance & Approval

### 8.1 Who approves what (code reality)

| Decision | Decider in code | Gate and key | Switch | File |
|---|---|---|---|---|
| CTO or CMO authorization request (code change, publish) | A PERSON (council key plus `X-Admin-Id`). The COO may decide a "Safe to Implement" task under the CEO's delegation | `POST /api/authorization/{audit_id}/approve` and `/reject`, `INTERNAL_COUNCIL_KEY` | Delegation needs `COO_AUTO_APPROVAL` on (shipped `"off"`) | `api/authorization.py`, `agents/operational_approval.py` |
| What the pull request does | Approval opens a PULL REQUEST only. Nothing merges, deploys or force-pushes: `agents/tools.py` has no merge, delete, force-push or workflow call | none | none | `agents/tools.py`, `api/authorization.py` |
| CAO or COO recommendation | A person. Delegable to the COO only if low or medium risk, fully reported, and free of the four CEO-only triggers | same endpoint | `COO_AUTO_APPROVAL` | `agents/exec_approval.py`, `agents/exec_requests.py` |
| Hotfix (emergency fix) | The COO, with a sandbox pass on the exact patch (sha256 recorded). A critical one goes to the CEO | `coo_approve_hotfix` tool, audit `coo_approve_hotfix` or `coo_reject_hotfix` | `COO_AUTO_APPROVAL` (off: every decision is refused and the hotfix stays `pending_review`) | `agents/coo_emergency_tools.py` |
| Deploy of a hotfix | Nobody in the app. `create_emergency_pr` opens a PR on `emergency/fix-<id>`; a person merges. `rollback_hotfix` opens a revert PR on `emergency/rollback-<id>` and needs a confirmation audit row | none | none | `agents/cto_emergency_tools.py`, `agents/hotfix_git.py` |
| Probation memory promotion | The CEO (HTTP), or the COO (`promote_memory` tool) | CEO: `POST /api/memory/{signature}/promote` with `INTERNAL_CEO_KEY` and `X-Admin-Id`. COO: tool, refuses unless the switch is on | `COO_AUTO_APPROVAL` for the COO route | `api/memory.py`, `agents/coo_tools.py::promote_memory` |
| Memory consolidation | The COO (`consolidate_memories`, or after its audit report). Without the switch it only PREVIEWS | tool | `COO_AUTO_APPROVAL` | `agents/coo_tools.py` |
| Internal document into the Walled Garden | CSO proposes, then COO curates, then CAO validates, then (high sensitivity only) CEO. Approved means ingested | `governance/internal_rag_approval.py`. The proposer cannot approve; each step checks `actor_role` and its own status | `ENABLE_INTERNAL_RAG` | `governance/internal_rag_approval.py` |
| Boardroom report delivery, INTERNAL caller (since 1.22) | The CEO | `POST /api/boardroom/{job_id}/approve`, `INTERNAL_CEO_KEY` plus `X-Admin-Id` | none | `api/boardroom.py` |
| Boardroom report delivery, CONSULTATION caller (since 1.22) | Nobody of ours: the subscriber is their own CEO. The COO quality gate must pass (code check, then the COO model, fail closed) | none: status `delivered` | none | `api/boardroom.py::needs_ceo_approval` |
| Kill or restore an agent | An admin | `POST /api/admin/agents/{agent}/kill` and `/restore`, `INTERNAL_ADMIN_KEY` plus `X-Admin-Id` | none | `api/admin/agents/kill.py` |
| Budget change for the screen tiers | The CoS tool, which no model can call yet | `adjust_routing_budget`, `disable_routing_tier` | none | `agents/cos_cost_tools.py` |
| Merge to `main` | A person, always | GitHub branch protection | none | repository settings (owner-only) |
| Change the memory controller mode (`MEMORY_CONTROLLER_MODE`: `off`, `shadow`, `enforce`; `enforce` since B-005) | A person merges the `render.yaml` change, or sets the variable in Render | owner-only | n/a | `render.yaml`, dashboard |

### 8.2 What requires COO approval (when `COO_AUTO_APPROVAL` is on)

- Hotfix approve or reject (`coo_approve_hotfix`).
- A small task the code classifies "Safe to Implement": UI component, prompt wording, test, document or strictly additive database change; no commands; at most 3 small files (`agents/safe_to_implement.py`). The COO reviews the three CEO questions (system integrity, safe, fully reported) in `agents/coo_review.py`. Any failure leaves the task Pending for the CEO.
- A CAO recommendation of low or medium risk (never the COO's own).
- Memory promotion, memory consolidation (apply), a document at the curation gate (`review_internal_document`).
- Whatever the COO decides is written onto the task's audit row (`operational_review`) so nothing happens off the record.

### 8.3 What requires CEO approval

- Anything the code marks CEO-only, recomputed from the stored text every time (`exec_approval.ceo_gate`): animals, chemicals, statutory or regulatory reporting, and money at or above `EXEC_MONEY_THRESHOLD` (default 1000, no currency conversion, a money topic with no figure also counts). A high or critical risk recommendation is the CEO's too.
- Boardroom reports (`POST /api/boardroom/{job_id}/approve`).
- Probation memory promotion over HTTP, and a COO's own memories (`POLICY["roles"]["COO"]["review"] = "ceo"`).
- A high-sensitivity internal document (`ceo_approve`). `agents/ceo_agent.py` holds the tool surface but nothing imports it, so no route, agent or model reaches it yet. Doctrine 4.5 and 12.5 imply an HTTP path; it is not built (`TODO: build`, see section 14.3).
- A COO immune-tuning recommendation is only recorded as `pending_ceo_approval`, never applied (`agents/coo_tools.py`, `governance/immune_review.py`).
- A critical decision the COO escalates: `notify_ceo_of_critical_decision` writes `CeoNotification` (`governance/ceo_notifications.py`, `GET /api/ceo-notifications`).
- Every merge to `main` and every environment change in Render or Vercel.

### 8.4 Doctrine laws against code

- Law 5 says no memory write, deployment or code lands without COO sign-off. In code, a person always merges and deploys, the COO's authority tools refuse while the switch is off, and the immune screen and the memory write gate act without any approval. The Doctrine Review asks for the sentence "a named human approves every merge to main, every exit from shadow mode and every budget change". That matches the code.
- The Doctrine's `APPROVAL_RULES` dictionary (`code_deployment: coo`, `budget_change: ceo`) does not exist.

### 8.5 Audit trail schema

`AdminAuditLog` (`frontend/prisma/schema.prisma`; one row per administrative or governance event; the backend writes it with plain SQL through `governance/db.py`):

| Field | Type | Meaning |
|---|---|---|
| `id` | Int, autoincrement | Row id |
| `actorId` | String | Who acted: a Clerk id or admin id, `cli`, or an actor such as `ai_coo`, `ai_cto`, `ai_cos`, `chief_of_staff`, `immune_system` |
| `action` | String | Event name (list below) |
| `targetType` | String, optional | What it acted on (`ExecutiveMemory`, `OrchestrationRun`, `RoutingDecision`, `HotfixProposal`, ...) |
| `targetId` | String, optional | Id of that thing (a memory signature is cut to 60 characters) |
| `details` | Json, optional | Facts only: counts, labels, hashes, dollars. Never a question, answer, memo or memory text |
| `ipAddress` | String, optional | Caller address where the writer has it |
| `timestamp` | DateTime, default now | When |

Indexes: `timestamp`, and `actorId` with `timestamp`. `GET /api/admin/audit` returns only a per-action allow-list of `details` keys (`governance/admin_store.py::DETAIL_KEYS`); any action not on the list comes back as `details: null` with `details_redacted: true`. Without `start_date` it covers the last 30 days.

Actions written today (each name was checked as a string literal in `backend/app`): `agent_kill`, `agent_restore`, `agent_reset`, `memory_decision`, `memory_status_change`, `memory_consolidation`, `memory_calibration`, `immune_system_triggered`, `immune_routing_decision`, `routing_threshold_adjusted`, `tier4_routing_decision`, `orchestration_plan`, `orchestration_optimization`, `orchestration_memory`, `epistemic_conflict_detected`, `scenario_model_run`, `cos_degraded`, `cos_adjust_budget`, `cos_disable_routing_tier`, `cto_emergency_fetch`, `cto_propose_hotfix`, `cto_run_sandbox_tests`, `cto_create_emergency_pr`, `cto_rollback_hotfix`, `cto_rollback_hotfix_confirmed`, `cto_draft_code_fix`, `coo_approve_hotfix`, `coo_reject_hotfix`, `internal_rag_approval`, `internal_rag_ingestion`, `council_governance`, `executive_read`, `executive_memory`, `executive_queue`, `sentiment_detected`, `tone_adjusted`, `feedback_recorded`, `immune_tuning_recommended`, `cso_upload_outcome`, `doc_automator_triggered`, `cto_draft_doc_update`, `coo_approve_doc_update`, `coo_reject_doc_update`, `doc_update_committed`, `doc_automator_webhook_auth_failed`. The list is not exhaustive (the COO's task decisions and the Boardroom write rows too): `TODO: verify` for any action added after this commit.

`AgentAuditLog` (one row per executive answer or executor run, Clause 6): `id`, `agentId`, `userId`, `query`, `response`, `constitutionalScore` (1 to 100, a surface check), `sourcesCited[]`, `reasoningChain[]`, `scenarios` (Json), `preConsultationRequests` (Json), `authorizationRequest` (Json), `humanAction` (`Pending`, `Approved`, `Modified`, `Rejected`), `humanActionAt`, `humanActionBy`, `executionMeta` (Json: orchestration id, status `success`, `failed` or `blocked_by_kill_switch`, tokens, cost, attempts, error code, `user_tier`, 50-character query preview, model), `timestamp`. A decision never rewrites the agent's own `timestamp`.

`AgentState` (per agent): `agentId` unique, `conversationHistory` (last 20 exchanges, never fed back to the model), `resetEpoch`, `lastReset`, `killedAt`, `killedBy`, `constitutionalViolations`, `updatedAt`.

### 8.6 Proposal Automator flow

File: `backend/app/orchestration/proposal_automator.py`. Started by `main.py::_start_proposal_automator` (lazy import inside `try/except`; on failure it prints the traceback and the app boots anyway).

| Step | What happens | Code |
|---|---|---|
| 0 | Switch: `PROPOSAL_AUTOMATOR_ENABLED` must be exactly `true` (default `false`). Not set in `render.yaml`, so whether production runs it is owner-only (`TODO: verify`; Doctrine Appendix A says LIVE) | `start_automator` |
| 1 | Prints `proposal_automator: background task started`, then `starting poll loop (interval=10s)`. One asyncio task per process | `_poll_loop` |
| 2 | Every `PROPOSAL_AUTOMATOR_POLL_INTERVAL` seconds (default 10) it reads the queue `approval.list_pending("COO")` (status `pending_co_review`) | `internal_rag_approval.list_pending` |
| 3 | It handles ONE proposal per pass and skips any with `MAX_ATTEMPTS` (default 2) failed attempts, counted in a plain dict | `_process_proposal`, `_attempts` |
| 4 | Kill-switch check for `coo` (`require_agent_active`). Killed: skip and log | `_process_proposal` |
| 5 | Calls `coo_agent.get_coo_result(query=message, history=[], user_id="proposal_automator", user_tier="internal")` with the instruction to record the decision through `review_internal_document` | `_process_proposal` |
| 6 | The COO's TOOL call decides, not its reply text. Approved goes to `pending_cao_validation`; rejected goes to `rejected` | `internal_rag_approval.coo_review` |
| 7 | If the status changed it prints the move, the decision and the first 500 characters of the comments. If not it counts an attempt; at the cap it logs "leaving for human review" | `_process_proposal` |

- Needs `review_internal_document` to be offered to the COO: `ENABLE_INTERNAL_RAG` on and tier `internal`.
- Limits (code facts): the proposal store `_PROPOSALS` is in memory (lost on restart, not shared between workers); there is no atomic claim, so two instances polling at once can send the same proposal to the COO twice; a proposal that hit the cap gets no status of its own (it stays `pending_co_review`). The Doctrine Review item S7 proposes a fix; not built.
- Phase 1 is COO only. CAO automation (`pending_cao_validation`) is not built: the CAO step is a manual call to `POST /api/cao` with the internal tier.
- `POST /api/cso/upload` (`api/cso_upload.py`, header `X-Internal-CEO-Key` against `INTERNAL_CEO_KEY`, body `content`, `source`, `classification`, `sensitivity`) creates the proposal in `pending_co_review`.

Sources: `api/authorization.py`, `agents/operational_approval.py`, `agents/exec_approval.py`, `agents/exec_requests.py`, `agents/coo_emergency_tools.py`, `agents/coo_tools.py`, `agents/coo_review.py`, `agents/safe_to_implement.py`, `agents/ceo_agent.py`, `agents/tools.py`, `governance/internal_rag_approval.py`, `governance/ceo_notifications.py`, `governance/admin_store.py`, `governance/audit.py`, `orchestration/proposal_automator.py`, `api/memory.py`, `api/boardroom.py`, `api/cso_upload.py`, `main.py`, `frontend/prisma/schema.prisma`, `render.yaml`.

### 8.7 Audited Documentation Automator, Parts 1 to 3 (B-073)

A merged pull request makes the AI_CTO DRAFT an update to the two living documents (Part 1), the AI_COO APPROVES or REJECTS the draft with its own tool, `review_documentation_draft` (Part 2), and **an APPROVED draft becomes a branch `docs/auto-sync-pr-<n>`, a commit per document and a pull request into the default branch (Part 3)**. A rejection stops the run. Nothing merges the pull request: a person reviews and merges it, and the automator has no merge, delete or force-push call at all. End to end: webhook, CTO draft, COO decision, GitOps, `doc_update_committed`. It is a separate path from the Walled Garden (section 8.6): the draft never enters the Internal RAG, no CSO, CAO or CEO step touches it, and `review_internal_document` cannot see it. The COO's new tool is a different tool from `review_internal_document` and cannot ingest anything.

| Step | What happens | Code |
|---|---|---|
| 1 | GitHub sends `POST /api/webhooks/github`. With `ENABLE_DOC_AUTOMATOR` off (the default) the answer is 200 and NOTHING else happens: no signature check, no task, no audit row | `api/webhooks.py`, `doc_automator.enabled` |
| 2 | Flag on but `GITHUB_WEBHOOK_SECRET` unset: 503, nothing processed | `api/webhooks.py` |
| 3 | The signature is checked on the RAW body before the JSON is read: `X-Hub-Signature-256` against HMAC-SHA256 of the body with the secret, constant-time. A bad or missing one is 403 and one `doc_automator_webhook_auth_failed` row (the caller's address and the header's state; of a well-formed signature only the scheme and 8 characters). At most 20 such rows a minute per process; a body over 2 MB is refused unread | `doc_automator.verify_signature`, `record_auth_failure` |
| 4 | Only `pull_request` with `action` `closed` and `merged` exactly `true`, from the repository `tools.allowed_repo()` names, merged into its default branch, and not from a `docs/auto-sync-pr-` branch (no loop). Anything else: 200, ignored | `doc_automator.parse_event` |
| 5 | A valid event: 202 at once, and `asyncio.create_task` runs the pipeline (the council and boardroom pattern: tasks kept in `_tasks`, at most 3 at once, one run per PR number) | `doc_automator.start_pipeline` |
| 6 | The pipeline reads the PR's file list (a GET through `GITHUB_PAT`). A PR that changed only the two documents needs no draft. Otherwise it writes `doc_automator_triggered`. No row, no model call (audit first) | `doc_automator.run_pipeline` |
| 7 | It reads the diff (a GET, secrets masked, cut to 60,000 characters) and asks the CTO for a JSON draft: ONE direct model call on the CTO's model with the Executive Constitution first, NO tools, no library, no memory. The CTO kill switch is honoured. The PR title, description and diff are fenced as DATA | `doc_automator.ask_cto`, `build_prompt` |
| 8 | The draft is checked in code. It may name ONLY `SYSTEM_MANUAL.md` (repository root) and `docs/BACKLOG.md`, by exact match, and only as additions (`append_to_section`, `insert_after_heading`). One other file, one other operation, a missing section, too much text or anything that looks like a secret refuses the WHOLE draft with a warning (no partial draft is kept) | `doc_automator.parse_draft` |
| 9 | The draft is kept in memory at `pending_coo_review` and `cto_draft_doc_update` is written. If that row cannot be written the draft is discarded: no draft without its audit row | `doc_proposal_store.create_draft`, `discard_draft` |
| 10 | **Part 2.** The pipeline asks the COO (`ask_coo`: the COO's normal path `coo_agent.get_coo_result` with its tools, **no user tier** so `review_internal_document` is not offered, no library, no memory, `audit=False`). The message carries the `draft_id` (written by code), the PR's diff and the CTO's proposed changes, fenced as DATA. The COO kill switch is honoured: a killed COO makes no model call | `doc_automator.build_review_prompt`, `ask_coo`, `review_draft` |
| 11 | The COO decides by CALLING `review_documentation_draft(draft_id, action, reasoning)`. `approve` makes the draft `approved` and writes `coo_approve_doc_update`; `reject` makes it `rejected` and writes `coo_reject_doc_update`. The decision is read back from the STORE, never from the COO's reply text. **A rejection stops the run cleanly** (logged, nothing else read or written). Only an `approved` draft goes on | `agents/doc_review_tools.py`, `doc_proposal_store.decide_draft` |
| 12 | **Part 3.** `commit_draft` re-reads the draft and proceeds ONLY if its store status is exactly `approved` (pending, rejected, committed and failed are refused and nothing is read or written). `doc_gitops.run_gitops` runs in a worker thread: it reads the default branch's tip, then BOTH documents raw (not the CTO's redacted reader) at that exact commit, and applies the draft's additions. Every anchor is checked against the real text (a heading outside a code fence; exact match, else case and leading symbols ignored, else a heading that starts with it; none, or more than one, refuses the WHOLE draft) and the result must be ADDITIONS ONLY (every original line still there, in order). NOTHING is written until the text is ready, so a refused draft leaves no stray branch | `doc_automator.commit_draft`, `orchestration/doc_gitops.py` |
| 13 | It creates `docs/auto-sync-pr-<n>` (`<n>` is the ORIGINAL PR's number) from the default branch, stopping if the default branch moved since the read; commits each changed document (message `docs: auto-sync documentation for PR #<n>`); and opens a pull request titled the same into the default branch. The body links the original PR, quotes the CTO's summary and the COO's approval reasoning, and carries a checklist (the boxes code checked are ticked; the last, for a person, is not) | `agents/tools.py`: `github_create_branch`, `github_write_file`, `github_open_pr` with `doc_sync=True` |
| 14 | `doc_update_committed` is written (`original_pr_number`, `doc_pr_url`, `commit_hash` = the last commit) and the draft becomes `committed`. ANY GitOps failure is logged (the step and a short, safe message), the draft becomes `failed`, and the run ends: nothing is retried or rolled back, and a branch created before the failure is left for a person | `doc_automator.commit_draft`, `doc_proposal_store.mark_committed`, `mark_failed` |

- **GitOps and the existing helpers (`agents/tools.py`, token `GITHUB_PAT`, NO new token).** The three write helpers gained one opt-in keyword, `doc_sync=True`, used only by `doc_gitops`. With it the branch must match EXACTLY `docs/auto-sync-pr-<1 to 9 ASCII digits>` (`tools.is_doc_sync_branch`: `docs/auto-sync-pr-12-x`, `docs/auto-sync-pr-`, the default branch and every `agent/` name are refused), only `SYSTEM_MANUAL.md` and `docs/BACKLOG.md` may be written (after the existing protected-file rules, which still apply), and secret-looking text is still refused. Without it nothing changes: an `agent/` branch is the only thing allowed, and a `docs/auto-sync-pr-` branch is refused like any other. The two rule sets never mix. `github_write_file` also gained `max_bytes`: the 40 KB per-file limit stays for every other write, and only a `doc_sync` write of the two documents may ask for more, up to `DOC_SYNC_MAX_FILE_BYTES` (400 KB; the manual is about 190 KB).
- **Line endings (owner decision).** The files are committed with the line endings they ALREADY have: `main` stores both documents with LF (a Windows checkout shows CRLF only because of `core.autocrlf`, and there is no `.gitattributes`). Forcing CRLF into the commit would rewrite every line of both files, so the code detects each file's own ending, writes the new lines in it, and refuses a file that mixes the two. `doc_gitops.ensure_crlf` (every LF, CR or CRLF, or a mix, to strict CRLF; idempotent) is a tested normalization utility only: the GitOps commit path never calls it and preserves the native LF line endings of the repository. Tests prove the exact bytes sent to GitHub for both an LF file (stays LF) and a CRLF file (keeps its own CRLF).
- **A Part 3 audit row.** `doc_update_committed` (actor `doc_automator`, target `DocUpdate` / `pr-<n>`): `original_pr_number`, `doc_pr_url`, `commit_hash`. On `DETAIL_KEYS` with exactly those keys, no free text, so no new guard exemption. It is written AFTER the pull request exists (GitHub keeps that side effect, so the draft is marked `committed` first and cannot be committed twice). If the row cannot be written the outcome is `committed_unaudited`, an error says which PR, and a person must record it. A failed run writes no row; its trace is the log line and the draft's `failed` status.

- **The COO's tool (`review_documentation_draft`, `agents/doc_review_tools.py`):** parameters `draft_id`, `action` (exactly `approve` or `reject`) and `reasoning` (required free text). It is in the COO's list only (`exec_tools.SPECS["coo"]`, `agent_registry` entry `coo`, a router branch that refuses every other role, and the tool asks the registry a second time). Rules in code: the flag `ENABLE_DOC_AUTOMATOR` must be on; a killed COO or an unreadable kill state decides nothing; only a `pending_coo_review` draft can be decided (an unknown id, an already decided draft, a wrong action or empty reasoning is refused with a clear message and **writes no audit row**); a decision is final; at most one per answer; **no audit, no decision** (if the row cannot be written the draft goes back to pending). It is NOT on `WITHHELD_IN_ORCHESTRATED_RUNS`: the tool refuses unless the flag is on and the exact `draft_id` of a pending draft is given, and an orchestrated chat has neither. It never imports or calls `internal_rag_*`, a vector index or the proposal workflow, so an approval cannot ingest anything (tests pin it).
- **No redaction of the reasoning.** A documentation review names environment variables and file paths (`ENABLE_X`, `GITHUB_PAT`, `SYSTEM_MANUAL.md`), which the Internal RAG's masking would mangle, so the reasoning is stored as the COO wrote it (whitespace collapsed, cut to 1,500 characters). It is REFUSED, not masked, only when it holds a real key in a known format (the patterns the CTO's draft is checked against): a variable's name is not a secret, a key's value is. The router's `_result` still masks the copy the model reads back; the audit row is not that copy.
- **Audit rows (`AdminAuditLog`, plain SQL through `db.transaction()` like the boardroom):** `doc_automator_triggered` (actor `doc_automator`: `pr_number`, `pr_title`, `commit_hash`, `files_changed`), `cto_draft_doc_update` (actor `ai_cto`: `pr_number`, `draft_id`, `target_files`, `summary`, `reasoning`) and `doc_automator_webhook_auth_failed` (actor `github_webhook`: `ip_address`, `signature_header`). All three are on the `admin_store.DETAIL_KEYS` allow-list with exactly those keys, so they show in `GET /api/admin/audit`. **Part 2 adds two more**, both written by the tool with actor `ai_coo`, target `DocUpdate` / `pr-<n>`: `coo_approve_doc_update` and `coo_reject_doc_update` (`pr_number`, `draft_id`, `reasoning`), on the allow-list with exactly those keys. No diff, no draft body and no secret is ever in a row. **`reasoning` is the one free-text key on that list, on exactly three actions** (`cto_draft_doc_update`, `coo_approve_doc_update`, `coo_reject_doc_update`): `tests/test_mission_control_admin_api.py` bans free text in `DETAIL_KEYS`, and it was relaxed for these three pairs on purpose (owner decision; the set is `FREE_TEXT_EXEMPTIONS` there and a second test pins that no other key or action is exempt). It is the executives' own words about documentation, refused if it holds a real key, and cut to 200 characters when shown.
- **The store** (`orchestration/doc_proposal_store.py`): a module-level dict, in memory, bounded at 200 drafts (the oldest is dropped, its audit row stays). It returns copies, imports nothing from the RAG or vector modules, and is lost on a restart. Statuses: `pending_coo_review`, `approved`, `rejected` (Part 2; `decide_draft` is one step with no await, so a draft cannot be decided twice; `reopen_draft` exists only for the no-audit-no-decision rollback), `committed` and `failed` (Part 3; only an `approved` draft can reach either, once: `mark_committed` keeps the PR address, last commit and branch, `mark_failed` the step and a short message).
- **Config:** `ENABLE_DOC_AUTOMATOR` and `GITHUB_WEBHOOK_SECRET` (section 9.4). Everything goes through the existing `GITHUB_PAT`, which now needs **Contents and Pull requests: read and write** on the one repository (Part 1 and 2 only read). **No new token and no new variable.** `GITHUB_DOC_PAT` was considered and is not used; a test pins that it appears nowhere.
- **Limits (code facts):** the anchors are checked against the real files only at the moment Part 3 writes. A refused, empty or failed run leaves the `doc_automator_triggered` row and a log line, not a row of its own. **If the COO is switched off, times out (180 s), fails, or answers without calling the tool, the draft stays `pending_coo_review` and nothing is decided** (outcomes `coo_unavailable` and `coo_no_decision`); nothing retries it, and a restart loses it. The COO's judgement is a model's: the tool checks the form of a decision, not whether the draft is true, so Part 3 checks every anchor and that only additions are made, and a person still reviews and merges the documentation PR. **Part 3 limits:** a branch `docs/auto-sync-pr-<n>` that already exists (a replayed delivery, or an earlier failed run) makes the run fail at the `branch` step: nothing is overwritten, and a person deletes the old branch to retry. A failure after the branch exists leaves it (and any commit) in place; nothing is rolled back. The documents are re-read from the default branch at the moment of the run, so the additions go on top of whatever is there then, and two documentation PRs open at once will conflict on the same lines (the second needs a rebase by a person). A PR that merges while the update is prepared stops the run (`stale_base`) before any commit. The token must be able to write to the repository: `403` at the `branch` step means it cannot. GitHub does not retry a failed delivery; replay it from the webhook's Deliveries page. Drafts, run counters and the failure-row limit are per process. Behind Render's proxy `request.client.host` may be the proxy's address (B-060), so the address in the failure row can be that. Proven only on a scripted model, a fake GitHub and an in-memory audit log: no real webhook, model or database was used.
- **Rollback:** set `ENABLE_DOC_AUTOMATOR` to `false` (or unset it). No deploy, no data change.
- **Tests:** `tests/test_doc_automator.py` (60, Part 1 and the pipeline), `tests/test_doc_review.py` (39, Part 2: the tool, the gates, separation from the Internal RAG, the background run, audit visibility, the guard exemption, the reasoning text) and `tests/test_doc_gitops.py` (57, Part 3: `ensure_crlf`, the branch rule and the size limit, applying additions, the whole GitHub sequence with the exact bytes committed, every failure step, `commit_draft` and its audit row, scope pins). No database, no network, no model: the COO is scripted and calls the real tool through the real router, and GitHub is an in-memory fake.

Sources: `api/webhooks.py`, `orchestration/doc_automator.py`, `orchestration/doc_proposal_store.py`, `agents/doc_review_tools.py`, `agents/exec_tools.py`, `orchestration/agent_registry.py`, `governance/admin_store.py`, `agents/tools.py`, `agents/llm_cache.py`, `main.py`, `render.yaml`, `backend/.env.example`.

### 8.8 Gate auto-approval rules (opt-in, `ENABLE_GATE_AUTO_APPROVAL`)

**What they are.** An explicit, deterministic rule set that can release a boardroom report the COO quality gate REJECTED, when every problem the COO listed is a minor one. It is the "explicit auto-approval rules" alternative to a person signing off every rejection. It does not replace the COO gate: the gate runs first and is unchanged (section 5.8). **Off by default** (`ENABLE_GATE_AUTO_APPROVAL`, read on every call). Off, nothing here runs and a rejection is a rejection.

**Doctrine note, read first.** Law 5 (section 8.4) puts approvals with the COO and, in code, a person. Turning this on lets CODE overrule the COO MODEL's rejection of a report. The rules are a heuristic over the COO's own sentences, not a check of the report against its sources. It is the owner's decision to make, and it is why the switch ships off.

**How it decides** (`orchestration/auto_approval_rules.py`, used by `api/boardroom.py::_apply_auto_approval`, after the gate and before the status check):

| Step | Rule |
|---|---|
| Eligible only if | the switch is on, the gate's status is `rejected`, the COO MODEL made the decision (`decided_by` is `coo_model`, never a code check), and it listed at least one violation |
| Each violation is classified | **major** (a fabrication: an invented confidence figure, a claim given to the wrong specialist, an invented number, date or source, a contradiction of the source, a false claim about the SYSTEM: that an answer "does not exist" or "was not provided", that "all findings were cut off" when one is not visibly truncated, that an agent "cites no sources") or **minor** (a logical inference, an over-generalisation including "any X" where the source said "X", a framing difference such as "no X exists" against "could not confirm X", a complaint about the WORDING of the novelty framing (`novelty_framing`, below), narrative smoothing, a paraphrase, an added "in fact" or "actually" that the same sentence says the source supports). The first match wins and MAJOR patterns are read first |
| Always major | a violation the COO typed `constraint` (a hard constraint was softened) or `other` (for example an instruction hidden in the memo), and any violation CODE raised (`gap_not_disclosed`, `format`), whatever its text says |
| Unplaceable wording | **major** (`UNCLEAR = "major"`): an unrecognised sentence never lets a report through. The first draft defaulted to minor; run on sample violations in the gate's own wording (an invented cost, a softened constraint, a confidence the specialist never stated) it called every one minor, so the default was reversed |
| Novelty framing | a complaint that the memo's novelty wording ("novel concept", "first-principles reasoning", "limited direct historical literature", "analogous systems") is boilerplate or not the findings' language is MINOR (`novelty_framing`, score 1). It needs positive evidence that the complaint is about the words, one short single-clause sentence, and NONE of: a digit or %, a confidence, a source, study, paper or citation, an agent named, an attribution or credit, a projection, conclusion, forecast, recommendation or claim. Anything else is read by the major patterns first and then the fail-closed default, so a memo that uses the framing AND invents a source, a figure or an attribution is still major. A regex cannot read meaning: this is a heuristic and the switch is off |\n| Severity score | each violation scores minor 1, major 10 (an unplaceable one scores as a major); the total is in the audit metadata as `score`, beside `max_score` 15. Auto-approve needs NO major violation (`MAJORS_ALLOWED = 0`) AND a score within 15, so the score caps how many minor violations are tolerated. The gate lists at most 6 violations, so 6 minor (score 6) is the most that can reach the check |
| Decision | auto-approve only if the report holds no major or unplaceable violation and its score is within 15. One major keeps the rejection, and so does 1 major + 5 minor (score 15) |
| If approved | the gate becomes `passed` (`decided_by` `auto_approval_rules`, `original_status` `rejected`, `auto_approved` true; the COO's own violations stay in it for the CEO's view), a note is put in the report BEFORE its closing `Recommendation for human review:` line, and the session row carries `auto_approved: true`. Then the tier decides as always: a subscriber gets `delivered`, an internal caller still goes to `pending_approval` |
| No audit, no approval | the decision row is written first; if it cannot be written the report is NOT approved. A crash in the rules leaves the rejection in place |

**Audit trail.** Every decision (approved or not) is ONE `AdminAuditLog` row, action `auto_approval_decision`, actor `ai_boardroom`, target the job id, written BEFORE the `boardroom_session` row of the same job. Its `details`: `job_id`, `tier`, `coo_status`, `auto_approved`, `reason` (`auto_approved_minor_violations` or `major_violations_present`), `major_count`, `minor_count`, `violation_types` (only the known words `faithfulness`, `constraint`, `other`, `gap_not_disclosed`, `format`) and `kinds` (which rule matched). The violations' TEXT is never stored, logged or put in the report: it is model text and can quote the question. The action is NOT on `admin_store.DETAIL_KEYS`, so `GET /api/admin/audit` shows it with `details` withheld; read it in SQL: `SELECT "createdAt", "targetId", details FROM "AdminAuditLog" WHERE action = 'auto_approval_decision' ORDER BY id DESC;`. The log lines are `boardroom <id>: COO rejected, auto-approved (...)` (info) and `... NOT auto-approved (...)` (warning).

**How to tune it.** All in `auto_approval_rules.py`, no model and no deploy of anything else: add or remove a pattern in `_MAJOR_RULES` or `_MINOR_RULES` (the spec's own phrases are all there, plus the gate's real wording), or change `UNCLEAR`, `MAX_AUTO_APPROVE_SCORE` or `MAJORS_ALLOWED`. **`MAJORS_ALLOWED` is the one to be careful with:** the first brief for the score asked for "approve when score <= 15" with major = 10 AND for one major to be rejected, and those cannot both hold (10 <= 15, and 1 major + 5 minor = 15). `MAJORS_ALLOWED = 1` is the literal reading: it approves a report holding a fabrication, and the report's note ("none as a fabrication") would then be untrue, so change the note in `api/boardroom.py` before you set it. It ships at 0 After any change: read a week of `auto_approval_decision` rows against the reports they released, and run `python -m unittest tests.test_auto_approval_rules`. Widen the minor list slowly: a pattern that is too loose releases a fabrication. **Limits:** it reads only what the COO wrote, so a violation the COO worded vaguely is major and a fabrication the COO called an "inference" would pass; the sample wording in the tests is written to look like the gate's, not taken from production.

**Config:** `ENABLE_GATE_AUTO_APPROVAL` (section 9.4), `false` in `render.yaml` (both services) and `backend/.env.example`. **Rollback:** set it to `false`; no deploy, no data change. **Tests:** `tests/test_auto_approval_rules.py` (78: the classifier on fabrications, system-state and truncation claims and inferences, the fail-closed default, the severity score, the decision, the switch, the real boardroom session end to end, the audit row, no audit no approval, the note and the closing line). Deliberate breakages each failed a test.

Sources: `orchestration/auto_approval_rules.py`, `api/boardroom.py`, `agents/consult_quality_gate.py`, `governance/admin_store.py`, `render.yaml`, `backend/.env.example`.

### 8.9 Agent-level Novelty and First-Principles Protocol (opt-in, `ENABLE_NOVELTY_PROTOCOL`)

**What it is.** DeepAqua Doctrine Part 11.2 asks Tier 4 for 5 to 10 year forecasting, which reasons beyond the literature. The synthesizer and the COO gate already accept the novelty framing; until now the specialists were not told how to produce it truthfully, so they filled the gap with invented sources and the synthesizer then synthesised flawed input. `orchestration/novelty_protocol.py` gives each of the CAO, COO, CMO, CTO and CSO the means to say "this is a novel concept" without inventing anything. The synthesizer, the COO gate, `boardroom.py` and `auto_approval_rules.py` are UNCHANGED.

**Two parts.** (1) A short STATIC rule, `NOVELTY_PROMPT` (the brief's five points), is in every role prompt and therefore in the cached prefix; it is always present and costs about 100 tokens. (2) A DYNAMIC block, added AFTER the cached prefix by `with_novelty()`, only when the switch is on AND the question is novel. In every agent it is the last step before `llm_cache.cacheable`, after the strategic layer and the internal-knowledge step.

**Detection is a two-key rule, relaxed for Tier 4 (8.11)** (`NoveltyProtocol.detect_novelty`): a novelty INDICATOR in the question AND weak retrieval; for the `consultation` and `internal` tiers the indicator alone is enough. Indicators: a named frontier concept (`marine tilapia`, `seawater tilapia`, `novel biofloc`, `marine biofloc`), or, only with an aquaculture word in the question, a novelty word (novel, unprecedented, frontier, emerging, untested ...) or a FORWARD 5 to 10 year horizon ("the next 10 years", 2032; "the last 10 years" and "10 years ago" do not count). Weak retrieval: fewer than 2 documents at similarity 0.45 or more, or a mean of the best three under 0.50, or no retrieved document that names the concept itself (the library holds only analogous systems). For the other tiers one key alone never fires it, and retrieval that did not run (RAG off) is "not novel": nothing can be said about a library nobody searched. For a Tier 4 sub-task even that fires it, and the block then says no documents were retrieved. `sea tilapia` is deliberately NOT a concept phrase: it is Century's own named strain, which the agents' prompts already carry facts about.

**What the block tells the model** (`apply_protocol`): (1) open with the approved framing, with the analogous systems filled in BY CODE from the documents really retrieved; (2) those are the only documents it may name as analogous (a public paper is labelled public literature, never Century data; no figure from an analogous document that its excerpt does not state; an analogy is never validation); (3) list its assumptions and mark each step a deduction; (4) state one confidence figure no higher than the CEILING; (5) the user's own situation: ground it in the user's memory notes (cite `[M#]`) only when the user's tier may read episodic memory and memory is on, otherwise "no personal memory is available: state your assumptions"; (6) log a dated projection with `record_prediction` only when that tool is really on offer; (7) never claim truncation that did not happen, never invent a source.

**The four memory layers.** Semantic: the retrieved documents. Episodic: the memory controller's own `decide_read` for the user's tier (a Free user is told no personal memory exists). Epistemic: the ceiling = 100 x (0.30 + 0.50 x mean similarity of the best relevant documents), at least 35, never above `BAND_HIGH - 5` (70), so frontier reasoning is never stated as High. Predictive: only when `record_prediction` is on offer for this tier.

**DESIGN CHANGES FROM THE BRIEF, on purpose.** (a) There is no `base_agent.py` and no `agent_reason()`: the five agents each have their own `get_X_result`, so the integration is one shared helper called in the same place in each. (b) `apply_protocol` does NOT return a ready-made `response` that replaces the model call. Code cannot reason about a frontier topic, and a canned template with "[insert reasoned projection]" filled by nothing would put invented content in front of the COO gate and skip the agent's real analysis. It returns the same fields minus `response`, plus `framing`, `block`, `layers`, `indicator` and `weak_reasons`; `confidence` is the CEILING the reasoning may state, not a measured confidence. The model still does the reasoning and its words are never edited. (c) It ships OFF, like the strategic layer, because nothing here has run against a real model.

**Audit.** After the answer, `log_audit` writes ONE log line for a novel answer: role, indicator, weak-retrieval reasons, number of analogous documents, ceiling, stated confidence, the layers in play, and `problems` (`framing_missing`, `confidence_over_ceiling`, `confidence_not_stated`). Labels and numbers only: never the question, a document name or the answer. It logs; it does not block or rewrite. A call with `audit=False` (a cross-check verdict, which must be a bare JSON verdict) never gets the block.

**Known limits.** (1) The numbers in `POLICY` are PROVISIONAL, set by reasoning and not data: tune them from the logged lines. (2) The indicator lexicon is a heuristic; a frontier concept in words it does not know is missed, and a domain question that merely says "emerging" with a poor search is caught. (3) A specialist reads its SUB-TASK, not the CEO's question: a sub-task the Chief of Staff words without the novelty cue gets no block. (4) A retrieval OUTAGE looks like an empty library, so a question with an indicator during an outage gets the block (which says to name no study: the safe direction). (5) The CTO's prompt had about 256 tokens of room under the 17,500 pin and now has about 146: do not add to it without trimming. (6) Not proven: that a real model follows the block, or that the COO gate accepts a report built from novelty-framed findings. Only a live boardroom run can show that.

**Config:** `ENABLE_NOVELTY_PROTOCOL` (section 9.4), `false` in `render.yaml` (both services) and `backend/.env.example`. **Rollback:** set it to `false`; no deploy, no data change. The static rule stays in the prompts either way. **Tests:** `tests/test_novelty_protocol.py` (67: detection, the record, the four layers, the switch, the audit, all five REAL agent functions with and without the switch, a cross-check, RAG off, and a boardroom-style run through the real parallel executor and the synthesizer's finding reader; 17 deliberate breakages each failed at least one test).

Sources: `orchestration/novelty_protocol.py`, `agents/cao_agent.py`, `agents/coo_agent.py`, `agents/cmo_agent.py`, `agents/cto_agent.py`, `agents/cso_agent.py`, `prompts/cso_prompt.py`, `render.yaml`, `backend/.env.example`.

### 8.10 Boardroom memory read (Phase 1 of the four memory layers in Tier 4; opt-in, `ENABLE_BOARDROOM_MEMORY_READ`)

**The brief's premise, checked against the repository (audit of 2026-12-28).** Several of its findings do not hold, and this section records that so nobody re-derives it. (1) The Memory Controller is **not** in shadow mode in production: `MEMORY_CONTROLLER_MODE=enforce` on both services since changelog 1.2 (shadow is only the code default for local runs). The mode is global, so "shadow for lower tiers" is not a setting; moving the other tiers back to shadow would loosen safety and was not done. (2) The epistemic calibration loop **is** wired: forecast, store, 24 h settle against `FarmRecord`, source weight, caution (6.9). (3) The resolution scheduler **is** wired: `main.py` starts the 24 h job and `ORCHESTRATION_OPTIMIZER_SCHEDULE=true` is set on both services (6.10). What the repository cannot show: that the job has run in production, and no real outcome has ever settled a real prediction (B-070).

**The real gap.** `parallel_executor` runs each boardroom specialist through `get_X_answer`. That function passes `memory=False` (B-081, decided 2026-12-23, so a cross-check verdict is not steered by remembered notes) and takes no tier. So a boardroom CAO, COO, CMO or CTO had the SEMANTIC layer only: no episodic note, no confidence on what it read, no caution about a source. The CSO already read notes in a sub-task, but with no tier, so its read gate judged the CSO's own minimum tier and not the user's.

**What it does** (`orchestration/boardroom_memory.py`), only with the switch on, a sub-task run by the executor for a `consultation` or `internal` user, and `audit` true (a cross-check passes `audit=False` and stays memory-off): (1) the executor sets the end user's tier for one sub-task (`tier_scope`, a ContextVar, so `get_X_answer` keeps its signature and concurrent sub-tasks never see each other's); (2) the CAO, COO, CMO and CTO get, AFTER the cached prefix, up to 3 recalled notes with citation handle, confidence and source type (EPISODIC and EPISTEMIC) and a SOURCE RELIABILITY block for a retrieved document whose learned factor is below 1.0 (PREDICTIVE feedback); (3) the `[M#]` notes the answer cites are counted. The CSO's own memory read now judges the user's tier when this is on.

**The gates**, in the controller's own order, all fail closed: kill switch; controller mode `off`; the read gate for the USER's tier; the search with the hooks installed ENFORCING whatever the mode is (an archived or probation note, a vector with no row, a poor score or a note over a year old is dropped, not just logged); a Medium-confidence floor. Reads cover the user's own notes plus the shared pool, never another user's. A missing or unknown tier reads nothing.

**Read-only, on purpose.** No save, no search tool, no `record_prediction`: a sub-task writes nothing, so no orphan prediction and no untracked forecast. **Phase 2 (not built):** `record_prediction` for CAO and COO sub-tasks and connecting them to the calibration loop (Doctrine 7.6); the TODO is in the module. It needs the owner's decision (B-081) and tracks forecasts the user may never see.

**Not changed.** The synthesizer, the COO gate, the novelty protocol, `MEMORY_CONTROLLER_MODE`, `exec_tools`, `memory_tools`, every other tier and every cross-check.

**Known limits.** (1) The learned caution is keyed by the document label ("title (year)" or file name), as the forecasting tool keys it; a document nobody forecast on has no history and adds nothing. (2) The caution is wired for the CAO, COO, CMO and CTO; the CSO gets notes through its own block and no caution. (3) Notes depend on what was saved: with an empty memory the specialist is shown nothing and nothing changes. (4) The read costs one embedding and one vector search per specialist (bounded by a 20 s timeout). (5) Not proven: that a real model weighs a note or a caution, or that the COO gate accepts the result; only a live boardroom run shows that.

**Config:** `ENABLE_BOARDROOM_MEMORY_READ` (section 9.4), `false` in `render.yaml` (both services) and `backend/.env.example`. **Rollback:** set it to `false`; no deploy, no data change. **Tests:** `tests/test_boardroom_memory.py` (59: the switch, the gates, the five real agents, the calibration loop through the real 24 h cycle, a whole boardroom session through the real executor, and the premise findings pinned; each deliberate breakage failed at least one test).

Sources: `orchestration/boardroom_memory.py`, `orchestration/parallel_executor.py`, `agents/cao_agent.py`, `agents/coo_agent.py`, `agents/cmo_agent.py`, `agents/cto_agent.py`, `agents/cso_agent.py`, `memory/controller.py`, `orchestration/memory_controller.py`, `render.yaml`, `backend/.env.example`.

### 8.11 Tier 4 novelty detection, the synthesizer's role, and a memory that fails fast (audit of 2026-12-28)

**Why.** A boardroom run was rejected for 6 major violations. Three causes were checked against the code and the Render logs quoted in the brief; this section records what was changed, what was NOT, and why.

**1. The weak-retrieval trap (`novelty_protocol.py`).** The protocol fired only when a novelty indicator AND weak retrieval were both present. The run retrieved generic marine-tilapia documents at 0.60 to 0.69. That is STRONG retrieval for this embedding model (a real match scores 0.41 to 0.45, per the `knowledge_retriever` note), so the protocol was skipped, and the specialists guessed the constraints no retrieved document covered (Vietnam broodstock licensing). A score says a document is ABOUT the topic, not that it covers the specific constraint a forecast depends on. Now, for `POLICY["relaxed_tiers"]` (`consultation` and `internal`, the two boardroom tiers) an indicator alone fires it, whatever the scores say. The brief's alternative, a 0.75 floor, was NOT used: on this model's scale it would almost never be met, so it would behave as "never weak" and fire on every frontier question anyway, while posing as a retrieval test. Free, Pro, Enterprise and an unknown or missing tier keep the strict two-key rule (saves compute). The tier is the one passed in, else the one the parallel executor set for the sub-task (`boardroom_memory.tier_scope`), so it works with `ENABLE_BOARDROOM_MEMORY_READ` off. The block no longer claims the library is thin when documents came back: it says that retrieving a document does not show it covers the question's specific constraints (licensing, regulation, disease notification) and that what they do not state is undocumented. Its last rule says a legal, licensing, regulatory or disease-notification requirement that nothing given states must be reported as not documented, never as established. The audit line gains `fired_by` (`retrieval` or `tier_policy`).

**2. The synthesizer's role (`synthesizer.py`).** `_SYSTEM` now opens with a ROLE DEFINITION block (a faithful reporter, not an analyst) and five rules, as briefed. Three things in the old prompt contradicted it and were changed, because a prompt that says two things gets the model's guess: (a) "say which view you lean to and why" is now "give each specialist's view in that specialist's own words ... never offer a view of your own"; (b) the old label "Confidence: Not stated by agent" is now "Confidence not stated", the same words as R1 and as the code (`NOT_STATED_CONFIDENCE` since 1.30); (c) **the cause of "all five findings were cut off":** a finding longer than the synthesizer's own per-finding budget (24,000 characters shared by the findings, so 4,800 each for five) was given the header `INCOMPLETE: only the first 4800 characters are shown to you`, the SAME tag as a specialist's real cut-off, so five complete answers of about 7,000 characters each read as five truncated ones. That header now says `CLIPPED: ... which is NOT a cut-off by the specialist`, and the prompt says what CLIPPED means and that it must never be reported as a cut-off or as the specialist omitting something. A real cut-off (the executor's flag, or the length-limit notice) still carries INCOMPLETE. NOT changed: the 4,800-character budget itself (raising it costs tokens: the owner's call, limit 3), the code checks, the COO gate and the auto-approval rules (by constraint).

**3. The memory read fails fast (`boardroom_memory.py`, one line in `memory/controller.py`).** The log line `could not count the recall (TimeoutError)` was not the read failing: the controller already catches that error and serves the notes anyway. The real exposure was that the whole read had a 20 s ceiling, so a slow database could hold every specialist for that long. Now the notes read has its own timeout (`READ_TIMEOUT_SECONDS` 8 s, env `BOARDROOM_MEMORY_TIMEOUT_SECONDS`, clamped 1 to 30), the recall COUNT inside it is capped at 2 s (`_Hooks.recall_timeout`; its default stays 3 s for every other caller) and never loses the notes, and the learned caution has its own 2 s. A timeout of either part leaves that part empty, logs one warning, and the specialist answers. The brief asked for 2 s on the whole read. That would time out on almost every real read (an embedding, a vector search and two database reads), so the notes would silently never arrive and a flag-gated feature would fail without anyone noticing; the 2 s cap is on the part that is only a best-effort write.

**4. The two audit lines were invisible in Render (`novelty_protocol.py`, `boardroom_memory.py`).** Both were written with `logger.info`, and nothing under `backend/app` configures logging, so Python's default (WARNING and above) dropped them. A run with zero `novelty protocol:` and zero `boardroom memory:` lines therefore did NOT prove the features were off or had not run. Each line is now also printed with `print(..., flush=True)`, as the `[KNOWLEDGE]` lines are. Labels and numbers only, never the question or a note. Both flags are still `false` in `render.yaml`: no line appears until they are on.

**5. More shapes of an invented confidence are caught (`synthesizer.py`, `_correct_loose_confidences`).** Probing `validate_and_correct_attributions` showed that `with 95% confidence`, `a 95% confidence level` and `high (95%)` beside a specialist slipped past check 1 (the figure sat on the wrong side of the label, or glued to the word confidence). They are now rewritten to `confidence not stated` when the figure is not in that specialist's finding, and ONLY when exactly one specialist label is in the same sentence (with two, whose figure it is cannot be told, so it is left to the prompt rules and the COO gate). Still NOT caught: `the CSO gives 95 percent`, and every prose claim (an invented conflict, a wrong source count, a dropped constraint).

**Not changed, on purpose: the CAO's JSON format prompt.** The Render lines `reasoning_chain missing or empty` and `output was not the structured JSON format` are format FINDINGS from `parse_cao_output`, not failures, and the boardroom reads each specialist's reply text, not the parsed fields. The CAO, COO and CMO are no longer shown the JSON format: it was removed on 11 Dec 2026 because its wording made the real model refuse the whole prompt (stop_reason `refusal`, 0 output tokens; see `cao_prompt.py`). Adding it back would risk that again.

**Config:** none new except the optional `BOARDROOM_MEMORY_TIMEOUT_SECONDS`. `ENABLE_NOVELTY_PROTOCOL` and `ENABLE_BOARDROOM_MEMORY_READ` are still `false` in `render.yaml`, so **fixes 1 and 3 reach no specialist until those flags are switched on.** Fix 2 is not flag-gated and applies at once. **Rollback:** (1) and (3) set the flags to `false`; (2) revert the commit.

**Known limits.** (1) Not proven against a real model: that the specialists follow the block, that the synthesizer obeys R1 to R5, or that the COO gate accepts the result. Only a live boardroom run shows that. (2) A relaxed tier fires on every frontier-worded question whatever the retrieval, so more specialists get the block (about 400 words each); the cost is prompt tokens, not calls. (3) The per-finding budget of 4,800 characters still clips a long finding, so a constraint a specialist states past that point is never shown to the synthesizer; the CLIPPED header says so honestly, but R4 cannot protect a constraint the model never saw. Raising `MAX_TOTAL_FINDING_CHARS` is the fix and is a cost decision. (4) R4 is a prompt rule: nothing in code checks that a licensing or notification constraint in a finding survives into the report.

**Tests:** new classes in `test_novelty_protocol.py` (Tier 4 detection at 0.61 to 0.69, the strict rule for the lower tiers, the block wording, all five real agents and a real executor session), `test_synthesizer_attribution.py` (the role block is first and carries the five rules, one label for a missing confidence, a clipped finding is never INCOMPLETE) and `test_boardroom_memory.py` (a timeout of the notes, of the recall count and of the caution, and a real agent still answers). Each new class was run against the OLD code and fails there. Five existing tests that pinned the replaced wording were rewritten to pin the new.

Sources: `orchestration/novelty_protocol.py`, `orchestration/synthesizer.py`, `orchestration/boardroom_memory.py`, `memory/controller.py`, `orchestration/parallel_executor.py`.

### 8.12 Why the memo still failed after the role block (audit of 2026-12-28, job 3369ddd4)

**Context.** With the novelty protocol on, all five specialists fired it (`fired_by=tier_policy` or `retrieval`), and the memo was still rejected for 6 faithfulness violations. This section records what the code shows, what was changed and what was NOT.

**1. "All five findings are marked INCOMPLETE" was probably not an invented word.** `INCOMPLETE` is written into a FINDING header by `_build_prompt` whenever the finding's `truncated` flag is set, and the executor sets that flag when an answer is longer than the sub-task's cap (`max_output_tokens` x 4 characters): 6,000 characters when the decomposer asks for its usual 1,500 tokens, 10,000 by default, 3,200 for the CTO (registry cap 800). A boardroom answer is often longer (in the earlier job the CAO wrote 3,698 output tokens, about 14,000 characters), so a FINISHED answer is clipped by the executor and flagged cut off. The model then reported what its header said. The COO gate never sees those headers, so to the gate the sentence is an invention. This is an inference from the numbers, not read from the job's log; the two new printed lines settle it on the next run. The cap itself (a token-cost decision) and the gate are NOT changed.

**2. The role block is in the prompt and is first** (`_SYSTEM`, sent as the system prompt in `_ask_model`). But it is about 13,000 characters (about 3,300 tokens) of rules, and two older lines asked for the opposite of it: "Weave the findings together ... name the connections" asks the model to link findings (what the gate calls an invented consensus), and the example "one figure for the structure of a plan and another for its dollar amounts" has the same shape as the invented "more confident on structure than on figures" (a likely source, not proven).

**What changed (`synthesizer.py`, `parallel_executor.py`).** (a) The weave line now allows a connection ONLY where a finding states one; the structure-versus-dollars example is gone and a confidence split needs the finding's own words. (b) `FINAL_REMINDER` is appended after the findings, so the last text the model reads restates the faithful-reporter rules (no consensus unless each states the point, no quotation marks unless the words are in a finding, `not stated in the findings`, never write INCOMPLETE or CLIPPED). (c) Two code checks on the model's text, in `validate_and_correct_attributions`: check 4 removes a sentence whose quoted words (4 or more) are in no finding, the question, a header or the conflict list; check 5 removes a sentence that names INCOMPLETE or CLIPPED in capitals. A removal loses a point, never adds one, and logs a count (never the text). Table rows and headings are never touched. (d) The executor prints one line when it clips or flags an answer, and the synthesizer prints one line per finding (`chars`, `shown`, `incomplete`, `clipped`): numbers and labels only.

**NOT fixed.** Violation 4 (a CTO claim given to the CAO), 5 (`Supports export residue limits (CSO)` when the CSO said it would not state residue numbers) and 6 (a blanket "none gives Vietnam-specific validation") need a reader that understands meaning. The table check (`_backs`) only compares words, so a cell that shares words with the finding passes even when it says the opposite; no code check can tell. They rest on the prompt, the reminder and the gate.

**Left for the owner.** (1) The gate and the synthesizer see different inputs: the gate is given the answers without headers, clipped at the same 6,000 characters, and the code-written evidence section still says "answer was cut at its length limit" for a flagged finding, which the gate may also read as unsupported. Showing both the same headers, or raising the cap, is a design and cost decision. (2) A prompt can only ask. The sturdier designs are extractive (code assembles each specialist's position in its own words and the model writes only a short bottom line) or verify-and-retry (run the gate's own check before delivery and regenerate once). Both are larger changes.

**Tests:** 21 new (19 in `test_synthesizer_attribution.py`, 2 in `test_parallel_executor.py`); 18 of them fail against the old source (the other 3 pin behaviour that must NOT change, such as an ordinary lower-case "incomplete" being left alone). NOT proven: that a real model follows the reminder or that the gate accepts the result.

### 8.13 Verify and retry the memo, the gate's headers, and the staging branch (2026-12-28)

**Why.** Job 3369ddd4: prompt rules alone did not stop invented consensus, confidence splits or a false "INCOMPLETE" claim, and the COO gate saw the answers WITHOUT the headers the memo writer was shown. Decisions taken by the owner: show the gate the same headers; retry the memo once; point staging at a branch that exists.

**1. The gate sees the writer's headers (always on).** `api/boardroom.domain_blocks` now builds each block from `synthesizer.items_from_parallel`, `per_finding_chars` and `finding_header`: the same header line (stated confidence, evidence, `INCOMPLETE`, `CLIPPED`) and the same clip as `synthesizer._build_prompt`. `gate_prompt` adds `HEADER_NOTE`, which says what the two labels mean. So "a finding was cut off" is faithful to the gate exactly when the header says `INCOMPLETE`, and an invented one is still a violation. The cap was NOT raised.

**2. Verify and retry (`ENABLE_SYNTHESIS_RETRY`, default off, read on every call).** After the first gate verdict, `boardroom._should_retry` is true only when the flag is on, the gate status is `rejected`, it was decided by the COO MODEL (not a code check or an error), it listed at least one violation, and at least `RETRY_MIN_REMAINING_SECONDS` of the 240 s are left (150 in 1.35, 60 since 1.36: see 8.14). `_retry_once` then calls `synthesizer.resynthesize(run_id, violations)`: the same findings, conflicts and scenarios, a prompt that adds the violations between `<<<REVIEW` markers as DATA with "Do not repeat these violations", the same code checks (`validate_and_correct_attributions`) and code-written sections, and the Chief of Staff's Safety Review (`add_suffix`). The same gate judges the new memo. **The LATEST verdict is the one reported:** a retry that passes is delivered; one that fails is the rejection. Auto-approval (8.8) then looks at that latest rejection.

**Bounded by construction, not by a counter.** The synthesizer keeps a run's findings in memory (`_remembered`, at most `MAX_REMEMBERED_RUNS` = 8, oldest dropped) only when the flag is on, and `resynthesize` REMOVES the entry before it calls the model, so a second request for the same run returns None with no model call. The boardroom also calls `synthesizer.forget` in a `finally`. Cost with the flag on and a rejection: one more Sonnet call and one more gate call. The job's `gate` dict then carries `retry` ({attempted, regenerated, first_status, first_violation_count, first_violation_types}), the gate's tokens and calls are summed, and the audit row keeps those counts and types, never the violations' text. A line `boardroom retry: job=... regenerated=... second_status=...` is printed (logger.info never reaches Render).

**3. Staging.** `render.yaml` staging now follows `main` (it was `feat/memory-controller`, absent from `git ls-remote --heads origin`). Both web services therefore redeploy on a push to main. `tests/test_render_yaml.py` pins this and that neither service names the old branch. The design doc `backend/docs/memory_controller_design.md` section K still describes the old branch as the record of why staging was made.

**Limits.** NOT proven: that a real model obeys "do not repeat these" or that the gate then passes. The retry only fixes what the gate names; it can trade one violation for another, and the second memo is judged by the same single-call gate, which is itself a model. In memory only: a restart between the memo and the retry loses the findings (the first rejection then stands). A retry that overruns the session limit is not started (see the 150 s rule) but a session already near it fails as before. **Tests:** `tests/test_synthesis_retry.py` (35).

### 8.14 Why the retry did not run, and clip versus cut-off (audit of job cdb5c361, 2026-12-29)

**Context.** 1.35 shipped `ENABLE_SYNTHESIS_RETRY`. The next live job was rejected with 6 violations and printed no `boardroom retry:` line.

**1. Why there was no retry (what the code shows, not the job log).** `_should_retry` was a silent AND of five tests, so a skipped retry left NO trace. Two are likely: (a) the flag was off in the dashboard (the owner says it was enabled only afterwards: if so, that alone explains it), and (b) the time rule. It required `RETRY_MIN_REMAINING_SECONDS` = 150 s of the 240 s to be left, but a session (decompose, five specialists, conflict check, synthesis, gate) reaches its first verdict at roughly 90 s or later, leaving under 150 s. That rule would have skipped the retry on EVERY normal run even with the flag on. I did not see the job's elapsed time, so (b) is a finding from the numbers. **Fixed:** the minimum is now 60 s; a retry that starts is bounded by what is left less `RETRY_SAFETY_SECONDS` (5 s) (`_retry_bounded`), so starting it cannot cost a finished first verdict; and a rejection that is not retried now PRINTS why: `boardroom retry: job=... skipped (flag_off | decided_by_code | no_violations | time_left_Ns_under_60s) elapsed=...s violations=N`. Read that line first on the next run.

**2. "incomplete=True clipped=False" was a bug, and the logs were right about the cause.** The executor sets `truncated` for BOTH its own clip of a finished answer and a guessed mid-sentence cut near the cap, and the synthesizer wrote `truncated` as INCOMPLETE. Its `clipped` printout compared only the synthesizer's own budget, which a 6,000-character answer never exceeds. So a finished answer the executor clipped read INCOMPLETE ("the specialist failed"). **Fixed:** the executor records `clipped` and `full_chars` on the result and the finding; the synthesizer's `truncated` (INCOMPLETE) is now only the specialist's own cut (its own length notice, or the near-cap mid-sentence guess); an executor clip is `executor_clipped` and reads CLIPPED ("the specialist finished its answer (N characters); the pipeline kept only the first M"), in the writer's header, the gate's header and the evidence section. The finding log line gains `executor_clipped` and `full_chars`, and `clipped` is true for either kind of clip. A finding written without the new keys reads as before. `contributions[].truncated` keeps its meaning and its keys. The cap itself is NOT raised.

**3. The hallucinations in cdb5c361: what could and could not be traced.** (a) "CTO 55% rests on knowledge-base documents": the header's `evidence: knowledge-base documents ([n])` is a REGEX on the text (`[n]` markers anywhere), not a statement about what a figure rests on, and the model read it as one. The reminder now says the tags show what the text cites, not what a figure rests on. (b) "Every specialist's overall confidence figure is stated as low or none" summed several specialists into one claim. The reminder now forbids summing confidence up across specialists and asks for each one's own figure. Both are PROMPT changes, in the last text the writer reads; no code check can read a sentence like these, and I have not seen a real model obey them. (c) The remaining violations ("only supported path", Vibrio vs S. iniae, a premium placed under Market Reward) are over-statements and slight conflations of the kind the retry is meant to catch: with the flag on they go back to the writer as violations to avoid.

**Tests:** `tests/test_retry_visibility_and_clip_flags.py` (28; 22 fail on the previous source, the other 6 pin behaviour that must not change). `test_synthesis_retry.py` and `test_parallel_executor.py` updated for the new wording. NOT proven: that a real model now passes the gate.

### 8.15 The Chief of Staff as the synthesizer (`ENABLE_COS_EXECUTIVE_SYNTHESIS`, default off, 2026-12-29)

**Audit (what the code does today).** The order the vision asks for already exists: `chief_of_staff._execute_and_synthesize` runs the specialists (`parallel_executor.execute_plan`), the conflict check, then `synthesizer.synthesize`, appends the Safety Review, and only then does `api/boardroom._run_and_gate` run the COO gate (and the one retry). The Consciousness Layer's tone is applied to the SPECIALISTS, before they answer, and by design never to the synthesizer. So the defect is not the order or where synthesis lives: it is what the synthesizer and the gate are HANDED. Four clips, in order: (1) `parallel_executor._run_sub_task` keeps `max_output_tokens x 4` characters of a finished answer (6,000 at the decomposer's usual 1,500 tokens; 3,200 for the CTO); (2) `synthesizer.per_finding_chars` shows at most 4,800 of those (`MAX_TOTAL_FINDING_CHARS` 24,000 / five); (3) `boardroom.domain_blocks` gives the gate the same clip; (4) `conflict_detector.MAX_RESPONSE_CHARS` reads 6,000. The specialists lose nothing by this (it trims what is KEPT, not what is written); the cost of keeping more is INPUT tokens.

**Design chosen: keep `synthesizer.py`, feed it the whole team, give it the Chief of Staff's framing.** Absorbing the module into `chief_of_staff.py` would move about 900 lines and 300 tests without changing what the model reads. Instead `orchestration/cos_synthesis.py` holds the flag and the Chief of Staff pieces, and four call sites ask it for their budget. With the flag ON: (a) the executor keeps a finished answer up to `FULL_ANSWER_CHARS` (24,000, the sub-task ceiling, which also fits the whiteboard's 40,000-character value limit); a near-cap mid-sentence guess still uses the PLAN's cap, so "INCOMPLETE" keeps its meaning; (b) `per_finding_chars` raises to 24,000 each and 120,000 in all (about 30,000 input tokens in the one Sonnet call); because `domain_blocks` and the writer use the same function, the COO gate reads exactly what the writer read; (c) the conflict detector reads 24,000; (d) `synthesizer.system_prompt()` inserts `EXECUTIVE_PERSONA` AFTER the role definition and R1 to R5, which stay first: lead with the team's position, carry every constraint, state where the findings settle a conflict and say where they do not, add no link, consensus or recommendation of your own; (e) the prompt gains a CONSTRAINT LEDGER: every sentence of the complete answers that states a legal, licensing, notification or compliance duty (`constraint_lines`, a regex, at most 12 lines of 300 characters), named by specialist. Flag OFF: every one of these returns the default it was given and `system_prompt()` is exactly `_SYSTEM`.

**What is preserved.** The COO gate is unchanged and still the sole reviewer of the final report (one call, the retry included). The Consciousness Layer, the Immune System and the Memory Controller are untouched. The attribution checks, the INCOMPLETE and CLIPPED headers, the retry and its time rules are unchanged. A failed synthesis still degrades to the labelled join, now of the whole answers. **Logging (printed, counts only):** `cos executive synthesis: on findings=N chars_total=N shown_each_up_to=N constraints_in_ledger=N`, `boardroom flow: specialists gathered, executive synthesis done (chars=N); the COO gate reviews it next`, and the executor line says how much it kept.

**Known limits and cost.** (1) NOT proven with a real model: that a memo written from the whole answers is more faithful, or that the gate passes it. A longer input can also give the writer more to over-state. (2) Cost: input tokens only, in the synthesis call and the gate call (up to about 30,000 each at the five-specialist maximum, against about 7,000 now); `orchestration_ledger.ESTIMATE_SYNTH_OVERHEAD_TOKENS` and the pre-launch estimate still assume the plan's caps, so with the flag on the estimate is LOW for those two calls. (3) The ledger is regex matching: it can include a sentence that merely mentions a licence and miss a duty worded another way; it finds, it does not judge. (4) "Resolve conflicts" is limited by the gate: the memo may state a resolution only where the findings give one. (5) The gate's input is bounded by the council's 80,000-token input ceiling; a test pins that the largest case fits.

**Rollback:** set the flag to `false`. **Tests:** `tests/test_cos_executive_synthesis.py` (28). `tests.test_conscious_integration.NoAddedLatencyTests` is timing-sensitive and fails intermittently on this machine WITH OR WITHOUT this change (checked on a stash of it).

**Step 7 as the Chief of Staff's own act (added in 1.38).** The Doctrine text is not in this repository (only the manual cites it), so the ten-step pattern below is the one given in the brief, mapped to the code as it is: (1) immune screen `_immune_screen`; (2) classify `classify`; (3) decompose `_decompose`; (4) route `_route`; (5) memory gate `_gate_memory`; (6) execute in parallel `execute_plan`; (7) SYNTHESIZE `_synthesize_as_chief_of_staff` in `chief_of_staff.py`; (8) the COO gate `boardroom.coo_quality_gate`; (9) deliver (the boardroom job status, or `/api/cos` returning `final_response`); (10) memory update by the agents and the learning job. Steps 1 to 7 are the Chief of Staff's (`orchestrate_request`); 8 and 9 are the caller's. The order already held, so nothing was moved. What 1.38 adds, with the flag on: synthesis is a named step OF the Chief of Staff (`_synthesize_as_chief_of_staff`, not an anonymous call), the writer's system prompt has ONE identity, "You are the Chief of Staff of an aquaculture company's AI executive team, and this report is your own" (the synthesizer's old first sentence is replaced; the role definition, R1 to R5 and every faithfulness rule still come first and are unchanged), and the flow is printed as `cos flow: step=N ...` lines: 5 planned, 6 specialists gathered, 7 synthesis done or failed (all in `orchestrate_request`), 8 the COO gate and 9 delivered or held (in `api/boardroom`). Counts and labels only. **Scope:** the flag reaches every path that calls `orchestrate_request` with `execute=True` for an enterprise or consultation caller: the boardroom AND `POST /api/cos` for an enterprise caller (inline). A free or pro question, or a single-task plan, never synthesizes, prints only the step 5 line, and is unchanged. The standalone consultation pipeline (`agents/consultation.py`, `POST /api/orchestrate/consult`) has its own memo writer and gate (`consult_synthesis`, `consult_quality_gate`) and is NOT changed. **Why `synthesizer.py` was kept:** it holds about 900 lines of faithfulness code that the retry and 300 tests rely on; absorbing it into `chief_of_staff.py` would change no byte of what the model reads. The Chief of Staff's CONVERSATIONAL prompt (`prompts/cos_prompt.py`, the chat at `POST /api/cos` for a solo answer) is NOT reused: it says "you do not route, dispatch or message any executive" and is written for a chat reply with the constitution's "Recommendation for human review" shape, not for a faithful report of five findings. **Tests:** `tests/test_cos_step7_synthesis.py` (21).

### 8.16 Strict aggregation: S1 to S4 (always on; job after the full-context run, 2026-12-29)

**Context.** With `ENABLE_COS_EXECUTIVE_SYNTHESIS` on, the writer was given the whole answers (`chars_total` 58,881, every finding kept whole) and a constraint ledger of 12 lines, and the COO gate still rejected the report: a consensus no specialist stated ("each of the five describes staged steps"), a sharpened CTO disagreement, a "joint recommendation" of the CAO and the CMO, and the CSO's duty "definitive pathogen identification and any diagnosis need a qualified aquatic veterinarian and an accredited laboratory" softened to "testing panels set by veterinarian". More context did not stop the smoothing; the writer was still asked to write a cohesive narrative.

**Change (`synthesizer.py`, text only).** `SYNTHESIS_RULES`, one constant, four rules headed "ABSOLUTE SYNTHESIS RULES (VIOLATION = REJECTION)": **S1** no invented consensus or generalisation (no "all specialists agree", "each of the five states", "the team recommends"; attribute each claim to the one who made it); **S2** verbatim constraints (a legal, licensing, notification, compliance or qualification requirement goes in in the specialist's exact words or as a direct quotation, never generalised); **S3** no blended recommendations (state them separately); **S4** no dramatised conflict (say neutrally what each focuses on; do not call a difference a clash or a disagreement unless a specialist used that word). The block is used in TWO places: in the system prompt right after the role definition and R1 to R5, before the long rules (`_SYSTEM`), and as the LAST text of the user message (`FINAL_REMINDER`, so the retry's prompt ends with it too). Two older lines that pulled the other way were rewritten: "treat each [detected conflict] as a real disagreement" (now: state each side neutrally, do not call it a clash yourself) and the theme line (now: S1 to S4 win over any wish to write smoothly). S2 says "every line of a ledger of constraints if one is given" and does not name the ledger, which exists only with the flag on. **Always on:** no flag, because it adds no model call and no input beyond about 1,800 characters in each of two places; roll back by reverting the commit.

**What this cannot do.** It is text. Nothing in code checks that a constraint in the ledger appears in the report, that a sentence is not a blend, or that a conflict is neutral; the COO gate and the retry still carry that. S1 and the older attribution rule overlap on purpose (the older one allows "the CAO and the CTO noted" when each did; S1 says the same in stronger words). A strict aggregator reads as a list rather than a narrative: that is the intended cost. NOT proven against a real model. **Tests:** `tests/test_strict_aggregation.py` (17; 12 fail on the old prompt).

### 8.17 The Code Law: deterministic constraints and false cut-off claims (`ENABLE_DETERMINISTIC_SYNTHESIS`, default off, 2026-12-29)

**Context.** The full-context run (8.15) and strict rules S1 to S4 (8.16) did not stop the COO gate rejecting the memo: the writer still softened the CSO duty "definitive pathogen identification and any diagnosis need a qualified aquatic veterinarian and an accredited laboratory" to "testing panels set by veterinarian", invented consensus and said a COMPLETE CTO answer was "truncated mid-sentence". Three prompt rounds had not moved these, so faithfulness for the parts that must be exact is now done by code (`orchestration/cos_deterministic.py`): the model writes the narrative, code guarantees the constraints. No model call, no extra cost.

**What it does, in order, on the model's text** (`synthesizer.finalize`, the ONE path of the first memo and the retry): (1) `remove_false_cut_off_claims` drops a sentence that says a specialist's ANSWER was truncated, cut off, or stopped mid-sentence when that finding is not flagged (not INCOMPLETE); a real cut-off, a table row and a heading are never touched; (2) `assemble` adds the code-written sections as before; (3) `enforce_constraints` finds every constraint sentence in the full findings (`candidates`: legal, licensing, notification, compliance and, new, QUALIFICATION duties such as the vet and laboratory one, which has no legal word; each specialist served in turn, at most 20, the same list as the prompt's ledger), checks whether the report carries it (`is_carried`: its words in order, or ONE sentence with 90% of its content words and every legal or qualification word, AND the specialist named within 300 characters), and appends each one that is missing, word for word, under `### Mandatory Regulatory & Biological Constraints (Verbatim)`, before the closing "Recommendation for human review:" line, which stays last. Nothing the model wrote is edited or removed by (3). A report that carries everything is returned unchanged; running it twice appends nothing the second time. The Safety Review is code-written from the immune check's flags; with the switch on `chief_of_staff._drop_false_cut_off_flags` drops a flag whose reason calls an answer cut off when that specialist's answer is complete (the audit row already written is untouched). The writer's prompt gains one line, `CUT-OFF STATUS (set by code)`, naming who may be called cut off.

**Logging (printed, counts only):** `cos cognitive synthesis: narrative generated, applying deterministic constraint enforcement...`, then `constraints enforced ledger=N carried_by_the_narrative=N appended_verbatim=N agents=... false_cut_off_sentences_removed=N report_chars=N`, and `safety review: dropped false cut-off flags`.

**What this cannot do.** It matches words and does not understand meaning. A duty worded in a way the patterns do not know is not in the ledger, so it is not enforced. The check for "carried" is strict on purpose (a false "carried" is the failure this stops; a false "missing" only repeats a sentence), so the section can repeat a constraint the narrative did carry in different words. The appended section is a list: the report reads less smoothly. It guarantees the constraints are PRESENT; it does not stop an invented consensus, a blended recommendation or a dramatised conflict in the narrative, which still rest on the prompt (S1 to S4), the retry and the gate. NOT proven against the real gate: a constraint can be present verbatim and the gate can still reject for another reason. **Rollback:** set the flag to `false`. **Tests:** `tests/test_deterministic_synthesis.py` (41; 13 fail without the wiring).

### 8.18 The authority layer: who leads, who audits, who decides (`ENABLE_USER_AUTHORITY`, default off, 2026-12-29)

**Audit of the authority structure as the code had it.** (1) Track B, the boardroom report: `api/boardroom._session` turned a COO gate result that was not `passed` into `_fail`, so the job was `failed`, `final_report` was None and the user was told only "No report was delivered" (`FAILED_GENERIC`). The verdict and violations were visible to the CEO key only. For a subscriber (`consultation`, their own CEO by 1.22) a pass meant `delivered` with no human step, so the COO model was the ONLY authority between the team and the user. An `internal` caller already had `pending_approval` and `POST /approve`, but only after a COO pass. (2) Track A, internal system actions: a RAG ingestion (`governance/internal_rag_approval`: CSO proposes, COO reviews, CAO validates, CEO for high sensitivity), a hotfix (`agents/coo_emergency_tools.coo_approve_hotfix`) and a memory promotion (`agents/coo_tools.promote_memory`) are separate modules the boardroom never calls; the COO is a hard gate in all three. (3) Leadership: no executive prompt and not the constitution names the Chief of Staff (the CAO prompt names nobody; the others only point to peer specialists).

**What the switch does (Track B only; off, nothing changes).** (a) A COO MODEL rejection is no longer a failure: `authority.audit_notes` turns the gate result into `{status: clear|flagged, decided_by, reason, notes: [{type, note}]}`, the COO's own words, at most 8 notes of 300 characters, stored on the job, and the report waits in `pending_approval` for the user. (b) The report is framed by code as `## Recommendation for your decision` ("a recommendation ... not a decision") with a `### COO audit notes` block, then the report unedited with its closing review line last (`authority.recommendation_text`). (c) `GET /api/boardroom/{id}` shows the owner `audit_notes` and, while waiting, `recommendation`, but never the raw gate. (d) `POST /api/boardroom/{id}/decision` with `{decision: accept|reject|refine, comment?}` (boardroom key plus `X-User-Id`; 404 with the switch off): `accept` releases the recommendation as `final_report` (status `approved`), `reject` closes it (`rejected_by_user`), `refine` is recorded (`refinement_requested`) and nothing is rerun. One decision only (409 after), owner only (another user's job is a 404), audited as `boardroom_user_decision` with ids, the decision and the audit status and note count, never the report or the comment (a length only). (e) The five executives add a static `CHIEF OF STAFF AUTHORITY` block AFTER the cached prefix for a boardroom sub-task only (`authority.with_reporting_line`, called before `llm_cache.cacheable`, so the cache is not broken; never for a cross-check): the Chief of Staff leads, you report to it, the CEO decides, you advise and do not approve or deliver, and it changes nothing about how you analyse or write. **Still a hard stop with the switch on:** no verdict (`error`), no report, a timeout, and a CODE check (a specialist that did not answer is not named: a fact, not a judgement). **Logging (printed, labels and counts only):** `authority: specialist acknowledges the chief of staff`, `authority: coo audited, user decides audit=... notes=... blocked=False`, `authority: hard stop ...`, `authority: user decided decision=...`.

**Track A is untouched and pinned.** No Track A module imports `authority` or reads the switch, `authority` imports none of them, and tests drive the RAG workflow with the switch on: the COO step still cannot be skipped or taken by another role, and a rejected document is never ingested.

**What this does NOT do, and open decisions.** (1) It does not make the audit more accurate; it makes it visible and non-binding. A user can accept a report with serious notes; the notes travel on the report they accept. (2) It asks the specialists to acknowledge the Chief of Staff in a prompt block; whether that changes their behaviour is not proven (the block says it must not). (3) `refine` records a request: re-running the team with the notes is a separate, costly step (decision for the owner). (4) A code-check rejection stays a hard stop: whether a missing specialist should also become a visible note is an owner decision. (5) `ENABLE_GATE_AUTO_APPROVAL` is unchanged and still applies first; with this switch on its note and the user's decision both exist. (6) A subscriber now waits for a decision instead of receiving the report at once: that is the intended change, and a client must call `/decision` (the report is not released otherwise). (7) Jobs are in memory (1.x limit): a restart loses a pending recommendation. **Rollback:** set the flag to `false`. **Tests:** `tests/test_authority_layer.py` (41).

### 8.19 The `/decision` endpoint contract, and the flag defaults in `render.yaml` (2026-12-29)

**`POST /api/boardroom/{job_id}/decision`** (live only with `ENABLE_USER_AUTHORITY` on; with it off the endpoint answers 404 before it looks at anything else). The user's decision on a recommendation that is waiting in `pending_approval` (section 8.18).

| | |
|---|---|
| **Authentication** | `X-Internal-Boardroom-Key` header: the same key that created the job. The CEO key (`X-Internal-CEO-Key`) does NOT open this endpoint (401). |
| **Ownership** | `X-User-Id` HTTP header, which must equal the `user_id` the job was created with. It is NOT read from the body: a `user_id` field in the JSON body is ignored. |
| **Body** | `{"decision": "accept" \| "reject" \| "refine", "comment": "optional, up to 1000 characters"}`. Case and surrounding spaces in `decision` are ignored. |
| **Success (200)** | `{job_id, status, decision, decided_at, final_report, decision_audit_id}`. `accept`: `status` `approved`, `decision` `accepted`, `final_report` is the recommendation WITH the COO's audit notes on it. `reject`: `rejected_by_user`, `final_report` null. `refine`: `refinement_requested`, `final_report` null, nothing is rerun. |

| Code | When |
|---|---|
| 200 | The decision was recorded. |
| 400 | `X-User-Id` is absent or empty. The body is `{"detail": {"error": "missing_user_id", "message": "Send the job owner's user_id in the X-User-Id HTTP header, not in the request body."}}` (FastAPI puts an `HTTPException` detail under `detail`, as for the 402 and the donations errors). A header that is present but malformed keeps the shared message "X-User-Id header has an invalid format." |
| 401 | The boardroom key is missing or wrong. This is checked FIRST, so a caller without the key learns nothing, not even which header to send. |
| 404 | The job does not exist, OR it belongs to another user (the two are deliberately indistinguishable), OR the switch is off. A wrong owner is a 404, never a 400. |
| 409 | The job is not in `pending_approval` (still running, failed, or never audited), or it was already decided. A job is decided once. |
| 422 | `decision` is not one of the three words, or `comment` is over 1000 characters. |

**A complete working call (PowerShell).**

```powershell
$jobId  = "<the job_id returned by POST /api/boardroom>"
$userId = "<the SAME user_id you sent when you created the job>"
$url    = "https://<your-backend>.onrender.com/api/boardroom/$jobId/decision"

$headers = @{
  "X-Internal-Boardroom-Key" = "<the boardroom key>"
  "X-User-Id"                = $userId          # a HEADER, not a body field
}
$body = @{ decision = "accept" } | ConvertTo-Json   # comment is optional: @{ decision = "refine"; comment = "Cover the licensing risk first." }

Invoke-RestMethod -Method Post -Uri $url -Headers $headers -Body $body -ContentType "application/json"
```

To read what you are deciding on first, `GET /api/boardroom/$jobId` with the same two headers returns `audit_notes` and `recommendation` while the job is in `pending_approval`.

**The flag defaults in `render.yaml`.** A flag set only in the Render dashboard was overwritten by the next Blueprint sync, so the owner had to re-enable it after every deploy. `render.yaml` is now the source of truth for the boardroom and governance flags, set to `"true"` on BOTH web services (`caip-backend` and `caip-backend-staging`, which a test requires to stay identical; the cron job carries none of them and there is no frontend service in this file, the frontend is on Vercel): `ENABLE_NOVELTY_PROTOCOL`, `ENABLE_BOARDROOM_MEMORY_READ`, `ENABLE_COS_EXECUTIVE_SYNTHESIS`, `ENABLE_SYNTHESIS_RETRY`, `ENABLE_DETERMINISTIC_SYNTHESIS`, `ENABLE_USER_AUTHORITY`, `ENABLE_CONFLICT_DETECTION`, `ENABLE_STRATEGIC_LAYER`, `ENABLE_SCENARIO_MODELING`, `ENABLE_CLAUDE_ROUTING`, `ENABLE_CONSCIOUS_LAYER`, `ENABLE_ORCHESTRATION_COST_TRACKING`. Still `"false"`: `ENABLE_GATE_AUTO_APPROVAL` (the user decides; no rule overrides the COO), `ENABLE_DEEPAQUA_STUDIO`, `ENABLE_DOC_AUTOMATOR`, `ENABLE_QWEN_ROUTING`, `ENABLE_CHIEF_OF_STAFF_DR_AQUA`. Only the values and a comment block above them changed; no variable was added, removed or reordered. **`ENABLE_DETERMINISTIC_SYNTHESIS` is in this list since the merge of `feat/deterministic-synthesis` (1.42):** it was not in `render.yaml` on `main` when this section was written because its branch was unmerged; it is now `"true"` on both web services. Its code default is still off.

**Consequences of the new defaults, read before deploying.** (1) A subscriber's boardroom report now WAITS for `/decision` instead of arriving at once (a client that polls for `delivered` will wait forever). (2) `ENABLE_ORCHESTRATION_COST_TRACKING` turns on the pre-launch budget check: a session ESTIMATED over `BOARDROOM_MAX_COST` ($5.00) is refused with HTTP 402, and writes an audit row per plan. (3) `ENABLE_SYNTHESIS_RETRY` and `ENABLE_COS_EXECUTIVE_SYNTHESIS` add model calls and input tokens to each session; conflict detection, scenario modelling and the conscious layer add Haiku or Sonnet calls (cost). (4) `ENABLE_CLAUDE_ROUTING` is the immune screen's Tier 3, reached only when Qwen escalates; Qwen stays off, so today it changes nothing. (5) To switch one off in an emergency, set it to `"false"` in the dashboard, then change `render.yaml` too, or the next deploy turns it back on. The CODE default of every flag is unchanged (off); only the deployed value changed. **Tests:** `tests/test_decision_contract.py` (11) and `tests/test_render_flag_defaults.py`. Three existing assertions that pinned `"false"` for flags the owner has now decided to run (`ENABLE_BOARDROOM_MEMORY_READ` in `test_boardroom_memory`, `ENABLE_SCENARIO_MODELING` in `test_memory_layers_activation`, `ENABLE_NOVELTY_PROTOCOL` in `test_novelty_protocol`) were updated, each with the date and the reason in its comment; the tests for `ENABLE_DEEPAQUA_STUDIO` and `ENABLE_CHIEF_OF_STAFF_DR_AQUA` still pin `"false"` and were not touched.


### 8.20 Synthesis as the Chief of Staff's own act (`ENABLE_COS_NATIVE_SYNTHESIS`, default off, 2026-12-29)

**Context.** Step 7 of the Chief of Staff's flow (8.14) called `synthesizer.synthesize(...)` and received a finished memo. Everything between the call and the memo (the prompt, the model call, the attribution checks, the Code Law of 8.17) happened inside another module, out of the Chief of Staff's sight. The doctrine places integration with the Chief of Staff; this change makes the Chief of Staff the one that runs it.

**What changed.** With the flag on, `chief_of_staff._native_synthesis` runs the sequence itself and `synthesizer.py` supplies only the steps: `gather` (the specialists' complete findings from the whiteboard, user-scoped), `write_narrative` (the ONE Sonnet call), `check_narrative` (the attribution checks) and `apply_code_law` (false cut-off claims removed, the code-written sections, every stated constraint the narrative did not carry appended word for word), then `finish` (the plan's `synthesis` dict, remembered for the one retry). The Code Law runs under the Chief of Staff's authority and is logged as its act: `authority: cos cognitive synthesis initiated`, `writing the narrative`, `narrative written, enforcing the code law`, `code law applied`, `done ... next=coo audits, the user decides` (counts and labels only, never report text). `cos_deterministic`'s own `cos cognitive synthesis:` lines are unchanged.

**What did NOT change, on purpose.** The model reads the same prompt and the report is the same text, byte for byte (a test compares both paths). `synthesizer.synthesize()` still exists and runs the same steps for every other caller; `finalize` is now `check_narrative` then `apply_code_law`, so the first memo, the retry and the Chief of Staff share one set of rules. The COO still audits and the user still decides through `/decision` (8.18, 8.19); the flag does not touch `boardroom.py` or `authority.py`. The flag is separate from `ENABLE_COS_EXECUTIVE_SYNTHESIS` and `ENABLE_DETERMINISTIC_SYNTHESIS`, which keep their own meaning; the Code Law only enforces when its own flag is on.

**What it is not.** It is a change in where control sits and what the logs show. It cannot make a memo more faithful and it adds no model call. It is NOT set in `render.yaml`: turning it on in production is the owner's call, in the dashboard. Tests that pin the old handoff patch `cos.synthesize`; they assume the flag is off, as it is by default.

### 8.21 The CEO's fetcher diagnostic: `GET /api/diagnostics/fetcher-stats` (2026-12-29)

**Why.** The coverage and ingestion reads (`GET /api/fetch-orchestration/coverage`, `GET /api/admin/ingestion-stats`) are admin-only, so the CEO key answered 401 on them. That is correct and was left alone. The CEO needed the fetcher's error rates, so this is a separate, narrower read.

| | |
|---|---|
| **Auth** | `X-Internal-CEO-Key` only, checked first: 401 for a missing or wrong key (the admin key, the boardroom key and every agent key are refused), 503 while `INTERNAL_CEO_KEY` is unset. |
| **Method** | `GET` only. Optional `days` (1 to 90, default 14) sets the window for the request, cycle and per-day figures. |
| **Read-only** | Every SQL statement is a `SELECT` after `SET TRANSACTION READ ONLY`; Pinecone is asked for `describe_index_stats` and nothing else; nothing is written, not even an audit row. A test pins all three. |

**Sections** (each fails on its own and says `available: false` with the error TYPE; the endpoint is a 503 only when nothing can be read): `vectors` (chunks per Pinecone namespace and in all), `documents` (the `IngestedSource` table: documents, chunks, last ingestion, per domain, per day, the newest five titles), `requests` (`FetchRequest` rows of the window by status, the failure rate, and what the FAILED ones were as fixed labels, rejection reasons and error types), `cycles` (the `fetch_cycle` and `fetch_sweep` audit rows added up: ingested, duplicates, rejected, failed, off-source, low-reliability).

**Never returned:** a database or Pinecone address, any key, a URL, a request's summary text, an audit row's details. Titles are public page titles cut to 100 characters.

**Limits to read before trusting a number.** `documents` covers only the pages the web fetcher ingested (the `IngestedSource` table); the PubMed papers of the manual `fetch_*` scripts are in `vectors` but not there. The failure classification matches fixed phrases in the request summaries the orchestrator writes, so a wording change there would move failures into `other`. The cycle totals read at most 200 audit rows. The SQL was tested against a fake cursor, not a real Postgres.

```powershell
$base = "https://<your-backend>.onrender.com"
$headers = @{ "X-Internal-CEO-Key" = "<the CEO key>" }
Invoke-RestMethod -Uri "$base/api/diagnostics/fetcher-stats?days=30" -Headers $headers | ConvertTo-Json -Depth 8
```

### 8.22 Fetcher Sprint 2: registered domain keys and new targets (2026-12-29)

**Domain keys (the blind spot).** The three manual PubMed fetchers tagged what they ingest with private labels (`fish_microbiology`, `aquaculture_operations`, `sustainability_climate`) that `domain_registry.py` does not know, so nothing counted them toward a domain. They now use registered keys: `fetch_microbiology` is `fish_health`, `fetch_operations_hydrology` is `aquaculture_technology`, `fetch_sustainability_climate` is `climate_change`. The last mapping is lossy: that script holds four topics (climate, sustainability, ESG, ASEAN trade) under one tag, and `climate_change` fits two of them. A test pins that every manual fetcher's domain is registered. **Papers ingested before this change keep their old tags** in Pinecone and in `IngestionAudit`; re-tagging them is a write to existing data and was not done.

**New targets (no fetching logic changed).** New `scripts/fetch_scholar_academic.py` (domain `scholar_academic`, the same pipeline, reviews and meta-analyses, queries limited to title and abstract with `[tiab]`: a first run on loose terms was 81% on-topic, this form 99% on a 510-paper sample). It is a manual run and is deliberately NOT added to `scheduled_10day_fetch.py` or `sustainable_fetcher.py`, which split their time across exactly three specs. `domain_registry.py` gained 6 `fish_health` and 7 `aquaculture_technology` search topics, appended after the original eight so `pick_topics` still asks the old ones first. `scripts/ingest_tech_literature.py` has sharper arXiv targets for multi-agent systems, RAG, LLM orchestration, cyber defense (including IoT security) and aquaculture tech.

**Diagnostic.** `GET /api/diagnostics/fetcher-stats` gained an `audited` section (`IngestionAudit` papers and chunks per domain, each key labelled `registry`, `tech_literature` or `unknown`), so a paper filed under a private label is visible instead of missing (section 8.21).

**Known limits.** The tech-literature run keeps its own six-domain vocabulary (`app/models/tech_literature.DOMAINS`), which is not the registry's; they are two lists on purpose and `audited` labels each. The web orchestrator's new topics only take effect once this is deployed and a cycle runs.

### 8.23 JIT literature fetch, Phase 1: the engine and its tool, not yet wired in (`ENABLE_JIT_FETCH`, default off, 2026-12-30)

**What it is.** A standalone pipeline, `orchestration/jit_fetcher.py` (`fetch_papers(query, domain, max_papers=3)`), and one tool that wraps it, `exec_tools.fetch_literature_on_demand(query, domain, max_papers=3, *, user_tier, user_id)`. PubMed (the existing `scripts/_fetch_common` search; arXiv too for `aquaculture_technology`) gives at most 10 candidates, Haiku scores each against the question, only a score of **0.7 or more** is kept, and Haiku summarises what is kept. It returns `{papers, cost_usd, cached, ...}`.

**Four gates in the tool, in order, each answering `{"error": ...}` with nothing spent:** (1) `ENABLE_JIT_FETCH` (off unless on/true/1/yes, read on every call); (2) the caller's tier, passed by code and never by the model: free, an unknown tier and no tier are refused, pro and above may; (3) the daily budget, `cost_governance.JitFetchBudget` (`JIT_FETCH_DAILY_BUDGET_USD`, default 2.0, its own ledger, apart from the security screen's `CostGovernor`): the WORST-CASE cost of the run is held first, so a run that could pass the limit never starts, and the hold is released and the real cost recorded afterwards even when the run fails; a cached question costs nothing; (4) the pipeline. Every run and every budget refusal is one `jit_fetch` row in `AdminAuditLog`: the question's hash (never its text), tier, tokens, papers, cost.

**The threshold is a constant.** `RELEVANCE_THRESHOLD = 0.7` in code. `JIT_FETCH_RELEVANCE_THRESHOLD` is in `render.yaml` and `.env.example` as a record only: nothing reads it. `JIT_FETCH_MAX_PAPERS` is a ceiling (1 to 5, default 3). `JIT_CACHE_TTL_HOURS` (default 24, 0 turns the cache off) keeps an answer to the same question in memory.

**The Phase 1 search bug and its fix (2026-12-30).** The first version sent the question to PubMed as it was. PubMed ANDs every word, so `streptococcosis vaccine tilapia Vietnam` found 0 papers (the same words without `Vietnam` find 145), and a run came back `candidates: 0, cost_usd: 0.0` with no error. Now the question is reduced to at most 5 keywords (stop words dropped; letters, digits and hyphens only, so a question cannot add a PubMed operator or field tag), joined with AND and scoped to aquaculture (`(fish OR aquaculture OR shrimp OR shellfish OR aquatic)`; without a scope `streptococcosis AND vaccine` is 13,000 human-medicine papers). If it finds nothing, the LAST keyword is dropped and it tries again, down to 2 keywords and at most 4 PubMed searches per question. Records with no abstract are skipped and the next query is tried. arXiv (aquaculture_technology only) is searched in its field syntax (`abs:keyword AND ...`). `scripts/_fetch_common` was NOT changed (the scheduled fetchers use it): an error NCBI sends inside an HTTP 200 is read there as zero hits, so the JIT fetcher does its own check of that one reply.

**Nothing is silent now.** A PubMed failure is `{"error": "PubMed query failed: <ExceptionType>", "papers": [], "candidates": 0, ...}` (the type only; the traceback is in the log). An empty answer with no failure is a `note` saying why, never cached. Every result carries `sources`: the keywords and each PubMed query with its hits, ids and usable records. The run prints `jit_fetcher: ...` lines to stdout (the query sent, hits, usable, kept, rejected, cost) because nothing under `app/` configures logging, so a plain `logger.info` is dropped. These lines hold the PubMed query (keywords sent to a public service), never a response body or a key; the audit row still holds only the question's hash. Known: arXiv answered HTTP errors or timed out on several test queries from this machine, so for `aquaculture_technology` PubMed carries the result when it does.

**Phase 2 (2026-12-30) wired it in; see 8.24.** The paragraph below describes Phase 1 and is kept as the record of what was true before it: No role's tool list holds it, `handle_block` does not dispatch it and nothing in the retriever or an agent loop imports the fetcher (tests pin all three). Phase 2 decides when an agent may call it.

**Limits to read before trusting it.** The cost is an estimate (a flat figure per Haiku call, not an invoice). The budget and the cache are in memory and per process: a restart zeroes them and with N workers the real ceiling is about N times the limit. The summaries are Haiku's reading of an abstract, not of the paper. The relevance score is a model's judgement. Nothing here was run against live PubMed, arXiv or Haiku: the tests replace all three. `render.yaml` sets the switch `"false"` on both web services.

### 8.24 JIT literature fetch, Phase 2: the agents look the literature up when the library is weak (`ENABLE_JIT_FETCH`, default off, 2026-12-30)

**What happens.** After the CAO or the CSO has searched the library, code works out a **confidence**: the mean of the three best similarity scores (`knowledge_retriever.confidence_score`; for the CSO both of its library searches count). Under **0.6**, for a user on **Pro or above**, `orchestration/jit_context.py` calls the Phase 1 tool `exec_tools.fetch_literature_on_demand` with the question and the agent's domain (CAO `aquaculture_general`, CSO `fish_health`). The papers go into the prompt **after** the cached prefix and the library excerpts, each entry marked `[JIT-FETCHED LITERATURE]` with its title and summary, fenced as data, with rules that tell the model to cite a paper by title and year exactly as it cites public literature, to say it is not Century Aqua data, and never to invent one. A fetched paper is also listed in the answer's `sources`. The structured result is `{chunks, confidence, jit_triggered, jit_papers, jit_chunks, status, cost_usd, cached}`.

**The model never decides.** No role's tool list holds the tool; code decides, so a model cannot ask for a fetch and a user cannot talk it into one. The threshold 0.6 is a constant (`CONFIDENCE_THRESHOLD`); no variable moves it.

**Every gate, in order.** Not a CAO or CSO call: nothing. `ENABLE_JIT_FETCH` off: **nothing, not even a note** (the prompt is byte-for-byte the old one). No tier, or an internal call (a cross-check, a call without its tools, `audit` false): nothing. Confidence at or above 0.6: nothing. **Free or an unknown tier: no fetch is attempted** and a short note tells the model to say plainly that real-time literature search needs Pro or higher, to answer from the library and to invent no citation. Fewer than two searchable keywords: nothing. Then the tool applies its own gates again (switch, tier, the **$2.00 daily budget**, the audit row), so a budget that is used up means no fetch and a note that the evidence is thin. A tool error, an empty result and a timeout (30 seconds) each add that note too. Whatever a gate refuses, **the answer still goes ahead** on the library's excerpts.

**Cost and timeout.** A fetch costs about $0.0015 to $0.003 (Haiku scoring and summaries, an estimate). A timeout stops the WAITING, not the fetch: it finishes in the background, so its cost is settled and its audit row written, and the same question is then a free cache hit.

**Internal trial decisions (owner, 2026-12-30).** (1) Scope: the CAO and the CSO ONLY; the COO, CMO, CTO, Chief of Staff and Dr. Aqua are untouched (a test pins that no other agent imports `jit_context`, and that a weak library result in the COO or CMO calls nothing). (2) The confidence trigger stays at exactly 0.6 for the trial. (3) Memory: *"JIT fetch is ephemeral by default, residing only in the session's episodic memory. Permanent promotion to Semantic Memory (RAG) requires explicit approval. The current Haiku/Sonnet pipeline is a placeholder; future iterations will integrate Qwen/DeepSeek models to significantly reduce per-fetch costs while maintaining the 0.7 relevance threshold."*

**What "ephemeral" means here, exactly.** Nothing in `jit_fetcher.py` or `jit_context.py` embeds, upserts, ingests or saves a memory (tests read their imports and calls, and run a real CAO turn and a real CSO turn with every writing function in the repo replaced by one that fails). A fetched paper is in the prompt of ONE turn, in the fetcher's in-process cache (public text, keyed by a hash of the question, emptied by a restart) and as a title in the answer's `sources` (the citation record in `AgentAuditLog`). Two corrections to the plain reading of "session episodic memory": (a) the chat's history is kept by the CALLER (the frontend sends it back), so a paper reaches a later turn only through the assistant's own earlier answer; this module writes no Postgres memory row and nothing from the paper itself is re-sent. (b) The one route from a paper into storage was the model's own `save_memory` tool, which writes the `executive_memory` namespace of Pinecone and the `ExecutiveMemory` table: on a turn that carries papers code WITHHOLDS it (not offered, and refused if called anyway), and the prompt tells the model the papers are transient session data, not Century Aqua RAG data. `search_memory` stays on. The only SQL a fetch turn runs is the one `AdminAuditLog` insert (the query's hash, never its words). Promotion to the library is a separate, approved step that does not exist yet.

**The Haiku/Sonnet placeholder, and what can really be swapped.** The relevance filter and the summaries are Claude Haiku (`jit_fetcher.default_score`, `default_summary`); Sonnet is the model of the CAO or CSO that reads the papers and answers. A cheaper Qwen or DeepSeek model can replace the FILTER cleanly: `fetch_papers` already takes the scorer and the summariser as arguments, and `jit_fetcher.py` marks three `MIGRATION POINT`s (the scorer call, the summariser call, the "is an Anthropic key set" precheck) and the flat per-call cost figure. Keep the 0.7 threshold, but check the new model's score scale first. It cannot swap the AGENT'S model the same way: each agent's loop is written against the Anthropic client and its tool-use protocol. And NOTHING of it exists yet: there is no DeepSeek client in the repo and the Qwen client's base URL and prices are unverified placeholders (9.2). Only the Haiku calls are metered by the $2.00 daily budget; the Sonnet input the papers add (up to about 1,500 tokens on a turn that fetched) is not.

**Who can reach the Free upgrade note.** Only a request that arrives at `/api/cao` with `user_tier` free (or an unknown tier). `/api/cso` answers 403 to Free AND Pro before the CSO runs, so the CSO's note can never be shown to them, and a Pro user never reaches the CSO through the API. Dr. Aqua, the only agent the Free tier normally reaches, is not wired.

**Limits to read before trusting it.** The confidence is a cosine similarity of `text-embedding-3-small`, which runs low (a real match is 0.5 to 0.7). Checked on the live library on 2026-12-30: 6 of 8 aquaculture questions scored under 0.6 and the two off-topic ones about 0.1, so with the switch on **most questions would trigger a fetch**; 0.6 is a number the owner chose, and it has not been tuned on real traffic. A fetch adds up to 30 seconds to the first answer of a question. Only the CAO and CSO are wired (the COO, CMO, CTO and the Chief of Staff are not, and neither is Dr. Aqua, the Free tier's only agent). The papers are summaries of abstracts. NOT proven: that a real model cites the papers as told. New `tests/test_jit_integration.py` (49 tests; six deliberate breakages each failed a test).

## 9. Environment Variables (Canonical Reference)

NO values appear here: only names, defaults and purposes. "Required" means required for the feature named, not for the app to boot (the app boots with none of them). "Default" is the default in code; `render.yaml` can differ and is noted. Dashboard values are owner-only. Flags are read on every call unless noted, so Render applies a change without a redeploy.

Truthy values for flags: exactly `on`, `true`, `1`, `yes` (case and spaces ignored). Anything else, unset included, is OFF. Exceptions that are ON by default: `ENABLE_SCHEDULED_FETCH`, `ENABLE_INTERNAL_RAG`, `ORCHESTRATION_OPTIMIZER`, `ORCHESTRATION_MEMORY`, `PROMPT_CACHING`.

### 9.1 Keys and access (backend; header names in `api/security.py`)

| Variable | Purpose | Default | Required? | Kill switch? | File where read |
|---|---|---|---|---|---|
| `ANTHROPIC_API_KEY` | All Claude calls | none | Yes (nothing answers without it) | Removing it disables every model call | `main.py`, `governance/claude_client.py`, `orchestration/*` |
| `INTERNAL_CAO_KEY` | `POST /api/cao`, `POST /api/feedback` (section 6.11) and `POST /api/admin/agents/{id}/reset`. Header `X-Internal-CAO-Key` | none, 503 if unset | Yes for those | Unset closes them | `api/security.py` |
| `INTERNAL_COO_KEY` | `POST /api/coo`. `X-Internal-COO-Key` | none, 503 | Yes for that endpoint | Unset closes it | `api/security.py` |
| `INTERNAL_CTO_KEY` | `POST /api/cto`. `X-Internal-CTO-Key` | none, 503 | Yes for that endpoint | Unset closes it | `api/security.py` |
| `INTERNAL_CMO_KEY` | `POST /api/cmo`. `X-Internal-CMO-Key` | none, 503 | Yes for that endpoint | Unset closes it | `api/security.py` |
| `INTERNAL_CSO_KEY` | `POST /api/cso`. `X-Internal-CSO-Key`. STRICT: exactly 64 hex characters | none, 503 | Yes for that endpoint | Unset or malformed closes it | `api/security.py` |
| `INTERNAL_COS_KEY` | `POST /api/cos`. `X-Internal-Cos-Key`. STRICT | none, 503 | Yes for that endpoint | Unset closes it | `api/security.py` |
| `INTERNAL_DR_AQUA_KEY` | Optional marker of the platform's server on `POST /api/dr_aqua`, so it may name the user (`X-Internal-Dr-Aqua-Key`). A wrong key is 401; none means an anonymous free caller | none | No | None | `api/security.py`, `api/dr_aqua.py` |
| `INTERNAL_BOARDROOM_KEY` | `POST /api/boardroom`, `GET /api/boardroom/{job_id}`. `X-Internal-Boardroom-Key` | none, 503 | For the boardroom | Unset closes it | `api/security.py` |
| `INTERNAL_CEO_KEY` | The CEO's key: boardroom approval, `GET /api/boardroom/pending`, `POST /api/cso/upload`, `POST /api/cso/upload_outcome`, `GET /api/memory/probation`, `GET /api/diagnostics/fetcher-stats` (read-only, section 8.21), `POST /api/memory/{signature}/promote`. `X-Internal-CEO-Key`, plus `X-Admin-Id` where state changes | none, 503 | For those | Unset closes them all | `api/security.py` |
| `INTERNAL_FOUNDER_KEY` | Read-only founder console feed. `X-Internal-Founder-Key` | none, 503 | For the console | Unset closes it | `api/security.py`, `api/founder_console.py` |
| `INTERNAL_ADMIN_KEY` | Kill switch, every `/api/admin/*` read, `GET /api/memory/held`, fetch orchestration. `X-Internal-Admin-Key`, plus `X-Admin-Id` | none, 503 | For admin | Unset closes it | `api/security.py` |
| `INTERNAL_COUNCIL_KEY` | Council, Mission Control audit log, authorization approve and reject, CEO notifications, COO decisions, operations summary. `X-Internal-Council-Key` | none, 503 | For those | Unset closes them | `api/security.py` |
| `INTERNAL_ORCHESTRATION_KEY` | `POST /api/orchestrate/execute` | none, 503 | For that endpoint | Unset closes it | `api/security.py` |
| `INTERNAL_CONSULT_KEY` | `POST /api/orchestrate/consult`. `X-Internal-Consult-Key` | none, 503 | For that endpoint | Unset closes it | `api/consult.py` |
| `INTERNAL_DONATIONS_KEY` | `POST /api/donations/negative` | none, 503 | For that endpoint | Unset closes it | `api/security.py` |
| `INTERNAL_DOCS_KEY` | `POST /api/documents/read`. `X-Internal-Docs-Key` | none, 503 | For that endpoint | Unset closes it | `api/documents.py` |
| `DR_AQUA_INTERNAL_USERS` | Comma-separated user ids always treated as the internal tier (honoured only on a keyed request) | empty | No | None | `api/dr_aqua.py` |
| `DR_AQUA_TRUSTED_PROXY_HOPS` | Named as a constant (`PROXY_HOPS_ENV`) but never read: the only use of the client address is `_client_ip`, which takes `X-Client-Ip` from a keyed request. DEAD CONFIG, setting it does nothing | n/a | No | None | `api/dr_aqua.py` (defined, unused) |

- Each key must be a different value. Generate with `secrets.token_hex(32)`.
- Key checks use `secrets.compare_digest`. A missing server key is a 503 and a wrong caller key is a 401; the log line names the variable only.
- Frontend-only variables (Vercel): `BACKEND_URL`, `ADMIN_PIN`, `ADMIN_SESSION_SECRET`, `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY`, `CLERK_SECRET_KEY`, `DATABASE_URL`, `SHADOW_DATABASE_URL` (local only), and the same `INTERNAL_*` keys the proxy routes forward (`frontend/.env.example`). `ADMIN_PIN` and `ADMIN_SESSION_SECRET` are listed in `render.yaml` as a record but the backend ignores them.

### 9.2 Data stores, hosts and tools

| Variable | Purpose | Default | Required? | Kill switch? | File |
|---|---|---|---|---|---|
| `GOVERNANCE_DATABASE_URL` (falls back to `DATABASE_URL`) | Postgres for audit, kill switch, memory, predictions. Without it agents answer but nothing is logged and the kill switch returns 503 | none | Yes for governance | None | `governance/db.py` |
| `ALLOW_REMOTE_GOVERNANCE_DB` | `1` lets a NON-Render process reach a remote database, for one command | unset | No | n/a | `governance/db.py` |
| `RENDER` | Set to `true` by Render. Local processes refuse a remote database (boot guard D4) | set by host | n/a | n/a | `governance/db.py` |
| `PINECONE_API_KEY`, `PINECONE_INDEX` | Vector store. Without both, RAG and memory are off | none | For RAG and memory | None | `rag/vector_db.py` |
| `PINECONE_NAMESPACE` | Namespace of the executives' memory | `executive_memory`. Staging: `executive_memory_staging` | No | A bad value switches memory off, never falls back | `rag/vector_db.py` |
| `PINECONE_INTERNAL_INDEX` | Namespace of the internal RAG (despite the name) | `century_internal_rag` | No | None | `governance/internal_rag_ingestor.py` |
| `OPENAI_API_KEY` | Embeddings (`text-embedding-3-small`) and the CMO's images | none | For RAG, images | None | `rag/embeddings.py`, `agents/image_tool.py` |
| `OPENAI_IMAGE_MODEL` | CMO image model | `gpt-image-1-mini` | No | None | `agents/image_tool.py` |
| `BLOB_READ_WRITE_TOKEN` | Vercel Blob (public store) for CMO pictures. Without it a labelled placeholder is used | none | For images | None | `agents/image_tool.py` |
| `GITHUB_PAT` | Fine-grained token to open pull requests (never merge); Contents and Pull requests read/write on the one repository (the documentation automator, section 8.7, needs both). Backend only | none | For PR tools | Unset turns the feature off | `agents/tools.py` |
| `GITHUB_OWNER`, `GITHUB_REPO` | The one repository the tools may touch | the project's own | No | None | `agents/tools.py` |
| `QWEN_API_KEY` (or `DASHSCOPE_API_KEY`), `QWEN_BASE_URL` | Qwen access. The base URL has no default. Model, base URL and prices are unverified placeholders | none | For Qwen tiers | None | `governance/qwen_client.py` |
| `QWEN_MODEL`, `QWEN_CODER_MODEL`, `QWEN4_MAX_MODEL` | Qwen model ids | `qwen-flash`, `qwen3-coder-flash`, `qwen4-max` | No | None | `governance/qwen_client.py` |
| `TAVILY_API_KEY` | Web search for fetchers | none (falls back to Wikipedia) | For web fetch | None | `rag/web_search.py` |
| `NCBI_API_KEY`, `CONTACT_EMAIL` | PubMed rate limit (3 to 10 requests per second with a key) and a courtesy contact sent to NCBI and Crossref. Scripts only, not the web app | none | No | None | `scripts/_fetch_common.py`, `scripts/auto_fetch_literature.py` |
| `ALLOWED_ORIGINS`, `ALLOWED_ORIGIN_REGEX` | CORS origins, comma-separated and a regex for previews | localhost:3000 | In production | None | `main.py` |

### 9.3 Models and token caps

| Variable | Purpose | Default | Required? | Kill switch? | File |
|---|---|---|---|---|---|
| `GATEKEEPER_MODEL` | Topic classifier model | `claude-haiku-5-5` | No | None | `agents/gatekeeper.py` |
| `SPECIALIST_MODEL` | Model of the legacy `POST /api/chat` Dr. Aqua | `claude-sonnet-5-5` | No | None | `agents/dr_aqua.py` |
| `CAO_MODEL`, `COO_MODEL`, `CTO_MODEL`, `CMO_MODEL`, `CSO_MODEL` | Each executive's model when no tier is asked for | `claude-sonnet-5-5` | No | None | `agents/*_agent.py` |
| `COUNCIL_MODEL` | Council and consultation model | `claude-sonnet-5-5` | No | None | `agents/council.py` |
| `HAIKU_MODEL`, `SONNET_MODEL`, `OPUS_MODEL` | What the tiers `haiku`, `sonnet`, `opus` mean. Read at call time | `claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5` | No | None | `agents/model_tiers.py` |
| `CAO_MAX_TOKENS` | Output cap | 8192 | No | None | `agents/cao_agent.py` |
| `COO_MAX_TOKENS`, `CMO_MAX_TOKENS` | Output cap | 16384 | No | None | `agents/coo_agent.py`, `agents/cmo_agent.py` |
| `CTO_MAX_TOKENS` | One variable, two ceilings. May LOWER either cap, never raise it: the direct `/api/cto` answer is clamped to 4000 (`CTO_MAX_TOKENS_CEILING`), the boardroom / consultation review to 16384 (`CTO_REVIEW_MAX_TOKENS_CEILING`) | 4000 direct, 16384 review (`render.yaml` and `.env.example` set 16384) | No | None | `agents/cto_agent.py` |
| `CSO_MAX_TOKENS` | Output cap | 8000 | No | None | `agents/cso_agent.py` |
| `COS_MAX_TOKENS` | CoS answer cap | 4000 | No | None | `agents/cos_agent.py` |
| `COUNCIL_THINKING` | `thinking` parameter for Sonnet. `between_tools` turns thinking off; `omit` sends none. Sonnet rejects `disabled` | `between_tools` | No | None | `agents/council.py`, `orchestration/llm_executor.py` |
| `SPECIALIST_THINKING` | `default` or `omit` restores the old no-parameter call | unset | No | Yes (reverts behaviour) | `orchestration/llm_executor.py` |
| `PROMPT_CACHING` | Anthropic prompt cache. `off`, `0`, `false`, `no`, `disabled` turn it off | `on` | No | Yes | `agents/llm_cache.py` |

- Never revert to a 2024 or early 2025 model id (`claude-3-*`). Those ids are retired; calls to them fail. Keep ids in env or `model_tiers.py`, never inline.
- The Doctrine's `MODELS` dict and `GATEKEEPER_MODEL=claude-3-5-haiku-latest` examples are out of date. Appendix C of the Doctrine also names `SONNET_PER_TOKEN_USD`; that variable was removed and is ignored (`backend/.env.example`).

### 9.4 Feature flags and kill switches

| Variable | Purpose | Default | `render.yaml` | Kill switch? | File |
|---|---|---|---|---|---|
| `ENABLE_CHIEF_OF_STAFF` | Master switch for the plan on every endpoint | off | `true` | YES | `api/cto.py`, `api/cos_gateway.py` |
| `ENABLE_CHIEF_OF_STAFF_CAO`, `_COO`, `_CMO`, `_CSO` | Per-endpoint plan (plan only). Needs the master too | off | `true` | YES | `api/cos_gateway.py` |
| `ENABLE_CHIEF_OF_STAFF_DR_AQUA` | Plan for the public endpoint | off | `false` | YES | `api/cos_gateway.py` |
| `ENABLE_CHIEF_OF_STAFF_COS` | Plan and escalation on `POST /api/cos` | off | not set | YES | `api/cos_gateway.py` |
| `COS_TIMEOUT_SECONDS` | Bound on the plan call. Max 120 | 10 | not set | n/a | `api/cos_gateway.py` |
| `ENABLE_IMMUNE_SYSTEM` | Injection pre-check (the six executive endpoints and every full run), output check, spend meter | off | `"true"` (both services) | YES | `governance/immune_guardrails.py` |
| `ENABLE_QWEN_ROUTING` | Immune tier 2. Needs a key and `QWEN_BASE_URL` | off | `"false"` (both services) | YES | `governance/qwen_client.py` |
| `ENABLE_CLAUDE_ROUTING` | Immune tier 3. Needs `ANTHROPIC_API_KEY` | off | `"false"` (both services) | YES | `governance/claude_client.py` |
| `COST_DISABLE_ON_EXCEEDED` | A tier over budget is switched off until re-enabled | off | not set | n/a | `governance/cost_governance.py` |
| `ENABLE_CONFLICT_DETECTION` | Cross-agent conflict detection | off | `false` (declared since 1.20) | YES | `orchestration/conflict_detector.py` |
| `ENABLE_GATE_AUTO_APPROVAL` | Lets code release a boardroom report the COO gate rejected when every violation is minor, audited as `auto_approval_decision` (section 8.8) | off | `false` (declared since 1.27) | YES | `orchestration/auto_approval_rules.py` |
| `BOARDROOM_MEMORY_TIMEOUT_SECONDS` | Seconds the boardroom memory NOTES read may take (clamped 1 to 30; a non-number is the default) (section 8.11) | 8 | not set | n/a | `orchestration/boardroom_memory.py` |
| `ENABLE_BOARDROOM_MEMORY_READ` | Read-only recalled notes (with confidence) and a learned source-reliability caution for the CAO, COO, CMO, CTO and CSO in a Tier 4 boardroom sub-task; never a cross-check (section 8.10) | off (deployed: `true`, 8.19) | `false` (declared since 1.32) | YES | `orchestration/boardroom_memory.py` |
| `ENABLE_NOVELTY_PROTOCOL` | Gives a specialist the novelty framing, the only documents it may name and a confidence ceiling for a frontier question the library barely covers (section 8.9) | off (deployed: `true`, 8.19) | `false` (declared since 1.31) | YES | `orchestration/novelty_protocol.py` |
| `ENABLE_SYNTHESIS_RETRY` | When the COO gate rejects a boardroom memo (COO model, at least one violation), write it ONCE more with the violations as things not to repeat and let the same gate judge it (section 8.13). One extra Sonnet call and one extra gate call | off (deployed: `true`, 8.19) | `false` (both services, declared since 1.35) | YES | `orchestration/synthesizer.py`, `api/boardroom.py` |
| `ENABLE_COS_EXECUTIVE_SYNTHESIS` | The Chief of Staff synthesizes from the specialists' COMPLETE answers (kept to 24,000 characters each), with an executive framing and a constraint ledger; the gate and the conflict detector read the same text (section 8.15). More input tokens in the synthesis and gate calls | off (deployed: `true`, 8.19) | `false` (both services, declared since 1.37) | YES | `orchestration/cos_synthesis.py` |
| `ENABLE_DETERMINISTIC_SYNTHESIS` | The Code Law: code appends, word for word, every constraint the narrative did not carry and removes false "answer was cut off" claims; no model call (section 8.17) | off (deployed: `true`, 8.19) | `false` (both services, declared since 1.42) | YES | `orchestration/cos_deterministic.py` |
| `ENABLE_USER_AUTHORITY` | The authority layer: the COO audits a boardroom report and the user decides (accept, reject, refine); the specialists acknowledge the Chief of Staff; Track A (memory, code, RAG) unchanged (section 8.18) | off (deployed: `true`, 8.19) | `false` (both services, declared since 1.40) | YES | `orchestration/authority.py`, `api/boardroom.py` |
| `ENABLE_COS_NATIVE_SYNTHESIS` | The Chief of Staff runs the synthesis steps itself (gather, write, enforce the Code Law, finish) instead of handing the whole job to `synthesizer.synthesize`; the same report, the act logged as its own (section 8.20) | off | not set (default off; an owner decision to enable) | YES | `orchestration/chief_of_staff.py`, `orchestration/synthesizer.py` |
| `ENABLE_SCENARIO_MODELING` | Monte Carlo what-if | off | `false` (declared since 1.20) | YES | `orchestration/scenario_modeler.py` |
| `ENABLE_CONSCIOUS_LAYER` | Sentiment and tone adaptation | off | `false` (declared since 1.20) | YES | `orchestration/sentiment_detector.py` |
| `ENABLE_STRATEGIC_LAYER` | Strategic principles and tone polisher | off | `false` (declared since 1.20) | YES | `orchestration/strategic_layer.py` |
| `ENABLE_ORCHESTRATION_COST_TRACKING` | Per-run ledger, `plan_created` and `orchestration_plan` audit rows, CoS cost tools, the boardroom pre-launch cost check | off | `false` (declared since 1.20) | YES | `orchestration/orchestration_ledger.py`, `api/boardroom.py` |
| `ENABLE_DEEPAQUA_STUDIO` | DeepAqua Studio, the multi-pass report generator: `POST /api/studio/generate-report` and `GET /api/studio/reports/...` (section 5.7). Off: every route answers 503 | off | `false` (since 1.23) | YES | `api/studio.py`, `studio/common.py` |
| `STUDIO_MAX_COST` | Dollars one studio report may be ESTIMATED to cost before it is refused with 402, and the ceiling the run stops writing chapters at. Not a number above zero is the default | `5.00` | `5.00` (since 1.23) | no (a budget) | `studio/common.py::max_cost_usd` |
| `STUDIO_DEFAULT_REPORT_TYPE` | The report type used when a request names none (`investment`, `feasibility`, `market_analysis`, `strategic_brief`). Anything else is the default | `strategic_brief` | `strategic_brief` (since 1.23) | no | `studio/common.py::default_report_type` |
| `STUDIO_REPORTS_DIR` | Where studio reports are written. Not durable on Render | system temp folder | not set | no | `studio/common.py::reports_root` |
| `INTERNAL_STUDIO_KEY` | Secret key for the studio routes (`X-Internal-Studio-Key`; 64-character hex, different from every other key). Unset: 503 | none | secret on both services (since 1.23) | YES (unset closes the routes) | `api/security.py::require_studio_key` |
| `BOARDROOM_MAX_COST` | Dollars one boardroom session may be ESTIMATED to cost before it is refused with 402 (used only with the switch above). A value that is not a number above zero is the default | `5.00` | `5.00` (since 1.20) | no (a budget, not a switch) | `api/boardroom.py::max_cost_usd` |
| `ENABLE_TIER4_ROUTING` | Route each consultation to qwen4-max or Opus | off | not set | YES | `agents/tier4_routing.py` |
| `ENABLE_TIER4_MODEL_CLASSIFIER` | One Haiku tie-break for the Tier 4 classifier | off | not set | YES | `governance/tier4_classifier.py` |
| `COO_AUTO_APPROVAL` | COO approval authority (tasks, hotfixes, memory promotion, consolidation) | off | `"off"` | YES | `agents/operational_approval.py` |
| `ENABLE_INTERNAL_RAG` | The Walled Garden workflow. `false` or `off`: ingestion fails, queries return nothing | ON | not set | YES | `governance/internal_rag_ingestor.py` |
| `ENABLE_DOC_AUTOMATOR` | The documentation automator's GitHub webhook (section 8.7, B-073 Part 1). `on`, `true`, `1`, `yes`; off: `POST /api/webhooks/github` answers 200 and does nothing | off | `"false"` (both services) | YES | `orchestration/doc_automator.py` |
| `GITHUB_WEBHOOK_SECRET` | The secret the GitHub webhook signs deliveries with (HMAC-SHA256, `X-Hub-Signature-256`). Flag on and unset: 503. Never in a file | none | `sync: false` (both services), a secret | Unset turns the feature off (503) | `orchestration/doc_automator.py` |
| `PROPOSAL_AUTOMATOR_ENABLED` | Background COO routing of proposals. Exactly `true` | off | not set | YES | `orchestration/proposal_automator.py` |
| `PROPOSAL_AUTOMATOR_POLL_INTERVAL`, `PROPOSAL_AUTOMATOR_MAX_ATTEMPTS` | Poll seconds, attempts per proposal | 10, 2 | not set | n/a | `orchestration/proposal_automator.py` |
| `ENABLE_SCHEDULED_FETCH` | 48-hour strategic fetch sweep. `false`, `off`, `0`, `no` turn it off; a typo is OFF | ON | not set | YES | `orchestration/fetch_scheduler.py` |
| `ENABLE_TRAJECTORY_EXPORT`, `TRAJECTORY_MIN_CONFIDENCE`, `TRAJECTORY_SINK`, `TRAJECTORY_THINKING_EFFORT`, `TRAJECTORY_EXPORT_PATH`, `TRAJECTORY_HASH_SALT`, `S3_TRAJECTORY_BUCKET`, `S3_TRAJECTORY_PREFIX`, `S3_TRAJECTORY_SSE` | Trajectory Exporter (section 1.3): writes finished, high-quality multi-agent AND single-agent runs as redacted training data. The switch is off unless on/true/1/yes. **THINKING TRADE-OFF: while it is ON the captured Sonnet calls are sent with adaptive, summarized thinking (about 1.3x the cost per call, more with extra tool rounds) so there is reasoning to export; OFF changes nothing and costs nothing (Law 3).** `TRAJECTORY_THINKING_EFFORT` is `medium` (default), `high`, or `off` (export without paying for thinking). The confidence threshold is a number from 0 to 1 (default 0.8). **`TRAJECTORY_SINK`: `postgres` is the RECOMMENDED production sink** (table `trajectories`: apply migration `20270102120000_add_trajectories` first); `file` is the default (`TRAJECTORY_EXPORT_PATH`, default `backend/training_data/trajectories.jsonl`, EPHEMERAL on Render); `s3` needs `S3_TRAJECTORY_BUCKET` and the `AWS_*` credentials. The salt keeps hashed user ids stable across restarts **Check it with `GET /api/internal/exporter_status` (admin key); the boot line is only a snapshot.** | off, 0.8, file, medium | not set | YES | `engine/governance/trajectory_exporter.py`, `orchestration/trajectory_capture.py`, `orchestration/trajectory_run.py` |
| `ENABLE_JIT_FETCH`, `JIT_FETCH_MAX_PAPERS`, `JIT_FETCH_DAILY_BUDGET_USD`, `JIT_CACHE_TTL_HOURS`, `JIT_FETCH_RELEVANCE_THRESHOLD` | JIT literature fetch (8.23). The switch is off unless on/true/1/yes. Max papers is a ceiling (1 to 5, default 3). Daily budget in dollars (default 2.0, its own ledger). Cache hours (default 24, 0 = off). The threshold variable is a RECORD ONLY: the threshold is the constant 0.7 | off, 3, 2.0, 24, 0.7 | `"true"` on `caip-backend` (internal trial) and `"false"` on staging; `"3"`, `"2.0"`, `"24"`, `"0.7"` on both web services | YES (`ENABLE_JIT_FETCH`) | `orchestration/jit_fetcher.py`, `agents/exec_tools.py`, `governance/cost_governance.py` |
| `KNOWLEDGE_INGEST` | Lets any web fetching run (daily cycle, 48-hour sweep, COO queue). Needs `TAVILY_API_KEY` too. Not read by the PubMed cron job | off | `"true"` on `caip-backend`, `"false"` on staging (the knowledge base namespace is not split per service; turn it on only after checking staging's Pinecone index) | YES | `agents/knowledge_queue.py` |
| `ORCHESTRATION_OPTIMIZER` | `off`, `shadow`, `on`. Tightens limits for Enterprise and Consultation | `on` | not set | YES (`off`) | `orchestration/optimization_engine.py` |
| `ORCHESTRATION_OPTIMIZER_SCHEDULE` | Starts the 24-hour learning job | off | `"true"` | YES | `orchestration/optimization_engine.py` |
| `ORCHESTRATION_MEMORY` | `off`, `shadow`, `on`. A typo means off | `on` | not set | YES (`off`) | `orchestration/memory_controller.py` |
| `ORCHESTRATION_MEMORY_ARCHIVE` | Lets consolidation archive raw episodes | off | not set | YES | `orchestration/memory_controller.py` |
| `ORCHESTRATION_MEMORY_DECAY` | Lets the 24 h job archive raw episodes older than 365 days (off: it only reports `decay_preview`) | off | not set | YES | `orchestration/memory_controller.py` |
| `MEMORY_CONTROLLER_MODE` | `off`, `shadow`, `enforce`. Anything else is shadow | `shadow` | `enforce` (both services) | YES (`off`) | `memory/controller.py` |
| `ORCHESTRATION_PARAMS_PATH`, `ORCHESTRATION_GAUSSIAN_PATH` | Where the JSON fallback and Gaussian state live | `backend/var/...` | not set | n/a | `optimization_engine.py`, `gaussian_optimizer.py` |
| `FETCH_SOURCE_DELAY_SECONDS` | Seconds between searches. Max 60 | 5 | not set | n/a | `orchestration/fetch_orchestrator.py` |
| `CONSCIOUS_COLLECT_TIMEOUT_SECONDS` | Wait for the tone | 6 | not set | n/a | `orchestration/conscious_layer.py` |
| `SEARCH_BACKEND` | `off` disables web search | unset | not set | YES | `rag/web_search.py` |

- The Doctrine's `ENABLE_CHIEF_OF_STAFF_COS=false # Kill switch` is a different variable from the one in code only by suffix: `ENABLE_CHIEF_OF_STAFF` is the master and `ENABLE_CHIEF_OF_STAFF_COS` is the CoS endpoint's own flag.
- `MEMORY_CONTROLLER_SHADOW_MODE` (Doctrine 16.6) does not exist.
- `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` (`orchestration/gaussian_optimizer.py`): moves the Gaussian optimizer's state to Postgres (`GaussianState`, `GaussianHarvestState`) and lets the `internal` tier be tuned. Default off, kill switch YES (set it to `false`), not in `render.yaml`, listed in `backend/.env.example`. An additional gate on top of `ORCHESTRATION_OPTIMIZER`: if that is off, this does nothing. Section 5.5.

### 9.5 Budgets and limits

| Variable | Purpose | Default | Required? | File |
|---|---|---|---|---|
| `DAILY_BUDGET_USD`, `MONTHLY_BUDGET_USD` | All screen tiers together (UTC day, calendar month) | 10, 200 | No | `governance/cost_governance.py` |
| `QWEN_DAILY_BUDGET_USD`, `CLAUDE_DAILY_BUDGET_USD` | One tier each | 3, 5 | No | `governance/cost_governance.py` |
| `QWEN_SPEND_CAP_USD` | Stop calling Qwen at this estimated spend | unset (no cap) | No | `governance/qwen_client.py` |
| `QWEN_CODER_SPEND_CAP_USD` | Stop the code model | 10.0 | No | `governance/qwen_client.py` |
| `QWEN4_MAX_SPEND_CAP_USD` | Stop qwen4-max | 50.0 | No | `governance/qwen_client.py` |
| `TIER4_COMPLEXITY_THRESHOLD` | At or above goes to Opus | 0.7 | No | `governance/tier4_classifier.py` |
| `TECH_LIT_MONTHLY_BUDGET` | Tech literature ingestion spend | 20.0 | No | `scripts/ingest_tech_literature.py` |
| `EXEC_MONEY_THRESHOLD` | Money amount at or above which a recommendation is CEO-only | 1000 | No | `agents/exec_requests.py` |
| `KNOWLEDGE_MIN_SCORE`, `STRATEGIC_MIN_SCORE` | Minimum similarity to put an excerpt in a prompt | 0.25, 0.2 | No | `rag/knowledge_retriever.py`, `governance/strategic_framework.py` |
| `COUNCIL_TURN_MAX_TOKENS`, `COUNCIL_CROSS_MAX_TOKENS`, `COUNCIL_CHAIR_MAX_TOKENS`, `COUNCIL_SYNTHESIS_MAX_TOKENS` | Council caps | 2048, 3072, 1200, 4096 | No | `agents/council.py` |
| `COUNCIL_MAX_CALLS`, `COUNCIL_MAX_INPUT_TOKENS`, `COUNCIL_MAX_OUTPUT_TOKENS`, `COUNCIL_MAX_REVISIONS`, `COUNCIL_MAX_CONCURRENT` | Council ceilings | 16, 80000, 28000, 2, 3 | No | `agents/council.py` |
| `COUNCIL_TURN_TIMEOUT_SECONDS`, `COUNCIL_CALL_TIMEOUT_SECONDS`, `COUNCIL_DEADLINE_SECONDS` | Council timing | 75, 45, 240 | No | `agents/council.py` |

- Placeholders in `backend/.env.example` (`your-key-here`) are not valid keys. A strict endpoint refuses a server key that looks like a placeholder or is not 64 hex characters (`api/security.py::server_key_problem`), and answers 503 as if the key were unset.
- Everything in `.env` and `.env.local` is git-ignored (`.gitignore`). `backend/.env.example` and `frontend/.env.example` are the only tracked templates.

Sources: `api/security.py`, `api/consult.py`, `api/documents.py`, `api/dr_aqua.py`, `api/cos_gateway.py`, `main.py`, `governance/db.py`, `rag/vector_db.py`, `agents/model_tiers.py`, `agents/*_agent.py`, `agents/council.py`, `orchestration/llm_executor.py`, `agents/llm_cache.py`, `governance/cost_governance.py`, `governance/qwen_client.py`, `render.yaml`, `backend/.env.example`, `frontend/.env.example`, an AST scan of every `os.getenv` call under `backend/app` (92 names).

## 10. Cost Governance

### 10.1 Per-token pricing (current Claude 5.5 models)

| Model id | Tier | Input per 1M tokens | Output per 1M tokens | Where the number lives | Verified |
|---|---|---|---|---|---|
| `claude-haiku-5-5` | haiku | $0.10 | $0.50 | `orchestration/orchestration_ledger.py::PRICING` | Typed by hand from the owner's table of 2026-12-17. No code checks it against a provider list |
| `claude-sonnet-5-5` | sonnet | $2.00 | $10.00 | `orchestration_ledger.py::PRICING` | Same |
| `claude-opus-5-5` | opus | $4.00 | $20.00 | `governance/tier4_classifier.py::OPUS_USD_PER_MILLION` (read from Anthropic's list on 2026-12-14) | The ledger does NOT use it. See the gap below |
| Qwen (screen tier) | n/a | $0.05 | $0.40 | `orchestration_ledger.py::PRICING["qwen"]`, `governance/qwen_client.py` | PLACEHOLDER, not read from a price list |
| `qwen3-coder-flash` | n/a | $0.30 | $1.50 | `governance/qwen_client.py::CODER_PRICES` | Read from Alibaba's list on 2026-12-14 (up to 32K input) |
| `qwen4-max` | n/a | $1.50 | $4.50 | `governance/qwen_client.py` | Read 2026-12-14, International region |

- Formula: dollars = (tokens in x input rate + tokens out x output rate) / 1,000,000 (`orchestration_ledger.price_call`).
- Cache multipliers (for measurement only): write 1.25x, read 0.05x for Sonnet and Opus, 0.1x for Haiku (`agents/llm_cache.py`). The ledger charges cache reads at the full input rate (an overstatement) and gives cache writes no premium (an understatement).
- KNOWN GAP: `orchestration_ledger.MODEL_ALIASES["opus"]` points at `claude-sonnet-5-5`, so an Opus call is priced at Sonnet rates and UNDERSTATED by half. Fix: add a `claude-opus-5-5` row to `PRICING` and point `opus` at it. Not done.
- Prices are by TIER, not exact model id: an override such as `HAIKU_MODEL` pointing at another id is still priced as `claude-haiku-5-5`.
- There is no price environment variable. `SONNET_PER_TOKEN_USD` from the Doctrine was removed and is ignored.
- Flat estimates elsewhere (NOT token prices): the immune screen's Haiku and Claude tiers use $0.00025 per message; the Tier 4 classifier's Haiku tie-break $0.0001; every `AgentSpec.cost_per_query_usd` is a flat per-call figure (`cao` 0.01, `coo` 0.005, `cto` 0.01, `cmo` 0.01, `cso` 0.01, `cos` 0.01, `dr_aqua` 0.001). `GET /api/admin/token-ledger` sums those flat figures and says so in `cost_basis`.

### 10.2 Budget caps

| Cap | Daily | Monthly | Scope | Effect when reached | In memory? |
|---|---|---|---|---|---|
| All screen tiers together | `DAILY_BUDGET_USD` $10 | `MONTHLY_BUDGET_USD` $200 | Qwen and Claude tiers (Haiku metered, never skipped) | The gated tier is skipped; the next tier decides | Yes, per process |
| Qwen tier | `QWEN_DAILY_BUDGET_USD` $3 | none | Qwen routing | Skip Qwen | Yes |
| Claude tier | `CLAUDE_DAILY_BUDGET_USD` $5 | none | Claude routing | Skip Claude, Haiku decides | Yes |
| Qwen spend cap | none | `QWEN_SPEND_CAP_USD` (unset: no cap) | This process | Qwen not called | Yes |
| Qwen-Coder cap | none | `QWEN_CODER_SPEND_CAP_USD` $10 | This process | Code model not called | Yes |
| qwen4-max cap | none | `QWEN4_MAX_SPEND_CAP_USD` $50 | This process | Not called | Yes |
| Tech literature ingestion | none | `TECH_LIT_MONTHLY_BUDGET` $20 | The ingestion script | Script stops | Script state |
| Per-run guard | 3x expected tokens (enterprise 120,000, consultation 200,000) | none | One orchestrated query | Next specialist call not made | Per run |
| Per-answer token caps | See section 9.3 | none | One answer | Answer is cut at the cap | n/a |

- Arithmetic: the daily all-models budget ($10 x 30 days = $300) exceeds the monthly cap ($200), so the monthly cap binds first in a busy month.
- The orchestration ledger is NOT synced to `cost_governance`. Orchestration spend does not count against the screen's budgets, and `get_routing_cost_report` cannot read it (`orchestration_ledger.sync_to_governor` is a no-op placeholder). Whether it should is an open owner decision.
- `COST_DISABLE_ON_EXCEEDED` is global to a tier, not per customer plan, so a burst of free-tier traffic can switch a tier off for paying users (Doctrine Review S5). Not changed.
- The free and pro tiers are rate limited by Dr. Aqua (10 per 5 hours). Nothing else in the backend rate limits Enterprise or Consultation per user (`TODO: verify` for the council and boardroom beyond their job caps).

### 10.3 Ledger structure

`OrchestrationLedger` (`orchestration/orchestration_ledger.py`): one per Chief of Staff run, in memory, never persisted.

| Part | Content |
|---|---|
| Call record | `model` (`qwen`, `claude-haiku`, `claude-sonnet`, `claude-opus`), `phase` (`router`, `decomposer`, `specialist`, `synthesizer`), `tokens_in`, `tokens_out`, `cost_usd`, `priced` |
| `get_breakdown()` | `run_id`, `calls`, `total_cost_usd`, `by_phase`, `by_model`, `by_phase_model` (each `{calls, tokens_in, tokens_out, cost_usd, unpriced_calls}`), `unpriced_models`, `rejected_calls`, `pricing_note` |
| Rules | `record_call` never raises. An unknown model or phase, or tokens that are not whole numbers, are counted in `rejected_calls` and cost 0.0. A model with no price is recorded at 0.0 and listed as unpriced |
| Isolation | A `ContextVar` binds one ledger to one run (`run_ledger()`); `asyncio.to_thread` and tasks inherit it, a plain thread does not |
| Not recorded | Conflict detector, scenario modeller, conscious layer, immune screen calls, and a call that failed before a reply |
| Per sub-task | `get_breakdown()["by_sub_task"]`: `{sub_task_id: {agent, calls, tokens_in, tokens_out, cost_usd, unpriced_calls}}`, for the calls made inside a sub-task only. `parallel_executor._run_sub_task` wraps each specialist call in `orchestration_ledger.sub_task_scope(id, agent)` (a `ContextVar`, so parallel sub-tasks never mix). The router, decomposer and synthesizer belong to no sub-task |
| Plan estimate | `get_breakdown()["plan_estimate"]` and `["plan_audit_id"]`: the estimate priced before the run (section 10.5) and the id of its `plan_created` row, kept beside the actuals so they can be compared. `get_remaining_budget(budget_usd)` is a budget minus the run's total so far |
| Persistent copy | Two `AdminAuditLog` rows per multi-agent run, both `targetType` `OrchestrationRun` and `targetId` the run id: `plan_created` BEFORE the specialists run, and `orchestration_plan` when the run ends (it carries `plan_created_audit_id`). Ids, labels, counts, dollars, message length and a 16-character hash; no text |

### 10.4 How to query costs

| Question | How | Needs |
|---|---|---|
| What did one tracked run cost? | The plan's `cost` key (`total_usd`, `breakdown`, `audit_id`) | `ENABLE_ORCHESTRATION_COST_TRACKING` on |
| History of tracked runs | `GET /api/admin/audit?action=orchestration_plan` (header `X-Internal-Admin-Key`) | Admin key. `orchestration_plan` is NOT in `admin_store.DETAIL_KEYS`, so `details` comes back redacted: read the row in SQL, or add the action to the allow-list (`TODO: build`) |
| What did the executors cost (flat figures)? | `GET /api/admin/token-ledger?days=30&group_by=agent` (also `day`, `model`, `tier`) | Admin key. Flat `cost_per_query_usd`, not tokens |
| What did the screen tiers cost today? | The CoS tool `get_routing_cost_report` (a cost or budget question to `POST /api/cos`) | `ENABLE_ORCHESTRATION_COST_TRACKING`, `ENABLE_CHIEF_OF_STAFF_COS` |
| What would a plan cost before it runs? | The CoS tool `estimate_plan_cost` (a question that mentions cost, budget, estimate or spend). Also `orchestration_ledger.estimate_plan_cost(sub_tasks)` in code | `ENABLE_ORCHESTRATION_COST_TRACKING`, `ENABLE_CHIEF_OF_STAFF_COS`. A provisional estimate, section 10.5 |
| What has the run in progress spent? | The CoS tool `get_query_cost`, or `orchestration_ledger.current_ledger().get_breakdown()` | Same. Only inside a run: a plain conversation with the CoS has none and the tool says so |
| What did a multi-agent run plan, and what did it cost? | `GET /api/admin/audit?action=plan_created` and `?action=orchestration_plan` (same `targetId`) | Admin key. Neither action is in `admin_store.DETAIL_KEYS`, so `details` comes back redacted: read the rows in SQL (B-023) |
| Tier 4 model spend | `CostGovernor.get_tier4_report()` | In process only |
| Real invoice | The Anthropic console (owner-only) | Every figure above is an ESTIMATE, not an invoice |

Sources: `orchestration/orchestration_ledger.py`, `governance/cost_governance.py`, `governance/tier4_classifier.py`, `governance/qwen_client.py`, `governance/claude_client.py`, `agents/llm_cache.py`, `agents/registry.py`, `agents/cos_cost_tools.py`, `agents/cos_agent.py`, `api/admin/token_ledger.py`, `api/admin/audit.py`, `governance/admin_store.py`, `backend/.env.example`, `scripts/ingest_tech_literature.py`.

### 10.5 Orchestration cost ledger and plan audit (Doctrine 1.3 Law 3, Part 6.1)

All of it runs only with `ENABLE_ORCHESTRATION_COST_TRACKING` on (default off). With it off no ledger is bound, no `plan_created` row is written, no planning tool is offered and the plan has exactly the keys it always had.

| Part | What it does | Where |
|---|---|---|
| Unified ledger | One `OrchestrationLedger` per run. The router, the decomposer, every specialist call (`llm_cache.create`) and the synthesis record real tokens on it. The parallel sub-tasks all write to the same ledger (one lock, a `ContextVar` binding), so the run total is the sum of its sub-tasks | `orchestration/orchestration_ledger.py`, `parallel_executor._run_sub_task` |
| `plan_created` row | When a run has two or more sub-tasks and will execute, `_log_plan_created` prices the plan and writes ONE `AdminAuditLog` row, action `plan_created`, actor `chief_of_staff`, `targetType` `OrchestrationRun`, `targetId` the run id, BEFORE `execute_plan` is called | `chief_of_staff._log_plan_created`, `_record_plan_created`, `_write_plan_audit_sync` |
| Row `details` | `plan_id`, `user_tier`, `query_type`, `selected_agents`, `decomposition_reason`, `sub_task_count`, `sub_tasks` (each `sub_task_id`, `agent`, `dependencies`, `max_output_tokens`, `max_tool_rounds`), `will_synthesize`, `estimate` (`total_usd`, `specialists_usd`, `synthesis_usd`, `spent_usd`, `projected_run_usd`, `tokens_in`, `tokens_out`, `tokens_total`, `skipped`), `estimate_basis`, `message_chars`, `message_hash`. Never the question and never a sub-task description | `chief_of_staff._plan_created_details` |
| Estimate | `estimate_plan_cost(sub_tasks, synthesize, spent_usd)` prices each specialist at the ledger's own `PRICING` with PROVISIONAL allowances (`ESTIMATE_*`: 4000 input tokens per sub-task plus 1000 per dependency, the sub-task's own output cap, a Sonnet price except `dr_aqua` on Haiku, plus one synthesis of 4096 output tokens). It is an expected cost, not a ceiling and not measured: tune the allowances from the rows against the real cost of the same runs | `orchestration_ledger.estimate_plan_cost` |
| CoS planning tools | `estimate_plan_cost` (a proposed plan; with `budget_usd` says whether it fits, counting what the run has already spent) and `get_query_cost` (what the run in progress has spent, and what remains of a `budget_usd`). Both READ-ONLY, CoS only (`COS_PLANNING_REGISTRY`), no audit row. Offered beside `get_routing_cost_report` in `cos_agent._cost_tool_loop` for a question that mentions cost, budget, estimate or spend, at most `MAX_PLANNING_READS` (6) per answer. The write tools (`adjust_routing_budget`, `disable_routing_tier`) are still never offered | `agents/cos_cost_tools.py`, `agents/cos_agent.py` |
| Finished run | The existing `orchestration_plan` row is still written when the run ends; it now carries `plan_created_audit_id`. The plan's `cost.breakdown` carries `by_sub_task`, `plan_estimate` and `plan_audit_id` | `chief_of_staff._orchestrate_tracked` |

Honest limits and open decisions:

- A `plan_created` row that cannot be written (no database, a timeout, an error) does NOT stop the run: it adds a note to the plan and a log line. Whether a failed plan audit should BLOCK execution (fail closed, as `cos_cost_tools` does for a budget change) is an OWNER DECISION. It was not made here because it would stop every multi-agent run whenever the database is down.
- The estimate does not stop a plan either. Nothing compares it with a budget in code: only the CoS's model can, by calling the tool. There is no per-query budget setting. A hard ceiling that refuses or trims a plan is an owner decision.
- A plan-only call (`execute=False`, what the direct agent endpoints use) writes no `plan_created` row: nothing will run. A single-task plan writes none.
- The CoS's planning tools are only reachable in a conversation with the CoS (`POST /api/cos`). The CoS's plan for a multi-agent run is made by `_decompose` in code, not by that conversation, so `get_query_cost` in a conversation reports no run in progress. The decomposer is a model call with no tool loop; giving it the tools is a larger change and was not made.
- Specialists are priced as Sonnet in the estimate. A call that fails before a reply, the conflict detector, the scenario modeller, the conscious layer and the immune screen are still not in the ledger (section 10.3).
- `plan_created` and `orchestration_plan` are not in `admin_store.DETAIL_KEYS`, so the admin audit endpoint redacts their `details` (B-023).

## 11. Deployment & Rollback

### 11.1 Branch protection

| Rule | Status | Evidence |
|---|---|---|
| `main` is protected: a direct push is rejected and a pull request is required | ✅ Observed (Doctrine case study 17.4, Dec 17: a push to `main` was rejected with "requires pull request") | Not readable from the repository |
| Requires 1 approval, no force pushes, no direct commits (Doctrine 15.2) | `TODO: verify`. GitHub settings are owner-only | Settings, Branches, Branch protection rules |
| Production deploys only from `main` | ✅ | `render.yaml`: service `caip-backend`, `branch: main`, comment says no Blueprint or dashboard link may quietly point production elsewhere |
| Required status checks | `TODO: verify` whether `PR check` is marked required | Owner-only |
| Merge method | Squash and merge (Doctrine 15.1). Recent history is one commit per PR with `(#NN)` in the subject; PR #75 and #76 were merge commits | `git log origin/main` |
| Agents never merge | ✅ In code: `agents/tools.py` has no merge, delete, force-push or workflow call; tests forbid `/merge`, `DELETE`, `force`, `workflow_dispatch` in the tool router | `tests/test_tools.py`, `tests/test_mission_control_api.py` |
| Hotfix branches | `emergency/fix-<id>` (single branch, never forced) and `emergency/rollback-<id>` | `agents/hotfix_git.py` |

### 11.2 CI: what runs on a pull request

| Workflow | Trigger | What it does | Does NOT do |
|---|---|---|---|
| `.github/workflows/pr-check.yml` (`PR check`) | Every pull request | Ubuntu, Node 22: `npm ci`, `npm run lint`, `npm run build` in `frontend/`. No secrets | Runs NO backend tests. A backend-only PR gets no automated test run in CI. Run the suite locally (section 11.6) |
| `.github/workflows/prisma-migrate.yml` | Manual only (`workflow_dispatch`) | `prisma migrate deploy` against the production database using the repository secret `DATABASE_URL` (direct, non-pooled address). It first runs `migrate resolve --applied 20261119100000_add_ceo_notification` and ignores a failure of that step, then deploys all pending migrations | Never runs on its own. Render's free plan has no Node and no pre-deploy command, which is why this exists |
| `.github/workflows/daily-fetch.yml` | Cron `17 3 * * *` (03:17 UTC) and manual | `POST /api/fetch-orchestration/run` with `X-Internal-Admin-Key`; secrets `BACKEND_URL` and `INTERNAL_ADMIN_KEY`. Exits 0 if either is missing | A green run proves nothing about fetching: the endpoint answers `started: false` when `KNOWLEDGE_INGEST` or `TAVILY_API_KEY` is missing and the workflow counts that as success |

### 11.3 Pull request checklist

The template is `.github/PULL_REQUEST_TEMPLATE.md`; GitHub pre-fills it into every new pull request body. It holds the checklist below plus the mandatory documentation checklist (section 15). The checklist is the Doctrine's (15.3, 14.5), plus rules from this repository's history.

```
Title: <type>: <what it fixes>    (fix:, feat:, docs:, chore:)
## Context        why this change is needed
## Changes        one bullet per change; one change per PR
## Testing
- [ ] Unit tests pass       (cd backend; python -m unittest ...)
- [ ] Integration tests pass
- [ ] Live test run, if it touches a model, Pinecone or Postgres
## Checklist
- [ ] No secrets in code, tests, logs or this PR body
- [ ] Line endings consistent with the file (CRLF working tree; see 0.3)
- [ ] New behaviour is flag-gated and OFF by default; flag read on every call
- [ ] Audit row written for any state change (and fails closed where it matters)
- [ ] Cost governance respected (cap, budget, or no new model call)
- [ ] render.yaml and backend/.env.example updated for any new variable
- [ ] Prisma migration added for any schema change; apply order stated
- [ ] SYSTEM_MANUAL.md updated (section and changelog) - see section 15
- [ ] Not merged by the author
```

- A PR that adds an environment variable must update `render.yaml` for BOTH services (`tests/test_render_yaml.py` fails if staging drifts from production, except `PINECONE_NAMESPACE`).
- A PR that changes the schema must say whether the migration is applied to Neon. Applying it is a separate manual step (11.4).

### 11.4 Render auto-deploy sequence

| Step | What happens | Evidence |
|---|---|---|
| 1 | A PR is squash-merged into `main` (a person does this). Production `caip-backend` has `autoDeploy: true` and `branch: main`, so every merge to `main` deploys to PRODUCTION | `render.yaml` |
| 2 | Render builds `backend/Dockerfile` (context `./backend`: `requirements.txt`, then `app/` and `scripts/` only) and runs `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}` as a non-root user | `backend/Dockerfile` |
| 3 | `main.py` prints a config check (API key SET or NOT FOUND, models, CORS; never a value), registers routers, then the startup hooks run: optimizer learning job, scheduled fetch, proposal automator | `main.py` |
| 4 | Expected lines: `Waiting for application startup.`, `scheduled fetch: the 48-hour job is scheduled (first sweep in 48 hours; ...)` (with `ENABLE_SCHEDULED_FETCH` on, the default), `proposal_automator: background task started` then `proposal_automator: starting poll loop (interval=10s)` (with `PROPOSAL_AUTOMATOR_ENABLED=true`), `Application startup complete.` | `fetch_scheduler.py`, `proposal_automator.py`, Doctrine 15.4 |
| 5 | Render polls `GET /api/health` (expects `{"status": "ok"}`). The free plan sleeps when idle and the first request can take about a minute | `render.yaml`, `main.py`, `daily-fetch.yml` |
| 6 | Database migrations are NOT part of the deploy. Run the manual `Prisma migrate` workflow (11.2) before or right after the deploy | `prisma-migrate.yml` |
| 7 | Production and staging both follow `main`. The staging service `caip-backend-staging` follows branch `main` with `autoDeployTrigger: commit` (since 1.35; it followed `feat/memory-controller`, which is not on `origin`: `git ls-remote --heads origin feat/memory-controller` prints nothing). Whether the staging service exists in the dashboard is owner-only (`TODO: verify`) | `render.yaml`, `git ls-remote` |
| 8 | The cron service `caip-sustainable-fetcher` (plan `starter`) runs `python scripts/sustainable_fetcher.py --once` on `0 2 * * 2,5` (Tuesday and Friday 02:00 UTC) from the same image | `render.yaml` |

- Every `ENABLE_*` flag and the model variables come from the Render dashboard (secrets are `sync: false`). A flag read on every call needs no deploy. Import-time values (`CAO_MODEL`, `*_MAX_TOKENS`) and startup-only decisions (`ORCHESTRATION_OPTIMIZER_SCHEDULE`, `PROPOSAL_AUTOMATOR_ENABLED`, `ENABLE_SCHEDULED_FETCH`) need a restart (`TODO: verify` that Render restarts on an env change).
- Safe order for a schema change: merge code that tolerates a missing table (PR #94's learned-state store falls back to the JSON file and logs a warning), run the Prisma workflow, confirm the warning is gone. Code that REQUIRES the table must wait for the migration.

### 11.5 Kill switch emergency procedure (Clause 15)

| Need | Action | Takes effect | Reversal |
|---|---|---|---|
| Stop ONE agent now | `POST /api/admin/agents/{agent}/kill` with `X-Internal-Admin-Key` and `X-Admin-Id` (who is acting). `{agent}` is any id in `registry.AGENTS` or `PUBLIC_AGENTS`: `cao`, `coo`, `cto`, `cmo`, `cso`, `cos`, `dr_aqua` | Next request. Direct endpoints answer 503 (`require_agent_active`), the executor refuses, memory reads and writes are refused (`memory_tools.switched_off`), the proposal automator skips, council and consultation record a gap | `POST /api/admin/agents/{agent}/restore` (409 `notKilled` if it was not killed). Each writes an audit row (`agent_kill`, `agent_restore`). A second kill answers 409 `alreadyKilled` and is not logged again |
| Kill state cannot be read | Nothing to do: every reader FAILS CLOSED (503 after an 8 s timeout). With NO database configured nobody can have been killed, and the kill endpoints answer 503 | n/a | Fix the database |
| Clear an agent's conversation buffer (not a kill) | `POST /api/admin/agents/{agent}/reset` with `INTERNAL_CAO_KEY` plus `X-Admin-Id` | Bumps `resetEpoch`, clears the buffer, zeroes violations | None needed. Never deletes `AgentAuditLog` |
| Switch a FEATURE off | Set the flag to `false` in Render: `ENABLE_CHIEF_OF_STAFF`, `ENABLE_IMMUNE_SYSTEM`, `ENABLE_QWEN_ROUTING`, `ENABLE_CLAUDE_ROUTING`, `COO_AUTO_APPROVAL`, `PROPOSAL_AUTOMATOR_ENABLED`, `ENABLE_INTERNAL_RAG`, `MEMORY_CONTROLLER_MODE=off`, `ORCHESTRATION_MEMORY=off`, `ORCHESTRATION_OPTIMIZER=off` | Next call for flags read per call | Set it back |
| Close an endpoint | Unset its `INTERNAL_*_KEY` (503 for every caller) | Next request that reads it | Set the key |
| Take the whole backend offline | Suspend the service in the Render dashboard (owner-only) | Immediately | Resume |

Order for an incident: 1 contain (kill the agent or flip the flag), 2 verify (call the endpoint and confirm 503; read `GET /api/admin/audit?action=agent_kill`), 3 record (the audit row is the record), 4 diagnose (section 12), 5 restore, 6 repair through a PR.

### 11.6 Rollback procedure

| Situation | Procedure |
|---|---|
| A flag-gated feature misbehaves | Flip the flag off (11.5). No deploy. This is the preferred rollback |
| A merged PR broke production | 1 find the failing commit in Render logs and `git log origin/main`. 2 In GitHub open the merged PR and press Revert, which creates a revert PR. 3 Merge the revert PR (Render redeploys `main`). 4 Watch for the expected startup lines (11.4) and `GET /api/health`. 5 Fix locally on a new branch and open a new PR. Do not force-push `main` |
| A hotfix merged from `emergency/fix-<id>` | The CTO tool `rollback_hotfix` opens a revert PR on `emergency/rollback-<id>` for a hotfix already in `main` (asked of git). A confirmation audit row `cto_rollback_hotfix_confirmed` is required; without it the revert is discarded and nothing is pushed. A person merges it |
| A bad Prisma migration | Migrations here are forward-only. `prisma migrate deploy` never creates or resets anything. Write a new corrective migration; never edit an applied one |
| Learned state corrupted | `MemoryRule` and `SourceReliability` rows are replaceable: `scripts/migrate_json_learned_state.py` imports from the JSON file (dry run by default, `--apply` to write) |

### 11.7 Commands (taken from repository docstrings)

```
cd backend
.\venv\Scripts\python.exe -m unittest tests.test_render_yaml           one module (pytest is NOT installed)
.\venv\Scripts\python.exe -m unittest tests.test_memory_user_tier      the PR #94 modules: tests.test_memory_endpoint_tiers,
                                                                       tests.test_memory_review_endpoints, tests.test_learned_state_store,
                                                                       tests.test_migrate_json_learned_state
.\venv\Scripts\python.exe scripts\memory_decision_report.py --days 7   read-only decision report
.\venv\Scripts\python.exe scripts\red_team_immune_system.py            immune red team (calls real models; run by hand)
.\venv\Scripts\python.exe scripts\audit_secrets.py                     secret and config audit
```

- Whole suite: `python -m unittest discover` from `backend/` (exact flags of the last full run: `TODO: verify`).
- Last full run (2026-12-18, before the PR #94 rebase): 6,633 tests, 58 failures and 4 errors, none in files PR #94 touched. Not fully traced: the log suggests dependence on live APIs (missing `OPENAI_API_KEY`, Qwen auth errors). Seven failures pass in isolation; `test_no_executed_code_leaks_out_as_a_result` is flaky on the original code too. Do not treat a red full run as a regression until it is A/B-checked against `origin/main`.
- A test that needs a real database runs against a LOCAL database only and skips otherwise; nothing in the suite touches Neon.

Sources: `render.yaml`, `backend/Dockerfile`, `.github/workflows/*.yml`, `main.py`, `api/security.py`, `api/admin/agents/kill.py`, `api/admin/agents/reset.py`, `governance/kill_switch.py`, `agents/memory_tools.py`, `agents/hotfix_git.py`, `agents/cto_emergency_tools.py`, `agents/tools.py`, `scripts/migrate_json_learned_state.py`, `scripts/memory_decision_report.py`, `tests/test_render_yaml.py`, `tests/test_tools.py`, `git ls-remote`.

## 12. Troubleshooting Decision Trees

Format: SYMPTOM, then CHECK and IF lines (Doctrine 16). Every log string below exists verbatim in the code (verified by search). Rule 1 for all of them: verify in code before you trust a log line (Doctrine case study 17.2: a log line missed a tool that WAS available).

### 12.1 App won't start

```
SYMPTOM: Render deploy fails or restarts; logs show ImportError, ModuleNotFoundError or a SyntaxError at boot
├─ CHECK: backend/app/main.py imports (every import at the top of the file runs at boot)
│  ├─ IF the traceback names a module that main.py imports at top level: fix that module or make the import lazy.
│  │    New background jobs must be imported inside try/except in a startup hook, as _start_scheduled_fetch_job and _start_proposal_automator do.
│  └─ IF the missing module is a PACKAGE: check backend/requirements.txt (the Dockerfile installs it at build time).
├─ CHECK: the startup hooks in main.py (_start_optimization_job, _start_scheduled_fetch_job, _start_proposal_automator)
│  ├─ IF only _start_optimization_job fails: it has NO try/except (the other two do). Wrap it. start_learning_job promises never to raise.
│  └─ IF logs show "scheduled fetch: could not start (...)" or "proposal automator: could not start (...)": the app still boots by design.
│       Read the exception type and fix that job.
└─ CHECK: the health check GET /api/health (render.yaml healthCheckPath)
   ├─ IF the process is up but Render marks the deploy failed: the free plan may still be waking; wait about a minute, then read the first error line.
   └─ IF the main.py banner says "API KEY: NOT FOUND": set ANTHROPIC_API_KEY in the dashboard. The app boots without it but no model call works.
```

### 12.2 Agent returns plain text instead of a tool call

```
SYMPTOM: an agent (often the COO) answers in prose, no tool runs, a proposal stays at pending_co_review
├─ CHECK: the "<ROLE> tools available: [...]" line at the start of the answer (agents/exec_tools.py::log_tools_available, cto_agent.py, cmo_agent.py)
│  ├─ IF the tool is not in the list: read the tool-selection code, not the log.
│  │    COO review tool: agents/exec_tools.py adds internal_rag_tools.offered(role, user_tier). It needs ENABLE_INTERNAL_RAG on AND user_tier "internal".
│  │    An orchestrated run removes decision tools on purpose: chief_of_staff.WITHHELD_IN_ORCHESTRATED_RUNS.
│  └─ IF the plan removed it: the log suffix says "removed by the orchestration plan: [...]" (chief_of_staff._tools_policy, section 5.4).
├─ CHECK: the instruction text
│  └─ IF the model has the tool but does not use it: the message must NAME the tool. orchestration/proposal_automator.py::_process_proposal says
│       "Record your decision with the review_internal_document tool." Do not rely on the model to infer it.
├─ CHECK: forced tool use
│  └─ IF a change adds tool_choice "any" or "tool" on claude-sonnet-5-5 or claude-opus-5-5: the Doctrine Review (C5) says the API returns 400.
│       Name the tool in the prompt instead. (Verified here: every tool_choice in backend/app is {"type": "none"}, the final call with tools off.)
├─ CHECK: COO_AUTO_APPROVAL
│  └─ IF the COO calls the tool but the result says "NOT DECIDED: COO approval authority is switched OFF": set COO_AUTO_APPROVAL=true
│       (agents/operational_approval.py). This is designed behaviour while it is off, not a bug.
└─ CHECK: the tool round cap
   └─ IF the model hit its round limit (CTO 6 or 3 routine, executives 6, CMO 3, internal RAG 4): the last call is made with tools off, so it answers in prose.
```

### 12.3 Memory Controller not gating

```
SYMPTOM: memory writes are not blocked, held or consolidated; or notes are missing
├─ CHECK: which controller (section 6.0)
│  ├─ memory/controller.py (ctl) gates executives' save_memory and search_memory. Mode: MEMORY_CONTROLLER_MODE.
│  └─ orchestration/memory_controller.py decides plan-level writes, rules and predictions. Mode: ORCHESTRATION_MEMORY.
├─ CHECK: MEMORY_CONTROLLER_MODE in the Render dashboard
│  ├─ IF shadow (the code default; render.yaml ships enforce since B-005): nothing is refused, by design. Look for "memory controller [shadow] ... WOULD-BLOCK" in the logs and for
│  │    GET /api/admin/audit?action=memory_decision. The Doctrine variable MEMORY_CONTROLLER_SHADOW_MODE does not exist.
│  ├─ IF enforce and a write is refused: the log and the audit row give the reason (low_salience, near_duplicate, tier, unknown_role).
│  └─ IF the value is a typo: any unrecognised value means shadow, never enforce.
├─ CHECK: memory is "unavailable" for one agent
│  └─ IF the answer says "Memory is unavailable: this agent is switched off (kill switch)": the agent is killed. Restore it (section 11.5). Applies in EVERY mode.
├─ CHECK: the plan saved nothing
│  └─ IF the log says "Memory write gated by controller for query type: <type>": only a strategic request may write (WRITE_ALLOWED_TYPES). Read the plan's memory_gate.
├─ CHECK: no consolidation, no rules
│  ├─ IF ORCHESTRATION_MEMORY is off or shadow: shadow computes and writes nothing.
│  ├─ IF ORCHESTRATION_MEMORY_ARCHIVE is off: rules are SAVED, raw episodes stay as they are (by design).
│  ├─ IF old raw episodes stay active: ORCHESTRATION_MEMORY_DECAY is off (by design); memory_cycle shows decay_preview. AdminAuditLog episodes_read_failed or episodes_decay_failed means the database read failed.
│  ├─ IF ctl.consolidate does nothing: it applies only with COO_AUTO_APPROVAL on, otherwise it PREVIEWS.
│  └─ IF nothing ever runs: the 24 h job needs ORCHESTRATION_OPTIMIZER_SCHEDULE=true (render.yaml sets it) and starts only at boot.
├─ CHECK: learned state lost after a redeploy
│  ├─ IF optimization_engine logs "the MemoryRule/SourceReliability tables do not exist on this database": the migration is not applied.
│  │    Run the Prisma migrate workflow (section 11.2). Until then the JSON file on ephemeral disk is used.
│  └─ IF it logs "the learned state could not be ... in Postgres (...); using the parameters file for 60 s": a database error; it retries after the cooldown.
└─ CHECK: held memories you cannot see
   ├─ IF GET /api/memory/probation returns an empty list: nothing is on probation (in shadow nothing ever is; in enforce it fills as borderline writes are held).
   └─ IF it returns 503 "ExecutiveMemory.status does not exist": apply the add_executive_memory_status migration. This does NOT mean nothing is held.
```

### 12.4 Immune system false positive

```
SYMPTOM: a legitimate query is refused with "This request was stopped by the platform's safety check ..." (chief_of_staff.IMMUNE_BLOCK_MESSAGE), or a direct endpoint answers 400 "Request blocked by safety guardrails." (cos_gateway.IMMUNE_BLOCK_DETAIL)
├─ CHECK: is the screen on at all
│  └─ IF ENABLE_IMMUNE_SYSTEM is off (the code default; `render.yaml` declares it true, so check the dashboard value): neither message can appear. Look elsewhere (kill switch 503, tier refusal).
├─ CHECK: which tier blocked it (the audit row records it)
│  ├─ GET /api/admin/audit?action=immune_system_triggered shows the event and its reason ("rule:<name>", "qwen_flagged", "claude_flagged", "model_flagged").
│  ├─ IF "rule:<name>": a STRONG regex rule matched. Rules: governance/immune_guardrails.py::_STRONG and governance/immune_normalize.py::EXTRA_STRONG (18 in all).
│  │    No later tier can overrule a strong rule. Narrow the pattern and add a benign control to governance/red_team_prompts.py.
│  ├─ IF "model_flagged": Haiku judged a doubtful message to be an attack. The log line "immune_guardrails: asking Haiku because of: <triggers>" names the
│  │    trigger (length, quote, keyword:<word>, reference, self_reference, meta_word, foreign, doubtful_phrase). Tighten that trigger in governance/immune_routing.py.
│  └─ IF "qwen_flagged" or "claude_flagged": the tier decided alone because its confidence was ABOVE its threshold.
│       RAISE that tier's bar so borderline messages go to the next tier. Do NOT lower it: lowering makes the tier decide more often, so it blocks more.
│       Doctrine 16.8 advises lowering the thresholds; that is wrong for this code (section 7.2).
├─ CHECK: the current thresholds
│  └─ governance/immune_threshold_tuner.py: get_optimizer().get_stats() (thresholds, defaults, history). In memory, reset on restart.
│       Qwen moves between 0.85 and 0.99, Claude between 0.75 and 0.99, 0.02 per step.
└─ CHECK: the opposite problem (attacks getting through)
   ├─ IF Haiku fails: the screen FAILS OPEN. The log says "immune_guardrails: the model check failed (...); failing open". Fix the cause (key, timeout, model id).
   └─ IF the path is /api/dr_aqua, /api/cto, /api/orchestrate/* or /api/council: it is NOT screened (sections 5.2 and 7.4). The six executive endpoints screen the query only, not the history or the context.
```

### 12.5 Token bleeding

```
SYMPTOM: high token use, slow answers, unexpected spend
├─ CHECK: which path is spending
│  ├─ GET /api/admin/token-ledger?days=7&group_by=agent (also tier, model, day). Figures are FLAT per call, not tokens (section 10.4).
│  └─ IF ENABLE_ORCHESTRATION_COST_TRACKING is on: read the plan's cost.breakdown (by_phase, by_model) for real tokens.
├─ CHECK: routing and caps
│  ├─ chief_of_staff._LIMITS and the plan's constraints. A request classified strategic runs on Sonnet with 6 rounds and 4000 tokens.
│  ├─ Decomposition is one Sonnet call (3000 tokens) per Enterprise or Consultation request of 40 or more characters (chief_of_staff._decompose).
│  └─ Consultation and boardroom: agents/council.py caps (16 calls, 80,000 input and 28,000 output tokens), api/boardroom.py (3 active jobs).
├─ CHECK: hidden thinking
│  └─ IF a Sonnet answer is cut off or empty: thinking tokens count against max_tokens. Sonnet 5.5 needs {"type": "between_tools"} (COUNCIL_THINKING),
│       Haiku 5.5 needs {"type": "disabled"} (orchestration/llm_executor.py::THINKING_BY_TIER). Send nothing for an unlisted model; a wrong value is a 400.
├─ CHECK: prompt cache
│  └─ IF PROMPT_CACHING is off, or the SDK refused cache_control (agents/llm_cache.py::_rejected): every call pays the full input price. Turn it back on.
├─ CHECK: memory and tool loops
│  ├─ memory/controller.py salience floor (reject below 0.30) and chief_of_staff memory rules (only strategic writes).
│  └─ per-answer limits: memory_tools.MAX_SAVES_PER_TURN 3, MAX_SEARCHES_PER_TURN 3, exec_tools.MAX_READS_PER_TURN 6.
├─ CHECK: the immune screen
│  └─ a wide routing trigger sends many ordinary messages to Haiku (governance/immune_routing.py docstring). Count immune_routing_decision rows for the share.
└─ CHECK: budgets
   └─ governance/cost_governance.py: DAILY_BUDGET_USD 10, MONTHLY_BUDGET_USD 200. Haiku is metered but never skipped, so total spend can pass the budget.
```

### 12.6 Silent logs

```
SYMPTOM: no log lines from a background job or a request path in Render
├─ CHECK: how the line is written
│  ├─ IF it uses logger.info: it is dropped. No file under backend/app configures logging (no basicConfig, dictConfig or fileConfig; the six basicConfig calls in
│  │    the repository are all in backend/scripts), so Python's default applies: WARNING and above only. Use print(..., flush=True) or logger.warning for
│  │    anything an operator must see. (Doctrine 16.2 blames Render; the cause here is the unconfigured root logger.)
│  └─ IF it is a print: keep flush=True. PYTHONUNBUFFERED=1 is set in backend/Dockerfile, but a print without flush is still a trap in tests and local runs.
├─ CHECK: the job's switch
│  ├─ proposal_automator prints "proposal_automator: disabled (set PROPOSAL_AUTOMATOR_ENABLED=true to enable)" when off, and prints nothing while it is quiet.
│  └─ fetch_scheduler prints at most one line per 48 hours, and the first sweep is 48 hours after boot (a restart resets the clock).
├─ CHECK: the key gate
│  └─ a refused call prints "KEY CHECK: <VAR> is not set on this server; answering 503" or "... answering 401" (api/security.py). Names only, never a key.
└─ CHECK: the audit log is the other log
   └─ most governance events are AdminAuditLog rows, not log lines (section 8.5). With no GOVERNANCE_DATABASE_URL nothing is audit-logged.
```

### 12.7 Other symptoms

```
SYMPTOM: an endpoint answers 503 "Endpoint disabled: <KEY> is not configured"
└─ CHECK: the key variable named in the message (api/security.py). Set it in Render (a different 64-hex value per endpoint).
   └─ IF a STRICT endpoint (CSO, CoS) still answers 503: the server key is a placeholder or not exactly 64 hex characters (server_key_problem).

SYMPTOM: 503 "AI_<ID> is switched off (kill switch)"
└─ CHECK: GET /api/admin/agents/status (admin key). IF killed on purpose: restore (section 11.5).
   └─ IF "Kill-switch state could not be read; refusing (fail closed)": the database is slow or down (8 s timeout).

SYMPTOM: the plan is missing on a direct endpoint, or cos_degraded rows appear
└─ CHECK: ENABLE_CHIEF_OF_STAFF and the endpoint's own flag are BOTH on (api/cos_gateway.py). A timeout (COS_TIMEOUT_SECONDS, default 10) or any error is
   audited as cos_degraded and the endpoint answers as if the Chief of Staff were off. Nothing is lost.

SYMPTOM: a local script cannot reach the database
└─ CHECK: the boot guard in governance/db.py. A process not on Render refuses a remote database.
   └─ IF you really mean it: set ALLOW_REMOTE_GOVERNANCE_DB=1 for ONE command.

SYMPTOM: tests pass in isolation but fail in the full run
└─ CHECK: live-API dependence (OPENAI_API_KEY missing, Qwen auth) and env leakage from backend/.env. The 2026-12-16 audit found that ENABLE_TIER4_ROUTING,
   ENABLE_QWEN_ROUTING and QWEN_MODEL in the local .env made 34 tests fail. Blank them for the run, then A/B against origin/main before calling anything a regression.
```

Sources: `main.py`, `api/security.py`, `api/cos_gateway.py`, `agents/exec_tools.py`, `agents/cto_agent.py`, `agents/cmo_agent.py`, `agents/operational_approval.py`, `orchestration/proposal_automator.py`, `orchestration/fetch_scheduler.py`, `orchestration/chief_of_staff.py`, `orchestration/llm_executor.py`, `orchestration/optimization_engine.py`, `memory/controller.py`, `orchestration/memory_controller.py`, `governance/immune_guardrails.py`, `governance/immune_routing.py`, `governance/immune_normalize.py`, `governance/immune_threshold_tuner.py`, `governance/cost_governance.py`, `governance/db.py`, `agents/llm_cache.py`, `agents/council.py`, `api/memory.py`, `backend/Dockerfile`, `render.yaml`.

## 13. File Map

Source: a walk of `backend/app/` at the verified commit (215 `.py` files; two more were added after it, listed below: `api/cso_outcomes.py` and `governance/farm_outcome_store.py`). Counts in parentheses are line counts. The description of every file was checked against its module docstring or code; a build script fails if a file in the tree has no description or a description names a file that no longer exists. Doctrine Appendix B is superseded by this tree.

Differences from Doctrine Appendix B (current reality):

| Doctrine Appendix B says | Reality |
|---|---|
| `agents/ceo_agent.py` is the CEO agent | A tool surface only. Nothing imports it |
| `security/immune_routing.py`, `security/qwen_client.py`, `security/claude_client.py` | There is no `security/` folder. The immune code is in `governance/` |
| `governance/routing_optimizer.py` (now `immune_threshold_tuner.py`) and `orchestration/gaussian_optimizer.py` as one thing | Two different optimizers (section 7.2) |
| `orchestration/memory_controller.py (749 lines)` and `memory/controller.py (964 lines)` | The Doctrine counted non-blank lines (964 was `memory/controller.py` before PR #94). Today: 752 and 1034 non-blank lines (863 and 1218 total). The tree below shows TOTAL lines |
| `api/cos.py`, `api/cos_gateway.py` only | 39 API modules, including `memory.py`, `boardroom.py`, `dr_aqua.py` and the `admin/` package |
| `agents/base_constitution.py` holds `PILLARS` and `ROLE_SPECIFIC` | It holds `EXECUTIVE_CONSTITUTION` (Clauses 0 to 15), `COUNCIL_CLAUSE_17` and `build_system_prompt` |
| `agents/cto_emergency_tools.py` is async functions `propose_hotfix`, `run_sandbox_tests` | Yes, plus the git half in `hotfix_git.py`, the file and process half in `hotfix_io.py`, the pure half in `hotfix_support.py`, and the child in `sandbox_runner.py` |

Outside `backend/app/`: `backend/scripts/` (48 files: ingestion, fetchers, red team, audits, live `try_*` runs, `memory_decision_report.py`, `migrate_json_*.py`), `backend/tests/` (177 `test_*.py` files), `backend/docs/` (design notes), `backend/var/` (git-ignored JSON state), `backend/emergency_fixes/` (git-ignored hotfix proposals), `frontend/` (Next.js, Prisma schema and 25 migrations), `.github/workflows/` (3 files), `.github/PULL_REQUEST_TEMPLATE.md`, `render.yaml`, `BUILD_LOG.md`.

```
backend/app/
  __init__.py  (0)  package marker
  main.py  (283)  FastAPI app: routers, CORS, startup hooks, /api/health, legacy /api/chat
  agents/
    __init__.py  (0)  package marker
    base_constitution.py  (140)  Executive Constitution Clauses 0 to 15, Council Clause 17, build_system_prompt
    cao_agent.py  (371)  AI_CAO answer function (reasoning, scenarios, predictions, memory, guard)
    cao_reasoning.py  (272)  CAO structured output (reasoning chain, three scenarios) parsing
    ceo_agent.py  (30)  CEO tool surface approve_internal_document. Nothing imports it
    chat_reply.py  (91)  Vets the short conversational chat_reply so it cannot claim more than the audited response
    cmo_agent.py  (500)  AI_CMO answer function (drafts, image tool loop, authorization request)
    cmo_authorization.py  (325)  CMO authorization request (publish): shape and claim detection
    consult_context.py  (141)  Request-scoped context store for one consultation
    consult_quality_gate.py  (306)  COO quality gate of a consultation memo (code checks, then model verdict)
    consult_synthesis.py  (253)  Synthesis step of a consultation
    consultation.py  (288)  Tier 4 consultation pipeline (decompose, ask domains, synthesize, COO gate)
    coo_agent.py  (375)  AI_COO answer function (operations, stress test of CAO plans)
    coo_emergency_tools.py  (166)  coo_approve_hotfix: the COO's hotfix decision (audited, fails closed)
    coo_escalation.py  (133)  Rules for when a CTO task must go to the CEO
    coo_review.py  (174)  COO review of a Safe-to-Implement task (three CEO questions)
    coo_tools.py  (698)  COO authority tools: review task, notify CEO, audit report, promote and consolidate memory, immune review
    cos_agent.py  (349)  AI_CoS conversation (founder advisor; read-only cost-report loop)
    cos_cost_tools.py  (327)  CoS cost tools: report and the two planning tools (offered); adjust budget, disable tier (offered to no model)
    council.py  (1090)  AI Executive Council protocol (multi-agent debate) and call_model
    council_governance.py  (175)  Council and consultation governance rows
    cross_validation.py  (227)  Clause 5 cross-validation between executives
    cso_agent.py  (519)  AI_CSO answer function (fish health; its own bounded loop for the memory tools and, at Tier 4, the internal knowledge tools)
    cto_agent.py  (1269)  AI_CTO answer function (tool loop, read-before-write, hotfix tools, distilled rules)
    cto_authorization.py  (224)  CTO authorization request (code change): shape and validation
    cto_code_tools.py  (313)  draft_code_fix: Qwen-Coder drafts, difflib makes the patch. Not wired into cto_agent
    cto_emergency_tools.py  (931)  CTO emergency tools: emergency_fetch, propose_hotfix, run_sandbox_tests, create_emergency_pr, rollback_hotfix
    cto_response_validator.py  (93)  Code-level enforcement of the CTO response format
    cto_schemas.py  (18)  CTOProposalSchema (pydantic, extra fields forbidden) used by the orchestrator executor for the CTO
    cto_tools.py  (441)  CTO plan-approval, feedback and tech-literature tools
    decomposer.py  (74)  Deterministic decomposer for consultations: one sub-task per reachable domain, no model call
    diagnostics.py  (257)  CTO self-diagnosis tool (diagnose_boardroom_session)
    doc_review_tools.py  (140)  review_documentation_draft: the COO approves or rejects the CTO's documentation draft (audited, never ingests; B-073 Part 2)
    dr_aqua.py  (108)  Dr. Aqua prompt and answer (airlock mode on claude-haiku-5-5)
    dr_aqua_guards.py  (177)  Dr. Aqua guards: free memory lock, confidence parse, no 'I don't know', escalation
    exec_approval.py  (105)  Approving CAO and COO recommendations; ceo_gate
    exec_checks.py  (188)  Code-written self-checks and read-before-write for CAO, COO, CMO
    exec_diagnostics.py  (177)  Read-only self-diagnosis tools for CAO, COO, CMO
    exec_requests.py  (162)  CAO and COO recommendation request; CEO-only sensitivity rules
    exec_retrieval.py  (166)  CAO, COO, CMO tuned retrieval arguments, cited ratio and numbers-only retrieval record (B-071 Part 2, flag-gated)
    exec_tools.py  (543)  CAO, COO, CMO read-only tools and the shared tool loop
    execution_plan.py  (238)  Execution plan (branch, files, PR) validation; protected paths
    gatekeeper.py  (49)  Haiku YES or NO aquaculture topic check
    guard_rules.py  (106)  Patterns behind the language guard
    hotfix_git.py  (231)  Git half of the emergency workflow (worktree, branch, push, PR, revert)
    hotfix_io.py  (296)  File and process half of hotfixes (sandbox copy, time-limited test run)
    hotfix_support.py  (411)  Pure half of hotfixes: allowed paths, core-infrastructure list, diff, secret check
    image_tool.py  (211)  CMO generate_image (OpenAI image model, Vercel Blob)
    internal_rag_tools.py  (318)  Walled Garden tools per role (query, propose, review, validate, approve)
    knowledge_queue.py  (180)  manage_fetch_queue tool (COO as information officer)
    language_guard.py  (258)  Language guard: removes hand-offs and offers to work later
    llm_cache.py  (171)  Anthropic prompt cache wrapper; the call every specialist request passes through
    memory_tools.py  (642)  save_memory and search_memory (ExecutiveMemory plus Pinecone)
    model_tiers.py  (43)  haiku, sonnet, opus tier to model id (env-overridable allow-list)
    specialist_debug.py  one [CAO/COO/CMO/CSO DEBUG] line per model call (stop_reason, usage, thinking_tokens): logging only (1.25, B-099)
    operational_approval.py  (157)  COO_AUTO_APPROVAL switch and COO-led routing
    plain_summary.py  (99)  Plain-language summary of an authorization request
    plan_checks.py  (183)  CTO self-check of a plan
    prediction_tools.py  (342)  record_prediction tool (CAO, COO; enterprise, consultation, internal)
    registry.py  (116)  LIVE roster: AgentSpec per agent (key env, answer path, min_tier, cost, caps)
    safe_to_implement.py  (148)  Code classifier for tasks the COO may approve under delegation
    sandbox_runner.py  (274)  Child side of the hotfix sandbox (behavioural guard, not a kernel sandbox)
    tier4_routing.py  (102)  ENABLE_TIER4_ROUTING: qwen4-max or Opus for one consultation
    tools.py  (518)  Tool router: opens pull requests, never merges (doc_sync: the one narrow branch and size exception of the documentation automator)
    database/
      __init__.py  (0)  empty package
      utils/
        __init__.py  (0)  empty package
  api/
    __init__.py  (1)  package marker
    audit_logs.py  (123)  GET /api/audit-logs
    authorization.py  (244)  Approve or reject an authorization request; may open a PR, never merges
    feedback.py  (135)  POST /api/feedback: a user's thumbs up or down on one answer (Law 7)
    boardroom.py  (494)  Boardroom: async jobs, pre-launch cost check, COO gate, tier-based delivery (consultation at once, internal after the CEO)
    cao.py  (178)  POST /api/cao
    ceo_notifications.py  (61)  GET and mark-read of the CEO's notifications
    cmo.py  (124)  POST /api/cmo
    consult.py  (46)  POST /api/orchestrate/consult
    coo.py  (88)  POST /api/coo
    coo_decisions.py  (77)  GET /api/coo-decisions
    cos.py  (251)  POST /api/cos: founder advisor; escalates an enterprise plan to a full run, hands a consultation plan to the boardroom
    cos_gateway.py  (237)  Gateway from direct endpoints to the Chief of Staff (plan only), timeout, cos_degraded audit, `immune_blocked` (the immune screen of the six executive endpoints)
    council.py  (169)  POST and GET /api/council
    council_sessions.py  (69)  GET /api/council/sessions
    cross_check.py  (55)  POST /api/agents/cross-check
    cso.py  (154)  POST /api/cso
    cso_outcomes.py  (163)  POST /api/cso/upload_outcome: CEO feeds measured farm outcomes (FarmRecord rows) that settle predictions
    cso_upload.py  (74)  POST /api/cso/upload: CEO hands a document, which becomes a proposal
    cto.py  (237)  POST /api/cto (internal only; Chief of Staff pilot)
    documents.py  (236)  POST /api/documents/read
    donations.py  (208)  POST /api/donations/negative
    dr_aqua.py  (245)  POST /api/dr_aqua: public airlock, server-side tier, rate limit
    fetch_orchestration.py  (70)  POST /api/fetch-orchestration/run and GET /coverage
    founder_console.py  (286)  Founder console read-only feed
    memory.py  (117)  Memory review: /held (admin), /probation and /promote (CEO)
    operations.py  (37)  GET /api/operations/summary
    orchestrate.py  (60)  POST /api/orchestrate/execute
    webhooks.py  (62)  POST /api/webhooks/github: signed GitHub webhook of the documentation automator (flag-gated, B-073)
    security.py  (229)  Key checks (require_*_key, including the studio's), actor header, kill-switch gate require_agent_active
    studio.py  (151)  POST /api/studio/generate-report, GET /api/studio/reports/{id}[/download/{fmt}]: DeepAqua Studio (off by default)
    admin/
      __init__.py  (1)  package marker
      audit.py  (72)  GET /api/admin/audit (AdminAuditLog, redacted details)
      common.py  (58)  Shared pieces of the admin read endpoints
      conflicts.py  (95)  GET /api/admin/conflicts
      emotional_memory.py  (59)  GET /api/admin/emotional-memory/{user_id}
      escalations.py  (94)  GET /api/admin/escalations
      immune.py  (46)  GET /api/admin/immune-stats
      ingestion.py  (119)  Sustainable fetcher trigger and stats
      predictions.py  (40)  GET /api/admin/prediction-stats
      scenarios.py  (95)  GET /api/admin/scenarios
      token_ledger.py  (97)  GET /api/admin/token-ledger (flat per-call cost)
      agents/
        __init__.py  (1)  package marker
        kill.py  (93)  POST kill and restore an agent
        reset.py  (53)  POST reset an agent's conversation buffer
        status.py  (79)  GET /api/admin/agents/status
  data/
    __init__.py  (0)  package marker
    data_collection.py  (54)  Negative-donation schema (pydantic), automated_screener and signature
  governance/
    __init__.py  (0)  package marker
    admin_store.py  (509)  Mission Control queries; DETAIL_KEYS allow-list for audit details
    audit.py  (333)  AgentAuditLog and AgentState writes (Clause 6); executionMeta
    audit_report.py  (150)  The COO's audit report
    ceo_notifications.py  (151)  CEO notifications for critical decisions
    claude_client.py  (152)  Immune tier 3: one Claude Haiku judgment, fallback SAFE 0.5
    conflict_audit.py  (83)  Audit trail for cross-agent conflicts
    conscious_audit.py  (71)  Audit trail for the Conscious Layer
    console_store.py  (83)  Founder console database reads
    coo_governance.py  (41)  evaluate_negative_donation: COO scoring and payout rule for the negative-donation flow
    cost_governance.py  (282)  In-memory spend ledger, budgets and off switch for the immune tiers
    council_store.py  (191)  CouncilSessionLog and CouncilTurnLog access
    db.py  (194)  pg8000 access, boot guard (D4), run and transaction helpers
    donation_store.py  (178)  Negative-donation staging and payout ledger writes
    emotional_memory_store.py  (158)  Per-user emotional memory counts (no message text)
    farm_outcome_store.py  (116)  The one WRITER of FarmRecord: outcome rows plus their audit row in one transaction
    feedback_store.py  (90)  The UserFeedback table: one row per rated answer, ownership and one-per-answer in one statement
    farm_records.py  (89)  Read-only role-scoped access to FarmRecord
    fetch_queue.py  (218)  The COO's fetch queue
    gaussian_state_store.py  (307)  GaussianState and GaussianHarvestState reads and writes, safe wrapper with cache and failure cooldown (B-071)
    graphify_safeguards.py  (158)  Egress safeguard: checks Graphify commands so company code never leaves the machine
    immune_guardrails.py  (245)  Immune system: injection check, output validation, spend meter
    immune_normalize.py  (163)  Text normalisation (look-alikes, leetspeak, base64) and extra strong rules
    immune_review.py  (135)  Immune oversight read side for the COO
    immune_routing.py  (270)  Which messages reach which immune tier (Qwen, Claude, Haiku)
    immune_threshold_tuner.py  (187)  Adaptive confidence thresholds for immune tiers 2 and 3 (Welford statistics, fixed step; was routing_optimizer.py)
    ingestion_audit_store.py  (96)  IngestionAudit reads and writes
    internal_rag_access.py  (50)  Access control for the internal RAG (tier 4 only)
    internal_rag_approval.py  (313)  Walled Garden approval workflow (in-memory proposals)
    internal_rag_ingestor.py  (208)  Century Internal RAG ingestion and query (Pinecone namespace)
    kill_switch.py  (238)  Kill, restore and reset an agent (Clause 15)
    learned_state_store.py  (120)  MemoryRule and SourceReliability reads and writes (PR #94)
    operations_log.py  (178)  COO operations log and the Operations Summary for the CEO (operational_review on the audit row)
    prediction_store.py  (255)  Prediction table reads and writes
    qwen_client.py  (518)  Qwen clients: routing screen, coder, qwen4-max; breaker and spend caps
    rate_limit.py  (135)  Sliding-window limiters (cross-check pairs, Dr. Aqua)
    red_team_prompts.py  (138)  38 adversarial and benign prompts for the red teamer
    routing_audit.py  (257)  Audit rows for routing tiers, thresholds, tier 4, internal RAG
    routing_optimizer.py  (11)  Backward-compatibility shim: re-exports immune_threshold_tuner.py (old imports keep working)
    scenario_audit.py  (69)  Audit trail for scenario runs
    scoring.py  (127)  Automatic constitutional score (1 to 100)
    strategic_framework.py  (141)  Looks up curated Sun Tzu and Mohist principles (strategic_principles namespace) by meaning
    strategy_store.py  (261)  ApprovedStrategies: the learning loop's memory
    task_events.py  (110)  Automatic audit trail of an executive task's life (plan_submitted, coo_decision, ...)
    tech_literature_ingest.py  (399)  Tech literature source fetchers and Haiku processing
    tech_literature_store.py  (237)  Pinecone store for tech literature
    tier4_classifier.py  (352)  Tier 4 complexity classifier (qwen4-max or Opus) and Opus price
    tone_polisher.py  (320)  Universal tone polisher (one Haiku call per answer, flag-gated)
  memory/
    __init__.py  (0)  package marker
    controller.py  (1238)  DEFINITIVE executives' memory controller (code default shadow, render.yaml enforce): read and write gates, salience, confidence, review
    handles.py  (52)  Citation handles [M#] for epistemic memory
  models/
    __init__.py  (0)  package marker
    conflict.py  (63)  Conflict records
    conscious.py  (56)  Conscious Layer records
    donation.py  (132)  Negative-donation staging record and payout rules
    ingestion_audit.py  (61)  IngestionAudit record
    prediction.py  (75)  Prediction record
    scenario.py  (119)  Scenario modelling records
    tech_literature.py  (29)  Tech literature record
  orchestration/
    __init__.py  (0)  package marker
    auto_approval_rules.py  (131)  Auto-approval rules for a COO gate rejection: major versus minor violations, fail closed, flag-gated (8.8, 1.27)
    agent_registry.py  (112)  Router's agent table (capabilities, default model, max_tier, cost_weight, tools); the tier ladder comes from shared/constants.py
    chief_of_staff.py  (1072)  THE orchestrator: orchestrate_request (classify, route, limit, optimize, gate memory, execute, synthesize)
    conflict_detector.py  (359)  Cross-agent epistemic conflict detection (flag-gated)
    conscious_layer.py  (140)  Conscious Layer coordinator (sentiment, tone, feedback)
    coverage_tracker.py  (156)  Counts documents per knowledge domain (IngestedSource), finds under-served domains
    domain_registry.py  (357)  The seven fetch domains and the curated sources trusted for each
    epistemic_tagger.py  (141)  Tags a fetched URL with source kind and reliability (pure code)
    feedback_tracker.py  (61)  Detects thanks or wrong in the next message (phrases, no model)
    fetch_orchestrator.py  (467)  Fetch orchestrator (daily cycle, full sweep)
    fetch_scheduler.py  (124)  48-hour fetch job started from main.py
    gaussian_optimizer.py  (441)  Tunes RAG and memory parameters per tier and query type (state in backend/var, or Postgres with ENABLE_GAUSSIAN_RAG_OPTIMIZATION)
    internal_knowledge.py  (91)  Internal RAG context for tier-4 agents
    llm_executor.py  (442)  Orchestrator LLM loop, kill-switch read, THINKING_BY_TIER
    memory_controller.py  (856)  Policy layer over memory/controller.py: write gate, rules, predictions, source weights
    doc_automator.py  (570)  Documentation automator Parts 1 to 3: signature check, merged-PR filter, CTO draft pipeline, COO review, GitOps step, audit rows (B-073, flag-gated)
    doc_gitops.py  (282)  Documentation automator Part 3: apply additions to the real files, branch docs/auto-sync-pr-<n>, commits, pull request (through agents/tools.py; never merges)
    doc_proposal_store.py  (174)  In-memory store of the CTO's documentation drafts (separate from the Internal RAG; never ingests)
    optimization_engine.py  (1162)  24-hour learning job, ParamStore, PgParamStore, constraint tightening, effective_optimized_tiers
    orchestration_ledger.py  (406)  Per-run cost ledger, per-sub-task rows, plan estimate and PRICING table
    orchestrator_agent.py  (494)  Orchestrator V1.1 (keyword classifier) used by consultation and executor; re-exports TIER_HIERARCHY and normalize_tier from shared/constants.py
    parallel_executor.py  (412)  Parallel execution of decomposed sub-tasks
    proposal_automator.py  (90)  Background COO routing of Walled Garden proposals
    rag_retriever.py  (149)  Curated platform-architecture RAG (Pinecone namespace platform_architecture)
    scenario_modeler.py  (543)  Monte Carlo what-if modelling (flag-gated)
    sentiment_detector.py  (150)  Haiku sentiment classifier (flag-gated)
    shared_context.py  (240)  Per-user, per-run whiteboard
    strategic_layer.py  (139)  Strategic principles and tone polisher wiring (flag-gated)
    boardroom_memory.py  (250)  Boardroom sub-task memory read: the user's tier, recalled notes with confidence, learned source caution; read-only, flag-gated (8.10, 1.32)
    jit_context.py  (193)  JIT literature in the agent context: confidence gate, the tool call, the marked block, the notes (8.24, 1.47)
    novelty_protocol.py  (368)  Agent-level novelty protocol: two-key detection, the framing, the confidence ceiling, the audit (8.9, 1.31)
    synthesizer.py  (336)  One-call synthesis with code-built confidence and a checked trade-off table
    tone_adjuster.py  (100)  Tone block appended to executive prompts
  prompts/
    __init__.py  (0)  package marker
    cao_prompt.py  (140)  CAO system prompt
    chat_style.py  (179)  Chat reply prompts for the executives
    cmo_prompt.py  (155)  CMO system prompt
    communication_protocol.py  (103)  Shared human-touch protocol and zero-friction text
    consult_prompts.py  (33)  Consultation sub-task prompts
    coo_prompt.py  (164)  COO system prompt
    cos_prompt.py  (42)  CoS system prompt
    council_prompts.py  (121)  Council turn prompts
    cso_prompt.py  (115)  CSO system prompt
    cto_prompt.py  (239)  CTO system prompt
    exec_tools_prompt.py  (94)  Prompt text for the executives' read tools
    persona.py  (288)  Shared voice and scope directives; CTO engineer prompt
    response_style.py  (99)  Balanced conversational style block
    role_protocols.py  (64)  Communication protocol and zero friction for CAO, COO, CMO
  rag/
    __init__.py  (12)  package marker
    document_processor.py  (461)  Document processing and chunking
    embeddings.py  (89)  OpenAI text-embedding-3-small
    ingestion.py  (84)  End-to-end ingestion for the CLI scripts
    knowledge_retriever.py  (430)  Per-agent retrieval from knowledge_base with agent_access_list; dynamic top_k, floor and excerpt cap per tier and query type (B-088)
    retrieval.py  (203)  Retrieval for the CAO
    vector_db.py  (227)  Pinecone store
    web_ingest.py  (228)  ingest_to_rag: put one public web page into the knowledge base (only the COO's fetch queue calls it)
    web_search.py  (144)  Tavily search with Wikipedia fallback
  studio/
    __init__.py  (1)  DeepAqua Studio package note
    common.py  (95)  switches, ids, prompt-data fencing
    llm.py  (62)  the one Sonnet call, recorded on the ledger
    audit.py  (40)  AdminAuditLog rows, actor ai_studio
    cost.py  (62)  pre-launch estimate and the per-chapter budget stop
    report_types.py  (61)  the four report types and their standard outlines
    outline_schema.py  (101)  the planner's prompt and the validator
    document_planner.py  (41)  phase 1: the outline
    chapter_prompt.py  (75)  the chapter writer's prompt and helpers
    chapter_generator.py  (50)  phase 2: one chapter, one call
    chapter_loop.py  (41)  the chapters in order, saved and audited one by one
    asset_data.py  (107)  finds tables and number lists in the boardroom report
    asset_render.py  (70)  matplotlib charts and pandas tables
    asset_generator.py  (86)  phase 3: assets from the source's own data
    markdown_blocks.py  (97)  the markdown reader both file builders share
    template.py  (51)  brand, styles and cover fields
    docx_builder.py  (207)  the Word file
    pdf_builder.py  (204)  the PDF (ReportLab, DejaVu fonts)
    document_assembler.py  (81)  phase 4: saves files and builds both formats
    report_delivery.py  (65)  phase 5: completion, failure, links, audit
    report_storage.py  (123)  the report folder and the job record
    registry.py  (38)  the in-memory job registry
    pipeline.py  (71)  phases 1 to 4 under one ledger
    report_templates/  styles.json and default_cover.md
  shared/
    __init__.py  (0)  package marker
    constants.py  (35)  TIER_HIERARCHY: the one tier ladder (consultation above enterprise), TIERS, normalize_tier, tier_level
    utils.py  (30)  naive_utc: datetime or ISO text as naive UTC (replaced three private copies)
```

Sources: a walk of `backend/app/` (252 files) checked against `docs` of each module, `backend/scripts/`, `backend/tests/`, `.github/workflows/`, `render.yaml`, `git show origin/main~1` (the pre-PR #94 line counts), Doctrine Appendix B.

## 14. What's Built / What's Next

References are PR numbers and short hashes from `git log origin/main` (squash merges end in `(#NN)`; dates are commit dates). Every hash below was looked up with `git log`.

### 14.1 ✅ Live features (merged to `main`)

| Feature | Reference | State |
|---|---|---|
| Memory Controller prerequisites: user-tier plumbing, CEO probation review path, learned state in Postgres, CTO event-loop protection | PR #94 (`4de48cb`, Dec 18) | Merged. Production ran `MEMORY_CONTROLLER_MODE=shadow` at merge time (see 14.2 for B-005). The `MemoryRule` and `SourceReliability` migration is NOT confirmed applied to production (`TODO: verify`) |
| Orchestration ledger priced per million tokens (Haiku 0.10 / 0.50, Sonnet 2.00 / 10.00) | PR #93 (`ab1187e`, Dec 18) | Merged. `ENABLE_ORCHESTRATION_COST_TRACKING` off |
| Orchestration cost tracking: per-run ledger, `orchestration_plan` audit row, CoS cost-report loop | PR #92 (`b439540`, Dec 18) | Merged. Off by default, not in `render.yaml` |
| Proposal Automator, COO-only, with the decision logged | PR #83 (`3aaede0`), runtime fixes #84 to #87, tool instruction and decision log #89 to #91 (Dec 17) | Merged. `PROPOSAL_AUTOMATOR_ENABLED` is not in `render.yaml`; whether it runs in production: `TODO: verify` |
| Walled Garden governance and Century Internal RAG; hybrid immune routing (Qwen, Claude, optimizer, cost governance) | PR #77 (`93751db`, Dec 15) | Merged. Immune tiers off by default in code; since `d6b4ece` `render.yaml` declares the master `true` and Qwen and Claude `false` (section 7) |
| Human-touch communication, CAO statutory obligations, audience-aware delivery | PR #78, #79, #80 (Dec 16) | Merged |
| Audit-verified build status and live verification notes (docs) | PR #81, #82, #88 (Dec 17) | Merged |
| Conscious Layer, COO immune oversight, light immune system, scenario modelling, conflict detection, CTO emergency response, Cyber Defender | merge commits for PR #75 (`7c466b2`, Dec 12) and PR #76 (`3519178`, Dec 13) | Merged. Every flag off by default in code (the immune master switch is now declared `true` in `render.yaml`, section 7) |
| Immune screen on the six executive endpoints (`cos_gateway.immune_blocked`); baseline flags declared in `render.yaml` | `9b68a7d`, `d6b4ece` (Dec 22, branch `feat/immune-system-screening`) | On a branch, NOT merged to `main` when this row was written. Live only after merge and deploy AND with `ENABLE_IMMUNE_SYSTEM` on (dashboard: `TODO: verify`). Fails open |
| Chief of Staff orchestration layer enabled in production (CAO, COO, CMO, CSO, CTO endpoints) | `df3805d` (Dec 11) | Live. Master and four endpoint flags `true`; Dr. Aqua flag `false` |
| Optimizer 24 h learning job scheduled | `a3f4846` (Dec 12) | `ORCHESTRATION_OPTIMIZER_SCHEDULE` is `true` in `render.yaml` |
| Predictions in Postgres (replacing the ephemeral JSON file) | `a34bf56` (Dec 12) | Merged. Production `Prediction` migration: `TODO: verify` |
| 10-day scheduled fetcher; COO prioritizer in the sustainable fetcher | `aa05280`, `94d0a59` (Dec 11) | Cron job `caip-sustainable-fetcher` in `render.yaml` |
| Dr. Aqua airlock (server tier, rate limit, Haiku only) | `f0d1ac2` (Dec 9) | Merged |
| Boardroom execution path (dual key, COO quality gate, CEO approval) | `172dd06` (Dec 9) | Merged. Since 1.22 the CEO step applies to INTERNAL callers only (section 5.8) |
| CSO agent | `08c3b12` (Dec 5) | Merged |
| Memory controller in shadow mode, `promote_memory`, decision report | `d6a55d4` (Dec 3) | Merged. Shadow only until B-005 (section 14.2) |
| AI Executive Council protocol | `226f9ba` (Nov 10) | Merged |

### 14.2 🚧 In progress or built but gated off

| Item | Why it is not live | Next step |
|---|---|---|
| `MEMORY_CONTROLLER_MODE=enforce` | Set to `enforce` in `render.yaml` (both services) by the B-005 pull request; reaches a running service only if Render applies `render.yaml` to it (`TODO: verify`, owner-only), otherwise set it in the dashboard. The owner states the migrations are applied and shadow was monitored (`TODO: verify`, owner-only). `INTERNAL_CEO_KEY` in Render is not confirmed | After the merge, run B-069: read `scripts/memory_decision_report.py --days 7` and `GET /api/memory/probation` for a week, confirm `INTERNAL_CEO_KEY` is set, keep or retune the thresholds. Roll back with `MEMORY_CONTROLLER_MODE=shadow` |
| Immune system: Qwen (Tier 2) and Claude (Tier 3) | Declared `false` in `render.yaml`. The baseline (`ENABLE_IMMUNE_SYSTEM=true`, Tier 1 regex + Tier 4 Haiku fail-safe) is declared ON and, the owner states, set in the production dashboard (`TODO: verify`, B-067). Blocker for Tier 2: Qwen base URL, model id and prices unverified (B-017). `EXPECTED_TOKENS` uncalibrated. Fails open (B-063) | Verify the Qwen config, enable Qwen in staging, run the red team, record the numbers. Tier 3 only after Tier 2 |
| Conflict detection, scenario modelling, conscious layer, strategic layer | Flags off, and since 1.20 declared `false` in `render.yaml` on both services | In STAGING first: turn on one at a time, ask one boardroom question, read the result (section 5.6), then production |
| Orchestration cost tracking in production, and the boardroom pre-launch cost check | Flag off (declared `false` since 1.20; the check refuses nothing while it is off). Opus is priced at Sonnet rates (understated by half). Since 1.18 the flag also turns on the `plan_created` row, the per-sub-task ledger rows and the CoS planning tools (section 10.5), proven only on scripted models and a fake connection | Add `claude-opus-5-5` to `PRICING`, set the flag in STAGING, run one multi-agent query and check the `cost` key and the audit rows (`plan_created`, `orchestration_plan`, `boardroom_cost_estimate`) in SQL, and confirm a deliberately tiny `BOARDROOM_MAX_COST` is refused with 402. Owner decisions in section 10.5 (fail closed on a failed plan audit, a hard budget ceiling) |
| `COO_AUTO_APPROVAL` | Shipped `off`. While off the COO cannot approve or reject a task or a hotfix | Owner decision |
| Dr. Aqua through the Chief of Staff | `ENABLE_CHIEF_OF_STAFF_DR_AQUA=false` by decision | Enable after observing the internal endpoints |
| Epistemic and predictive memory for end users | Policy rows have no end-user call site. The CEO can now upload outcomes (`POST /api/cso/upload_outcome`, section 6.5), but none has been uploaded and nothing sends them automatically | Wire the policy; upload real outcomes (B-010); IoT intake is B-052 |
| Gaussian optimizer state, `rag_config`, `memory_config` | In Postgres only with `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` on (B-071, migration `20261219120000_add_gaussian_rag_state`, section 5.5). Flag off: JSON on ephemeral disk (`backend/var/`), lost on a free-plan redeploy. `constraints` is still JSON only | Apply the migration, turn the flag on in staging first. `constraints` stays on B-020 |
| Audited Documentation Automator, Parts 1 to 3 | Built, OFF (`ENABLE_DOC_AUTOMATOR`, section 8.7, B-073): a signed GitHub webhook starts a CTO draft of `SYSTEM_MANUAL.md` and `docs/BACKLOG.md` updates after a merged PR; the COO approves or rejects it with `review_documentation_draft`; an approved draft becomes a branch `docs/auto-sync-pr-<n>`, a commit per document and a pull request, with the audit row `doc_update_committed`. A rejection or any GitOps failure stops the run, and a person merges the pull request. Proven only on a scripted model, a fake GitHub and an in-memory audit log | Joe: give `GITHUB_PAT` Contents and Pull requests read/write, set `GITHUB_WEBHOOK_SECRET`, add the webhook in GitHub (pull_request events, JSON), switch the flag on in STAGING first, and watch whether the real COO calls the tool (`coo_no_decision` in the log if not) and whether a real PR produces a clean documentation PR (B-073 stays open until it does) |
| Optimizer learning | `chief_of_staff._optimize` applies learned limits only for Enterprise and Consultation (`optimization_engine.OPTIMIZATION_TIERS`); the 2026-12-16 audit found no tuned entry can be created from real traffic yet (it said only the CTO writes tuning and its tier is excluded). Checked 2026-12-19 on `e8dcac3`: still true with the flag off. With `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` on, `internal` is tuned too and the CAO, COO and CMO use the tuned `top_k` and threshold and write a numbers-only retrieval record with a cited-ratio signal (section 5.5, Part 2, `agents/exec_retrieval.py`). Flag off, they write none, as before. `read_knowledge_base` is not tuned. Part 2 is proven only on a scripted model | Joe: apply the migration, turn the flag on in staging, check `GaussianState` fills from real traffic. Whether to tune model-initiated retrieval tools is B-072 |
| Full test-suite failures | 58 failures and 4 errors in the last full run, not traced | Trace them; isolate the API key in the flaky tests |

### 14.3 📋 Backlog

| Item | Source |
|---|---|
| A "digital twin" built on per-user episodic memory (the `ExecutiveMemory.ownerId` isolation itself is built, B-054; the twin and per-user rule distillation are not) | SaaS Brief 3.2, Doctrine 7.3 |
| HTTP path for the CEO's final approval of a high-sensitivity document (`ceo_agent.py` is unreachable) | Doctrine 4.5, `agents/ceo_agent.py` |
| CAO automation in the proposal automator (Phase 2); atomic claim of a proposal (two instances can double-route) | `proposal_automator.py`, Doctrine Review S7 |
| Persist the proposal store (`_PROPOSALS` is in memory) | `governance/internal_rag_approval.py` |
| Add `orchestration_plan` to `admin_store.DETAIL_KEYS` so its cost shows in `GET /api/admin/audit` | Section 10.4 |
| Wrap `main.py::_start_optimization_job` in `try/except`; configure logging once at startup | Sections 1 (Law 6) and 12.6 |
| Persist immune thresholds and statistics (reset on restart) | `governance/immune_threshold_tuner.py` |
| Decide fail-closed versus a degraded mode when the immune screen cannot run | Doctrine Review D4 |
| Route fetched web content through COO review, or record it as an exception to Law 5 | Doctrine Review C4 |
| Screen what is still unscreened (`/api/dr_aqua`, `/api/cto`, `/api/orchestrate/*`, `/api/council`) and the history and context of every endpoint | Section 7.4 |
| Sync the ledger to `cost_governance`, or decide not to | Section 10.2 |
| Subscription billing, mobile app, third-party API, white label, multi-language, IoT, voice, VIM, 5 to 10 year forecasts | SaaS Brief 7, Doctrine Appendix A |
| Apply the `Prediction` and PR #94 migrations to production and confirm | Owner-only |
| Schedule the red team, dependency scan and secret audit (all run by hand) | Section 7.1 |
| Add a `.gitattributes` for line endings (the PR template now exists: section 15) | Doctrine Review (nice to have) |
| Enforce documentation updates in CI, not only in a checklist (B-068) | Section 15.5, `docs/BACKLOG.md` |

### 14.4 Open design decisions (owner)

Taken from the Doctrine Review; none is decided in code.

| # | Decision | Where the code stands today |
|---|---|---|
| D1 | Who signs off deploys: COO, a human, or both | A person always merges; the COO's authority tools are off |
| D2 | Which memory controller stays | `memory/controller.py` is definitive (this manual treats it so); the orchestration module is its policy layer. Not merged |
| D3 | How much the COO reviews | The COO reviews consultation memos and delegated tasks, not every answer |
| D4 | What happens when the immune screen cannot run | Fails open for Haiku errors |
| D5 | Whether anything learned from one farm may help another | Rules are per owner; only the pool owner has data |
| D6 | When a human vet or biologist must step in | The CAO states notifiable disease and statutory duties plainly (`prompts/role_protocols.py`); no escalation rule beyond the CEO-only triggers |

### 14.5 Maintaining this manual

- Update this file in the same PR as the change, and add a line to the changelog. The full rule, with what to update for each kind of change, is section 15.
- When a section cites a file or function, re-check it with a search before editing the claim. Mark anything you cannot check `TODO: verify`.
- Keep the file under 3000 lines (it is about 1,000 today). If it grows past that, move sections 12 and 13 to `SYSTEM_MANUAL_APPENDIX.md`.
- Never add a secret, a database URL or a key. Names, defaults and purposes only.
- Update "Last-Verified Commit" in section 0 only after re-verifying the sections that changed.

Sources for section 14: `git log origin/main` (hashes, dates, PR numbers), `render.yaml`, `backend/.env.example`, the 2026-12-16 audit notes carried over from the previous `PROJECT_CONTEXT.md`, Doctrine Appendix A and the Doctrine Review.

## 15. Documentation Governance (MANDATORY)

### 15.1 The rule

- A change and its documentation ship in the SAME pull request. Not a follow-up.
- Two files are kept in step with the code: this manual (how the system works now) and `docs/BACKLOG.md` (what to build next).
- Why it matters in this repository: agents read this file at run time. The CMO's brand-rule lookup (`agents/exec_tools.py::BRAND_RULE_FILES`) and the hotfix sandbox copy list (`agents/hotfix_io.py::COPY_FILES`) both name `SYSTEM_MANUAL.md`. A stale manual changes what they do.
- Precedence is unchanged (section 0): code, then this manual, then the Doctrine. A manual that disagrees with the code is a bug in the manual.

### 15.2 What to update

| If the PR does this | Update |
|---|---|
| Adds, renames or removes an agent, tool or endpoint | Section 3, section 13 (file map), and the section for the area |
| Changes memory, immune system or orchestration logic | Sections 5, 6 or 7 |
| Adds or changes an environment variable or flag | Section 9, plus `render.yaml` (both services) and `backend/.env.example` |
| Changes cost logic, prices or budgets | Section 10 |
| Changes approvals, authorization or a kill switch | Section 8 and section 11.5 |
| Changes CI, deploy or branch rules | Section 11 |
| Adds, moves or deletes a file under `backend/app/` | Section 13 |
| Finishes, adds or re-ranks a task | `docs/BACKLOG.md` (tick the item with the PR number, or add a new id, or change the priority) and section 14 |
| Any of the above | A changelog line in the file you changed (the manual's table, the backlog's list) |

### 15.3 The checklist

- The checklist is `.github/PULL_REQUEST_TEMPLATE.md`. GitHub pre-fills it into the body of every new pull request.
- Three boxes apply to a code change: the manual updated, the backlog updated, no drift.
- A documentation-only PR checks one box: the manual or the backlog was the only file changed.
- A bug fix with no architectural change checks one box and says in the PR description why no update is needed.
- Failure to update documentation when required is a blocking issue. A reviewer does not approve until it is fixed.

### 15.4 Checking for drift

Run these before ticking "no documentation drift". Each cited item must still exist.

| Check | How |
|---|---|
| A cited file path exists | `git ls-files <path>` prints it |
| A cited function or class exists | `git grep -n "def <name>" -- backend/app` (or `class <name>`) |
| A cited environment variable is still read | `git grep -n "<NAME>" -- backend/app render.yaml backend/.env.example` |
| A count in the manual (files, tests, migrations) is still right | Recount it, or change the sentence so it carries no number |
| A claim you cannot check from the repository | Mark it `TODO: verify`. Do not guess |

- Update "Last-Verified Commit" in section 0 only after re-verifying every section the PR changed (section 14.5).
- No secret, database URL or key goes into either file. Names, defaults and purposes only.

### 15.5 Limits of this rule today

- The template is a checklist, not a gate. Nothing in CI fails a code PR that leaves the manual unchanged (`.github/workflows/pr-check.yml` runs only the frontend lint and build, section 11.2). Tracked as B-068 in `docs/BACKLOG.md`.
- Whether branch protection requires a review before merge is owner-only (`TODO: verify`, section 11.1). The "blocking issue" rule depends on the reviewer until it is.
- `.github/` is on the agents' protected-path list (`agents/execution_plan.py::PROTECTED_PREFIXES`). An in-app agent cannot edit the template. A person changes it.
- The template does not apply to a direct push. A direct push to `main` is rejected (section 11.1).

Sources for section 15: `.github/PULL_REQUEST_TEMPLATE.md`, `agents/exec_tools.py`, `agents/hotfix_io.py`, `agents/execution_plan.py`, `.github/workflows/pr-check.yml`, sections 0.3, 11 and 14.5 of this manual.

---

## Changelog

Newest first. One line per change to THIS manual. Add a line in the same PR as the change it records.

| Date | Version | Verified at | Change |
|---|---|---|---|
| 2027-01-02 | 1.53 | branch `feat/user-feedback` (hash `TODO: verify` after merge) | End-user feedback (new section 6.11, Law 7). New `POST /api/feedback` (`app/api/feedback.py`): an end user's thumbs up or down on one answer, gated by the existing `INTERNAL_CAO_KEY` plus `X-User-Id` (no new variable). `run_id` is the answer's `audit_id`; the answer must be the caller's own (404 otherwise, the same as a missing one); a second rating of the same answer is 409. New table `UserFeedback` and enum `FeedbackRating` (migration `20270102130000_add_user_feedback`, additive, `runId` UNIQUE, no foreign key), written by `app/governance/feedback_store.py` in one `INSERT ... ON CONFLICT DO NOTHING` transaction, so a race has one winner. New `memory/controller.calibrate_for_user_feedback`: after the 201 is sent (a background task) it moves the `calibrationScore` of the memories that bear on the question by +1 or -1 (the shared pool and the rater's own only, never another user's) under the actor `user_feedback`, and saves a comment of 10 or more characters as a memory of the user's own. `calibrate_for_audit` (the CEO path) and every existing route are unchanged. Nothing calls the route yet and no frontend was changed; migration not yet applied anywhere. New `tests/test_feedback.py` (59, of which 16 need the LOCAL database) |
| 2027-01-02 | 1.52 | branch `feat/exporter-observability` (hash `TODO: verify` after merge) | Trajectory Exporter observability (section 1.3, new bullet "Is it on?"). New read-only route `GET /api/internal/exporter_status` (`app/api/exporter_status.py`, `INTERNAL_ADMIN_KEY`) reporting the live switch, the raw setting, the sink, the threshold, the thinking effort and the counters, with no secret and no text; `trajectory_capture.status()`, `startup_line()` and `peek_exporter()`; one boot line printed by `app/main.py` (ENABLED, DISABLED with the reason, or UNKNOWN). Reason: a deployed exporter could only be checked by inferring from the `thinking_sent=` log line. New `tests/test_exporter_status.py` (23 tests). No behaviour of the exporter changed; no flag changed; nothing enabled. |
| 2027-01-02 | 1.51 | branch `feat/trajectory-exporter` (hash `TODO: verify` after merge) | Trajectory Exporter, version 2 (section 1.3 rewritten). (1) `<thinking>` capture: the assistant turn is `<thinking>reasoning</thinking>` + blank line + `Final answer: ...` when there is reasoning; the reasoning is the model's own thinking blocks (new `orchestration/trajectory_run.py`, a collector fed by `llm_cache.create`, the synthesizer, the router and the decomposer), else the answer's stated `reasoning_chain`, else none; `metadata.reasoning_source` says which. Sonnet is sent `thinking: between_tools`, which measured 0 thinking tokens, so real thinking text is rare today. (2) `TRAJECTORY_SINK` = `file` (default) / `s3` (one encrypted object per record; `S3_TRAJECTORY_BUCKET`, `AWS_*`; `boto3==1.45.11` added to `requirements.txt`) / `postgres` (new `trajectories` table: Prisma model `Trajectory` and migration `20270102120000_add_trajectories`, additive; apply it BEFORE selecting the sink). A failing sink is counted and logged by type, never seen by the caller. (3) Single-agent capture: the CAO, COO, CMO and CSO endpoints offer their answers; `metadata.run_type` is `multi-agent` or `single-agent`; extra gates for single-agent runs (no format findings, confidence stated in the text, immune screen on, no authorization request). (4) `token_count` and `cost_usd` are never null: the cost ledger, else the usage measured from the responses, else chars/4 priced as Sonnet; `metadata.cost_basis` says which. (5) Tests 63 -> 124 at this point. (6) THINKING ENABLED WHILE EXPORTING: `trajectory_run.for_capture` swaps Sonnet's `between_tools` for adaptive + `display: summarized` + `output_config.effort` medium (+2,000 `max_tokens`) ONLY while the exporter is on, on the four single-agent endpoints' specialist calls and the synthesizer (`llm_cache.create`, `synthesizer._ask_model`); `TRAJECTORY_THINKING_EFFORT` (medium/high/off). The `enabled`+`budget_tokens` form was tried against the real model and is rejected (HTTP 400). Measured cost about 1.3x per call; the increase is intentional (Law 7), the switch is the control (Law 3). `metadata.thinking_tokens` added. (7) `postgres` documented as the recommended production sink; verified live against a real PostgreSQL 16 (row written after the response returned). (8) Tests 63 -> 139. Nothing enabled; no production flag changed. |
| 2027-01-02 | 1.50 | branch `feat/trajectory-exporter` (hash `TODO: verify` after merge) | Trajectory Exporter (new section 1.3): `engine/governance/trajectory_exporter.py` (gate, redaction, non-blocking writer, JSONL sink) and `orchestration/trajectory_capture.py` (host side; uses `scripts/audit_secrets.py` patterns), called from `chief_of_staff.orchestrate_request` by `_offer_trajectory`. New switches `ENABLE_TRAJECTORY_EXPORT` (off) and `TRAJECTORY_MIN_CONFIDENCE` (0.8); optional `TRAJECTORY_EXPORT_PATH` and `TRAJECTORY_HASH_SALT`; `.env.example`, `.gitignore` and `backend/.dockerignore` updated; the Dockerfile creates `/app/training_data` for the non-root user. Captures multi-agent runs only, never a high-risk one, and exports nothing unless `ENABLE_IMMUNE_SYSTEM` was on. No `<thinking>` text, no COO approval and no token or cost figures unless cost tracking is on. Nothing enabled; no production flag changed. |
| 2027-01-02 | 1.49 | branch `refactor/engine-domain-plugin` (hash `TODO: verify` after merge) | Engine and domain plugin architecture, Phase 1 (scaffolding). New section 1.2. `backend/engine/` (portable core) and `backend/domains/` (`aquaculture`, and `ironwall_mock` as a portability test) added; aquaculture prompts, plain read-tool definitions, JIT scope and RAG namespace moved out of code into the plugin's files and loaded by `app/` at import; `backend/main.py` reads `DOMAIN` (default `aquaculture`, which still serves `app.main:app`). Dockerfile copies `engine/` and `domains/`; PyYAML added. Phase 1 only: 87 hybrid files untouched, aquaculture not yet run through the engine. |
| 2026-12-31 | 1.48 | branch `feat/jit-enable-in-render-yaml` (hash `TODO: verify` after merge) | JIT literature fetch switched ON in `render.yaml` for production `caip-backend` only (`ENABLE_JIT_FETCH="true"`; staging stays `"false"`), so a Blueprint sync no longer resets a dashboard-only value to off. Reason: a live test after a Blueprint sync found the switch back at `"false"`. The threshold is unchanged (0.6), no application code changed. `tests/test_render_yaml.py` lists the switch among the deliberate production/staging differences; `tests/test_jit_trial_scope.py` pins `true` on production and `false` on staging. Sections 8.24 and 9.4. A live run with a real paper fetch is still to be done. |
| 2026-12-30 | 1.47 | branch `feat/jit-fetch-phase-2` (hash `TODO: verify` after merge) | JIT literature fetch, Phase 2. Finalised for the internal trial (CAO and CSO only, 0.6 held, read-only and ephemeral, Haiku and Sonnet noted as placeholders for a future Qwen/DeepSeek filter; `tests/test_jit_trial_scope.py` pins the scope, the four gates and the no-write guarantee; the model's `save_memory` is withheld on a turn that carries papers). New `orchestration/jit_context.py` and `knowledge_retriever.confidence_score`; the CAO and the CSO call `jit_context.with_jit` after their library search. Under a confidence of 0.6 and for Pro or above, the Phase 1 tool is called and the papers go into the prompt after the cached prefix, marked `[JIT-FETCHED LITERATURE]`, with citation-first rules, and into the answer's sources. Free: no fetch and a note. Switch off: nothing at all. Budget, audit and the tier gate are the tool's own. No new variable. Section 8.24. New `tests/test_jit_integration.py` (49). `render.yaml` still sets the switch `"false"`. NOT proven against a real model. |
| 2026-12-30 | 1.46 | branch `feat/jit-fetch-phase-1` (hash `TODO: verify` after merge) | JIT literature fetch, Phase 1. New `orchestration/jit_fetcher.py` (PubMed, arXiv for aquaculture_technology, Haiku relevance at the constant 0.7, Haiku summaries, an in-memory cache), the tool `exec_tools.fetch_literature_on_demand` (switch, tier gate, budget gate, audit row) and `cost_governance.JitFetchBudget` (its own daily budget, default $2.00). Off by default (`ENABLE_JIT_FETCH="false"` in `render.yaml`). NOT wired into the retriever or any agent loop: no role is offered the tool (Phase 2). Section 8.23. New `tests/test_jit_fetcher.py` and `tests/test_jit_fetch_tool.py`. NOT proven against live PubMed, arXiv or Haiku. |
| 2026-12-29 | 1.45 | branch `feat/fetcher-sprint-2` (hash `TODO: verify` after merge) | Fetcher Sprint 2. The three manual fetchers now use registered domain keys (fish_health, aquaculture_technology, climate_change), a new `fetch_scholar_academic.py` targets reviews and meta-analyses, the registry gained 13 search topics for fish_health and aquaculture_technology, the tech-literature arXiv targets were sharpened, and the CEO diagnostic gained an `audited` section. No fetching logic changed. Section 8.22. New `tests/test_fetcher_sprint2_targets.py` (16); diagnostics tests 26. Papers ingested live went to Pinecone only (no database was reachable from the run), so the Postgres tables do not yet show them. |
| 2026-12-29 | 1.44 | branch `feat/fetcher-diagnostics-ceo` (hash `TODO: verify` after merge) | A read-only fetcher diagnostic for the CEO key. The admin reads (`/api/fetch-orchestration/coverage`, `/api/admin/ingestion-stats`) answered 401 to the CEO key by design and were NOT widened. New `GET /api/diagnostics/fetcher-stats` (`api/diagnostics.py`, mounted in `main.py`), gated by `X-Internal-CEO-Key` only: chunks per Pinecone namespace, document counts and the newest titles, the `FetchRequest` failure rate with fixed-label failure kinds and error types, and the `fetch_cycle` and `fetch_sweep` audit totals. Strictly read-only (SELECT after READ ONLY; Pinecone stats only), sections fail independently, nothing sensitive is returned. Section 8.21. New `tests/test_fetcher_diagnostics.py` (25). NOT proven against a real Postgres. |
| 2026-12-29 | 1.43 | branch `feat/cos-native-synthesis` (hash `TODO: verify` after merge) | Synthesis as the Chief of Staff's own act. `synthesizer.synthesize` is split into `gather`, `write_narrative`, `check_narrative`, `apply_code_law`, `finish` and `fallback` (it runs them in the same order for every other caller; `finalize` is `check_narrative` then `apply_code_law`). New `ENABLE_COS_NATIVE_SYNTHESIS` (default off, not in `render.yaml`): `chief_of_staff._native_synthesis` drives those steps itself and logs them as `authority: cos cognitive synthesis ...`. The report is byte-identical to the handoff's (tested); no model call is added; the COO audit and `/decision` are untouched. Section 8.20. New `tests/test_cos_native_synthesis.py` (28). NOT proven against a real model or the real gate. |
| 2026-12-29 | 1.42 | branch `feat/deterministic-synthesis` (hash `TODO: verify` after merge) | Path B, the Code Law. After S1 to S4 (1.39) the gate still rejected for a softened CSO duty and a false "truncated mid-sentence" claim about a complete CTO answer. New `orchestration/cos_deterministic.py` under `ENABLE_DETERMINISTIC_SYNTHESIS` (default off, no model call): constraints the narrative did not carry (legal, licensing, notification, compliance and now qualification duties) are appended word for word under a mandatory-constraints heading with the specialist named; a sentence or Safety Review line that calls a complete answer cut off is removed; one `synthesizer.finalize` path serves the first memo and the retry; printed `cos cognitive synthesis:` lines. The prompt ledger and the enforcement share one list. Section 8.17. New `tests/test_deterministic_synthesis.py` (41). It guarantees the constraints are present, not that the narrative is faithful in other ways. NOT proven against the real gate MERGE WITH MAIN: this row was written as 1.40 before main took 1.40 (the authority layer) and 1.41 (the /decision contract and the flag defaults), so it is renumbered 1.42. `render.yaml` now sets `ENABLE_DETERMINISTIC_SYNTHESIS` to `"true"` on both web services (it was `"false"` on the branch), and `tests/test_render_flag_defaults.py` pins it. |
| 2026-12-29 | 1.41 | branch `chore/dx-decision-errors-and-flag-defaults` (hash `TODO: verify` after merge) | Two polish items. (1) `POST /api/boardroom/{id}/decision`: an absent or empty `X-User-Id` is now a 400 whose body is `{"detail": {"error": "missing_user_id", "message": "Send the job owner's user_id in the X-User-Id HTTP header, not in the request body."}}`; a wrong owner is still a 404, a missing key still a 401 (checked first), a malformed id keeps the shared message; the endpoint contract is documented in 8.19 with a PowerShell example. (2) `render.yaml`: eleven boardroom and governance flags are `"true"` on both web services (a dashboard-only change was reset by every deploy): novelty, boardroom memory read, executive synthesis, synthesis retry, user authority, conflict detection, strategic layer, scenario modelling, Claude routing, conscious layer, cost tracking. Still `"false"`: gate auto-approval, DeepAqua Studio, doc automator, Qwen routing. `ENABLE_DETERMINISTIC_SYNTHESIS` is NOT set because it is not in `render.yaml` on main (unmerged branch). Only values and a comment block changed. Three existing assertions updated; new `tests/test_decision_contract.py` (11) and `tests/test_render_flag_defaults.py` (11) |
| 2026-12-29 | 1.40 | branch `feat/governance-authority-layer` (hash `TODO: verify` after merge) | The authority layer, flag-gated. Audit in 8.18: on the boardroom path a COO rejection failed the job and the user saw only "No report was delivered" (for a subscriber the COO model was the only authority); the specialists' prompts named no leader. New `orchestration/authority.py` under `ENABLE_USER_AUTHORITY` (default off): a COO model rejection becomes audit notes the user reads, the report is framed as a recommendation and waits in `pending_approval`, `POST /api/boardroom/{id}/decision` (accept, reject, refine) lets the user decide, and the five executives carry a Chief of Staff reporting-line block after the cached prefix for a boardroom sub-task. Still a hard stop: no verdict, no report, a timeout, a code check. Track A (memory, code, RAG) is untouched and pinned by tests. Section 8.18. New `tests/test_authority_layer.py` (41). NOT proven: that the specialists reason differently, or what a user does with the notes |
| 2026-12-29 | 1.39 | branch `fix/strict-aggregation` (hash `TODO: verify` after merge) | The COO gate still rejected a full-context report for invented consensus, a dramatised conflict, a blended recommendation and a softened CSO duty. New `synthesizer.SYNTHESIS_RULES` (S1 no invented consensus, S2 verbatim constraints, S3 no blended recommendations, S4 no dramatised conflict), in the system prompt right after R1 to R5 and as the last text of `FINAL_REMINDER`; two older lines that pulled the other way rewritten. Always on, no new flag, no model call. Section 8.16. New `tests/test_strict_aggregation.py` (17). NOT proven against a real model |
| 2026-12-29 | 1.38 | branch `feat/cos-synthesis-step-7` (hash `TODO: verify` after merge; stacked on `feat/cos-executive-synthesis`) | Synthesis as the Chief of Staff's own step 7, under the same flag `ENABLE_COS_EXECUTIVE_SYNTHESIS`. Audit: the order (steps 1-7 in `orchestrate_request`, 8-9 in the caller) already matched the brief's pattern, so nothing moved. Added: `_synthesize_as_chief_of_staff`; one identity in the writer's prompt (the Chief of Staff's, the rules unchanged); printed `cos flow: step=N` lines for steps 5 to 9. Reaches every `orchestrate_request` caller of an enterprise or consultation tier (the boardroom and POST /api/cos); the standalone consultation pipeline is not changed. Section 8.15 extended. New `tests/test_cos_step7_synthesis.py` (21). Flag off, nothing changes. NOT proven against a real model |
| 2026-12-29 | 1.37 | branch `feat/cos-executive-synthesis` (hash `TODO: verify` after merge) | Architectural pivot, flag-gated. Audit in 8.15: the order (gather, synthesize, then gate) already existed; the defect was four clips (executor 6,000, writer 4,800, gate, conflict detector) so the writer and the gate read the first half of each answer. New flag `ENABLE_COS_EXECUTIVE_SYNTHESIS` (default off): the executor keeps up to 24,000 characters, the writer, the gate and the detector read them whole, the executive framing follows the role definition and R1 to R5, and a constraint ledger lists legal, licensing and notification duties. New `orchestration/cos_synthesis.py`; new `tests/test_cos_executive_synthesis.py` (28). Flag off, nothing changes. NOT proven against a real model |
| 2026-12-29 | 1.36 | branch `fix/retry-visibility-and-clip-flags` (hash `TODO: verify` after merge) | Job cdb5c361. (1) A rejection that is not retried now prints WHY (`boardroom retry: ... skipped (reason)`); the minimum time left is 60 s, not 150 (150 skipped every normal run), and a started retry is bounded by the time left. (2) The executor's cap on a finished answer is `clipped` (CLIPPED header, in the writer's, the gate's and the evidence section); INCOMPLETE is the specialist's own cut only. The finding log line gains `executor_clipped` and `full_chars`. (3) Two lines added to the reminder: do not sum up confidence across specialists; the evidence tags are not what a figure rests on. Section 8.14. New test file `tests/test_retry_visibility_and_clip_flags.py` (28). NOT proven against a real model |
| 2026-12-28 | 1.35 | branch `fix/synthesis-verify-and-retry` (hash `TODO: verify` after merge) | Owner decisions after 1.34. (1) The COO gate is shown the same finding headers and clip as the memo writer (`boardroom.domain_blocks`, `synthesizer.finding_header`), so INCOMPLETE and CLIPPED mean the same to both; the cap is not raised. (2) New flag `ENABLE_SYNTHESIS_RETRY` (default off): a memo the COO model rejects is written once more with the violations in the prompt and judged again by the same gate; at most one retry, enforced by the synthesizer (a run's entry is used once); the latest verdict stands; skipped when under 150 s remain. (3) `render.yaml` staging now follows `main`. New section 8.13, new test file `tests/test_synthesis_retry.py` (35), `test_render_yaml.py` updated. Flag off, the only change is the gate's headers. NOT proven against a real model |
| 2026-12-28 | 1.34 | branch `fix/boardroom-finding-integrity` (hash `TODO: verify` after merge) | Job 3369ddd4: the novelty protocol fired for all five specialists and the memo was still rejected for 6 violations. Audit in 8.12. (1) "All five findings are INCOMPLETE" most likely came from the EXECUTOR clip: a finished answer longer than the sub-task cap (6,000 characters at the usual 1,500 tokens) is flagged `truncated`, the header says INCOMPLETE and the gate, which sees no headers, calls the sentence invented. Code now removes a sentence that names INCOMPLETE or CLIPPED. (2) Two prompt lines asked for the behaviour the gate rejects ("weave the findings ... name the connections"; an example about confidence in structure versus dollars): rewritten. A `FINAL_REMINDER` follows the findings. (3) A sentence quoting words no finding contains is removed. (4) Printed diagnostics: one line per finding (`synthesizer finding:`) and one when the executor clips an answer. UNCHANGED: the COO gate, the auto-approval rules, the caps. NOT fixed: a claim given to the wrong specialist, a table cell that contradicts its source, a blanket negative. NOT proven against a real model. Not merged when written |
| 2026-12-28 | 1.33 | branch `fix/tier4-novelty-and-synth-role` (hash `TODO: verify` after merge) | Tier 4 hallucination fixes after a boardroom run was rejected for 6 major violations; new section 8.11. (1) `novelty_protocol.py`: for the `consultation` and `internal` tiers a novelty indicator alone fires the protocol, whatever the similarity scores say (the run's 0.60 to 0.69 is STRONG retrieval for this embedding model, so the strict two-key rule skipped it); Free, Pro and Enterprise keep the strict rule. The block no longer calls the library thin when documents came back, and tells the specialist an unstated legal, licensing or disease-notification requirement is "not documented", never established. The brief's 0.75 floor was NOT used (it would almost never be met). (2) `synthesizer.py`: a ROLE DEFINITION block (a faithful reporter, five rules) opens `_SYSTEM`; three older lines that contradicted it were changed (\"say which view you lean to\", the label \"Not stated by agent\", and the clip header). The cause of \"all five findings were cut off\" was found: a finding longer than the synthesizer's 4,800-character budget was tagged INCOMPLETE, the SAME tag as a real cut-off; it is now tagged CLIPPED and the prompt says it is not a cut-off. (3) `boardroom_memory.py` and one line of `memory/controller.py`: the notes read has its own 8 s timeout (was 20 s for the whole read), the recall count is capped at 2 s and never loses the notes, the learned caution has its own 2 s; a timeout means no notes, one warning, and the specialist answers. The `TimeoutError` in the log was already caught by the controller; the brief's 2 s for the whole read was NOT used (it would time out on almost every real read). The COO gate, the auto-approval rules and the code checks are UNCHANGED. Both feature flags are still `false` in `render.yaml`, so (1) and (3) reach no specialist until they are switched on; (2) applies at once. Tests: new classes in `tests/test_novelty_protocol.py`, `tests/test_synthesizer_attribution.py` and `tests/test_boardroom_memory.py` (each fails on the old code); five existing tests that pinned the replaced wording were rewritten to pin the new. NOT proven: that a real model follows any of it, or that the COO gate accepts the result. Not merged when written |
| 2026-12-28 | 1.32 | branch `feat/boardroom-memory-read` (hash `TODO: verify` after merge; stacked on `feat/agent-novelty-protocol`) | Phase 4 of the four memory layers in Tier 4, after an AUDIT that found most of the brief's premise already true in the code the other way round: `MEMORY_CONTROLLER_MODE` is `enforce` on both services (not shadow; the mode is global, so no tier was moved), the calibration loop and the 24 h resolution job are wired (6.9, 6.10). The REAL gap: a boardroom sub-task runs `get_X_answer`, which passes `memory=False` (B-081) and takes no tier, so the CAO, COO, CMO and CTO had the semantic layer only. New `orchestration/boardroom_memory.py` and section 8.10, behind `ENABLE_BOARDROOM_MEMORY_READ` (default off, declared `false` in `render.yaml` on both services and in `.env.example`): the executor sets the end user's tier for one sub-task (a ContextVar), and with the switch on, a consultation or internal sub-task that is not a cross-check gets, AFTER the cached prefix, up to 3 recalled notes with confidence and source type (read gate for the user's tier, hooks enforcing, Medium floor, the user's own notes plus the pool) and a source-reliability caution for a retrieved document the learning loop has demoted. The CSO's read gate now judges the user's tier. READ-ONLY: no save, no search tool, no prediction. Phase 2 (`record_prediction` for CAO/COO sub-tasks) is a TODO in the module and needs the owner. The synthesizer, the COO gate, the novelty protocol and every cross-check are UNCHANGED. Tests: 59 new in `tests/test_boardroom_memory.py`. NOT proven: that a real model uses a note or a caution, or that the COO gate accepts the result. Not merged when written |
| 2026-12-28 | 1.31 | branch `feat/agent-novelty-protocol` (hash `TODO: verify` after merge) | Phase 2: the Novelty and First-Principles Protocol at AGENT level. New `orchestration/novelty_protocol.py` and section 8.9. A short static rule (the brief's five points) is in the CAO, COO, CMO, CTO and CSO role prompts; a dynamic block (the approved framing with the analogous systems filled in by code from the documents really retrieved, the only documents the model may name, a confidence ceiling below the High band, the user's memory layers by tier) is added AFTER the cached prefix, behind `ENABLE_NOVELTY_PROTOCOL` (default off, declared `false` in `render.yaml` on both services and in `.env.example`). Detection is a two-key rule (a novelty indicator AND weak retrieval); retrieval that did not run is never novelty. One audit log line per novel answer (labels only). DESIGN CHANGES FROM THE BRIEF, on purpose: there is no `base_agent.py` (the five agents share a helper instead); `apply_protocol` returns no canned `response` (code cannot reason about a frontier topic, and a template with its gaps unfilled would put invented content in front of the COO gate), so the model still answers and `confidence` is a ceiling. The synthesizer, the COO gate, `boardroom.py` and `auto_approval_rules.py` are UNCHANGED. Tests: 67 new in `tests/test_novelty_protocol.py`; 17 deliberate breakages each failed a test. NOT proven: that a real model follows the block or that the COO gate accepts the result; the `POLICY` numbers are provisional. Not merged when written |
| 2026-12-28 | 1.30 | branch `fix/synthesizer-phase1-bugs` (hash `TODO: verify` after merge) | Three synthesizer fixes (Phase 1). (1) `NOT_STATED_CONFIDENCE` is now `confidence not stated` (was `Confidence: Not stated by agent`): lower case, no colon, so it reads inside a sentence. The bigger fault was in the sentence the run produced: for `confidence (50%, 45% and 55%)` the check ate the figure AND dropped the opening bracket, leaving a lone `)`; the bracket is now kept when the figure only opened a list. The audit warning is unchanged. The PROMPT still tells the model to write `Confidence: Not stated by agent` (rule 1 of the absolute prohibitions); it was left alone because the brief did not ask for a prompt change, so the model's own wording and the code's now differ. (2) `_correct_false_negatives` catches more ways to say `no sources`: `has no`, `lacks`, `does not have`, `no sources cited for the CAO`, `no sources were cited by the CAO`; each is rewritten to the true positive. `shared_context.cites_sources` knows more kinds of citation: a journal the knowledge base holds (`KNOWN_PUBLICATIONS`, a list to extend), a DOI, a file name (`Biofloc.pdf`), and a surname with a year (`Boyd 2020`, `Boyd (2020)`, `Smith and Jones 2019`). WHERE THIS DIFFERS FROM THE BRIEF, on purpose: it listed `publication years (e.g. 2020, 2023)` as evidence of a source. A year alone is not a citation (`demand will rise by 2030`, `March 2027`, `Q3 2025`), and counting it would make a TRUE `cites no sources` look false and be rewritten into a false claim, which is the mistake this work exists to stop. A year counts only beside a surname that is not a month, a role label, a place or a business word, and not in the future. Known limit: an unlisted capitalised word before a past year (`Overall 2024`) can still read as an author. (3) `parallel_executor` flags an answer as cut off (`truncated`, which becomes the `INCOMPLETE` header tag) when it is within 10% of its size limit AND `shared_context.ends_abruptly` says its prose stops mid-sentence. Both are required. The specialist's own closing lines (the length notice, the review line, the retrieved-documents footer) are ignored when judging, and a last bullet or table row is never abrupt. Measured on the 37 real specialist outputs in `backend/logs/conflict_live_runs`: 25 were already flagged by the clip, none of the rest ends abruptly, so this fixes a case those runs did not contain; the live run's `Every specialist's answer was cut off` came from the model, not from a missing tag, so (3) is a smaller part of the cause than it looks. Limit: the executor sees the PLAN's size cap, not the agent's own larger token limit, so an answer cut at the agent's limit but far below the plan's cap is still not flagged. Tests: 19 new in `tests/test_synthesizer_attribution.py` (137) and 8 in `tests/test_parallel_executor.py` (33); 20 deliberate breakages each failed a test. Not run on a real model. Not merged when written |
| 2026-12-28 | 1.29 | branch `fix/auto-approval-severity-scoring` (hash `TODO: verify` after merge) | Novelty and First-Principles Protocol. (1) `orchestration/synthesizer.py`: a block after the zero-tolerance rules for a topic the specialists themselves treat as new or frontier, where their findings document little direct literature. It prescribes ONE truthful shape (\"The findings treat this as a novel concept with limited direct documented literature. The [specialist] reasons from first principles and from analogous systems ... Direct validation is not documented in the findings.\") and says it is not a way round Z1 to Z6 or any ABSOLUTE PROHIBITION: no invented source, no cut-off claim without the INCOMPLETE tag, no 'cites no sources' when the finding names one, no confidence but the finding's own. (2) `orchestration/auto_approval_rules.py`: a complaint about the WORDING of that framing is a minor pattern (`novelty_framing`, score 1), read before the other minor rules and after every major one. The scoring is unchanged (`MAJORS_ALLOWED = 0`, ceiling 15). WHERE THIS DIFFERS FROM THE BRIEF, on purpose: (a) the brief's prompt text says the COO gate and the auto-approval rules 'are instructed to accept' the framing. That is not true (the gate prompt is unchanged, by constraint) and telling the model it will be accepted invites it to use the framing as a pass, so the sentence is left out and a test pins its absence. (b) The brief's slot 'the system projects [insert reasoned projection]' has the SYNTHESIZER make a projection, which Z2, Z3 and 'use ONLY facts in the findings' forbid; the slot is the specialist's own projection or nothing, and 'limited literature in the core database' became 'in the findings' because the synthesizer never sees a database. (c) The brief's classifier rule ('complains about these phrases is minor') would approve 'the memo credits the CTO with a first-principles projection the CTO never made', a false attribution that contains the phrase. The rule needs positive evidence of a wording complaint and no fabrication marker; each guard was removed in turn and a test failed. Found by the tests: a blacklist alone passed 'the wording of the novel concept paragraph is odd and it says the pond doubled in size'. Tests: 13 new in `tests/test_auto_approval_rules.py` (78) and 8 in `tests/test_synthesizer_attribution.py` (118). NOT proven: that the model uses the framing as written or that the COO gate stops complaining about it (the gate prompt is unchanged, so it may still reject a report that uses it); the switch is still off. Not merged when written |\n| 2026-12-28 | 1.28 | branch `fix/auto-approval-severity-scoring` (hash `TODO: verify` after merge) | Auto-approval classifier tuned to the real gate wording, plus a severity score (`orchestration/auto_approval_rules.py`, section 8.8; `api/boardroom.py` UNCHANGED). New MAJOR patterns: `system_state_fabrication` ("no CSO answer exists / was provided"), `false_truncation` ("all findings were cut off", or a cut-off claim against an answer that is "not visibly truncated"), `false_negative_sources` ("cites no sources"). New MINOR patterns: "any X" over "X", `framing_difference` (named, or "no X exists" against "could not confirm X"), and `minor_phrasing` (an added "in fact"/"actually" that the same sentence says the source supports). Measured before the change, on 14 sentences in the gate's own wording: the old classifier placed 2 by a pattern and sent the other 12 to the fail-closed default, including 3 that are minor (an 'any X' widening, a framing difference, an added 'in fact'), so it was right on the majors only by default. After the change all of 25 such sentences are placed as intended. Severity score: minor 1, major 10, ceiling 15, in the audit row as `score`/`max_score`. DESIGN DECISION, on purpose: the brief asked for "approve when score <= 15" AND for one major to be rejected AND for 1 major + 5 minor to be rejected; those cannot all hold (one major scores 10, and 10 + 5 = 15). The shipped rule is `MAJORS_ALLOWED = 0` (no major is tolerated) plus the score ceiling for minors; setting it to 1 is the literal brief, approves a fabrication, and needs the report's note changed first. Found and fixed by the tests: the first `in fact`/`actually` rule only ruled out contradiction words, so an unplaceable sentence that merely mentioned the word next to a wrong figure passed as minor; it now needs positive evidence that the source states the claim. Default is still MAJOR. Tests: 28 new in `tests/test_auto_approval_rules.py` (65 in all); 14 deliberate breakages each failed a test (two of the first 16 were no-ops, and were redone). NOT proven: that the patterns match the gate's wording in production; the ENABLE_GATE_AUTO_APPROVAL switch is still off. Not merged when written |
| 2026-12-27 | 1.27 | branch `feat/gate-auto-approval-rules` (hash `TODO: verify` after merge) | Gate auto-approval rules (Doctrine Law 5, "explicit auto-approval rules"). New `orchestration/auto_approval_rules.py` and section 8.8; `api/boardroom.py` gains `_apply_auto_approval`, called once in `_session` after the COO gate and before the status check. OPT-IN: `ENABLE_GATE_AUTO_APPROVAL` (default off, declared `false` in `render.yaml` on both services and in `.env.example`); off, the boardroom is exactly what it was. When the COO MODEL rejects and lists violations and EVERY one is classed minor (a logical inference, an over-generalisation, narrative smoothing, a paraphrase), the rejection is overridden: the gate becomes `passed` (`decided_by` `auto_approval_rules`, the original verdict kept), the report carries a note before its closing review line, and the tier then decides as before. Any major or unplaceable violation, a `constraint` or `other` violation, a code check, a gate error and a rejection with no violation all stay rejected. Every decision is one `auto_approval_decision` AdminAuditLog row (counts, types, kinds; never the violations' text) written first: no audit row, no approval. DESIGN CHANGE FROM THE BRIEF, on purpose: a violation the rules cannot place is MAJOR (the brief's default was minor). Run on realistic violations, the brief's classifier called an invented cost, a softened hard constraint, an instruction hidden in the memo and a confidence the specialist never stated all minor, and the three violations quoted from the last gate run (a wrong confidence figure, a false 'cites no sources', a wrong group tag) too. The COO gate, the synthesizer and the deterministic checks are UNCHANGED. Tests: 37 new in `tests/test_auto_approval_rules.py`; 8 deliberate breakages each failed a test. NOT proven: that the heuristic matches the gate's real wording in production, or what the owner wants Law 5 to allow. Not merged when written |
| 2026-12-26 | 1.26 | branch `fix/scenario-parser-resilience` (hash `TODO: verify` after merge) | Backlog B-100. The 1.25 debug lines showed `stop_reason=end_turn` and `thinking_tokens=0` for the CAO, COO, CMO and CSO, so the token caps were never the cause of `scenarios were present but incomplete or malformed; dropped`. That finding fires only for COMPLETE, valid JSON whose scenarios fail validation. The CAO, COO and CMO are no longer shown a scenario format (their output-format prompts were removed on 11 Dec 2026 because the real model refused them), so the model improvises one. `agents/cao_reasoning.py` (shared by the three): (1) the usual names for the three scenarios are read as the canonical ones (`SCENARIO_ALIASES`: best-case, upside, base case, expected, worst-case, downside, in any case, hyphen, underscore or spacing); a name given twice drops the set; an unknown name is not guessed at. (2) A confidence written as a fraction between 0 and 1 (0.7, '0.7', '.7') is read as a whole percentage (70). (3) The finding now names WHICH scenario and fields failed (names only, never the model's words). UNCHANGED, on purpose: scenarios are all-or-nothing and NOTHING IS INVENTED (no default confidence, no padded field); the number 1 or 1.0 is still read as 1% (a known quirk, B-100); `max_tokens`, `thinking`, every prompt. `orchestration/conflict_detector.py`: one `[CONFLICT DEBUG]` line per Haiku call (logging only), because `the claims of cao could not be read from the model's reply` could be a reply cut off at its 1500-token cap and nothing said which. Honest scope: the parsed scenarios are NOT used by the boardroom (it reads each executive's reply text), so this removes a log warning and fills the audit row's scenarios; it does not change the boardroom's outcome. Tests: 24 new in `tests/test_scenario_names_and_confidence.py` and 5 in `tests/test_conflict_detector.py`; the test that pinned 0.7 as rejected now pins `'0.7%'`; 12 deliberate breakages each failed a test. Not run on a real model. Not merged when written |
| 2026-12-26 | 1.25 | branch `chore/specialist-debug-logging` (hash `TODO: verify` after merge) | Backlog B-099. LOGGING ONLY. The CAO, COO, CMO and CSO now print one `[CAO DEBUG]`, `[COO DEBUG]`, `[CMO DEBUG]` or `[CSO DEBUG]` line after every model call, like the CTO's: `stop_reason`, `usage`, `input_tokens`, `output_tokens`, `thinking_tokens`, the `call` label (`initial`, `tool-round-N`, `final-tools-off`, `review-no-tools`, `no-tools`), the model, the `max_tokens` and the `thinking` setting actually SENT (`thinking_sent=None` means none was sent), and `seconds`. New `agents/specialist_debug.py`, used by `exec_tools.tool_loop` (the CAO, COO and CMO) and by the CAO, COO and CMO no-tools calls and the CSO's loop. Why: Render showed `scenarios were present but incomplete or malformed` and `has no 'Diagnosis / Assessment' section`, and the code reads as a COMPLETE answer in the wrong shape rather than a cut-off one (a cut-off reply gives a different finding); one boardroom run's lines settle whether it was max_tokens, hidden thinking (a `*_MODEL` that is not a tier's model id gets no thinking setting) or a model that ignored the format. UNCHANGED: every `max_tokens`, every `thinking` setting, every prompt, every validation and the COO gate. A call that fails prints the exception TYPE and re-raises it; a diagnostic that breaks never costs an answer. Tests: 15 new in `tests/test_specialist_debug_logging.py`; 9 deliberate breakages each failed a test. Not merged when written |
| 2026-12-26 | 1.24 | branch `fix/cto-boardroom-token-headroom` (hash `TODO: verify` after merge) | Backlog B-098. The Render logs showed the CTO's boardroom review stopping at `max_tokens` with 3429 of its 4000 output tokens spent on hidden thinking, so its JSON was cut off and the COO quality gate rejected it (score 50, under 70). `agents/cto_agent.py`: the no-tools review (`get_cto_answer`, `reader=False`: the boardroom, a consultation and a cross-check) now has its OWN ceiling, `CTO_REVIEW_MAX_TOKENS_CEILING` 16384 (the COO and CMO already use 16384), and sends the same `thinking` setting as the other four executives (`specialist_thinking_kwargs`). `CTO_MAX_TOKENS` is still ONE variable and can only lower either cap. UNCHANGED: the direct `POST /api/cto` path (4000 ceiling, no `thinking` parameter), the CTO prompt (which still says 4000), the COO gate and its threshold of 70, audit and cost governance. `render.yaml` (both services) and `.env.example` now say 16384. Tests: 6 new in `tests/test_cto_max_tokens_cap.py`; 5 deliberate breakages each failed a test. NOT proven: that the real model now finishes inside the cap, which only a staging boardroom run shows. Not merged when written |
| 2026-12-25 | 1.23 | branch `feat/deepaqua-studio-foundation` (hash `TODO: verify` after merge) | Backlog B-094, Track 2A: DeepAqua Studio foundation. New package `app/studio/` (23 Python files and 2 template files) and `api/studio.py`, new section 5.7. A multi-pass report generator: one Sonnet call plans an outline, one call per chapter writes it, matplotlib and pandas draw charts and tables from the boardroom report's own numbers, python-docx and ReportLab build a branded Word file and PDF. Routes `POST /api/studio/generate-report` (202 and a report id), `GET /api/studio/reports/{id}` and `.../download/{docx|pdf}`; key `INTERNAL_STUDIO_KEY`; tier `consultation` or `internal`. Cost: estimated before launch and refused with 402 over `STUDIO_MAX_COST` (default 5.00); every call is a ledger entry (each chapter tagged `chapter-NN`); the run stops writing chapters when the budget is spent. Audit: `studio_cost_estimate`, `studio_outline`, `studio_chapter`, `studio_assets`, `studio_assembly`, `report_generated`, `report_failed` (actor `ai_studio`). Law 4: a failed chapter is a labelled placeholder, a skipped asset is listed, one failed file format leaves the other. NO approval step in the studio; it reads ONLY a boardroom report the boardroom has released (never a draft). Off by default: `ENABLE_DEEPAQUA_STUDIO=false`, declared in `render.yaml` (both services) and `.env.example`, with `STUDIO_MAX_COST`, `STUDIO_DEFAULT_REPORT_TYPE` and a secret `INTERNAL_STUDIO_KEY`. New pinned libraries: matplotlib 3.11.2, pandas 3.1.2, reportlab 5.2.0 (no system packages: WeasyPrint was not used because the slim image has no pango or cairo). 56 new tests in `tests/test_studio.py` (scripted model; matplotlib, pandas, python-docx, ReportLab and the real FastAPI app run for real). NOT done: any real-model run, durable file storage, a client, VIM, PowerPoint, token quotas, multilingual prompts. Not merged when written Numbering: this work was first written as 1.21; it was rebased onto the merged Track 1 fix (1.22) and renumbered 1.23, so there is no 1.21 row. |
| 2026-12-25 | 1.22 | branch `fix/boardroom-commercial-self-service` (hash `TODO: verify` after merge) | Backlog B-097, a Track 1 fix, on the founder's directive that a commercial subscriber is their own CEO. `api/boardroom.py`: a CONSULTATION caller's report is now DELIVERED (new status `delivered`, `final_report` returned) as soon as the COO quality gate passes, with no CEO approval; an INTERNAL caller's report is still held (`pending_approval`, then the CEO's `approve`). The decision is one fail-closed function, `needs_ceo_approval(tier)`: only `pro`, `enterprise` and `consultation` skip the CEO; internal, unknown, blank and non-text tiers are held, and a `Job` with no tier defaults to held. `POST /api/boardroom` now accepts `internal` as well as `consultation`; the pipeline still runs at `consultation` for both. New audit rows `boardroom_delivered` and `boardroom_awaiting_ceo_approval` after the session row; the session row now names the caller's tier. `api/cos.py`: wording only (it hands over to the boardroom). New section 5.8. UNCHANGED: the COO gate, cost governance, the immune screen, the keys, `approve`. Tests: 27 new in `tests/test_boardroom_approval.py`; 7 test changes in `tests/test_boardroom.py` and 3 comments in `tests/test_cos_endpoint.py`. DeepAqua Studio was first written as 1.21 and is now 1.23 (it was rebased onto this fix); 1.21 was never used, so this changelog has no 1.21 row. Not run on a real model. Not merged when written |
| 2026-12-25 | 1.20 | branch `feat/tier4-boardroom-wiring` (hash `TODO: verify` after merge) | Backlog B-092, the last wiring gaps the Tier 4 boardroom audit found (Doctrine 11.2). Version 1.19 was not used. New section 5.6. (1) The CTO's live registry gate is `consultation` (was `internal`): a consultation run seats five executives, CAO, COO, CMO, CTO and CSO, with no gap; enterprise is unchanged; the CTO answers as the no-tools review it always did in an orchestrated run. (2) A prediction may be dated up to 3,650 days out for `consultation` and `internal` (`memory_controller.max_resolution_days`), 730 for every other tier. (3) A consultation-tier question that `POST /api/cos` would have escalated is handed to the boardroom (`launch_session`, answered 202 with a job id and no report): the COO quality gate and the CEO's approval now apply on that path too. Enterprise keeps the inline escalation. (4) Pre-launch cost check, behind `ENABLE_ORCHESTRATION_COST_TRACKING`: `check_launch_cost` prices the whole consultation team from the ledger's provisional allowances, refuses with 402 above `BOARDROOM_MAX_COST` (default 5.00) and writes one `boardroom_cost_estimate` audit row. (5) The synthesizer prompt asks for a `## Trade-Off Analysis` table (Factor, Biological Risk, Market Reward, Operational Cost; 3 to 5 rows) and code checks its shape (`trade_off_table`), noting a missing table instead of inventing one. (6) `render.yaml` and `.env.example` declare the four dormant layers, the cost-tracking switch and `BOARDROOM_MAX_COST` as off. Also: `test_consultation_decomposition` no longer reads the developer's `ENABLE_TIER4_ROUTING` (it failed 27 and errored 3 on a machine whose `.env` turns routing on); the tests that pinned the CTO at `internal` and four-domain consultations were updated on purpose (17 existing test files were touched: 15 had a pin changed on purpose (the consultation, council, orchestrator, executor, CSO, CTO-registry, `/api/cos`, Tier 4 routing and render-flag pins) and 2, `test_memory_controller` and `test_prediction_tools`, only gained tests; no test was deleted or loosened except that `test_memory_layers_activation` now accepts `ENABLE_SCENARIO_MODELING` declared `false` where it used to require the name to be absent). `test_cto_agent::test_no_executed_code_leaks_out_as_a_result` is FLAKY and is not caused by this change: it fails about 1 run in 10 on an unchanged `main` when the developer's `backend/.env` has `ENABLE_STRATEGIC_LAYER=true` (the strategic layer's polish sometimes writes "has been applied"), and never with the layer off. New tests in `tests/test_orchestration_audit_wiring.py` (70 in the file, 32 of them new), plus 5 in `test_memory_controller`, 1 in `test_prediction_tools`, 1 in `test_council_governance`, 4 in `test_cos_endpoint` and 2 in `test_consultation_decomposition`. NOT changed: any production value, the tier ladder, the COO gate, the CEO approval, `PRICING`. Nothing ran on a real model. Not merged when written |
| 2026-12-24 | 1.18 | branch `feat/orchestration-audit-wiring` (hash `TODO: verify` after merge) | Backlog B-090, the final core wiring task: the orchestration cost ledger and the plan audit (Doctrine 1.3 Law 3 and Part 6.1). New section 10.5. Audited first: the ledger, the CoS report tool and the per-run `orchestration_plan` row already existed (PR #92, #93), but a run's spend was not split by sub-task, nothing priced a plan before it ran, the CoS could not ask what a plan would cost, and the only audit row was written AFTER the run. Fixed, all behind `ENABLE_ORCHESTRATION_COST_TRACKING` (default off): `parallel_executor` wraps each specialist call in `orchestration_ledger.sub_task_scope`, so `get_breakdown()` gains `by_sub_task`, `plan_estimate` and `plan_audit_id`; new `orchestration_ledger.estimate_plan_cost` (provisional allowances) and `get_remaining_budget`; `chief_of_staff._log_plan_created` writes ONE `plan_created` `AdminAuditLog` row (sub-tasks, limits, estimated dollars, never the question) BEFORE `execute_plan`, and the finished run's `orchestration_plan` row now carries its id; the CoS is offered two more read-only tools, `estimate_plan_cost` and `get_query_cost` (`cos_cost_tools.PLANNING_SPECS`, at most 6 reads per answer), beside `get_routing_cost_report`; the write tools are still never offered. New `tests/test_orchestration_audit_wiring.py` (38); two tool-list pins in `test_orchestration_cost_tracking` updated for the two new tools. NOT changed: any production flag, the three routing tools, `PRICING`, `admin_store.DETAIL_KEYS`. Owner decisions (B-091): should a failed `plan_created` write block the run, and should an estimate over a budget refuse or trim the plan. Not merged when written |
| 2026-12-24 | 1.17 | branch `feat/memory-lifecycle` (hash `TODO: verify` after merge) | Backlog B-088, Item 6 of the wiring audit: dynamic RAG parameter injection (Doctrine 4.4 and 7.2). New section 5.5 Part 3. `knowledge_retriever.get_dynamic_rag_params(tier, query_type)` and `with_knowledge(..., tier=, query_type=)` size the `knowledge_base` search (`top_k`, similarity floor, excerpt cap) by the end user's tier and the plan's query type: the tier's static defaults (`TIER_RAG_POLICY`; paid tiers keep exactly the old 3 / 0.25 / 4000, Free is 2 / 0.35 / 1500) or, with `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` and the optimizer `on`, the optimizer's tuned values from `OptimizationEngine.gaussian_for`, always clamped to the tier (top_k to the optimizer's tier cap, the floor only raised). Empty, expired, corrupt, raising or switched-off store: the static defaults. CAO, COO, CMO, CTO and CSO pass `knowledge_args_for(user_tier, execution_plan)`; with no tier the call is the old one. New `tests/test_rag_parameter_wiring.py` (38); `test_knowledge_retriever` pin updated for the new call text. NOT changed: any production flag, the agent's own library search (Parts 1 and 2), `chunk_size` (acts at ingestion), the CoS. Owner decision B-089: Dr. Aqua (the Free tier's only agent) takes no tier by a pinned test, so the Free clamp is not live yet. Not merged when written |
| 2026-12-24 | 1.16 | branch `feat/memory-lifecycle` (hash `TODO: verify` after merge) | Backlog B-086, Item 5 of 6 of the duplicate and wiring audit: are memory consolidation and decay wired (Doctrine 7.3)? New section 6.10 (the steps, rules, gates, switches, what is not scheduled). Consolidation was already scheduled inside the 24 h job on both services, with raw-episode archiving off by the owner's decision (unchanged). Decay did not exist: new `memory_controller.decay_stale_episodes` archives (soft) the shared pool's active episodes older than 365 days, at most 200 per cycle, after consolidation, behind its own switch `ORCHESTRATION_MEMORY_DECAY` (default off: it only reports `decay_preview`). A failed episode read now writes an `AdminAuditLog` row (`episodes_read_failed`, `episodes_decay_failed`) instead of looking like nothing to do. `render.yaml` and `backend/.env.example` document it; both archive switches stay unset. Enterprise and consultation only, shared pool only (`ownerId IS NULL`), never a CEO lesson, nothing deleted. New `tests/test_memory_consolidation_decay.py` (33 tests); `test_memory_controller` harness gains one argument. NOT changed: any production flag, any gate, the tier policy (Pro is not eligible by the pinned policy). Open: B-086 switches, B-087 per-user consolidation. Not merged when written |
| 2026-12-24 | 1.15 | branch `feat/learning-loop` (hash `TODO: verify` after merge) | Backlog B-084, Item 4 of 6 of the duplicate and wiring audit: is the self-optimizing learning loop closed? New section 6.9 (the five steps, state of each, gaps). One gap fixed: the loop could not start from the founder console, because the proxy named a tier only for the CSO, the CAO and COO endpoints treat a missing tier as `pro`, and `record_prediction` is offered from Enterprise up. `foundry-proxy.ts` now adds the server-set `user_tier: "internal"` for `cao` and `coo`; new `memory_controller.PREDICTION_TIERS` (enterprise, consultation, internal) and `prediction_tier_allowed`, used by `prediction_tools.available`, `record_prediction`, `update_epistemic_weight` and the 24 h job; consolidation and rule serving stay on `FULL_MEMORY_TIERS`. Side effect, chosen by the owner: the console's CAO and COO also get the internal RAG tools and the shared memory pool. `render.yaml` comment corrected (learned state is in Postgres). New `tests/test_learning_loop_closed.py` (15 tests: the whole chain through the real CAO and COO loops and the real job, once-only, no outcome, tiers, proxy wiring); updated `test_prediction_tools`, `test_memory_controller` and `foundry_proxy.test.mjs`. No production flag changed. B-070 (a real outcome) still open. Not merged when written |
| 2026-12-23 | 1.14 | branch `feat/memory-layers-activation` (hash `TODO: verify` after merge) | Backlog B-082, Item 3 of 6 of the duplicate and wiring audit: are the four memory layers (Doctrine Part 7) active? New section 6.8 (per layer: code, who invokes it, flag, tests, state, gaps). Three fixes: (1) the nightly distillation read users' own notes as well as the pool's (`orchestration/memory_controller._pool_episodes_sync` now adds `ownerId IS NULL`, with a fallback for a database without the B-054 migration); (2) the learned source weight was stored and never read, so `prediction_tools.reliability_note` now tells the model, in the `record_prediction` result, when its main source has missed before; (3) `test_optimization_engine` pinned a stale importer list and failed on `main`. New test file `tests/test_memory_layers_activation.py` (53 tests). Production flags NOT changed, by the owner's decision: the Gaussian optimizer and scenario modelling stay off. Not merged when written |
| 2026-12-23 | 1.13 | PR #122 (`e8e7885`) | Backlog B-079: the CSO now holds `search_memory` and `save_memory`. `cso` is in `memory_tools.ROLES` and `MEMORY_ROLES`; `POLICY["roles"]["CSO"]` reviews with the COO and escalates to the CEO (`escalate_to`, a new key no gate reads). The COO's `promote_memory` takes an optional `reasoning` and, for a CSO note, ESCALATES instead of promoting: it writes `AdminAuditLog` action `cso_note_escalated_to_ceo` (fails closed) and the CEO decides through the existing `/api/memory/{signature}/promote`. `list_held` shows `escalate_to` for the CSO only; `_coo_roles` leaves the CSO out of a merge. `internal_rag_tools.run_tool_loop` gained two optional keywords, `cso_agent` runs the memory tools through `memory_controller.handle` with the request's user and tier, `get_cso_answer` offers none (B-081), the router's `scientific` and `analytical` types still remove `save_memory`. New `CSO_MEMORY_PROMPT`. Dr. Aqua (B-080) and consultation sub-tasks (B-081) unchanged by decision. New `tests/test_cso_memory_tools.py`; updated 6.7. Not merged when written |
| 2026-12-23 | 1.12 | PR #121 (`6738042`) | Backlog B-078, Item 2 of 6 of the duplicate and wiring audit: which agents use the memory tools. New section 6.7 (per-agent table, invocation path, tier and mode limits, the three gaps) and new test file `tests/test_agent_memory_tool_usage.py` (30 tests). The audit found the CAO, COO, CMO and CTO fully wired (tools offered, user id and tier on the outcome, every call through the memory controller) and changed NO application code. Three gaps are open and need an owner decision, not a refactor: the CSO has a memory read but no memory tools (B-079), Dr. Aqua has no memory (B-080), consultation sub-tasks run with memory off (B-081). Not merged when written |
| 2026-12-23 | 1.11 | PR #120 (`8691d37`) | Backlog B-076, Phase 2 of the duplicate audit: `governance/routing_optimizer.py` renamed to `governance/immune_threshold_tuner.py`, because its old headline ("Gaussian optimizer, light") was wrong: it uses Welford statistics and a fixed step, not a Gaussian process. The old path is a re-export shim, so nothing that imported it breaks. Direct imports updated in `immune_routing.py`, `agents/cos_cost_tools.py` and five test files. No logic changed; one log line prefix changed (`routing_optimizer:` to `immune_threshold_tuner:`). Updated 0.2 (version), 3.1, 5.5, 6.6, 7, 7.2, 12, 13, 14.3. Not merged when written |
| 2026-12-23 | 1.10 | PR #119 (`2fd8068`) | Backlog B-075, Phase 1 of the duplicate audit: new package `app/shared` (`utils.naive_utc`, `constants.TIER_HIERARCHY` with `TIERS`, `normalize_tier`, `tier_level`). Three private `_naive_utc` copies and four copies of the tier ladder now use it (`memory/controller.py`, `orchestration/memory_controller.py`, `orchestration/optimization_engine.py`, `orchestration/orchestrator_agent.py`, `orchestration/agent_registry.py`); every old name still works. No gate, threshold or `mode()` changed. New section 6.6 (layers, not duplicates); updated 3.2 and 13. New test file `tests/test_shared_helpers.py`. Not merged when written |
| 2026-12-22 | 1.9 | `d6b4ece` | Immune system flags and endpoint screening (branch `feat/immune-system-screening`, commits `9b68a7d` and `d6b4ece`). `render.yaml` now declares `ENABLE_IMMUNE_SYSTEM="true"`, `ENABLE_QWEN_ROUTING="false"` and `ENABLE_CLAUDE_ROUTING="false"` on both services (the owner states the production dashboard already has the master switch on: `TODO: verify`, B-067). `cos_gateway.immune_blocked` screens the query on `/api/cos`, `/api/cao`, `/api/coo`, `/api/cmo`, `/api/cso` and `/api/boardroom` before any model call (a block is a 400); new section 7.4. Clarified that Tier 4 Haiku is a fail-safe that runs when a routing trigger fires, not a check on every message, and that with Qwen and Claude off no `immune_routing_decision` row is written. Updated 0.2 (version), 2 (organ map), 5 (callers and 5.2), 7, 9.4, 12.4, 13 (line counts), 14.1, 14.2 and 14.3. Documentation only in this commit: no code changed. Not merged to `main` when written, so none of this is live until merge and deploy |
| 2026-12-20 | 1.8 | `913bca1` | Backlog B-073, Part 3 of the Audited Documentation Automator (same flag `ENABLE_DOC_AUTOMATOR`, no new variable, NO new token): an APPROVED draft now becomes a branch `docs/auto-sync-pr-<n>`, a commit per document and a pull request into the default branch, then the audit row `doc_update_committed` (`original_pr_number`, `doc_pr_url`, `commit_hash`, on `DETAIL_KEYS`, no free text, so the guard exemption stays at three pairs). New `orchestration/doc_gitops.py` (reads both documents raw at the default branch's tip, checks every anchor against the real text, refuses anything but additions, writes nothing until the text is ready, stops at the first failure) and `doc_automator.commit_draft` (only an `approved` draft; a failure is logged and the draft becomes `failed`; the run never crashes). `doc_proposal_store` gains `committed`, `failed`, `mark_committed`, `mark_failed`. **`agents/tools.py` (a protected file, changed by a person-reviewed PR):** `github_create_branch`, `github_write_file` and `github_open_pr` gain the opt-in keyword `doc_sync=True`; with it the branch must be exactly `docs/auto-sync-pr-<1 to 9 digits>` and only the two documents may be written; without it nothing changes (owner decision A1). `github_write_file` gains `max_bytes` (default unchanged at 40 KB; only a `doc_sync` write of the two documents may go up to 400 KB, because the manual is about 190 KB; owner decision B1); `execution_plan.check_content` gains a `max_bytes` parameter with the same default. **Line endings (owner decision C1):** `main` stores both documents with LF, so they are committed with the line endings they already have; `ensure_crlf` exists and is tested but the commit path does not force CRLF into an LF file. `GITHUB_PAT` now needs Contents and Pull requests read/write for this. Updated 8.7, 9 (`GITHUB_PAT`), 13, 14.2 and the audit action list; `render.yaml` and `backend/.env.example` comments only. New test file `tests/test_doc_gitops.py` (57); `test_doc_automator.py` and `test_doc_review.py` updated for the new final step. Proven on a fake GitHub only |
| 2026-12-19 | 1.7 | `2032892` | Backlog B-073, Part 2 of the Audited Documentation Automator (same flag `ENABLE_DOC_AUTOMATOR`, no new variable): the COO now decides the CTO's draft with a NEW tool, `review_documentation_draft(draft_id, action, reasoning)` (`agents/doc_review_tools.py`; `approve` or `reject` exactly; COO only by the agent registry, the router and a second registry check; flag, kill switch and per-answer bound; a decision is final; no audit, no decision; a refusal writes no row). `review_internal_document` and the whole CSO / COO / CAO / CEO Internal RAG workflow are untouched, and the new tool cannot ingest. `doc_automator.run_pipeline` asks the COO after the draft is stored (`ask_coo`: no user tier, no memory, no library, `audit=False`) and ends at the decision: a rejection stops the run cleanly, an approval also ends it (Part 3 not built), a COO that does not call the tool leaves the draft pending (`coo_no_decision`). `doc_proposal_store` gains the statuses `approved` and `rejected`, `decide_draft` and `reopen_draft`. Two `AdminAuditLog` actions on `admin_store.DETAIL_KEYS`: `coo_approve_doc_update` and `coo_reject_doc_update` (`pr_number`, `draft_id`, `reasoning`). The free-text guard in `tests/test_mission_control_admin_api.py` is now relaxed for exactly three pairs (`FREE_TEXT_EXEMPTIONS`: the CTO's and the COO's `reasoning`), pinned by two tests. The COO's tool list gains one name, so four existing test files that pin that list were updated (`test_coo_approval`, `test_promote_memory`, `test_executive_capability` with a second named exception to its tool-name regex, and the importer list in `test_chief_of_staff`). The reasoning is not masked (it names variables); a real key in it is refused. Updated 8.7, the COO row of the agent table, 13, 14.2 and the audit action list (no new environment variable, so 9.4 is unchanged). New test file `tests/test_doc_review.py` (39). Commit and PR (Part 3) NOT built. Proven on a scripted COO only |
| 2026-12-19 | 1.6 | `c4b07e5` | Backlog B-073, Part 1 of the Audited Documentation Automator: new `POST /api/webhooks/github` (`api/webhooks.py`), new `orchestration/doc_automator.py` (HMAC-SHA256 signature check on the raw body, merged-PR filter, a background task that has the CTO DRAFT updates to `SYSTEM_MANUAL.md` and `docs/BACKLOG.md` only, checked in code: any other file refuses the whole draft) and `orchestration/doc_proposal_store.py` (in-memory, separate from the Internal RAG, never ingests). Three `AdminAuditLog` actions, all on `admin_store.DETAIL_KEYS`: `doc_automator_triggered`, `cto_draft_doc_update`, `doc_automator_webhook_auth_failed`. New flag `ENABLE_DOC_AUTOMATOR` (default off: the endpoint answers 200 and does nothing) and secret `GITHUB_WEBHOOK_SECRET`, both in `render.yaml` (both services) and `backend/.env.example`. New section 8.7; updated 9.4, 13, 14.2 and the audit action list. New test file `tests/test_doc_automator.py` (60). The guard in `tests/test_mission_control_admin_api.py` that bans free text in `DETAIL_KEYS` was relaxed for exactly one pair, `cto_draft_doc_update` / `reasoning` (owner decision). The COO review (Part 2) and the commit and PR (Part 3) are NOT built: Part 1 changes nothing in the repository. Proven on a scripted model only |
| 2026-12-19 | 1.5 | `f0b4db1` | Backlog B-071, Part 2 of the Gaussian RAG sweep (same flag `ENABLE_GAUSSIAN_RAG_OPTIMIZATION`, no new variable, no migration): the CAO, COO and CMO pass the plan's tuned `top_k` and `similarity_threshold` to their own library search and leave a numbers-only retrieval record (`params`, `relevance_score`, `token_cost`, `mean_similarity`, `cited_ratio`) under `executionMeta.chief_of_staff.applied.retrieval`. New `agents/exec_retrieval.py` (shared helper; shared ceiling `MAX_TUNED_TOP_K` = 10; cited ratio is `null`, not 0, when no valid `[n]` is found; blended 0.5 / 0.5 with the mean similarity only when known; computed from the pre-rewrite `model_text`); `exec_tools.cos_meta` and `plan_execution_meta` gain an optional `retrieval` argument (default `None`, byte-identical when absent). `read_knowledge_base`, the CTO's path, Dr. Aqua, CSO and `routing_optimizer.py` are untouched. New section 5.5 Part 2 block; updated 13 and 14.2. New test file `tests/test_exec_retrieval.py` (35). Flag off, nothing changes. Verified on a scripted model only |
| 2026-12-19 | 1.4 | `e8dcac3` | Backlog B-071, Part 1 of the Gaussian RAG sweep: new flag `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` (default off, an additional gate on `ORCHESTRATION_OPTIMIZER`); new tables `GaussianState` and `GaussianHarvestState` (migration `20261219120000_add_gaussian_rag_state`) and `governance/gaussian_state_store.py` holding the Gaussian optimizer's observations, harvest watermark, `rag_config` and `memory_config`, with the JSON files as fallback and a 60 s failure cooldown; `optimization_engine.effective_optimized_tiers()` adds the `internal` tier (the CTO's) with the flag on. New section 5.5; updated 7.2, 9.4, 13 and 14.2. New test file `tests/test_gaussian_state_store.py`. Flag off, nothing changes. `chunk_size` and `decay_rate` are still not applied per request; CAO, COO and CMO are not wired (Part 2). The migration is applied to the LOCAL database only |
| 2026-12-19 | 1.3 | `fff6fac` | Backlog B-010 and B-011: new `POST /api/cso/upload_outcome` (`api/cso_outcomes.py`) and the first writer of `FarmRecord` (`governance/farm_outcome_store.py`), so the 24 h job can settle predictions. Existing table, no migration. CEO key, one transaction with an `AdminAuditLog` row (`cso_upload_outcome`, on the `DETAIL_KEYS` allow-list). New section 6.5; updated 0.2, 6.1, 6.4, 9, 13, 14.2 and the audit action list. New test file `tests/test_cso_outcomes.py`. The loop itself (`optimization_engine._learn_memory`) is unchanged. No real outcome has been uploaded |
| 2026-12-19 | 1.2 | `9a20d74` | Backlog B-005: `MEMORY_CONTROLLER_MODE` is `enforce` in `render.yaml` on both services (was `shadow`); `tests/test_render_yaml.py` pins `enforce`; `backend/.env.example` explains the modes and keeps `shadow` for local runs. Updated sections 6.0, 8.1, 9, 11.6, 12.3, 13, 14.1 and 14.2 to match. The owner's statement that the migrations are applied and shadow was monitored is recorded as owner-stated, not verified. No application code changed |
| 2026-12-19 | 1.1 | `d205e2a` | Added section 15, Documentation Governance (MANDATORY): the rule, what to update for each kind of change, the drift checks, and its limits. Added `.github/PULL_REQUEST_TEMPLATE.md` with the mandatory documentation checklist. Updated 11.3, 13, 14.3 and 14.5 to match. No code changed |
| 2026-12-18 | 1.0 | `4de48cb` | Dead references to `PROJECT_CONTEXT.md` updated in 20 files (code, tests, `render.yaml`, `backend/.env.example`, `frontend/src/proxy.ts`). Live lookups now name `SYSTEM_MANUAL.md` (the CMO's `read_brand_file` allow-list and brand-rules check in `agents/exec_tools.py`, the CMO prompt text, the hotfix sandbox copy list). Comments that cited a section of the OLD file now say so and point at git history (`4de48cb`). No logic changed |
| 2026-12-18 | 1.0 | `4de48cb` | Created from `PROJECT_CONTEXT.md` (renamed with `git mv`), the DeepAqua Doctrine v1.0 with its Review, and the SaaS Brief. All 15 sections (0 to 14) rebuilt as tables, trees and lists, with every file and function reference checked against the repository. The 1,700-line phase history of the old file is not carried over: it stays in git at `4de48cb:PROJECT_CONTEXT.md` (see section 0). Code that named `PROJECT_CONTEXT.md` was fixed in the next commit (the second row below) |

### Old-name references that were deliberately left alone

These still say `PROJECT_CONTEXT.md` because they are records of what was true when they were written, or are not source code. Editing them would make them wrong.

| File | Why it is left |
|---|---|
| `backend/docs/capability_audit.md` | A dated audit: it quotes what the old file said |
| `backend/docs/mission_control_apis_design.md` | A design note: it asks for edits to the old file that were made there |
| `backend/docs/prompt_caching_design.md` | Cites a figure the old file held (a system prompt near 7,500 tokens) |
| `backend/docs/dr_aqua_airlock.diff` | A recorded patch. Changing its text would stop it describing the patch it records |

Check: `git grep -n -i project_context -- backend/app` returns nothing.
