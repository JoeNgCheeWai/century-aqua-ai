# Century Aqua AI - Project Backlog

- **Last Updated:** December 25, 2026
- **Owner:** Joe Ng (CEO)
- **Executor:** AI CTO (Cline)
- **Status:** Active Development
- **Verified against:** `origin/main` at `7643733` (PR #95)
- **Companion:** `SYSTEM_MANUAL.md` says how the system works today. This file says what to build next.

## How to use this file (rules for the AI CTO)

- Pick the highest item whose `Depends on` items are all `[x]`.
- Audit before build: read the matching `SYSTEM_MANUAL.md` section and search the code first. Each item lists what already exists.
- One PR per item. Flag-gated, default off. Update `SYSTEM_MANUAL.md` in the same PR.
- Tick `[x]` only after the PR is merged. Add the PR number.
- Never merge your own PR. Never touch a dashboard (Render, Vercel, Neon, GitHub): ask Joe.
- `Who: Joe` means only Joe can do it. `Who: AI` means a PR.
- IDs are stable. Never reuse one.
- Priority: P0 now, P1 next, P2 later, P3 future.

## 🚀 Current Sprint / Focus

- [x] **B-001** PR #94 Memory Controller prerequisites (tier plumbing, probation review, learned state in Postgres, event-loop protection) — **MERGED** (`4de48cb`)
- [x] **B-002** PR #95 `SYSTEM_MANUAL.md` and dead-reference fixes (20 files) — **MERGED** (`7643733`)
- [ ] **B-003** Apply the Memory Controller migration to a STAGING Neon branch and monitor for 1 week (P0, Who: Joe, with AI reading the logs)
  - Migration: `frontend/prisma/migrations/20261218100000_add_memory_rule_and_source_reliability`
  - The `Prisma migrate` workflow uses the PRODUCTION secret only. For a Neon branch run `npx prisma migrate deploy --config prisma7.config.ts` from `frontend/` with `DATABASE_URL` set to the branch's direct (non-pooled) URL.
  - Staging service `caip-backend-staging` follows branch `feat/memory-controller`. That branch is NOT on origin (checked). Confirm the service exists, or repoint it (changing `render.yaml` needs a `tests/test_render_yaml.py` update).
  - Watch: the log line "the MemoryRule/SourceReliability tables do not exist" must be gone.
  - Watch: `GET /api/admin/audit?action=memory_decision` rows, and `scripts/memory_decision_report.py --days 7`. A non-Render process may need `ALLOW_REMOTE_GOVERNANCE_DB=1` for that one command.
  - RISK: staging has no real users, so shadow mode may log nothing. A quiet week is not evidence. Feed test traffic, or read the report from production shadow data (B-004).
  - Done when: 7 days, no warning, the report read and its numbers written into this item.
- [ ] **B-004** Production Neon migration: verify status (P0, Who: Joe)
  - Status is UNVERIFIED. The AI has never run it against Neon (it was applied to the local database by hand).
  - Verify: re-run the `Prisma migrate` workflow. It is safe to repeat and says nothing is pending if applied. Or check the production deploy log for the warning above.
  - Also confirm `20261211235218_add_prediction` is applied (`Prediction` table).
  - Done when: both migrations confirmed applied and recorded here.
- [x] **B-005** Flip `MEMORY_CONTROLLER_MODE` to `enforce` (P0, Who: AI writes the PR, Joe sets any dashboard value) — **PR OPEN** (`feat/memory-controller-enforce`). Ticked at the owner's request while the PR is open; enforce is live only if Render applies `render.yaml` to the service after the merge (production auto-deploys from `main`, but whether it is Blueprint-linked is owner-only, B-067); otherwise set the variable in the Render dashboard
  - Depends on: B-003, B-004.
  - Gates before the PR: the decision report read on real traffic, and `INTERNAL_CEO_KEY` set in Render (the review endpoints need it).
  - Change: `render.yaml` value `shadow` to `enforce`. `tests/test_render_yaml.py` line 117 pins `shadow` and must be changed in the same PR, on purpose.
  - Rollback: set `shadow` or `off` in the dashboard. No deploy needed.
  - Held (probation) memories are reviewed with `GET /api/memory/probation` and `POST /api/memory/{signature}/promote`. There is no UI for it yet (B-035). Plan for curl until then.
  - Done: `render.yaml` (both services) and `tests/test_render_yaml.py` now say `enforce`; `backend/.env.example` explains the modes and keeps `shadow` for local runs; SYSTEM_MANUAL 6.0 and 14.2 updated. No application code changed.
  - On the owner's word, not verified: the migrations are applied (B-003 and B-004 stay open until evidence is recorded there) and shadow mode was monitored. `INTERNAL_CEO_KEY` in Render is NOT confirmed (B-067); without it the probation list cannot be reviewed.
  - Done when: merged and enforce live. The first-week review is B-069, which stays open.
- [ ] **B-069** Review the first week of `enforce` (P0, Who: Joe, AI reads the report)
  - Depends on: B-005 merged and deployed.
  - Read: `scripts/memory_decision_report.py --days 7` (blocked and held counts by reason), `GET /api/admin/audit?action=memory_decision`, `GET /api/memory/probation`.
  - Look for: a high share of refused writes (the salience thresholds are PROVISIONAL, `memory/controller.py` docstring), free-tier users losing episodic memory by design, an empty probation list (nothing borderline) or a long one (nobody reviewing it).
  - Confirm enforce is really live: a log line `memory controller [enforce] ...` (it says `[shadow]` today) and `memory_decision` audit rows with `mode` `enforce`. If not, the service did not take `render.yaml`: set `MEMORY_CONTROLLER_MODE=enforce` in the Render dashboard.
  - Confirm: `INTERNAL_CEO_KEY` is set in Render, or the probation endpoints answer 503.
  - Rollback if it goes badly: `MEMORY_CONTROLLER_MODE=shadow`.
  - Also record here: the evidence for B-003 and B-004.
  - Done when: a week of numbers is written into this item and the thresholds are kept or retuned.

## 🧠 Phase 1: Complete the AI Layer (Priority: High)

Gate for Phase 2: B-010 to B-013 done and validated.

- [x] **B-010** Epistemic calibration loop: prove it works end to end (P1, Who: AI) — **PR OPEN** (`feat/outcome-ingestion-calibration`). Ticked at the owner's request: proven by a test on a LOCAL database, NOT yet on real data
  - ALREADY BUILT, do not rebuild: `OptimizationEngine._learn_memory` in `orchestration/optimization_engine.py` runs in the 24 h job. It resolves due predictions, calls `update_epistemic_weight`, expires stale ones, and consolidates episodes.
  - ALREADY BUILT: source weights live in Postgres (`SourceReliability`, PR #94).
  - Gap: nothing proves it runs on real data. `ORCHESTRATION_OPTIMIZER_SCHEDULE` is `true` in `render.yaml`. `ORCHESTRATION_MEMORY` defaults to `on` and is not in `render.yaml` (the dashboard value is owner-only).
  - Do: a non-production run where one prediction resolves and one weight moves. The rows must show in `GET /api/admin/prediction-stats` and the audit log.
  - Depends on: B-011.
  - Done when: the run is repeatable and a test or script pins it.
  - Done (test): `tests/test_cso_outcomes.py::TheWholeLoopTests` uploads an outcome through the endpoint, runs the REAL `_learn_memory` cycle over the REAL `Prediction` and `FarmRecord` tables of the local database, and checks that the prediction resolves, the source weight moves once and only once, and that a record too early, for another site or past the 7-day window settles nothing.
  - NOT done: a run on real data. No real outcome has been uploaded and the job has not been observed settling a real prediction. Stays the follow-up in B-070.
- [x] **B-011** Predictive memory: outcome intake (P1, Who: AI, decision from Joe) — **PR OPEN** (`feat/outcome-ingestion-calibration`). The owner chose a CEO-key upload endpoint
  - ALREADY BUILT: `agents/prediction_tools.py::record_prediction`, the `Prediction` table, `orchestration/memory_controller.py::resolve_prediction` and `due_predictions`.
  - Gap: resolution needs a measured value, and no code inserts `FarmRecord` rows (it only reads them). Predictions expire unresolved after 60 days.
  - Decide first (Joe): where do outcomes come from? Options: a person-supplied endpoint, a CSV or script loader for `FarmRecord`, or IoT later (B-052).
  - Do: build the chosen intake, with an audit row per outcome.
  - Done: `POST /api/cso/upload_outcome` (`api/cso_outcomes.py`) and the first writer of `FarmRecord` (`governance/farm_outcome_store.py`). CEO key, one transaction with an `AdminAuditLog` row (`cso_upload_outcome`), duplicates skipped, 503 with nothing stored on a database failure. Existing table, no migration. SYSTEM_MANUAL 6.5 is the guide.
  - Still open, by design: a prediction made WITHOUT a `metric_kind` has nothing to match, and there is no endpoint for a person to settle one by hand. No automatic feed (IoT is B-052). No delete endpoint for a bad batch.
  - Done when: a logged prediction resolves from intake without a code edit. Met in the test; not yet seen on real data (B-070).
- [ ] **B-070** Settle a real prediction with a real outcome (P0, Who: Joe, AI reads the result)
  - Depends on: B-011 merged and deployed, B-004 (production database has the `FarmRecord` and `Prediction` tables), B-067 (`INTERNAL_CEO_KEY` set).
  - Do: take one open prediction (`GET /api/admin/prediction-stats`; its resolution date, kind, parameter and site are in its row), upload one outcome dated on or after its resolution date (the day AFTER for a date-only one), then wait for the next 24 h job.
  - Check: `GET /api/admin/prediction-stats` shows it resolved, the log has `memory_cycle` with `resolved` 1, and `GET /api/admin/audit?action=cso_upload_outcome` shows the upload.
  - Confirm on Render: `ORCHESTRATION_OPTIMIZER` and `ORCHESTRATION_MEMORY` are `on` (not in `render.yaml`), and the job really runs (it starts at boot; the free plan sleeps).
  - Also decide: who may hold `INTERNAL_CEO_KEY`, and whether a hand-settle endpoint for predictions without a `metric_kind` is wanted (B-085).
  - Since B-084 the founder console's CAO and COO can log forecasts, so there should now be real open predictions to settle (check `GET /api/admin/prediction-stats`).
  - Done when: one real prediction is resolved from a real upload and the numbers are written here.
- [ ] **B-012** Wire epistemic and predictive tier policy to end users (P2, Who: AI)
  - Gap: `memory/controller.py::POLICY["tiers"]` has epistemic and predictive rows with no call site. Only `episodic` is checked.
  - Depends on: B-005, B-011.
  - Done when: a Pro caller is refused predictive tooling and an Enterprise caller is not, pinned by tests.
- [ ] **B-013** Tier 4 Boardroom: validate and enable (P1, Who: AI, Joe sets flags)
  - ALREADY BUILT: `api/boardroom.py` (async jobs, dual key, CEO approval), `chief_of_staff.orchestrate_request`, `synthesizer.py`, `conflict_detector.py` (`ENABLE_CONFLICT_DETECTION`), `scenario_modeler.py` (`ENABLE_SCENARIO_MODELING`), tests `test_boardroom*.py`, live scripts `try_boardroom_session.py` and `try_boardroom_turn.py`.
  - Gap: the conflict and scenario flags are off and not in `render.yaml`. No recorded live run with both on.
  - Gap: the CTO is gated at `internal` in the live registry, so a consultation-tier run may not seat it (`TODO: verify`).
  - Do: in a non-production environment, turn both flags on and run one complex strategic query. Check the conflict section, the scenario section, the CEO approval step and the cost (needs B-021, then B-014).
  - Done when: one live run is recorded, with findings and fixes noted here.
- [ ] **B-014** Turn on orchestration cost tracking in production (P1, Who: Joe sets the flag)
  - Depends on: B-021.
  - Flag: `ENABLE_ORCHESTRATION_COST_TRACKING`. Not in `render.yaml`.
  - Check after: the plan's `cost` key, an `orchestration_plan` audit row, a clean log.
  - Done when: confirmed on one real query.
- [ ] **B-015** Test hygiene (P1, Who: AI)
  - CMO leak: `tests.test_cmo_agent...test_the_positive_claim_check_would_catch_a_model_that_says_it_published` fails when run in one process with `test_api_wiring`. Reproduce: `python -m unittest tests.test_cmo_agent tests.test_api_wiring`. It passes alone. It also failed 2 of 3 such runs on the tree before PR #95, so the rename did not cause it. Cause not found.
  - `test_cto_hotfix_tools`: 2 tests failed in every run observed, on the tree before PR #95 as well. They are `test_at_most_two_proposals_per_answer_and_the_rest_are_refused_but_audited` and `test_the_model_proposes_then_tests_and_gets_structured_results`. Cause not found. They are failing, not flaky, so "fix flaky tests" understates them.
  - `test_executive_parity.test_a_well_behaved_reply_is_left_exactly_as_the_model_wrote_it` fails in a multi-module run and passes alone.
  - Full suite (2026-12-18): 58 failures and 4 errors, not traced. Suspects: live-API dependence (`OPENAI_API_KEY` missing, Qwen auth) and `backend/.env` leaking `ENABLE_TIER4_ROUTING`, `ENABLE_QWEN_ROUTING`, `QWEN_MODEL`.
  - Done when: the full suite is green, or every failure is traced and recorded here.
- [ ] **B-016** Run backend tests in CI (P1, Who: AI)
  - Gap: `.github/workflows/pr-check.yml` runs only the frontend lint and build. A backend-only PR gets no automated test run.
  - Depends on: B-015 (a red suite cannot gate a PR).
  - Constraints: no secrets in CI; blank the leaking env variables; `python -m unittest`, not pytest.
  - Done when: a backend PR runs the suite and fails on a regression.
- [ ] **B-068** Enforce documentation updates in CI (P2, Who: Joe merges, AI drafts)
  - Why: the PR template (`.github/PULL_REQUEST_TEMPLATE.md`, SYSTEM_MANUAL 15) is a checklist, not a gate. Nothing fails a code PR that leaves the manual stale.
  - Do: a script (for example `backend/scripts/check_docs_drift.py`) that fails when a path, `file::name` reference or env variable cited in `SYSTEM_MANUAL.md` or `docs/BACKLOG.md` no longer exists. Run it in `.github/workflows/pr-check.yml`.
  - Do (optional): warn when a PR changes `backend/app/**` or `render.yaml` and touches neither doc, unless the PR says why.
  - Constraint: `.github/` is on `execution_plan.PROTECTED_PREFIXES`, so an in-app agent cannot edit the workflow. A person opens the PR. Python only, no secrets in CI.
  - Depends on: B-016 (shares the same workflow change).
  - Done when: a PR that deletes a cited file fails the check, and a test pins the checker.

### Phase 1b: Hardening of what already exists (found in the audit)

- [ ] **B-017** Immune system rollout plan (P2, Who: AI plus Joe)
  - DONE (flag declaration): `render.yaml` declares `ENABLE_IMMUNE_SYSTEM=true`, `ENABLE_QWEN_ROUTING=false` and `ENABLE_CLAUDE_ROUTING=false` on both services (`d6b4ece`), and the six executive endpoints screen the query (`9b68a7d`, SYSTEM_MANUAL 7.4). The owner states the production dashboard has the master switch on: verify under B-067. Not merged to `main` when this was written.
  - Running today (once merged and deployed): Tier 1 regex plus the Tier 4 Haiku fail-safe. Tier 4 is asked only when a routing trigger fires, it fails open, and with Qwen and Claude off no `immune_routing_decision` row is written.
  - REMAINING BLOCKER for Tier 2: the Qwen base URL, model id and prices are unverified. Tier 3 (Claude) is reached only after a Qwen escalation, so it waits for Tier 2. `EXPECTED_TOKENS` is still a guess.
  - Open decision: what happens when the screen cannot run (today it fails open). See B-063 and SYSTEM_MANUAL 14.4, D4.
  - Done when: Qwen config verified and Qwen enabled in staging, red team run (`scripts/red_team_immune_system.py`) against the baseline and against Qwen, numbers recorded.
- [ ] **B-018** Proposal automator hardening (P2, Who: AI)
  - Atomic claim of a proposal (two instances can double-route). Persist `_PROPOSALS` (in memory today). A status for proposals that hit the attempt cap. Phase 2: the CAO step.
  - Verify first (Joe): is `PROPOSAL_AUTOMATOR_ENABLED` set in production? It is not in `render.yaml`.
- [ ] **B-019** HTTP path for the CEO's final approval of a high-sensitivity document (P2, Who: AI)
  - `agents/ceo_agent.py` exists and nothing imports it. Needs a CEO-key endpoint (`INTERNAL_CEO_KEY`, `X-Admin-Id`).
- [ ] **B-020** Move learned and tuned state off the ephemeral disk (P2, Who: AI)
  - Still JSON in `backend/var/`: Gaussian state, `constraints`, `rag_config`, `memory_config`. Lost on a free-plan redeploy.
  - PROGRESS (B-071, Part 1 merged, PR #100): the Gaussian state (observations, harvest watermark) and `rag_config` and `memory_config` now have Postgres tables, used only with `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` on. Still open here: `constraints` (JSON only), the flag being switched on in production, and the migration being applied there.
  - Also per process and reset on restart: immune thresholds and the spend ledger.
- [ ] **B-071** Gaussian RAG sweep: Part 1 state persistence and flag foundation (merged, PR #100), Part 2 CAO, COO and CMO wiring (P1, Who: AI) — **PART 2 PR OPEN** (`feat/gaussian-rag-agent-wiring`)
  - ALREADY BUILT, not redone: `orchestration/gaussian_optimizer.py` (RAG and memory parameters per tier and query type), `chief_of_staff._gaussian_config`, the daily `_learn_gaussian` cycle, `cto_agent.tuned_retrieval` and `retrieval_record`. `governance/immune_threshold_tuner.py` (formerly `routing_optimizer.py`) is a separate optimizer (immune thresholds) and stays so.
  - Found in the audit: the CTO runs on the `internal` tier, which is outside `OPTIMIZED_TIERS`, so its retrieval records were discarded and its plan was skipped. Nothing could be learned from real traffic.
  - Done (flag `ENABLE_GAUSSIAN_RAG_OPTIMIZATION`, default off, an additional gate on top of `ORCHESTRATION_OPTIMIZER`): tables `GaussianState` and `GaussianHarvestState` (migration `20261219120000_add_gaussian_rag_state`) with `governance/gaussian_state_store.py` (cache, 60 s failure cooldown, JSON fallback, no text stored, watermark written with its observations); `optimization_engine.effective_optimized_tiers()` adds `internal` with the flag on (`INTERNAL_TIER_POLICY`, never spends more). Flag off: nothing changes. SYSTEM_MANUAL section 5.5 is the guide.
  - Tests: `tests/test_gaussian_state_store.py` (88, five on the real LOCAL database only).
  - PART 1 is merged and deployed (PR #100, `f0b4db1`; Joe's statement, not re-verified here beyond `origin/main` holding the code, the migration folder, the tests and the docs).
  - PART 2 (PR OPEN, branch `feat/gaussian-rag-agent-wiring`, same flag, no migration): CAO, COO and CMO pass the plan's tuned `top_k` and `similarity_threshold` to their own library search and write a numbers-only retrieval record with a `cited_ratio` signal. New `agents/exec_retrieval.py`; `exec_tools.cos_meta` and `plan_execution_meta` take an optional `retrieval` (default `None`, byte-identical when absent). Decisions: shared ceiling `MAX_TUNED_TOP_K` = 10; `cited_ratio` is `null`, not 0, when no valid `[n]` is found; relevance is the mean similarity, blended 0.5 / 0.5 with the ratio only when it is known; the ratio comes from the pre-rewrite `model_text`; no text is stored or logged. `read_knowledge_base` is not tuned (B-072). Flag off, nothing changes. Tests: `tests/test_exec_retrieval.py` (35). SYSTEM_MANUAL section 5.5 is the guide.
  - STILL NOT done: `chunk_size` and `decay_rate` are not applied per request. No Dr. Aqua change, no CSO change. Nothing has been proven on real traffic: the cited ratio assumes the model cites excerpts as `[n]`, which the prompts only ask for.
  - Joe: apply the migration (workflow `.github/workflows/prisma-migrate.yml`, B-004 explains how), then set the flag in STAGING first. Applied to the LOCAL database only so far.
  - Done when: Part 2 merged, migration applied, flag on in staging, and a daily cycle has stored a row in `GaussianState` from real CTO, CAO, COO or CMO traffic, with the `cited_ratio` seen non-null on at least some rows. Not met yet. Do not tick this item until then; the whole sweep is not done.
- [ ] **B-072** Should model-initiated retrieval tools receive tuned arguments (P3, Decider: Joe)
  - Fact: `read_knowledge_base` (`agents/exec_tools.py`, the CAO's tool) is called by the model with its own query string and always uses the default `top_k`. B-071 Part 2 tunes only the agent's own prompt retrieval, on purpose: tuning a tool call is a different question and was kept out of that PR.
  - Question: should the plan's tuned `top_k` and `similarity_threshold` also apply to `read_knowledge_base`, and should its results feed the retrieval record? Consider: the record is built from the prompt's excerpts, so tool results would need their own accounting; the model chooses the query, so the relevance signal means something different; `top_k` on a tool call changes what the model can read mid-answer.
  - Option A: leave it untuned (today). Option B: pass the tuned arguments and record it separately. Evaluate with real Part 2 data first.
  - Depends on: B-071 Part 2 running with the flag on for a while.
- [ ] **B-073** Audited Documentation Automator: webhook, CTO draft, COO review, documentation PR (P1, Who: AI) — **IN PROGRESS: Parts 1 to 3 built** (Part 1 merged as #102, `2032892`; Part 2 merged as #103, `913bca1`; Part 3 on `feat/doc-automator-part3`: an approved draft becomes the branch `docs/auto-sync-pr-<n>`, an anchor-checked additions-only commit per document, a documentation PR and the `doc_update_committed` row; a person merges it). **Stays open until a real merged PR produced a reviewed documentation PR in staging.** Open: the `GITHUB_PAT` needs write scope (Contents and Pull requests read/write; Joe must confirm it, it cannot be checked from code); whether to persist drafts (they are lost on a restart); watch that the real COO calls the tool (`coo_no_decision` in the log if not); a leftover `docs/auto-sync-pr-<n>` branch from a failed run blocks a retry until a person deletes it
  - Goal: after a PR is merged, the CTO drafts the update to `SYSTEM_MANUAL.md` (repository root) and `docs/BACKLOG.md`, the COO reviews it, and an approved draft becomes a documentation PR. Every step is audited in `AdminAuditLog`.
  - PART 1 (this PR, flag `ENABLE_DOC_AUTOMATOR`, default off, plus the secret `GITHUB_WEBHOOK_SECRET`): `POST /api/webhooks/github` (HMAC-SHA256 on the raw body, merged-PR filter, 202 and a background task), the CTO's draft (one direct model call, no tools, checked in code: ONLY the two documents, additions only, one bad change refuses the whole draft), an in-memory draft store separate from the Internal RAG, and three audit rows on `admin_store.DETAIL_KEYS`: `doc_automator_triggered`, `cto_draft_doc_update`, `doc_automator_webhook_auth_failed`. Nothing is written to the repository. Tests: `tests/test_doc_automator.py` (60). SYSTEM_MANUAL section 8.7 is the guide.
  - Decision recorded: the guard test that banned free text in `DETAIL_KEYS` was relaxed for exactly one pair (`cto_draft_doc_update` / `reasoning`), by the owner.
  - PART 2 (merged, #103): the COO's own tool `review_documentation_draft`, because `review_internal_document` cannot review a documentation draft (it decides only the CSO's Internal RAG proposals and an approval ingests the text). Audit rows `coo_approve_doc_update` / `coo_reject_doc_update`.
  - PART 3 (this PR, same flag, NO new token and NO `GITHUB_DOC_PAT`): `orchestration/doc_gitops.py` checks every section anchor against the real files, accepts additions only, then creates the branch, commits each document and opens the PR through the existing helpers in `agents/tools.py`; `doc_update_committed` is the audit row (`original_pr_number`, `doc_pr_url`, `commit_hash`). Tests: `tests/test_doc_gitops.py` (57), on a fake GitHub only; nothing was tried against real GitHub.
  - Owner decisions for Part 3: (A1) a narrow, opt-in `doc_sync` exception in `agents/tools.py` for the branch `docs/auto-sync-pr-<n>` and the two documents; (B1) a `max_bytes` parameter for the file-size limit (400 KB for those two documents only, 40 KB everywhere else); (C1) the files are committed with the line endings they already have (LF on `main`), not forced to CRLF.
  - Protected files edited by this PR, for the reviewer: `backend/app/agents/tools.py` and `backend/app/agents/execution_plan.py`.
  - Joe: set `GITHUB_WEBHOOK_SECRET` (a long random value) in Render, add the webhook in GitHub (payload URL `/api/webhooks/github` on the backend, content type `application/json`, event: Pull requests, the same secret), give `GITHUB_PAT` Contents and Pull requests: read and write (Part 3 writes a branch and a PR), then turn the flag on in STAGING first.
  - Risks: the draft is only proven on a scripted model, so whether the real CTO writes usable, anchored additions is unknown; GitHub does not retry a failed delivery; drafts are lost on a restart; `request.client.host` may be Render's proxy (B-060).
  - Done when: Parts 1 to 3 are merged, the flag is on in staging, a real merged PR produced a reviewed documentation PR, and all four audit rows were seen. Not met. Do not tick this item until then.
- [ ] **B-022** Wrap `main.py::_start_optimization_job` in try/except and configure logging once at startup (P2, Who: AI)
  - The other two startup hooks already protect the boot. No file under `backend/app` configures logging, so `logger.info` is dropped.
- [ ] **B-021** Fix the Opus cost understatement in the orchestration ledger (P1, Who: AI)
  - Cause: `orchestration/orchestration_ledger.py::MODEL_ALIASES["opus"]` points at `claude-sonnet-5-5`, so an Opus call is priced at Sonnet rates (understated by half).
  - Fix: add a `claude-opus-5-5` row to `PRICING` ($4.00 in, $20.00 out per 1M tokens, the figure already in `governance/tier4_classifier.py::OPUS_USD_PER_MILLION`) and point `opus` at it.
  - Tests that pin the current behaviour must change on purpose: `tests/test_orchestration_ledger.py` (`opus_expected = sonnet_expected`, `MODEL_ALIASES` equality, `test_opus_is_priced_at_the_sonnet_rates_for_now...`).
  - Also fix the docstring and `PRICING_NOTE` that say Opus is understated, and `SYSTEM_MANUAL.md` 10.1.
  - Not "blocked": the prices are known. Joe only needs to confirm the $4 and $20 figures are still current.
  - Done when: an Opus call costs $4 / $20 per 1M tokens in the ledger and the tests say so.
- [x] **B-075** Phase 1 of the duplicate audit: extract shared helpers (P2, Who: AI) — **MERGED** (PR #119, `2fd8068`)
  - Done: `app/shared/utils.py::naive_utc` and `app/shared/constants.py::TIER_HIERARCHY` (plus `TIERS`, `normalize_tier`, `tier_level`) replace three private `_naive_utc` copies and four copies of the tier ladder. Old names are kept as aliases. `tests/test_shared_helpers.py` pins the ladder order (consultation ABOVE enterprise) and the aliases.
  - Not changed, on purpose: `decide_read`, `decide_write`, `should_save_memory`, both `mode()` functions (their fallbacks differ by design), every threshold, and every module name.
  - Known, unchanged: `tests.test_optimization_engine` has one failing test (its importer list lacks `agents/exec_retrieval.py` and `api/cso_outcomes.py`) and `tests.test_consultation_decomposition` has 30 failing results (27 failures and 3 errors, 24 distinct tests). Both fail identically before and after this change; the cause is not investigated here.
- [x] **B-076** Phase 2 of the duplicate audit: fix the naming confusion in `governance/routing_optimizer.py` (P3, Who: AI) — **MERGED** (PR #120, `8691d37`)
  - Done: the file is now `governance/immune_threshold_tuner.py` (docstring says Welford statistics, not a Gaussian process; no logic changed). `governance/routing_optimizer.py` is a re-export shim, so every old import still works. Direct imports updated in `immune_routing.py`, `agents/cos_cost_tools.py` and the tests (`test_routing_optimizer`, `test_tier4_classifier`, `test_claude_routing`, `test_qwen_routing`, `test_cost_governance`). Four new tests in `test_routing_optimizer.py` pin the shim.
  - Original problem: its headline said "GAUSSIAN OPTIMIZER, LIGHT" but it holds Welford statistics and a fixed step (`orchestration/gaussian_optimizer.py` is the real Gaussian one).
  - Follow-up B-077 (P3): delete the shim once nothing imports `routing_optimizer` (old branches and any local scripts included).
  - Do not merge it with the RAG optimizer: `governance` must not import from `orchestration`.
  - Also decide here whether `app/shared/` should join `agents/hotfix_support.py::CORE_INFRASTRUCTURE` (the tier ladder gates access).
- [ ] **B-077** Delete the `governance/routing_optimizer.py` shim (P3, Who: AI)
  - Depends on: B-076 merged. Done when `git grep routing_optimizer -- backend` finds only the shim and its own test, the shim and that test are removed, and the manual (3.1, 6.6, 7.2, 13) is updated.
  - Note: `agents/execution_plan.py::PROTECTED_PREFIXES` already protects all of `backend/app/governance/`, so an in-app agent cannot do this; a person's PR does.
- [x] **B-078** Item 2 of 6 of the audit: do the agents really use the memory tools (P2, Who: AI) — **MERGED** (PR #121, `6738042`). This ticks the AUDIT and its tests only: three gaps stay open (B-079 to B-081)
  - Done: audited the CAO, COO, CMO, CTO, CSO and Dr. Aqua. The CAO, COO, CMO and CTO are fully wired: both tools offered, every call through `memory_controller.handle`, `user_id` and `user_tier` set by code on the outcome, gates enforced (30 tests in `tests/test_agent_memory_tool_usage.py`, including a kill-switch check in all three modes). No application code changed. `SYSTEM_MANUAL.md` 6.7 holds the table.
  - Not provable by any test: that a real model chooses to call a memory tool. Watch `<ROLE> memory: search_memory ok=...` in the logs and `AdminAuditLog` action `executive_memory`.
- [x] **B-079** CSO: memory tools, with the COO reviewing and the CEO deciding its borderline notes (P2, Decider: Joe, decided: option C) — **MERGED** (PR #122, `e8e7885`)
  - Done: `cso` in `memory_tools.ROLES` and `MEMORY_ROLES`; `POLICY["roles"]["CSO"]` = review `coo`, `escalate_to` `ceo`; the CSO's own bounded loop offers both tools on a real conversation and runs them through `memory_controller.handle` with the request's user and tier; the router's table lists them; `CSO_MEMORY_PROMPT` tells it to use them. The COO's `promote_memory` takes a `reasoning` and ESCALATES a CSO note (AdminAuditLog `cso_note_escalated_to_ceo`, fails closed, needs no `COO_AUTO_APPROVAL`) instead of promoting it; the CEO decides through `POST /api/memory/{signature}/promote`. No gate, threshold or `mode()` changed. `tests/test_cso_memory_tools.py` (61 tests); `SYSTEM_MANUAL.md` 6.7.
  - Not provable by any test: that a real CSO chooses to call a memory tool, or that a real COO writes good reasoning. Watch `AdminAuditLog` actions `executive_memory` and `cso_note_escalated_to_ceo`.
  - Open limits (not built, each a small follow-up if wanted): the CEO has no REJECT action (a declined note stays on probation, nothing archives it); no "request external verification" path; `COO_AUTO_APPROVAL` is still `off` in `render.yaml`, which does not affect the CSO escalation but still stops the COO promoting the CAO's, CTO's and CMO's notes.
  - Branched from `feat/agent-memory-tool-usage` (B-078, not merged when written), so this PR carries that commit too; merge B-078 first.
- [ ] **B-080** Dr. Aqua: memory (P3, Decider: Joe, decided: keep her stateless)
  - Today: none. One plain call, no user id or tier in `get_aquaculture_answer`. Free tier has episodic memory off by policy (`dr_aqua_guards.lock_memory_for_free`).
  - Needs first: B-054 isolation for anonymous callers, and whether the public agent should remember at all. DECIDED 2026-12-23: no, keep her stateless. Left open only so a future change of mind has a place to land; pinned by `tests/test_agent_memory_tool_usage.py`.
- [ ] **B-081** Consultation and sub-task calls run with memory off (P3, Decider: Joe, decided: keep `memory=False`)
  - Today: `parallel_executor._run_sub_task` calls `get_*_answer`, which pass `memory=False` (and `tools=False` for the CAO and COO) and take no tier. The `user_id` does travel.
  - Off on purpose (a cross-check verdict must not be steered by remembered notes). DECIDED 2026-12-23: keep `memory=False` to preserve the independence of cross-checks.
  - UPDATE 2026-12-28 (owner's choice, Phase 1 of the four memory layers, SYSTEM_MANUAL 8.10): `get_*_answer` STILL passes `memory=False`, and a cross-check (`audit=False`) stays memory-off. A boardroom sub-task (the executor sets the user's tier; `ENABLE_BOARDROOM_MEMORY_READ`, default off) now gets a READ-ONLY memory block through `orchestration/boardroom_memory.py` instead. Writes and predictions are still off: `record_prediction` for CAO/COO sub-tasks is Phase 2 and needs the owner's decision. `get_cso_answer` also passes `memory_tools_on=False`, so a CSO sub-task cannot write a lesson.
- [x] **B-082** Item 3 of 6 of the audit: are all four memory layers (Doctrine Part 7) active? (P2, Who: AI) — **PR OPEN** (`feat/memory-layers-activation`), ticked while the PR is open
  - Done: audited semantic, episodic, epistemic and predictive memory (`SYSTEM_MANUAL.md` 6.8 has the table). Fixed three things: the nightly distillation also read users' own notes (it now reads the pool only, `ownerId IS NULL`); the learned source weight was stored and never read (`prediction_tools.reliability_note` now tells the model when a forecast rests on a source that missed before); a stale importer pin in `test_optimization_engine`. 53 tests in `tests/test_memory_layers_activation.py`, each fix checked by breaking it and seeing the tests fail.
  - NOT changed, by the owner's decision (2026-12-23): no production flag. `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` and `ENABLE_SCENARIO_MODELING` stay unset (off) in `render.yaml`; `ORCHESTRATION_MEMORY_ARCHIVE` stays off. Recommendation: Gaussian flag first (it only tightens; the migration is `20261219120000_add_gaussian_rag_state`), then watch `GET /api/system/pulse`; scenario modelling later (it spends two model calls per use). Tracked as B-071 and B-072.
  - Not provable by any test: that a real model reads and uses the new caution, or that the 24 h job has run in production.
- [x] **B-084** Item 4 of 6 of the audit: is the self-optimizing learning loop closed? (P2, Who: AI) — **PR OPEN** (`feat/learning-loop`), ticked while the PR is open
  - Done: audited prediction -> store -> 24 h resolve -> weight update -> caution (`SYSTEM_MANUAL.md` 6.9). One gap fixed: from the founder console the CAO and COO never got `record_prediction` (the proxy sent no tier, the endpoints default to `pro`). The proxy now sends the server-set `user_tier: "internal"` for them, and the predictive leg accepts `internal` (`memory_controller.PREDICTION_TIERS`); consolidation and rule serving do not. DECIDED 2026-12-24 by Joe (option 3). 15 end-to-end tests in `tests/test_learning_loop_closed.py`, each fix checked by breaking it and seeing the tests fail. `render.yaml` comment about ephemeral disk corrected.
  - Side effect: the console's CAO and COO also get the internal RAG tools (with `ENABLE_INTERNAL_RAG`) and the shared memory pool, as the CTO and CSO do. Revert by removing `fixedFields` from `cao` and `coo` in `foundry-proxy.ts`.
  - NOT changed: no production flag. Not provable by any test: that a real model calls the tool, or that the job has run in production. The real settlement is still B-070.
- [x] **B-086** Item 5 of 6 of the audit: are memory consolidation and decay wired (Doctrine 7.3)? (P2, Who: AI) — **BRANCH** (`feat/memory-lifecycle`, not yet pushed), ticked while unmerged
  - Done: audited (`SYSTEM_MANUAL.md` 6.10). Consolidation already ran in the 24 h job on both services. Decay did not exist, so it was built as one more step of that job (`memory_controller.decay_stale_episodes`: soft archive, pool only, enterprise and consultation only, older than 365 days, at most 200 a cycle, after consolidation). A failed episode read is now an audit row. 33 tests in `tests/test_memory_consolidation_decay.py`, each safeguard checked by breaking it and seeing a test fail.
  - NOT changed: no production flag. The new switch `ORCHESTRATION_MEMORY_DECAY` and the old `ORCHESTRATION_MEMORY_ARCHIVE` are both unset (off) in `render.yaml`, so with them off the job saves rules and only REPORTS what it would archive (`memory_cycle` `decay_preview`). No second scheduler, no new worker.
  - OWNER DECISION: when to turn both switches on. Recommendation: let the job run a week, read `decay_preview` and the `episodes_consolidated` rows in `GET /api/admin/audit?action=orchestration_memory`, then set both to `on` in the Render dashboard. Undo: set them back (archived rows are kept; `ctl.promote` restores one).
  - Not provable by any test: that the job has run in production, or how many episodes are there.
- [x] **B-088** RAG Parameter Wiring: dynamic `top_k`, similarity floor and excerpt cap per tier and query type for the `knowledge_base` search (Doctrine 4.4 and 7.2) (P2, Who: AI) — **BRANCH** (`feat/memory-lifecycle`, not yet pushed), ticked while unmerged
  - Done: audited (`SYSTEM_MANUAL.md` 5.5 Part 3). The agents' own library search was already tuned (B-071 Parts 1 and 2); the `knowledge_base` search (`knowledge_retriever.with_knowledge`) was not: fixed `top_k` 3, one floor, one excerpt cap, no tier, no optimizer. New `get_dynamic_rag_params(tier, query_type)`: the tier's static defaults, or with `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` and the optimizer `on`, the tuned values from `OptimizationEngine.gaussian_for`, always clamped to the tier (the optimizer's own caps; the floor only raised). Empty, expired, corrupt, raising or switched-off store: the defaults. CAO, COO, CMO, CTO and CSO pass the end user's tier and the plan's query type. Paid-tier defaults are exactly the old behaviour; only Free is smaller (2 excerpts, floor 0.35, 1500 characters). 38 tests in `tests/test_rag_parameter_wiring.py`, three safeguards checked by breaking them and seeing tests fail.
  - NOT changed: no production flag (`ENABLE_GAUSSIAN_RAG_OPTIMIZATION` stays unset, off). The agent's own library search, `read_knowledge_base` (B-072), the CoS.
  - NOT done: `chunk_size` is tuned and reported but cannot be applied per request (it acts at ingestion; applying it means re-ingesting). The per-request equivalent is the excerpt cap.
  - Not provable by any test: that tuned values improve real answers (no real traffic has produced a tuned entry), or that 0.35 is the right Free floor (taken from measured scores, not an A/B test).
- [ ] **B-089** Size Dr. Aqua's knowledge search by tier, so the Free clamp is live (P2, Decider: Joe)
  - Fact: Dr. Aqua is the only agent the Free tier reaches, and her answer function takes no user and no tier. That is pinned by `tests/test_agent_memory_tool_usage.py::DrAquaHasNoMemoryTests` (B-080, the owner kept her stateless). So the Free-tier limits built in B-088 (2 excerpts, floor 0.35, 1500 characters) are tested but NOT applied to any real Free user. A first attempt (an optional `tier` argument, passed from `api/dr_aqua.py` with the server-resolved tier) was reverted because it breaks that pin and 40 tests that fake the call.
  - Option A: leave it (Dr. Aqua keeps her old retrieval for every tier; nothing changes). Option B: allow a `tier` and `query_type` argument on `get_aquaculture_answer` that is used for the knowledge search only, not memory, and relax the one pin to say so (recommended if cost per Free query matters: it is the only way the clamp reaches Free users). Option C: size the search inside `api/dr_aqua.py` and hand the finished prompt to the agent (larger change).
  - Depends on: B-088 merged.
- [x] **B-090** Audit Wiring (Cost Ledger): the orchestration cost ledger, the CoS cost tools and the `plan_created` audit row (Doctrine 1.3 Law 3 and Part 6.1) (P2, Who: AI) — **BRANCH** (`feat/orchestration-audit-wiring`, not yet pushed), ticked while unmerged. There was no earlier backlog item of this name: this records the final core wiring task
  - Done: audited (`SYSTEM_MANUAL.md` 10.5). The ledger, `get_routing_cost_report` and the finished run's `orchestration_plan` row already existed (PR #92, #93). Gaps found and fixed: spend was not split by sub-task (`orchestration_ledger.sub_task_scope`, set by `parallel_executor`, adds `by_sub_task`); nothing priced a plan before it ran (`estimate_plan_cost`, provisional allowances); the CoS could not ask what a plan costs (two new READ-ONLY tools, `estimate_plan_cost` and `get_query_cost`, offered beside the report); the only audit row came AFTER the run (a `plan_created` row is now written BEFORE `execute_plan`, and the finished run's row carries its id). 38 tests in `tests/test_orchestration_audit_wiring.py`, three safeguards checked by breaking them and seeing tests fail.
  - NOT changed: no production flag (`ENABLE_ORCHESTRATION_COST_TRACKING` stays unset, off, and gates all of it). The three routing tools, `PRICING` (Opus still priced at Sonnet rates, B-021), `admin_store.DETAIL_KEYS` (B-023: `plan_created` and `orchestration_plan` details are still redacted by the admin audit endpoint).
  - Not provable by any test: that a real model calls the planning tools, that the estimate allowances are close to real spend (they are provisional), or that the rows are written to a real database.
- [ ] **B-091** Cost governance at the plan: should a failed `plan_created` write block the run, and should an over-budget estimate refuse or trim the plan? (P2, Decider: Joe)
  - Today both are advisory. A `plan_created` row that cannot be written is a note on the plan and a log line, and the run goes ahead (so a database outage cannot stop every multi-agent run). The estimate is compared with a budget only if the CoS's model calls the tool; there is no per-query budget setting.
  - Option A: leave it (recommended until the estimate is calibrated against a week of `plan_created` and `orchestration_plan` rows). Option B: fail closed on a failed `plan_created` write, as `cos_cost_tools` does for a budget change (no audit row, no run). Option C: add a per-query ceiling (a setting per tier) and refuse or trim a plan whose estimate passes it.
  - Depends on: B-090 merged, the flag on in staging, and B-023 (so the rows can be read).
- [x] **B-100** The scenario parser read only one spelling and one form of confidence (P2, Who: AI) — **BRANCH** (`fix/scenario-parser-resilience`, ticked while unmerged). `cao_reasoning.py` now reads the usual scenario names and a fractional confidence, names what failed, and still invents nothing (`SYSTEM_MANUAL.md` 1.26). Open: (1) the CAO, COO and CMO are never shown a scenario format (the prompts were removed 11 Dec 2026 after the real model refused them): designing one the model does not refuse is the real fix, and a Doctrine decision; (2) the parsed scenarios are not used by the boardroom, so none of this changes its outcome; (3) the NUMBER 1 or 1.0 is read as 1%, so a model that means 100% by writing 1.0 is recorded as 1%; (4) read the new `[CONFLICT DEBUG]` lines after one run: if `stop_reason=max_tokens` on `extract-claims`, `EXTRACT_MAX_TOKENS` (1500) is too small and conflict detection is silently finding nothing.
- [x] **B-099** Diagnostic `[CAO/COO/CMO/CSO DEBUG]` lines on the specialists' model calls (P1, Who: AI) — **BRANCH** (`chore/specialist-debug-logging`, ticked while unmerged). Logging only (`agents/specialist_debug.py`): stop_reason, usage, thinking_tokens, the thinking setting sent, seconds. Purpose: find out why the four fail their format checks in the boardroom (`SYSTEM_MANUAL.md` 1.25). Open: after one boardroom run, read the lines and decide the real fix; do NOT raise a token cap on a guess (the caps are already 8192, 16384, 16384 and 8000, and a cut-off reply gives a different finding from the one seen).
- [x] **B-098** The CTO's boardroom review ran out of tokens on hidden thinking (P1, Who: AI) — **BRANCH** (`fix/cto-boardroom-token-headroom`, ticked while unmerged). The review (`get_cto_answer`) now has its own 16384 ceiling and sends the specialists' `thinking` setting; the direct `/api/cto` path is unchanged at 4000. `SYSTEM_MANUAL.md` 1.24. Open: (1) the CTO prompt still tells the model its "hard output limit is 4000 tokens" for the review too (a test pins that wording, and prompts were out of scope), so the model may still write short; (2) a staging boardroom run must show the verdict now closes inside the cap.
- [x] **B-097** Track 1 fix: no CEO approval for a commercial subscriber's boardroom report (P1, Who: AI) — **BRANCH** (`fix/boardroom-commercial-self-service`, not yet pushed), ticked while unmerged. The founder's directive: *"I DO NOT act as CEO for commercial subscribers, they are their own CEO in their own right."* A consultation report is now delivered when the COO quality gate passes; an internal report is still held for the CEO. One fail-closed function decides (`needs_ceo_approval`). `SYSTEM_MANUAL.md` 5.8.
  - NOT changed: the COO gate, cost governance, the immune screen, the keys, the `approve` route.
  - Open, for Joe: (1) staff can no longer see subscribers' reports in the CEO's pending list or the founder console count: should they be able to LOOK (not approve) at delivered reports? (2) DeepAqua Studio (B-094) reads only `approved` boardroom reports; it needs a one-line change to read `delivered` too, in its own branch. (3) Nobody at Century Aqua AI reads a subscriber's report before they do; the COO gate is a model checking a model.
- [x] **B-092** Tier 4 Boardroom Synthesis, final wiring (Doctrine 11.2) (P1, Who: AI) — **BRANCH** (`feat/tier4-boardroom-wiring`, not yet pushed), ticked while unmerged. Closes the seven gaps the boardroom audit of 2026-12-25 found in the PLUMBING. It does NOT make Tier 4 complete: see B-093
  - Done (`SYSTEM_MANUAL.md` 5.6): the CTO's registry gate is `consultation`, so a consultation run seats CAO, COO, CMO, CTO and CSO; a prediction may be dated 3,650 days out for `consultation` and `internal` (730 elsewhere); a consultation question to `POST /api/cos` is handed to the boardroom (COO gate and CEO approval apply; 202 and a job id, no report in the answer); a pre-launch cost check (`BOARDROOM_MAX_COST`, default $5.00, 402 and a `boardroom_cost_estimate` audit row, behind `ENABLE_ORCHESTRATION_COST_TRACKING`); the synthesizer asks for a `## Trade-Off Analysis` table and code checks its shape; the four dormant layers and the cost switch are declared `false` in `render.yaml`; `test_consultation_decomposition` no longer reads a developer's `ENABLE_TIER4_ROUTING`.
  - NOT changed: no production value (every new switch is off), the tier ladder, the COO gate, the CEO approval, `PRICING`.
  - Not provable by any test: that a real model returns the table, that the estimate is close to real spend, that the CTO adds value without tools, or that any client copes with the 202 from `POST /api/cos`.
- [x] **B-094** DeepAqua Studio foundation, Track 2A (P1, Who: AI) — **BRANCH** (`feat/deepaqua-studio-foundation`, not yet pushed), ticked while unmerged. A multi-pass document generator (outline, a model call per chapter, charts and tables, Word and PDF) behind `ENABLE_DEEPAQUA_STUDIO` (off). Built to the Track 2A brief: `SYSTEM_MANUAL.md` 5.7.
  - Done: the five phases; `POST /api/studio/generate-report` and the two read routes; tier gate, studio key, immune screen, 402 budget check, ledger metering per chapter, audit rows, Law 4 placeholders; 56 tests.
  - NOT proven: that a real model returns a usable outline or writes good, source-faithful chapters; that the estimate (about $0.61 to $0.85) is close to real spend. ONE real staging run is the first thing to do.
  - The studio reads only a boardroom report that the boardroom has RELEASED: status `delivered` (a subscriber's, since the boardroom fix B-097) or `approved` (an internal report the CEO released). It never reads a draft. Merge B-097 first, or a subscriber's report is not usable here.
- [ ] **B-095** Studio follow-ups, each its own task (P2, Decider: Joe): (1) durable report storage (the blob store) and a durable job registry: files and jobs vanish on a restart today; (2) a client: a frontend page that starts a report, polls it and offers the downloads, and the proxy route; (3) pass the executives' SEPARATE analyses to the studio, not only the 3,000-word synthesis, so 30 pages have more to stand on; (4) a read-only fact check of each chapter against the source (without becoming an approval gate); (5) the Word contents page without relying on a field.
- [ ] **B-096** Deferred Studio tracks, by the founder's brief: Track 2B the VIM (DALL-E, Runway); Track 2C PowerPoint output; Track 2D weekly token economy and quotas; multilingual output and prompts (with B-093).
- [ ] **B-093** Tier 4 is not finished: what the boardroom audit found is still missing (P1, Decider: Joe)
  - Still missing, each its own task: (1) a market-intelligence and competitor source for the CMO (it has image, brand and memory tools only); (2) a real forecasting method (a time-series model and data; the 10-year date cap only lets a forecast be filed); (3) a report longer than `SYNTH_MAX_TOKENS` 4096 (the 50-page deliverable); (4) a scenario trigger that fits "over the next 5 years" (`scenario_modeler.is_what_if` wants a "what if" phrase); (5) giving the CTO tools in a boardroom run, or deciding it stays a no-tools reviewer; (6) a durable boardroom job store (a restart loses every job); (7) a client for the 202 hand-off from `POST /api/cos`.
  - Also decide: B-091 (fail closed on a failed estimate or plan audit; a hard per-query ceiling rather than an estimate), and whether the two parallel Tier 4 pipelines (`api/boardroom.py` and `agents/consultation.py`) should become one.
  - Depends on: B-092 merged, the layers switched on in staging, and ONE real boardroom question run against a real model, read end to end. Until that run, the size of this item is a guess.
- [ ] **B-087** Per-user consolidation and the Pro tier for memory jobs (P3, Decider: Joe)
  - Today only the shared executive pool is consolidated and decayed. A user's own episodes (`ownerId` set) never are, so a busy user's rows still grow. The brief names Pro as eligible; the pinned policy (`memory_controller.FULL_MEMORY_TIERS`, pinned by `test_shared_helpers`) is enterprise and consultation, and rule serving and calibration read it.
  - Options: (A) leave it (recommended until the pool jobs have run on real data, B-086). (B) consolidate and decay per owner for Enterprise and Consultation users: needs an episode source per owner, a tier lookup per owner and rules served per owner. (C) as B, and widen the policy to Pro: a gate change that also opens rule serving and calibration to Pro.
  - Depends on: B-086 switched on and watched.
- [ ] **B-085** Hand-settle endpoint for a forecast with no `metric_kind` (P3, Decider: Joe)
  - Today such a forecast says "a person must supply the result", has no endpoint to do so, and expires after 60 days moving no weight. Options: (A) leave it, and tighten the CAO and COO prompts to name a record kind (recommended first: no new write path). (B) `POST /api/cso/...` style CEO-keyed endpoint that settles one prediction by id with a value, audited like `upload_outcome`. (C) refuse a forecast with no `metric_kind`.
  - Depends on: B-070 (see first whether the automatic path works on real data).
- [ ] **B-083** Join the learned source weight to what an agent reads (P3, Decider: Joe)
  - Today the weight in `SourceReliability` is read at one place only: the `record_prediction` result for the CAO and COO. It does not re-rank library excerpts and does not change a stored note's confidence (two scales, no join: a note is weighted by source TYPE, the weight is about a cited DOCUMENT). Options: (A) leave it (recommended until forecasts have settled on real data, B-070). (B) show the factor beside each library excerpt. (C) fold it into `ctl.confidence` for a note that cites a document.
  - Depends on: B-070 (no real prediction has settled, so every factor is still 1.0 in production).
- [ ] **B-023** Add `orchestration_plan` to `admin_store.DETAIL_KEYS` (P2, Who: AI)
  - Without it `GET /api/admin/audit` redacts the cost rows, so the dashboard in B-032 cannot read them.
  - Done when: the cost fields show in the audit endpoint and a test pins the allow-list.

## 💻 Phase 2: Frontend & Command Centre (Priority: Medium)

Begins after the Phase 1 gate. IMPORTANT: most of the frontend ALREADY EXISTS. Do not re-initialise it. Next.js 16.4.5, React 19.3, Tailwind 4 are in `frontend/package.json`. No charting or realtime library is installed.

What exists today (verified):
- Mission Control (`/mission-control`, PIN login): dashboard, agents, audit, authorizations, COO decisions, council. Dashboard polls every 30 s (`REFRESH_MS` in `DashboardView.tsx`; the file says WebSockets are out of scope).
- System Control, the founder console (`frontend/src/components/system-control/`, proxy routes `/api/foundry/*`).
- Staff areas `/internal` and `/admin`. Every `/admin` page except the landing page is a `ComingSoon` placeholder: costs, system health, analytics, RAG, users.
- Design specs live OUTSIDE the repo: `Desktop\Century Aquaculture\Admin\century-aqua website development\deepaqua-*-spec.md`.

- [ ] **B-030** Frontend audit and design decision (P2, Who: AI plus Joe)
  - Replaces "initialise the frontend" (already done). Read the five design specs, compare with what exists, list the gaps.
  - Decide: one console or three (Mission Control, System Control, `/admin`)? Merge or keep?
  - Move the design specs into the repo (`docs/design/`) so the AI can read them.
  - Done when: a gap list with sizes is recorded here.
- [ ] **B-031** Realtime transport (P3, Who: AI)
  - Today: polling only. The backend has no SSE or WebSocket route (searched).
  - Vercel and Render's free plan limit long-lived connections (`TODO: verify`). Prefer polling at a shorter interval or SSE through a Next.js route before WebSockets.
  - Done when: one feed updates without a page reload, and the cost of keeping the connection is measured.
- [ ] **B-032** Cost and metrics dashboard (P2, Who: AI)
  - Depends on: B-014 (data), B-021 (correct Opus cost), B-023 (readable audit rows).
  - Backend gap: no HTTP route exposes `cost_governance.get_spend_report()` (only the CoS tool reads it). Add a read-only admin route, or read `AdminAuditLog` plus `/api/admin/token-ledger`.
  - Honest limits to show on screen: figures are ESTIMATES, flat per call in `token-ledger`, in memory and per process for the screen budgets.
  - Replaces the `ComingSoon` page `frontend/src/app/admin/costs/page.tsx`.
  - Done when: today's spend, month to date, and spend by agent and by model are shown from real rows.
- [ ] **B-033** Budget alerts (P2, Who: AI)
  - Depends on: B-032.
  - Warn at a configurable share of `DAILY_BUDGET_USD` (10) and `MONTHLY_BUDGET_USD` (200). Note the daily budget times 30 exceeds the monthly cap.
  - Done when: an alert shows before a tier is skipped, with a test.
- [ ] **B-034** System health page (P2, Who: AI)
  - Replaces `frontend/src/app/admin/system/page.tsx`. Planned items are listed on that page. Never show a secret value.
- [ ] **B-035** Memory review screen for the CEO (P2, Who: AI)
  - Depends on: B-005. UI over `GET /api/memory/probation` and `POST /api/memory/{signature}/promote` (`INTERNAL_CEO_KEY`, `X-Admin-Id`).
- [ ] **B-036** Animated "living" visuals (P3, Who: AI)
  - Gauges for health, cost burn and active queries, in the Bio-Tech style (navy `#0A2342`, teal `#00C9A7`).
  - Depends on: B-030, B-032. Adds a chart library: choose one deliberately.
  - "Active queries" has no data source today. Needs a backend counter first.
- [ ] **B-037** Analytics and usage (P3, Who: AI)
  - Blocked: `QueryLog` does not record anything yet (stated on the page). `frontend/src/app/admin/analytics/page.tsx`.
- Not a task: wiring the frontend to `/api/cao`, `/api/coo` and the rest. Done. The browser never holds a backend key: it calls `/api/mc/*` and `/api/foundry/*`, and the server adds the keys. Keep it that way.

## 📈 Phase 3: Scale & Advanced Features (Priority: Low / Future)

None has any code today, except where stated.

- [ ] **B-050** VIM, visual intelligence for farm renders (P3). Only the CMO's `generate_image` exists (`gpt-image-1-mini`, Vercel Blob). The Doctrine names DALL-E 3 and Runway ML. DALL-E 3 is shut down. No Runway code.
- [ ] **B-051** Voice layer: speech to text, text to speech (P3). No code.
- [ ] **B-052** IoT: live sensor webhooks for dissolved oxygen, pH, temperature, salinity (P3). No code. Would feed B-011.
- [ ] **B-053** Subscription billing, Stripe (P2 once a paid tier launches). No billing code. The frontend has a `Role` enum that nothing upgrades (`role` is changed by hand).
  - Must also add a `consultation` plan: there is no such role.
- [ ] **B-054** Per-user memory (multi-tenant) (P2). `ExecutiveMemory` has `role` and no user or tenant column. The SaaS brief's "digital twin" needs it. Needs a migration, a decision on isolation (Doctrine Review D5), and a privacy review. STATUS: code built on `feat/per-user-memory-isolation` (nullable `ownerId`, `user_id` in the vector metadata, filtered search, per-owner dedup); still open: create and apply the `add_user_isolation_to_memory` migration, the privacy review, and per-user rule distillation.
- [ ] **B-055** Advanced RAG: hybrid search, re-ranking (P3). Today: vector search with an `agent_access_list` filter.
- [ ] **B-056** Backend rate limits for Enterprise and Consultation (P2). Only free and pro are limited, in memory per process.
- [ ] **B-057** Mobile app, third-party API, white label, multi-language (P3). From the SaaS brief.

## 📋 Blocked / Awaiting Decisions

Each item says who decides and what the options are. An item leaves this list when its decision is written here.

- [ ] **B-060** `DR_AQUA_TRUSTED_PROXY_HOPS`: remove or implement (P3, Decider: Joe)
  - Fact: `api/dr_aqua.py` defines `PROXY_HOPS_ENV` and never reads it. Setting it does nothing. Referenced only there and in `SYSTEM_MANUAL.md`.
  - Why it might matter: anonymous callers are rate limited by IP. `_client_ip` trusts `X-Client-Ip` only on a keyed request, else the connection's own address. Behind a proxy that address may be shared, so all anonymous visitors could share ONE bucket (the docstring warns of this). `TODO: verify` what address Render shows.
  - Option A (cheap): delete the constant and update the manual. Option B: implement a trusted-hop read of `X-Forwarded-For`. Only worth it if anonymous traffic reaches the backend directly rather than through the Next.js server.
  - Recommendation: A, unless anonymous traffic is confirmed to hit the backend directly.
- [ ] **B-061** Which memory controller stays (P2, Decider: Joe)
  - Today: `memory/controller.py` is definitive and `orchestration/memory_controller.py` is its policy layer. Not merged. Doctrine Review D2.
  - The 2026-12-23 audit found them layered, not duplicated (`SYSTEM_MANUAL.md` 6.6). The one real overlap is consolidation: `ctl.consolidate` (probation rows) and `mc.consolidate_episodes` (active episodes into a rule).
- [ ] **B-062** Who signs off deploys (P2, Decider: Joe)
  - Law 5 says the COO. In code a person always merges and `COO_AUTO_APPROVAL` is `off`. Doctrine Review D1. Decide whether to turn the COO's authority on.
- [ ] **B-063** What happens when the immune screen cannot run (P2, Decider: Joe)
  - Fail closed, or a degraded mode (no tools, no internal knowledge, no writes). Today: fails open, and the Tier 1 + Tier 4 baseline is now declared on (B-017), so this is a live risk and no longer only a rollout prerequisite. Doctrine Review D4.
- [ ] **B-064** Cross-farm learning and per-customer isolation (P2, Decider: Joe)
  - Doctrine Review D5. Needed before B-054.
- [ ] **B-065** When a vet or biologist must step in (P2, Decider: Joe)
  - Doctrine Review D6. Medication, mass mortality, regulatory cases. Today only the CEO-only triggers exist.
- [ ] **B-066** Should orchestration spend count against the immune screen budgets (P3, Decider: Joe)
  - Today the ledger is not synced to `cost_governance` on purpose, so a busy day cannot switch off Qwen and Claude screening. Syncing changes that.
- [ ] **B-067** Production dashboard values the repo cannot show (P1, Who: Joe)
  - Record here: `PROPOSAL_AUTOMATOR_ENABLED`, `ORCHESTRATION_MEMORY`, `ENABLE_IMMUNE_SYSTEM` (owner states `true`), `ENABLE_QWEN_ROUTING` and `ENABLE_CLAUDE_ROUTING` (expected `false`), `COO_AUTO_APPROVAL`, `INTERNAL_CEO_KEY` set or not, whether branch protection requires 1 approval and the PR check, and whether the staging service exists.
  - These are the 20 `TODO: verify` marks in `SYSTEM_MANUAL.md`. Closing them makes the manual and this file trustworthy.

## 🔗 Dependency map

```
B-004 --\
         +--> B-005 (enforce) --> B-012, B-035
B-003 --/
B-011 --> B-010
B-011 --> B-070
B-004 --> B-070
B-005 --> B-069
B-021 --> B-014 --> B-013, B-032 --> B-033, B-036
B-023 -----------------------------> B-032
B-015 --> B-016 --> B-068
B-030 --> B-036
Phase 1 gate (B-010..B-013) --> Phase 2
B-063 --> B-017        B-064 --> B-054        B-011 --> B-052
   - [ ] B-074: Test item for doc automator validation (Joe)
```

## 📜 Changelog

Newest first. One line per change to THIS file. Add a line in the same PR as the change.

- **2026-12-26**: B-100 done in code (branch `fix/scenario-parser-resilience`, ticked while unmerged): the scenario parser reads the usual scenario names and a fractional confidence, names what failed, and invents nothing; one `[CONFLICT DEBUG]` line per conflict-detector call. `SYSTEM_MANUAL.md` 1.26.
- **2026-12-26**: B-099 done in code (branch `chore/specialist-debug-logging`, ticked while unmerged): one diagnostic line per model call for the CAO, COO, CMO and CSO. Logging only. `SYSTEM_MANUAL.md` 1.25.
- **2026-12-26**: B-098 done in code (branch `fix/cto-boardroom-token-headroom`, ticked while unmerged): the CTO's boardroom review got its own 16384 token ceiling and the specialists' thinking setting; the direct `/api/cto` path is unchanged. `SYSTEM_MANUAL.md` 1.24.
- **2026-12-25**: B-094 done in code (branch `feat/deepaqua-studio-foundation`, ticked while unmerged): DeepAqua Studio, Track 2A: the multi-pass report generator (`app/studio/`, `api/studio.py`), off by default. Added B-095 (follow-ups) and B-096 (deferred tracks 2B, 2C, 2D and multilingual). Not run on a real model.
- **2026-12-25**: B-097 done in code (branch `fix/boardroom-commercial-self-service`, ticked while unmerged): a Track 1 fix on the founder's directive that a commercial subscriber is their own CEO: a consultation boardroom report is delivered when the COO gate passes; only an internal one waits for the CEO. `SYSTEM_MANUAL.md` 5.8, version 1.22.
- **2026-12-25**: B-092 done in code (branch `feat/tier4-boardroom-wiring`, ticked while unmerged): the seven wiring gaps of the Tier 4 boardroom audit (CTO at consultation, a 10-year prediction horizon for consultation, a consultation question on `POST /api/cos` handed to the boardroom, a pre-launch cost check, a checked trade-off table, the dormant layers declared off, a test-environment leak fixed); `SYSTEM_MANUAL.md` 5.6, version 1.20. No production flag changed. Added B-093: Tier 4 is NOT finished (market data, real forecasting, report length, the scenario trigger, CTO tools, a durable job store, a client for the 202 hand-off).
- **2026-12-24**: B-090 done in code (branch `feat/orchestration-audit-wiring`, ticked while unmerged): the orchestration cost ledger and plan audit (Doctrine 1.3 Law 3, Part 6.1) audited and wired. Per-sub-task ledger rows, a provisional plan estimate, two read-only CoS tools (`estimate_plan_cost`, `get_query_cost`), and a `plan_created` audit row written before the specialists run; 38 tests; `SYSTEM_MANUAL.md` 10.5, version 1.18. No production flag changed. Added B-091 (owner decision: fail closed on a failed plan audit, a hard per-query ceiling).
- **2026-12-24**: B-088 done in code (branch `feat/memory-lifecycle`, ticked while unmerged): RAG parameter wiring. The `knowledge_base` search is now sized by the end user's tier and the plan's query type, from the optimizer's tuned values (flag on) or the tier's defaults, always clamped; 38 tests; `SYSTEM_MANUAL.md` 5.5 Part 3, version 1.17. No production flag changed. Added B-089 (Dr. Aqua takes no tier, so the Free clamp is not live yet: owner decision). `chunk_size` still cannot be applied per request.
- **2026-12-24**: B-086 done in code (branch `feat/memory-lifecycle`, ticked while unmerged): memory consolidation and decay audited; decay built as a step of the 24 h job behind a new off-by-default switch; failed episode reads audited; 33 tests; `SYSTEM_MANUAL.md` 6.10. No production flag changed. Added B-087 (per-user consolidation, Pro tier).
- **2026-12-24**: B-084 done in code (PR `feat/learning-loop`, ticked while the PR is open): the learning loop audited end to end; the founder console's CAO and COO now get `record_prediction` (server-set `user_tier: "internal"`, predictive leg only), 15 tests, `SYSTEM_MANUAL.md` 6.9. No production flag changed. Added B-085 (hand-settle endpoint). B-070 unchanged: no real outcome yet.
- **2026-12-23**: B-082 done in code (PR `feat/memory-layers-activation`, ticked while the PR is open): audit of the four memory layers, three fixes, 53 tests, `SYSTEM_MANUAL.md` 6.8. No production flag changed, by the owner's decision. Added B-083 (join the learned source weight to what an agent reads).
- **2026-12-23**: B-079 done in code (PR `feat/cso-memory-tools`, ticked while the PR is open): the CSO has `search_memory` and `save_memory`; its borderline notes are reviewed by the COO and decided by the CEO (`cso_note_escalated_to_ceo`). B-080 and B-081 decided and left as designed (stateless, `memory=False`).
- **2026-12-23**: Added B-078 (audit of agent memory tool usage, ticked while PR `feat/agent-memory-tool-usage` is open; the audit and tests only) and B-079 to B-081 (the three gaps found, each an owner decision). No application code changed.
- **2026-12-23**: B-076 done in code (PR `refactor/immune-threshold-tuner-phase2`, ticked while the PR is open): `routing_optimizer.py` renamed to `immune_threshold_tuner.py` with a re-export shim. Added B-077 (delete the shim later).
- **2026-12-23**: Added B-075 (Phase 1 of the duplicate audit: shared helpers in `app/shared`, ticked while the PR `refactor/shared-helpers-phase1` is open) and B-076 (Phase 2: naming confusion in `routing_optimizer.py`). Noted the audit's finding on B-061 (layered, one real overlap).
- **2026-12-22**: B-017 updated (branch `feat/immune-system-screening`, not ticked: it stays open until Qwen is verified and enabled in staging and the red team is recorded). The flag declaration is done: `render.yaml` declares `ENABLE_IMMUNE_SYSTEM=true`, `ENABLE_QWEN_ROUTING=false`, `ENABLE_CLAUDE_ROUTING=false` on both services (`d6b4ece`), and the six executive endpoints screen the query (`9b68a7d`). The remaining blocker is the Qwen base URL, model id and prices. B-063 now notes that the fail-open baseline is declared on, and B-067 records the owner's statement that the dashboard has the master switch on.
- **2026-12-20**: B-073 Part 3 (PR `feat/doc-automator-part3`, B-073 stays open until a real merged PR produced a reviewed documentation PR in staging). Parts 1 and 2 are recorded as merged (#102, #103). The open question about a separate `GITHUB_DOC_PAT` is closed: the existing `GITHUB_PAT` is used and needs write scope (Contents and Pull requests read/write). Owner decisions A1, B1 and C1 recorded; the PR edits the protected files `agents/tools.py` and `agents/execution_plan.py`.
- **2026-12-19**: B-073 Part 2 (PR `feat/doc-automator-part2`, B-073 stays open until Part 3 is merged and a real PR produced a reviewed documentation PR). Part 1 is recorded as merged (PR #102, `2032892`). The owner chose a NEW COO tool, `review_documentation_draft`, so `review_internal_document` and the Internal RAG workflow are untouched. The `DETAIL_KEYS` free-text guard is now relaxed for exactly three pairs (the CTO's and the COO's `reasoning`, owner decision).
- **2026-12-19**: Added B-073 (Audited Documentation Automator) and built its Part 1 (PR `feat/doc-automator`, not ticked: the item closes only when Parts 1 to 3 are merged and a real PR produced a reviewed documentation PR). Recorded why Part 2 needs a decision: `review_internal_document` cannot review a documentation draft. Recorded the one-pair relaxation of the `DETAIL_KEYS` free-text guard (owner decision).
- **2026-12-19**: B-071 Part 2 (PR `feat/gaussian-rag-agent-wiring`, not ticked: B-071 closes only when merged, migrated, flag on in staging and seen working on real traffic). Part 1 is recorded as merged and deployed (PR #100, `f0b4db1`). Added B-072 (should model-initiated retrieval tools such as `read_knowledge_base` receive tuned arguments, P3, decider Joe), the follow-up to the decision to leave that tool untuned in Part 2.
- **2026-12-19**: Added B-071 (Gaussian RAG state persistence and flag foundation, Part 1 of the sweep; PR `feat/gaussian-rag-state-persistence`, not ticked: it closes only when merged, migrated and seen working). Progress note on B-020: the Gaussian state and `rag_config` and `memory_config` now have Postgres tables behind `ENABLE_GAUSSIAN_RAG_OPTIMIZATION` (default off). `constraints` is still JSON only, so B-020 stays open.
- **2026-12-19**: B-010 and B-011 done in code (PR `feat/outcome-ingestion-calibration`): `POST /api/cso/upload_outcome` and the first writer of `FarmRecord`, so the 24 h job can settle predictions. The loop itself (`_learn_memory`) was already built and is unchanged. Ticked at the owner's request while the PR is open. B-010 is proven by a local-database test, not on real data; added B-070 for that.
- **2026-12-19**: B-005 done in code (PR `feat/memory-controller-enforce`): `MEMORY_CONTROLLER_MODE` is `enforce` in `render.yaml` on both services, the test pin and the manual are updated (manual version 1.2). Added B-069 (review the first week). Ticked at the owner's request while the PR is open. The owner's statement that B-003 and B-004 are done is not verified here, so they stay open until evidence is recorded.
- **2026-12-19**: Added B-068 (enforce documentation updates in CI). It follows from the new PR template and SYSTEM_MANUAL section 15.
- **2026-12-18**: Created the initial backlog. Moved the merged Memory Controller prerequisites (PR #94) and `SYSTEM_MANUAL.md` with the dead-reference fixes (PR #95) to Done.
- **2026-12-18**: Corrections made while writing it, against the first draft of this plan:
  - B-004: marked UNVERIFIED, not "already done". The migration was applied to the local database only.
  - B-010 and B-011: the resolution job and source-weight update already exist (`_learn_memory`), so the item is to prove and feed them, not build them. Outcome intake is the real gap.
  - B-013: the boardroom endpoint already exists, so the item is validation and enabling the flags.
  - B-015: the two `test_cto_hotfix_tools` failures are constant, not flaky.
  - B-021: moved out of "Blocked". The Opus price is known, so it is a normal fix.
  - Phase 2: the frontend, Tailwind, Mission Control and System Control already exist, so "initialise the frontend" became B-030 (audit and design decision).
  - Frontend-to-backend wiring and key authentication: already done, so not a task.
  - Added B-016, B-017 to B-020, B-022, B-023, B-056 and B-067, found in the audit.
