# emergency_fixes/

This directory is for **CTO-generated emergency hotfixes only**. Nothing else belongs here, and nothing here is ever deployed by itself.

## The rules

1. **Sandboxed.** Everything in this directory is a *proposal*. The CTO's `propose_hotfix` tool writes a patch and a report here and never touches the real source code. `run_sandbox_tests` applies the patch to a throwaway **copy** of the code (`<incident>_sandbox_<pid>/`, deleted after the run, even after a timeout) and runs tests there, in a subprocess with no network, no writes outside that copy, no child processes and no secrets in its environment.
2. **COO approval is required before deployment.** A hotfix starts as `status: pending_review`. Applying it to the real code, committing, pushing or deploying is **not done by these tools**; that is a later step and needs the COO's approval (a critical one goes to the CEO).
3. **Every hotfix has an incident report.** For incident `N` the files are:

| File | What it is |
|---|---|
| `N_patch.diff` | the proposed change, as a unified diff |
| `N_report.md` | the incident report: Incident Summary, Root Cause, Proposed Fix, Affected Files, Test Plan, Rollback Plan |
| `N_test_results.txt` | the output of the last sandbox test run (secrets redacted) |
| `N_patch.diff.revK`, `N_report.md.revK` | earlier versions, kept when a proposal for the same incident is revised |

`N` is the audit id of the triage fetch (`emergency_fetch`) or alert that opened the incident, so every hotfix can be traced to a row in `AdminAuditLog`. Each action is itself audited: `cto_propose_hotfix`, `cto_run_sandbox_tests`.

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