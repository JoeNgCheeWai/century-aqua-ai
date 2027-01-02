# Test failure audit: the 9 failing test files

Date: 2027-01-02. Branch under review: `refactor/engine-domain-plugin` (cut from `origin/main` at `f329f67`). Baseline: a clean `git worktree` of `origin/main` at the same commit.

## Summary

The earlier statement "9 test files fail, none because of the refactor" was true but hid several different things. The 9 came from a run on a machine that had a `backend/.env` and a stray file. Run properly, they split into three groups, and a tenth file turned up that fails only when `.env` is **absent** (group D):

| Group | Files | Cause |
|---|---|---|
| A. Fail on clean `main`, no local files involved | `test_cto_hotfix_tools` (2 tests), `test_memory_user_tier` (1 test) | A date-dependent fixture, and a test that was not updated when the code changed |
| B. Pass on clean `main`; fail only because of files in the developer's working folder | `test_cao_reasoning`, `test_cmo_agent`, `test_cos_endpoint`, `test_phase_6_5`, `test_founder_console` (local `backend/.env`); `test_strategic_integration` (a stray `backend/test_outcome_upload.py`) | The tests read real settings from `.env`, or forbid a file that was lying in the backend root |
| C. Flaky timing test | `test_conscious_integration` (1 test) | A 0.75 s wall-clock bound that fails when the machine is busy, on `main` as well |
| D. Fails only WITHOUT a `.env` (not one of the original 9) | `test_cso_upload` (1 test) | `test_the_ceo_key_opens_no_agent_endpoint_it_was_not_made_for` gets 503 from `/api/cos` where it expects 401, because the server key for that endpoint is not configured. It passed when the developer's full `.env` was present and failed on clean `main` and on the refactor alike when it was absent (so the test depends on a key that only exists in `.env`). I found it by running the whole suite without `.env`. The exact variable was not isolated: `INTERNAL_COS_KEY` alone, or `ENABLE_CHIEF_OF_STAFF` alone, did not make it pass |

With no `.env` and no stray file, the full suite on the refactored branch fails exactly the same three files as clean `main`: `test_cso_upload`, `test_cto_hotfix_tools` and `test_memory_user_tier` (plus `test_conscious_integration` on the runs where its timing bound is missed). Nothing in this refactor causes any of them. With the developer's `.env` present, a different set fails (the 9 of the original report). **No environment makes the whole suite pass**: without `.env` three files fail, with it five to six others do.

## How this was measured

- Each file was run on its own, one process per file (`python -m unittest tests.<file>`). The repository's tests are `unittest` and the virtual environment has no pytest, so `pytest` was not used.
- "Clean" means no `backend/.env` and no `backend/test_outcome_upload.py`. The real `.env` was moved aside for the runs and restored afterwards (its SHA-256 was checked before and after). The stray file was moved outside the repo, with a backup kept.
- The `.env` effect was isolated by writing a `.env` with only some of the variables and bisecting. Values were never printed.
- "Clean main" means a separate worktree of `origin/main`, not the working folder.

## Results with a clean environment

| Test file | Fails on clean main? | Fails on refactor? | Root cause | Action needed |
|---|---|---|---|---|
| `test_cao_reasoning` | No | No | Fails only with a local `.env` (second table) | None in code. Document; see "Local .env files" |
| `test_cmo_agent` | No | No | Same | Same |
| `test_conscious_integration` | Intermittent | Intermittent | `NoAddedLatencyTests.test_the_layer_runs_while_routing_runs_not_before_it` asserts a run takes under 0.75 s with two 0.4 s sleeps, so it fails under load. Across all runs: 3 failures in 21 on clean main, 4 in 21 on the refactor. Those samples are too small to say the rates differ, and runs were not all made under the same load | Loosen the bound, or measure overlap instead of wall time |
| `test_cos_endpoint` | No | No | Fails only with a local `.env` | As the first row |
| `test_cto_hotfix_tools` | **Yes** (2 tests) | **Yes** (same 2) | Date-dependent fixture. The test fixes `NOW = 2026-12-13 12:00 UTC` and builds an incident one hour old, but the refusal the model receives reads "incident 22820 is 471 hours old (the limit is 72)". 471 hours is the gap between 2026-12-13 11:00 UTC and the real clock at the time of this run, so the code appears to age the incident against the real clock, not the fixed one. That is an inference from the message: I did not read the clock code path | Inject the clock or freeze time in the test. Not done here |
| `test_founder_console` | No | No | Fails only when `GOVERNANCE_DATABASE_URL` is set (second table) | Have the test clear that variable. Not done here |
| `test_memory_user_tier` | **Yes** (1 test) | **Yes** (same 1) | A source-text assertion. `test_the_cso_sets_it_and_its_direct_read_gate_uses_it` looks for the literal `memory_controller.set_user_tier(user_tier)` in `cso_agent.py`. PR #145 (2026-12-28) changed the CSO to `set_user_tier(read_tier)` and the test was not updated | Update the asserted string to `read_tier` |
| `test_phase_6_5` | No | No | Fails only with a local `.env` | As the first row |
| `test_strategic_integration` | No | No | Fails only when `backend/test_outcome_upload.py` exists: `test_no_python_file_in_the_backend_root_looks_like_a_test_to_discovery` forbids any `backend/test*.py` | Stray file removed (see below) |

## What a local `.env` and the stray file do

Measured on clean `main` with only that one thing added.

| Condition | Files that then fail | Finding |
|---|---|---|
| `backend/.env` present (the developer's real one) | `test_cao_reasoning`, `test_cmo_agent`, `test_cos_endpoint`, `test_phase_6_5`, `test_founder_console` | For `test_cao_reasoning`, a delta-debugging run found the smallest failing set is **two variables together**: `ANTHROPIC_API_KEY` and `ENABLE_STRATEGIC_LAYER`. Neither alone breaks it. Setting both also broke `test_cmo_agent`, `test_cos_endpoint` and `test_phase_6_5` (`test_founder_console` passed with this pair; its own cause is in the next row). With both set, the agent rewrites the answer text through the strategic and tone layer, which these tests do not expect, and the failure messages show model-style rewording. The tests appear to make a real model call on a machine that has a key. That is inferred from the output; the network traffic was not captured |
| `GOVERNANCE_DATABASE_URL` set | `test_founder_console` | Tried each variable alone: this was the only one that failed it. The run took about 83 s instead of about 10 s, which fits a real connection attempt. The assertion that fails is a rate limit that returns 200 where 429 is expected; the mechanism past that was not traced |
| `.env` present AND several test files run in one process | `test_cto_plan_tool.RagIsConditionalTests.test_rag_is_not_called_for_simple_code_file_and_configuration_tasks`, `test_executive_parity.EveryAgentsRealReplyPathRunsTheGuardTests.test_a_well_behaved_reply_is_left_exactly_as_the_model_wrote_it` | Found late, when 17 modules were run together. Both pass when run alone, both pass with `.env` absent, and both fail the same way on clean `origin/main` with the same `.env` (checked in a scratch worktree). So they are not caused by the refactor, but they show that one-file-per-process runs hide order- and environment-dependent failures. Their mechanism was not investigated |
| `backend/test_outcome_upload.py` present | `test_strategic_integration` | A manual script that posts to a live URL taken from `.env`. Nothing in the repository references it, and it is untracked |

## Local `.env` files change test results

`backend/.env` is already ignored (`backend/.gitignore` line 1, and the root `.gitignore`), so nothing was added to `.gitignore` and the file is not committed. `backend/app/main.py` calls `load_dotenv()` on import, so **any test that imports the app reads the developer's real settings, including live API keys.** So a local run can fail where CI passes, and a run on a machine with real keys may spend money. Until the tests clear those variables themselves, run the suite with `backend/.env` moved aside.

## Working tree cleanup

| Item | What I found | What I did |
|---|---|---|
| `backend/test_outcome_upload.py` | Untracked. 0 references anywhere in the repository (code, docs, workflows). A hand-run script that calls `/api/cso/upload_outcome` on a URL from `.env`. It breaks `test_strategic_integration`, which forbids a test-like file in `backend/` | Removed from the tree. A copy is kept outside the repository in the temp folder, so nothing is lost. It is not the same as `backend/tests/test_cso_outcomes.py`, which covers the endpoint. If you still want the script, move it to `backend/scripts/` under a name that does not start with `test_` |
| `backend/.env` | Tracked by git: no. Ignored: yes | Not touched and not committed. Moved aside only while running tests, then restored. Its SHA-256 matched before and after |
| Other untracked files (`PROJECT_CONTEXT.md`, `backend/AUDIT_REPORT_2026-12-16.md`, `backend/check_fetcher.py`, `backend/radar.md`, `backend/docs/boardroom_*.diff`, `backend/scripts/test_conflict_detector_seeded.py`, `backend/scripts/test_openai.py`, `backend/test_output.txt`, `frontend/staging.env`, `test-cao.ps1.ps1`) | Were untracked before this work | Left alone and not committed. `frontend/staging.env` and `test-cao.ps1.ps1` may hold secrets; check them before ever adding them |

## Build validation (2027-01-02)

| Step | Result |
|---|---|
| `from engine import orchestration, memory, immune, governance, retrieval, jit, constitutional` | **Pass**: "Engine imports OK" |
| `from domains.aquaculture import config` and `from domains.ironwall_mock import config` (as written in the brief) | **Fail, and expected**: `config` is `config.yaml`, not a Python module, so there is nothing to import. The packages import fine; the plugins are loaded with `engine.plugin.load_domain(name)` instead, which passes for both (aquaculture: 5 tiers, 6 prompts; ironwall_mock: 4 tiers, 2 prompts) |
| `python backend/main.py --domain ironwall_mock` | **Pass** (run on port 8011, because the brief's 8000 is the default; stopped afterwards). `GET /health` returned `{"status":"ok","domain":"ironwall_mock",...,"budget":{"limit":5.0,...}}`. `POST /api/agent` with "Scan the asset 192.168.1.100" as a `pro` user returned the mock scan through `scan_asset_mock` |
| `docker build --no-cache` of `backend/` (the same context Render uses) | **Pass**, exit 0. Docker Desktop had to be started first; it was not running |
| Inside the built image | **Pass**: both plugins load (`aquaculture` 6 prompts, `ironwall_mock` 2), `import app.main` succeeds as the `appuser` user, the CAO prompt builds to 21,836 characters (the same length as before the move), and `/app/engine`, `/app/domains/aquaculture/prompts/*.md` are present |
| `python -m compileall main.py engine domains` (the brief's `py_compile`, applied to the whole tree) | **Pass**, exit 0 |
| Every `COPY` source in the Dockerfile exists; `.dockerignore` does not exclude `engine`, `domains`, `main.py`, `*.yaml` or `*.md` | **Pass** |
| The image was **not** started as a running web server or pushed | Not done. `docker build` plus an import check is not a Render deploy. Confirm on the first deploy |
| Full suite on the refactored tree, no `.env`, no stray file, one process per file | **203 files, 8,297 tests. 200 files pass. 3 files fail:** `test_cso_upload`, `test_cto_hotfix_tools`, `test_memory_user_tier`. All three fail identically on clean `origin/main`. `test_conscious_integration` passed in this run (it is the flaky one). The 8,297 includes the 67 new engine and plugin tests, which all pass |

## What was not done

- None of the failures in groups A, C or D was fixed. They are not caused by this refactor, and fixing them is a separate change.
- The refactor did change two guard files outside `engine/` and `domains/` (`app/agents/safe_to_implement.py` and `app/agents/plan_checks.py`) so that the CTO's prompt checks still cover the prompt text after it moved to markdown. That is described in `SYSTEM_MANUAL.md` section 1.2 and pinned by `tests/test_engine_plugin.py`.
- The `.env`-dependent tests were not made independent of the developer's machine.
- The measurements were taken on one Windows machine. CI on Linux may differ.

