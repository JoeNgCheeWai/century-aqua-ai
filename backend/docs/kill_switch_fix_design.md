# Kill switch on the direct agent endpoints: design (NOT implemented)

## 1. Current state
Storage: `AgentState.killedAt` / `killedBy`. `app/governance/kill_switch.py` writes it (`kill_agent`, `restore_agent`)
and reads it (`killed_agents(ids)`). `app/governance/admin_store.py` only reports on it (status, audit rows).
`killed_agents` returns `{agent_id: {killed_at, killed_by}}` for killed agents only. It returns `{}` when the DB is not
configured or the `killedAt` column is missing. Any other read failure raises `KillSwitchUnavailable`.

| Path | Checks the kill switch? | How |
|---|---|---|
| Council (`council.py::_gate` -> `council_governance.gate_stage` -> `read_kill_state`) | YES, fresh read per stage | `llm_executor.killed_among` |
| Orchestrator (`llm_executor.py`) | YES, before any API call | `killed_among` |
| Memory tools (`memory_tools.switched_off`) | YES | `killed_agents`, 3s timeout |
| `POST /api/cao`, `/api/coo`, `/api/cto`, `/api/cmo` | **NO** | none |

The four endpoints only read `audit.current_epoch(...)` (the reset epoch, which is NOT the kill state). The leak is
real: a killed agent still answers, writes AgentAuditLog and proposes authorization requests.

## 2. Function to reuse
`app/orchestration/llm_executor.py::killed_among(agents)` (public alias of `_killed_among`). It already:
- wraps `kill_switch.killed_agents` in `asyncio.wait_for(..., KILL_SWITCH_TIMEOUT_SECONDS=8)`
- FAILS CLOSED: any error or timeout marks every agent `kill_switch_unreadable`
- returns `{agent: {killed_at, reason}}`; an empty dict means allowed

Extraction needed: no logic change, but `app/api/*` should not import the heavy executor module. Plan: move the body
into `kill_switch.py` as `killed_among` and keep `llm_executor.killed_among = kill_switch.killed_among`. Tests that
patch `llm_executor` internals must be re-checked. Fallback: import from `llm_executor` as `council_governance` does.

New shared helper in `app/api/security.py` (next to the `require_*_key` helpers):
`async def require_agent_active(agent_id: str) -> None`. It raises `HTTPException(503)` when the agent is killed or the
state is unreadable, and returns None otherwise.

## 3. Endpoints to change (4)
- `backend/app/api/cao.py` (`cao`, agent id `"cao"`)
- `backend/app/api/coo.py` (`coo`, `AGENT_ID`)
- `backend/app/api/cto.py` (`cto`, `AGENT_ID`)
- `backend/app/api/cmo.py` (`cmo`, `AGENT_ID`)
Follow-up audit (not in this fix): other routes that call `get_*_result/answer` directly, e.g. the chat or
decision routes, if any.

## 4. Fail-closed behavior
- Killed: HTTP 503, `detail="AI_<X> is switched off (kill switch). No model call was made."`
- Unreadable or timeout: HTTP 503, `detail="Kill-switch state could not be read; refusing (fail closed)."`
- 503 matches the existing "closed" pattern in `security.py`. 403 is avoided because `test_cto_chat_403` shows 403
  already means an upstream model permission error.
- No model call, no audit row from the agent, no history or epoch work. Log a warning (agent id only, never the query).
- Order: key check (401/503) FIRST, then actor header, then kill check. An unauthenticated caller must not learn kill state.

## 5. Avoiding duplication
Options: (a) middleware, (b) decorator, (c) shared function called inline.
- Middleware: rejected. It runs before the key check, and it must parse the path to guess the agent. It would also
  expose kill state to unauthenticated callers.
- Decorator: workable but hides the order relative to the key check, and FastAPI signature wrapping is fragile.
- **Recommended: (c)**, one shared `require_agent_active(agent_id)` plus ONE line per endpoint, placed after
  `require_*_key` and `require_actor` and BEFORE the `try:`.
- Why before the `try`: cao/coo/cmo catch `Exception` (which includes `HTTPException`) and convert it to 502, which
  would hide the 503.

## 6. Test strategy (new `backend/tests/test_kill_switch_direct_endpoints.py`, unittest style)
Reuse `AGENT_PATHS` / `AGENT_HEADERS` from `test_council_protocol.py` and the fake-postgres from
`test_llm_executor_governance.py`.
1. For each of the 4 paths, with the agent killed: 503 and the agent function (`get_*_result`) is never called.
2. For each path, with another agent killed (e.g. only cao killed): the other three still return 200.
3. For each path, with `killed_agents` raising `KillSwitchUnavailable` or timing out: 503 (fail closed).
4. For each path, after `restore_agent`: 200 again.
5. Missing or wrong key while killed: 401, not 503 (no state leak).
6. DB not configured or `killedAt` column missing: allowed (existing `killed_agents` contract).
7. Regression: existing endpoint tests (`test_coo_agent`, `test_cto_agent`, ...) still pass.

## 7. Risks and edge cases
- Extra DB read on every call (small query, 8s worst-case timeout). Consider a shorter timeout (about 3s like memory).
- The frontend and Next.js proxy must show a clear message for the new 503 instead of retrying.
- Kill during an in-flight request is allowed to finish (same as the Council). Document this.
- `AGENT_ID` must match the `AgentState.agentId` casing (lowercase). Use the registry id.
- Existing tests that hit these endpoints with no DB: `killed_agents` returns `{}`, so they should be unaffected.
- Follow-up: add a registry-driven test that every `AgentSpec` route calls the guard, to stop future regressions.
