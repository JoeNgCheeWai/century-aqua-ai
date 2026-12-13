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

## Rolling back

Nothing is deployed from here, so the first rollback is to delete the files. If a patch was applied later: `git apply -R backend/emergency_fixes/N_patch.diff` from the repository root, or `git revert` the commit that applied it.

## Git

The contents of this directory are ignored by git for now (see `.gitignore`); this README is the one tracked file. The git workflow for approved hotfixes is a later step.
