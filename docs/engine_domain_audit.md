# Engine / Domain audit of `backend/app/`

Generated 2026-12-31 on branch `refactor/engine-domain-plugin` (from `main` at `f329f67`). Input to the engine/domain-plugin consolidation.

## How to read this

- **ENGINE**: domain-agnostic. It would work unchanged for another domain (for example IronWall).
- **DOMAIN**: aquaculture-specific content or behaviour.
- **HYBRID**: a generic mechanism with aquaculture content mixed into the same file. This is what needs refactoring.

### Evidence level (read this before trusting a row)

The column **Evidence** says how each row was decided. It is not equally strong for every file:

- `read`: the code was read for this audit.
- `partial`: the file's header, symbols and imports were read, not every line.
- `inferred`: classified from the file name, the density of aquaculture terms (a regex count of `aquacult|tilapia|shrimp|fish|farm|...`) and the import graph. **Treat these rows as a first pass.** A person who knows the file should confirm them before it is moved.

A low term count does not prove a file is generic: a prompt can be domain-specific without the words. A high count does not prove the file is domain code: many hits are in comments.

## Summary

262 Python files under `backend/app/` (54,338 lines).

| Class | Files | read | partial | inferred |
|---|---:|---:|---:|---:|
| ENGINE | 160 | 0 | 16 | 144 |
| DOMAIN | 15 | 2 | 4 | 9 |
| HYBRID | 87 | 5 | 8 | 74 |

Refactoring needed: **97** files. Every HYBRID is a refactor candidate, plus a few ENGINE files that import the agent roster and a few DOMAIN files whose text should move into the plugin.

## Cross-cutting findings

1. **The roster is wired into the engine.** `app.agents.registry` (the six agents) is imported by `governance/kill_switch.py`, `memory/controller.py` and `orchestration/llm_executor.py`. Those three are otherwise generic. The roster should be injected, not imported.
2. **Prompts are Python strings.** `app/prompts/*_prompt.py` hold the role prompts and append generic blocks (`response_style`, `communication_protocol`) at import time. The aquaculture text can move to markdown, but the append order and the length ceilings pinned by tests (for example the CTO prompt under 17,500 tokens) must be preserved byte for byte.
3. **Domain keys are hardcoded in three places**: `orchestration/domain_registry.py` (the seven domains), `orchestration/jit_context.py` (`DOMAIN_BY_AGENT`) and `orchestration/jit_fetcher.py` (the PubMed scope strings and `ARXIV_DOMAINS`).
4. **Tool specs mix plumbing and domain.** `agents/exec_tools.py` builds `read_farm_records` and `read_knowledge_base` specs in code, from `governance/farm_records.py`'s `ROLE_KINDS`.
5. **Product identity** (the app title, `/api/chat`, the aquaculture gatekeeper) sits in `main.py`.
6. **Tests import `app.*` 1,055 times** and patch `app.*` paths about 50 times, so moving files would break them. See the plan in `docs/porting_guide.md`.

## Classification table

| File path | Classification | Reason | Refactoring needed | Evidence | Lines | Term hits |
|---|---|---|---|---|---:|---:|
| `backend/app/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/agents/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/agents/base_constitution.py` | ENGINE | The 16-clause executive constitution (domain-neutral). | no | inferred | 141 | 2 |
| `backend/app/agents/cao_agent.py` | HYBRID | Agent loop is generic. The prompt wiring, JIT domain and farm tools are aquaculture. | yes | partial | 388 | 8 |
| `backend/app/agents/cao_reasoning.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 372 | 0 |
| `backend/app/agents/ceo_agent.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 31 | 0 |
| `backend/app/agents/chat_reply.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 92 | 0 |
| `backend/app/agents/cmo_agent.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 511 | 4 |
| `backend/app/agents/cmo_authorization.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 326 | 2 |
| `backend/app/agents/consult_context.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 142 | 0 |
| `backend/app/agents/consult_quality_gate.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 307 | 1 |
| `backend/app/agents/consult_synthesis.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 254 | 1 |
| `backend/app/agents/consultation.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 289 | 1 |
| `backend/app/agents/coo_agent.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 385 | 4 |
| `backend/app/agents/coo_emergency_tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 167 | 0 |
| `backend/app/agents/coo_escalation.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 134 | 0 |
| `backend/app/agents/coo_review.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 175 | 0 |
| `backend/app/agents/coo_tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 737 | 0 |
| `backend/app/agents/cos_agent.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 350 | 0 |
| `backend/app/agents/cos_cost_tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 328 | 0 |
| `backend/app/agents/council.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 1091 | 1 |
| `backend/app/agents/council_governance.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 176 | 0 |
| `backend/app/agents/cross_validation.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 228 | 0 |
| `backend/app/agents/cso_agent.py` | HYBRID | Agent loop is generic. SCIENCE_DOMAINS, the fish-health keyword rule and the engineering redirect are aquaculture. | yes | partial | 536 | 18 |
| `backend/app/agents/cto_agent.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 1286 | 23 |
| `backend/app/agents/cto_authorization.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 225 | 0 |
| `backend/app/agents/cto_code_tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 314 | 0 |
| `backend/app/agents/cto_emergency_tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 932 | 1 |
| `backend/app/agents/cto_response_validator.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 94 | 0 |
| `backend/app/agents/cto_schemas.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 19 | 0 |
| `backend/app/agents/cto_tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 441 | 3 |
| `backend/app/agents/database/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/agents/database/utils/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/agents/decomposer.py` | HYBRID | Sub-task decomposer that lists the aquaculture domains. | yes | inferred | 75 | 5 |
| `backend/app/agents/diagnostics.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 258 | 0 |
| `backend/app/agents/doc_review_tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 141 | 0 |
| `backend/app/agents/dr_aqua.py` | DOMAIN | Public aquaculture assistant (prompt, persona, airlock). | no | partial | 108 | 39 |
| `backend/app/agents/dr_aqua_guards.py` | DOMAIN | Dr. Aqua answer guards. | no | inferred | 178 | 6 |
| `backend/app/agents/exec_approval.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 106 | 0 |
| `backend/app/agents/exec_checks.py` | HYBRID | Read-before-write checks with brand and farm specifics. | yes | inferred | 189 | 5 |
| `backend/app/agents/exec_diagnostics.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 178 | 0 |
| `backend/app/agents/exec_requests.py` | HYBRID | Approval-request validation with farm-sensitivity rules. | yes | inferred | 163 | 6 |
| `backend/app/agents/exec_retrieval.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 167 | 0 |
| `backend/app/agents/exec_tools.py` | HYBRID | Tool-loop plumbing, budgets and dispatch are generic. read_farm_records, read_knowledge_base wording, the JIT tool description and the ROLES/READ_TOOLS tables are aquaculture. | yes | read | 629 | 20 |
| `backend/app/agents/execution_plan.py` | ENGINE | Path and secret rules for plans. | no | inferred | 239 | 0 |
| `backend/app/agents/gatekeeper.py` | DOMAIN | Haiku scope check: is this aquaculture? | yes | inferred | 49 | 15 |
| `backend/app/agents/guard_rules.py` | DOMAIN | Scope rules phrased for aquaculture. | yes | inferred | 107 | 12 |
| `backend/app/agents/hotfix_git.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 232 | 0 |
| `backend/app/agents/hotfix_io.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 297 | 0 |
| `backend/app/agents/hotfix_support.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 412 | 1 |
| `backend/app/agents/image_tool.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 212 | 1 |
| `backend/app/agents/internal_rag_tools.py` | HYBRID | Tool loop for internal RAG with aquaculture wording. | yes | inferred | 326 | 8 |
| `backend/app/agents/knowledge_queue.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 181 | 1 |
| `backend/app/agents/language_guard.py` | HYBRID | Language guard with some aquaculture terms. | yes | inferred | 259 | 10 |
| `backend/app/agents/llm_cache.py` | ENGINE | Prompt-cache helper. | no | inferred | 172 | 1 |
| `backend/app/agents/memory_tools.py` | ENGINE | save_memory and search_memory. | no | inferred | 743 | 1 |
| `backend/app/agents/model_tiers.py` | ENGINE | Tier-name to model-id allow-list. | no | inferred | 44 | 0 |
| `backend/app/agents/operational_approval.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 158 | 0 |
| `backend/app/agents/plain_summary.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 100 | 0 |
| `backend/app/agents/plan_checks.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 184 | 0 |
| `backend/app/agents/prediction_tools.py` | HYBRID | record_prediction mechanism is generic. Examples and units are farm-related. | yes | inferred | 364 | 26 |
| `backend/app/agents/registry.py` | HYBRID | The agent table (ids, key env names, handlers) is the live aquaculture roster. The lookup and kill-switch plumbing is generic. | yes | partial | 119 | 8 |
| `backend/app/agents/safe_to_implement.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 149 | 0 |
| `backend/app/agents/sandbox_runner.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 275 | 0 |
| `backend/app/agents/specialist_debug.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 90 | 0 |
| `backend/app/agents/tier4_routing.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 103 | 0 |
| `backend/app/agents/tools.py` | ENGINE | Agent infrastructure (tools, memory, hotfix, sandbox, CTO tooling). | no | inferred | 519 | 3 |
| `backend/app/api/__init__.py` | ENGINE | Package marker. | no | inferred | 2 | 0 |
| `backend/app/api/admin/__init__.py` | ENGINE | Package marker. | no | inferred | 2 | 0 |
| `backend/app/api/admin/agents/__init__.py` | ENGINE | Package marker. | no | inferred | 2 | 0 |
| `backend/app/api/admin/agents/kill.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 94 | 0 |
| `backend/app/api/admin/agents/reset.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 54 | 0 |
| `backend/app/api/admin/agents/status.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 80 | 1 |
| `backend/app/api/admin/audit.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 73 | 0 |
| `backend/app/api/admin/common.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 59 | 0 |
| `backend/app/api/admin/conflicts.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 96 | 0 |
| `backend/app/api/admin/emotional_memory.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 60 | 0 |
| `backend/app/api/admin/escalations.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 95 | 0 |
| `backend/app/api/admin/immune.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 47 | 0 |
| `backend/app/api/admin/ingestion.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 120 | 0 |
| `backend/app/api/admin/predictions.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 41 | 0 |
| `backend/app/api/admin/scenarios.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 96 | 1 |
| `backend/app/api/admin/token_ledger.py` | ENGINE | Admin read/write endpoints over audit, kill switch, ingestion and ledgers. No domain logic. | no | inferred | 98 | 0 |
| `backend/app/api/audit_logs.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 124 | 0 |
| `backend/app/api/authorization.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 245 | 0 |
| `backend/app/api/boardroom.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 711 | 2 |
| `backend/app/api/cao.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 179 | 0 |
| `backend/app/api/ceo_notifications.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 62 | 0 |
| `backend/app/api/cmo.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 125 | 0 |
| `backend/app/api/consult.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 47 | 0 |
| `backend/app/api/coo.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 89 | 0 |
| `backend/app/api/coo_decisions.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 78 | 0 |
| `backend/app/api/cos.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 252 | 0 |
| `backend/app/api/cos_gateway.py` | HYBRID | Chief-of-Staff gateway that names agents. | yes | inferred | 238 | 4 |
| `backend/app/api/council.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 170 | 0 |
| `backend/app/api/council_sessions.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 70 | 0 |
| `backend/app/api/cross_check.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 56 | 0 |
| `backend/app/api/cso.py` | HYBRID | CSO endpoint: plumbing generic, fish-health scope rule. | yes | inferred | 155 | 5 |
| `backend/app/api/cso_outcomes.py` | DOMAIN | Farm outcome upload. | no | inferred | 164 | 11 |
| `backend/app/api/cso_upload.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 75 | 0 |
| `backend/app/api/cto.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 238 | 0 |
| `backend/app/api/diagnostics.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 272 | 3 |
| `backend/app/api/documents.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 237 | 0 |
| `backend/app/api/donations.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 209 | 0 |
| `backend/app/api/dr_aqua.py` | DOMAIN | Public Dr. Aqua endpoint (airlock, upsell, tiers). | no | inferred | 246 | 56 |
| `backend/app/api/fetch_orchestration.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 71 | 0 |
| `backend/app/api/founder_console.py` | HYBRID | Console feed that lists the roster. | yes | inferred | 287 | 5 |
| `backend/app/api/memory.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 118 | 0 |
| `backend/app/api/operations.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 38 | 0 |
| `backend/app/api/orchestrate.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 61 | 0 |
| `backend/app/api/security.py` | HYBRID | Key checks are generic. The per-agent key names are the roster. | yes | inferred | 230 | 14 |
| `backend/app/api/studio.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 154 | 5 |
| `backend/app/api/webhooks.py` | HYBRID | Endpoint plumbing is generic. The endpoint serves one named aquaculture agent. | yes | inferred | 63 | 0 |
| `backend/app/data/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/data/data_collection.py` | DOMAIN | Collects farm and aquaculture data. | no | inferred | 55 | 2 |
| `backend/app/governance/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/governance/admin_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 516 | 1 |
| `backend/app/governance/audit.py` | ENGINE | AgentAuditLog writer. Depends only on db, scoring and task_events. | no | partial | 334 | 0 |
| `backend/app/governance/audit_report.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 151 | 0 |
| `backend/app/governance/ceo_notifications.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 152 | 0 |
| `backend/app/governance/claude_client.py` | ENGINE | Tier 3 Claude client. | no | inferred | 153 | 1 |
| `backend/app/governance/conflict_audit.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 84 | 1 |
| `backend/app/governance/conscious_audit.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 72 | 0 |
| `backend/app/governance/console_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 84 | 0 |
| `backend/app/governance/coo_governance.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 42 | 0 |
| `backend/app/governance/cost_governance.py` | ENGINE | Budget ledgers (CostGovernor, JitFetchBudget). No app.* imports and no domain terms. | no | partial | 389 | 0 |
| `backend/app/governance/council_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 192 | 0 |
| `backend/app/governance/db.py` | ENGINE | Postgres access helper. No app.* imports. | no | partial | 195 | 0 |
| `backend/app/governance/donation_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 179 | 0 |
| `backend/app/governance/emotional_memory_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 159 | 0 |
| `backend/app/governance/farm_outcome_store.py` | DOMAIN | Writes FarmRecord outcomes for the learning loop. | no | inferred | 117 | 20 |
| `backend/app/governance/farm_records.py` | DOMAIN | Role-scoped reads of FarmRecord (water quality, feeding, inventory, cost). | no | read | 90 | 4 |
| `backend/app/governance/fetch_queue.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 219 | 0 |
| `backend/app/governance/gaussian_state_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 308 | 0 |
| `backend/app/governance/graphify_safeguards.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 159 | 0 |
| `backend/app/governance/immune_guardrails.py` | HYBRID | Injection and output screens are generic. _ROLES and _VOCAB describe the aquaculture roles and the screening prompts name an aquaculture company. | yes | partial | 246 | 8 |
| `backend/app/governance/immune_normalize.py` | ENGINE | Unicode and obfuscation normalisation for the Tier 1 regex screen. No app.* imports. | no | partial | 164 | 3 |
| `backend/app/governance/immune_review.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 136 | 0 |
| `backend/app/governance/immune_routing.py` | ENGINE | Tier 2/3/4 routing logic with adaptive thresholds. | no | partial | 271 | 1 |
| `backend/app/governance/immune_threshold_tuner.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 188 | 0 |
| `backend/app/governance/ingestion_audit_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 97 | 0 |
| `backend/app/governance/internal_rag_access.py` | HYBRID | Access rules with aquaculture agent names. | yes | inferred | 51 | 2 |
| `backend/app/governance/internal_rag_approval.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 314 | 0 |
| `backend/app/governance/internal_rag_ingestor.py` | HYBRID | Ingest pipeline with aquaculture classifications. | yes | inferred | 209 | 4 |
| `backend/app/governance/kill_switch.py` | ENGINE | Per-agent kill state. It imports app.agents.registry for the agent list, which should be injected. | yes | partial | 239 | 0 |
| `backend/app/governance/learned_state_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 121 | 0 |
| `backend/app/governance/operations_log.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 179 | 0 |
| `backend/app/governance/prediction_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 256 | 0 |
| `backend/app/governance/qwen_client.py` | ENGINE | Tier 2 Qwen client. | no | partial | 519 | 2 |
| `backend/app/governance/rate_limit.py` | ENGINE | Per-key rate limiting. No app.* imports. | no | partial | 136 | 6 |
| `backend/app/governance/red_team_prompts.py` | HYBRID | Attack prompts: generic attacks mixed with aquaculture-themed ones. | yes | inferred | 139 | 8 |
| `backend/app/governance/routing_audit.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 258 | 0 |
| `backend/app/governance/routing_optimizer.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 12 | 0 |
| `backend/app/governance/scenario_audit.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 70 | 0 |
| `backend/app/governance/scoring.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 128 | 0 |
| `backend/app/governance/strategic_framework.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 142 | 1 |
| `backend/app/governance/strategy_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 262 | 2 |
| `backend/app/governance/task_events.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 111 | 0 |
| `backend/app/governance/tech_literature_ingest.py` | HYBRID | Haiku call, marker fencing, arXiv fetch and reply parsing are generic. The summary prompt and topic lists are aquaculture technology. jit_fetcher depends on it. | yes | inferred | 400 | 55 |
| `backend/app/governance/tech_literature_store.py` | ENGINE | Governance plumbing (audit, cost, kill switch, immune, stores). | no | inferred | 238 | 0 |
| `backend/app/governance/tier4_classifier.py` | ENGINE | Complexity scoring for Tier 4 routing. | no | partial | 352 | 0 |
| `backend/app/governance/tone_polisher.py` | ENGINE | Constitutional tone rewrite. Depends on model_tiers and llm_executor.thinking_for. | no | partial | 321 | 0 |
| `backend/app/main.py` | HYBRID | FastAPI wiring, CORS and startup jobs are generic. The app title, the aquaculture gatekeeper, /api/chat and the agent routers are the aquaculture product. | yes | read | 290 | 27 |
| `backend/app/memory/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/memory/controller.py` | ENGINE | Epistemic memory controller (probation, caps, decay). It imports agents.registry and agents.memory_tools, which should be injected. | yes | partial | 1246 | 0 |
| `backend/app/memory/handles.py` | ENGINE | Memory plumbing. | no | inferred | 53 | 0 |
| `backend/app/models/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/models/conflict.py` | ENGINE | Data models. | no | inferred | 64 | 0 |
| `backend/app/models/conscious.py` | ENGINE | Data models. | no | inferred | 57 | 0 |
| `backend/app/models/donation.py` | ENGINE | Data models. | no | inferred | 133 | 0 |
| `backend/app/models/ingestion_audit.py` | ENGINE | Data models. | no | inferred | 62 | 0 |
| `backend/app/models/prediction.py` | ENGINE | Data models. | no | inferred | 76 | 0 |
| `backend/app/models/scenario.py` | HYBRID | Scenario model with farm fields. | yes | inferred | 120 | 2 |
| `backend/app/models/tech_literature.py` | DOMAIN | Tech-literature table model. | no | inferred | 30 | 3 |
| `backend/app/orchestration/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/orchestration/agent_registry.py` | HYBRID | RegisteredAgent, tier gating and capability lookup are generic. The six agents, capabilities and tool names are the aquaculture roster. | yes | read | 114 | 11 |
| `backend/app/orchestration/authority.py` | ENGINE | Orchestration plumbing. | no | inferred | 127 | 0 |
| `backend/app/orchestration/auto_approval_rules.py` | ENGINE | Orchestration plumbing. | no | inferred | 180 | 2 |
| `backend/app/orchestration/boardroom_memory.py` | ENGINE | Orchestration plumbing. | no | inferred | 281 | 3 |
| `backend/app/orchestration/chief_of_staff.py` | HYBRID | Routing and decomposition engine that names the six aquaculture agents and their tools. | yes | inferred | 1184 | 20 |
| `backend/app/orchestration/conflict_detector.py` | ENGINE | Cross-agent conflict detection. | no | inferred | 389 | 4 |
| `backend/app/orchestration/conscious_layer.py` | ENGINE | Orchestration plumbing. | no | inferred | 141 | 0 |
| `backend/app/orchestration/cos_deterministic.py` | ENGINE | Orchestration plumbing. | no | inferred | 229 | 2 |
| `backend/app/orchestration/cos_synthesis.py` | HYBRID | Synthesis step with aquaculture wording. | yes | inferred | 83 | 2 |
| `backend/app/orchestration/coverage_tracker.py` | ENGINE | Orchestration plumbing. | no | inferred | 157 | 0 |
| `backend/app/orchestration/doc_automator.py` | ENGINE | Orchestration plumbing. | no | inferred | 571 | 1 |
| `backend/app/orchestration/doc_gitops.py` | ENGINE | Orchestration plumbing. | no | inferred | 286 | 0 |
| `backend/app/orchestration/doc_proposal_store.py` | ENGINE | Orchestration plumbing. | no | inferred | 175 | 0 |
| `backend/app/orchestration/domain_registry.py` | HYBRID | Validation machinery (Source, DomainConfig, reliability caps) is generic. The seven domains, sources, queries and URLs are aquaculture data. | yes | read | 371 | 210 |
| `backend/app/orchestration/epistemic_tagger.py` | HYBRID | Source-reliability tagging is generic. The host lists and domain labels are aquaculture. | yes | inferred | 142 | 17 |
| `backend/app/orchestration/feedback_tracker.py` | ENGINE | Orchestration plumbing. | no | inferred | 62 | 1 |
| `backend/app/orchestration/fetch_orchestrator.py` | ENGINE | Orchestration plumbing. | no | inferred | 467 | 3 |
| `backend/app/orchestration/fetch_scheduler.py` | ENGINE | Orchestration plumbing. | no | inferred | 125 | 1 |
| `backend/app/orchestration/gaussian_optimizer.py` | ENGINE | Orchestration plumbing. | no | inferred | 442 | 0 |
| `backend/app/orchestration/internal_knowledge.py` | HYBRID | Internal-RAG helper with aquaculture wording in its prompts. | yes | inferred | 92 | 6 |
| `backend/app/orchestration/jit_context.py` | HYBRID | Gate order and prompt injection are generic. DOMAIN_BY_AGENT maps cao/cso to aquaculture domains. | yes | partial | 230 | 7 |
| `backend/app/orchestration/jit_fetcher.py` | HYBRID | Pipeline, cache, budget and keyword relaxation are generic. The PubMed scope strings, the arXiv domain list and the domain keys (from domain_registry) are aquaculture. | yes | read | 447 | 93 |
| `backend/app/orchestration/llm_executor.py` | ENGINE | Model-call runner (thinking settings, kill switch, audit). It imports app.agents.registry for the agent list, which should be injected. | yes | partial | 443 | 4 |
| `backend/app/orchestration/memory_controller.py` | ENGINE | Predictive-memory layer. Term hits are in comments. | no | inferred | 971 | 13 |
| `backend/app/orchestration/novelty_protocol.py` | HYBRID | Protocol mechanism is generic. The prompt text and examples are aquaculture. | yes | inferred | 418 | 26 |
| `backend/app/orchestration/optimization_engine.py` | ENGINE | Orchestration plumbing. | no | inferred | 1165 | 1 |
| `backend/app/orchestration/orchestration_ledger.py` | ENGINE | Orchestration plumbing. | no | inferred | 407 | 1 |
| `backend/app/orchestration/orchestrator_agent.py` | HYBRID | Query classifier and plan builder are generic in shape. Agent ids and keyword rules are aquaculture. | yes | inferred | 495 | 32 |
| `backend/app/orchestration/parallel_executor.py` | ENGINE | Orchestration plumbing. | no | inferred | 425 | 0 |
| `backend/app/orchestration/proposal_automator.py` | ENGINE | Orchestration plumbing. | no | inferred | 90 | 0 |
| `backend/app/orchestration/rag_retriever.py` | ENGINE | Chunk, embed, search and format. The 7 term hits are in comments. | no | partial | 150 | 7 |
| `backend/app/orchestration/scenario_modeler.py` | HYBRID | What-if modelling mechanism is generic. The scenario variables are farm variables. | yes | inferred | 544 | 14 |
| `backend/app/orchestration/sentiment_detector.py` | ENGINE | Orchestration plumbing. | no | inferred | 151 | 2 |
| `backend/app/orchestration/shared_context.py` | HYBRID | Shared-context builder with some farm fields. | yes | inferred | 359 | 8 |
| `backend/app/orchestration/strategic_layer.py` | ENGINE | Orchestration plumbing. | no | inferred | 140 | 0 |
| `backend/app/orchestration/synthesizer.py` | ENGINE | Orchestration plumbing. | no | inferred | 1063 | 4 |
| `backend/app/orchestration/tone_adjuster.py` | ENGINE | Orchestration plumbing. | no | inferred | 101 | 0 |
| `backend/app/prompts/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/prompts/cao_prompt.py` | DOMAIN | Chief Aquaculture Officer prompt: company DNA, sea tilapia strain, aquaculture mandate. | yes | read | 141 | 72 |
| `backend/app/prompts/chat_style.py` | ENGINE | Chat formatting rules. | no | inferred | 180 | 4 |
| `backend/app/prompts/cmo_prompt.py` | DOMAIN | Marketing prompt with Century Aqua brand rules. | yes | partial | 156 | 30 |
| `backend/app/prompts/communication_protocol.py` | HYBRID | Zero-friction protocol is generic. Role keys and examples are aquaculture. | yes | inferred | 104 | 10 |
| `backend/app/prompts/consult_prompts.py` | ENGINE | Tier 4 consultation prompts with no domain terms. | no | inferred | 34 | 0 |
| `backend/app/prompts/coo_prompt.py` | DOMAIN | Operations prompt for aquaculture operations. | yes | partial | 165 | 12 |
| `backend/app/prompts/cos_prompt.py` | HYBRID | Chief-of-Staff framing with a small aquaculture note. | yes | partial | 43 | 5 |
| `backend/app/prompts/council_prompts.py` | HYBRID | Council prompts for the six roles. | yes | inferred | 122 | 9 |
| `backend/app/prompts/cso_prompt.py` | DOMAIN | Chief Science Officer prompt: fish pathology and vaccines. | yes | partial | 119 | 30 |
| `backend/app/prompts/cto_prompt.py` | HYBRID | Software-engineering rules (generic) tied to this repo and its protected files. | yes | partial | 240 | 8 |
| `backend/app/prompts/exec_tools_prompt.py` | HYBRID | Tool-usage prompt naming farm tools. | yes | inferred | 105 | 8 |
| `backend/app/prompts/persona.py` | DOMAIN | Dr. Aqua and executive personas (73 term hits). | yes | inferred | 289 | 73 |
| `backend/app/prompts/response_style.py` | HYBRID | Style rules are generic. Examples are aquaculture and blocks are keyed to role ids. | yes | inferred | 100 | 19 |
| `backend/app/prompts/role_protocols.py` | HYBRID | Per-role leading rules. | yes | inferred | 65 | 6 |
| `backend/app/rag/__init__.py` | ENGINE | Package marker. | no | inferred | 13 | 1 |
| `backend/app/rag/document_processor.py` | ENGINE | RAG plumbing. | no | inferred | 462 | 2 |
| `backend/app/rag/embeddings.py` | ENGINE | OpenAI embeddings client. No app.* imports. | no | partial | 90 | 0 |
| `backend/app/rag/ingestion.py` | ENGINE | RAG plumbing. | no | inferred | 85 | 0 |
| `backend/app/rag/knowledge_retriever.py` | HYBRID | Confidence score and per-agent filtering are generic. KNOWLEDGE_NAMESPACE and the agent_access_list convention are the domain's RAG config. | yes | partial | 452 | 11 |
| `backend/app/rag/retrieval.py` | ENGINE | RAG plumbing. | no | inferred | 204 | 1 |
| `backend/app/rag/vector_db.py` | ENGINE | Pinecone wrapper. The executive-memory namespace is an env setting. | no | partial | 228 | 0 |
| `backend/app/rag/web_ingest.py` | ENGINE | URL ingestion. | no | inferred | 229 | 2 |
| `backend/app/rag/web_search.py` | ENGINE | RAG plumbing. | no | inferred | 145 | 1 |
| `backend/app/shared/__init__.py` | ENGINE | Package marker. | no | inferred | 1 | 0 |
| `backend/app/shared/constants.py` | ENGINE | Tier ladder. | no | partial | 36 | 0 |
| `backend/app/shared/utils.py` | ENGINE | Small helpers. | no | inferred | 31 | 0 |
| `backend/app/studio/__init__.py` | ENGINE | Package marker. | no | inferred | 2 | 1 |
| `backend/app/studio/asset_data.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 108 | 1 |
| `backend/app/studio/asset_generator.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 87 | 1 |
| `backend/app/studio/asset_render.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 71 | 1 |
| `backend/app/studio/audit.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 41 | 1 |
| `backend/app/studio/chapter_generator.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 51 | 1 |
| `backend/app/studio/chapter_loop.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 42 | 1 |
| `backend/app/studio/chapter_prompt.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 76 | 4 |
| `backend/app/studio/common.py` | HYBRID | Studio helpers with DeepAqua constants. | yes | inferred | 96 | 8 |
| `backend/app/studio/cost.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 63 | 1 |
| `backend/app/studio/document_assembler.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 82 | 1 |
| `backend/app/studio/document_planner.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 42 | 1 |
| `backend/app/studio/docx_builder.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 208 | 1 |
| `backend/app/studio/llm.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 63 | 1 |
| `backend/app/studio/markdown_blocks.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 98 | 1 |
| `backend/app/studio/outline_schema.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 102 | 4 |
| `backend/app/studio/pdf_builder.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 205 | 2 |
| `backend/app/studio/pipeline.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 72 | 1 |
| `backend/app/studio/registry.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 39 | 1 |
| `backend/app/studio/report_delivery.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 66 | 1 |
| `backend/app/studio/report_storage.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 124 | 1 |
| `backend/app/studio/report_types.py` | HYBRID | Generic report pipeline (planner, assembler, docx and pdf builders) branded for DeepAqua Studio. | yes | inferred | 62 | 1 |
| `backend/app/studio/template.py` | HYBRID | Report template with DeepAqua branding. | yes | inferred | 52 | 7 |

