## Context

<!-- Why this change is needed. -->

## Changes

<!-- One bullet per change. One change per PR. -->

## Testing

- [ ] Unit tests pass (`cd backend; python -m unittest ...`)
- [ ] Integration tests pass
- [ ] Live test run, if it touches a model, Pinecone or Postgres

## Checklist

- [ ] No secrets in code, tests, logs or this PR body
- [ ] Line endings consistent with the file (CRLF working tree; see SYSTEM_MANUAL.md 0.3)
- [ ] New behaviour is flag-gated and OFF by default; flag read on every call
- [ ] Audit row written for any state change (and fails closed where it matters)
- [ ] Cost governance respected (cap, budget, or no new model call)
- [ ] `render.yaml` (both services) and `backend/.env.example` updated for any new variable
- [ ] Prisma migration added for any schema change; apply order stated
- [ ] Not merged by the author

## Documentation Update Checklist (MANDATORY)

Before merging this PR, verify:

- [ ] **SYSTEM_MANUAL.md updated** (if this PR changes architecture, adds agents, modifies memory/immune/orchestration logic, or adds new environment variables)
- [ ] **docs/BACKLOG.md updated** (if this PR completes a backlog item, adds new work, or changes priorities)
- [ ] **No documentation drift** (all file paths, function names, and env var references in SYSTEM_MANUAL.md still match the code)

If this PR is documentation-only, check:

- [ ] SYSTEM_MANUAL.md or docs/BACKLOG.md was the only file changed

If this PR is a bug fix with no architectural changes, check:

- [ ] No documentation update needed (explain why in the PR description)

**Failure to update documentation when required is a blocking issue.**

See SYSTEM_MANUAL.md section 15 for the rules behind this checklist.
