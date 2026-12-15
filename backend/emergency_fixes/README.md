# emergency_fixes/

This directory is for **CTO-generated emergency hotfixes only**. Nothing else belongs here, and nothing here is ever deployed by itself.

## The rules

1. **Sandboxed.** Everything in this directory is a *proposal*. The CTO's `propose_hotfix` tool writes a patch and a report here and never touches the real source code (`draft_code_fix` writes nothing here at all: it only returns a patch). `run_sandbox_tests` applies the patch to a throwaway **copy** of the code (`<incident>_sandbox_<pid>/`, deleted after the run, even after a timeout) and runs tests there, in a subprocess with no network, no writes outside that copy, no child processes and no secrets in its environment.
2. **COO approval is required before deployment.** A hotfix starts as `status: pending_review`. Applying it to the real code, committing, pushing or deploying is **not done by these tools**; that is a later step and needs the COO's approval (a critical one goes to the CEO).
3. **Every hotfix has an incident report.** For incident `N` the files are:

| File | What it is |
|---|---|
| `N_patch.diff` | the proposed change, as a unified diff |
| `N_report.md` | the incident report: Incident Summary, Root Cause, Proposed Fix, Affected Files, Test Plan, Rollback Plan |
| `N_test_results.txt` | the output of the last sandbox test run (secrets redacted) |
| `N_patch.diff.revK`, `N_report.md.revK` | earlier versions, kept when a proposal for the same incident is revised |

`N` is the audit id of the triage fetch (`emergency_fetch`) or alert that opened the incident, so every hotfix can be traced to a row in `AdminAuditLog`. Each action is itself audited: `cto_draft_code_fix`, `cto_propose_hotfix`, `cto_run_sandbox_tests`.

## Recommended workflow (with `draft_code_fix`)

Do not hand-write the diff. `draft_code_fix` has Qwen-Coder write the new code and **Python's `difflib` make the patch**, so the patch is always a valid unified diff. The model never writes diff syntax.

| # | Step | Tool (who) | Audit action | What it gives the next step |
|---|---|---|---|---|
| 1 | diagnose | `emergency_fetch` (CTO) | `cto_emergency_fetch` | the `audit_id`: that is the incident id |
| 2 | **draft the patch** | `draft_code_fix(description, file_paths)` (CTO) | `cto_draft_code_fix` | `patch_content` (a unified diff) and `files_modified` |
| 3 | submit | `propose_hotfix` (CTO), with `patch_content` **unchanged** and `affected_files` = `files_modified` | `cto_propose_hotfix` | `<id>_patch.diff`, `<id>_report.md`, status `pending_review` |
| 4 | validate | `run_sandbox_tests` (CTO) | `cto_run_sandbox_tests` | the sandbox verdict, stored on the status |
| 5 | approve | `coo_approve_hotfix` (COO only) | `coo_approve_hotfix` / `coo_reject_hotfix` | `approved` / `rejected` |
| 6 | deploy | `create_emergency_pr` (CTO) | `cto_create_emergency_pr` | branch `emergency/fix-<id>`, a pull request a person reviews and merges |

What `draft_code_fix` does (`app/agents/cto_code_tools.py`):

1. **Checks every path before it reads anything**, with the same rule `propose_hotfix` uses: only existing `.py` files under `backend/app/` or `backend/scripts/`, never core infrastructure (`chief_of_staff.py`, `memory_controller.py`, `main.py`, the registries, governance, the emergency tools, the sandbox, the admin API), tests, config or secrets. One bad path refuses the whole request, and no file is read and no model is called.
2. Reads each file and sends its text, as context, to Qwen-Coder (`qwen_generate_code`), one call per file, with the prompt "rewrite the entire file to achieve the goal ... maintain all existing functionality not mentioned in the goal".
3. Compiles the new code (`py_compile`, on a temporary file; nothing runs). Code that does not compile fails the draft.
4. Builds the diff with `difflib.unified_diff`, then reads it back with `propose_hotfix`'s own parser. It must reproduce the new code exactly, or the draft fails.
5. Writes **one audit row per call** (`cto_draft_code_fix`), including refusals and failures. The row holds paths, the outcome, a reason code, hashes and line counts, never the description, the code or the diff. If the row cannot be written the patch is withheld.

It returns `{success, patch_content, files_modified, error_message, ...}`. It is all or nothing: if any file fails, `patch_content` is empty. **It writes nothing here and applies nothing**: it only returns a patch, and everything after step 2 is the existing, unchanged approval gate.

Limits, stated plainly:

- **Whole-file rewrite.** A file over 24,000 characters is refused (Qwen-Coder cannot be shown all of it, and a rewrite from part of a file would drop the rest). Many files in `backend/app/` are bigger, so this suits small files today.
- **A rewrite can lose code.** The draft warns when a top-level function or class disappears, but it cannot prove behaviour is kept. Read the diff; the sandbox tests and the COO's review are the controls.
- **A path that does not exist is drafted as a new file**, but `propose_hotfix` modifies existing files only and refuses it (the draft says so in `warnings`).
- **Not yet offered to the CTO model.** `draft_code_fix` exists and is tested, but `cto_agent.py` does not list it yet, so until that is wired in only code can call it.
- Qwen-Coder has not been called against the real service (see `app/governance/qwen_client.py`).

## What a hotfix may change

- Only `.py` files under `backend/app/` and `backend/scripts/`.
- Never the guardrails or core infrastructure: governance (audit, kill switch, immune system), the Chief of Staff, the memory controllers, the agent registries, `main.py`, the authorization and security files, the emergency tools themselves, tests, CI, deployment files and anything that holds a secret.
- No secret may appear anywhere in a patch or a description. A patch that contains one is refused and the refusal is audited (without the secret).

## The approval gate and the git workflow (Step 3)

Each hotfix also has `N_status.json` (its status and history). The flow, every step audited in `AdminAuditLog`:

| Step | Tool (who) | Audit action | Result |
|---|---|---|---|
| propose | `propose_hotfix` (CTO) | `cto_propose_hotfix` | `pending_review` |
| test | `run_sandbox_tests` (CTO) | `cto_run_sandbox_tests` | the verdict is stored on the status |
| decide | `coo_approve_hotfix` (COO only) | `coo_approve_hotfix` / `coo_reject_hotfix` | `approved` / `rejected` |
| branch and PR | `create_emergency_pr` (CTO) | `cto_create_emergency_pr` | branch `emergency/fix-N`, a commit, a push, a pull request; status `committed`, then `pr_created` |
| undo | `rollback_hotfix` (CTO) | `cto_rollback_hotfix` then `cto_rollback_hotfix_confirmed` | branch `emergency/rollback-N`; status `rolled_back` |

- An approval needs the sandbox to have passed on the exact patch (its hash is recorded). Only the COO can approve; the CTO cannot approve its own hotfix.
- `create_emergency_pr` is refused unless the status is `approved`. It works in a throw-away git worktree, so the checkout the server runs from and its uncommitted files are never touched. If the push or the pull request fails, the local commit is kept and the error is recorded; call it again to retry.
- Nothing here merges or deploys. A hotfix is *deployed* only when a person merges the pull request. `rollback_hotfix` is refused for a hotfix that is not merged, and its revert is a proposal on its own branch that a person merges too.

## Rolling back

Before a merge nothing is deployed: close the pull request and delete the branch. After a merge, call `rollback_hotfix` (or `git revert` the commit by hand). A patch that was only ever proposed can be undone by deleting its files.

## Git

The contents of this directory are ignored by git (see `.gitignore`); this README is the one tracked file. The branches the tools create are the only git objects they add; they never write to `main`.