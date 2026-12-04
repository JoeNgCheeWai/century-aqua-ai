# Prompt caching design (Anthropic's 5-minute server-side cache)

Status: DESIGN ONLY. Nothing in `backend/app` has been changed. The registry prices are untouched. Date: 2026-12-04.
This is Anthropic's own cache (`cache_control: {"type": "ephemeral"}`), not an application cache.

## 1. SDK support
- `backend/requirements.txt` pins `anthropic==2.6.0`; the venv has 2.6.0. There is no `pyproject.toml`. Caching needs >= 0.39.0, so it is supported.
- Verified in the installed types: `CacheControlEphemeralParam` (`type`, optional `ttl` "5m"|"1h"); `cache_control` on `TextBlockParam`, `ToolParam` and
  as a top-level `messages.create` argument; `system: str | Iterable[TextBlockParam]`; `Usage.cache_creation_input_tokens` and `cache_read_input_tokens` (both Optional).

## 2. Which prompts qualify
Sizes are `len(text) // 4` of the assembled prompt (the repo's own rule of thumb), measured by a throwaway script outside the repo.
They are about +/-20%, not tokenizer counts. `PROJECT_CONTEXT.md` independently puts a system prompt near 7,500 tokens.

| Prompt (path) | Est. tokens | Model tier (registry) | Qualifies |
|---|---|---|---|
| CAO, executor (`llm_executor.system_prompt_for`) | 3,755 | sonnet | yes |
| COO, executor | 5,055 | haiku | floor unclear (see below) |
| CTO, executor (5,241 with the JSON schema) | 4,843 | sonnet | yes |
| CMO, executor | 5,776 | sonnet | yes |
| Dr. Aqua (`dr_aqua.SYSTEM_PROMPT`) | 1,327 | haiku | borderline; at risk on Haiku |
| CAO / COO / CTO / CMO direct endpoints (`BASE_SYSTEM_PROMPT`) | 10,308 / 12,184 / 15,195 / 13,833 | sonnet (env default) | yes |
| Council seat prompt (`council.system_prompt_for`) | about 1,645 each | sonnet | yes, narrowly |
| Constitution block alone | 899 | n/a | no: never a breakpoint on its own |
| Gatekeeper | 150 | haiku | never |
| Tool specs (cao / coo / cmo) | 1,031 / 2,381 / 936 | n/a | sent before `system`; they count toward the prefix |

The minimum cacheable length is NOT VERIFIED. The official docs page was fetched but cut off before its limits table, so no floor is quoted here. Common knowledge puts it at 1,024 tokens for Sonnet and higher for Haiku, but the figure for the exact model ids in use (`claude-sonnet-5-5`, `claude-haiku-5-5`) must be read from the current docs before implementation.
A prompt below the floor is expected to run uncached without error, which would show only as `cache_creation_input_tokens == 0` (to confirm live).
Against the 1,024 figure in the brief, every Sonnet-tier prompt qualifies. The Haiku-tier ones (COO executor, Dr. Aqua) are the open question.

## 3. Where to put `cache_control`
The cache prefix order is tools, then system, then messages. A change anywhere earlier invalidates everything after it.
`build_system_prompt` already puts the static text first and `extra` last, which is the right shape.

1. **One breakpoint, on the last STATIC system block.** Make `system` a list of two text blocks:
   `[{static: constitution + role prompt (+ JSON instruction and schema), cache_control}, {dynamic: RAG excerpts, recalled memory}]`.
   The RAG excerpts (`cao_agent._build_system_prompt`) and the memory block (`memory_controller.with_memory`) differ on every request, so they must stay AFTER the
   breakpoint, or the prefix never repeats and nothing is ever read.
2. **Tool loops** (`exec_tools.tool_loop`, `cto_agent._create_with_reader`) re-send the same `system` and `tools` up to 7 times per answer. The one system
   breakpoint is enough for phase 1. A second breakpoint on the last `tool_result` message is a later option.
3. **Retries** (`llm_executor.run_agent`, `cto_agent` format retry, `cmo_agent`) resend the same static block, so they read the cache.
4. **Do not cache:** the gatekeeper (150 tokens), the cross-check review path (so a verdict is built the same way as today), and the dynamic block.
5. Use one or two breakpoints (the API caps how many; check the limit in the docs). Use the default 5-minute TTL; the 1-hour TTL is out of scope.
6. Add one helper, `backend/app/llm_cache.py` (new), e.g. `system_blocks(static, dynamic="")`. It returns the plain string when caching is off or unsupported.
   Callers change from `system=system` to `system=system_blocks(...)`. Nothing else in a call site changes.

Call sites: `cao_agent.py:202`, `coo_agent.py:209`, `cmo_agent.py:159,182,189,310`, `cto_agent.py:197`, `dr_aqua.py:71`, `exec_tools.py:350-376`,
`council.py:295`, `llm_executor.py:228`. Gatekeeper excluded.

## 4. Pricing (to be decided separately; the registry is NOT changed here)
The registry has one flat `cost_per_query_usd` per agent and no per-token price, so cache pricing cannot be applied yet.
Proposed multipliers on the model's base input price, as specified in the brief: **cache write (5m) = 1.25x, cache read = 0.1x**. These were not re-checked against Anthropic's pricing page (the fetch was cut off).
Keep them as named constants and confirm before use.
Formula once per-token prices exist: `cost = (input*p_in + cache_write*p_in*1.25 + cache_read*p_in*READ + output*p_out) / 1e6`.
Until then `cost_usd` stays flat, and the dashboard shows tokens and hit rate, not dollars saved.
Break-even: a write costs 0.25x extra and each read saves 0.9x, so one read inside 5 minutes pays for it. A role that is asked less than once per 5 minutes only pays the premium.


## 5. Tracking hits and misses in `executionMeta`
`executionMeta` is JSONB on `AgentAuditLog`, so new keys need **no migration**. `audit.execution_meta()` takes fixed keyword arguments; add three optional ones that default to 0:
- `cache_creation_input_tokens`, `cache_read_input_tokens` (summed over attempts, like `input_tokens`) and `cache_hit` (true when reads > 0).
- Per attempt, the same two numbers inside `attempt_log`.
- Read them with `getattr(usage, ..., 0) or 0` in `llm_executor._usage_of` (and in `council.call_model`), so a response or test fake without the fields counts as 0.

**`input_tokens` keeps its API meaning: only the tokens NOT read from or written to the cache.** With caching on it drops sharply. Total input is the sum of the three fields, and
the dashboard must say so. Hit rate = reads / (reads + writes + input_tokens).
Mission Control: `admin_store` already sums `executionMeta` keys with `_sum_meta`. Add the two sums to the token-ledger query and return `cache_hit_rate` as a new key (no existing key changes).

## 6. Fallback
- Off by default: a `PROMPT_CACHING` env var (also in `render.yaml`) must be set to `on`. With it off, or with no cache fields in a response, behaviour is byte-identical to today.
- `llm_cache` checks `importlib.metadata.version("anthropic") >= 0.39.0`. If it is older or unreadable, it returns the plain string `system`, with no `cache_control`.
- If the API rejects a request over `cache_control` (a 400 naming it), retry that one call once without it, log a warning, and turn caching off for the process.
- A prompt below the floor is not expected to error; it should run uncached and report `cache_creation_input_tokens == 0` (to be confirmed live).
- The kill switch, authorization and audit paths are untouched.

## 7. Risks and conflicts with existing code
1. **Tests pin `system` as a string.** `test_rag`, `test_cao_reasoning`, `test_cmo_agent`, the boardroom tests, `test_llm_executor` and `test_operations_summary` use
   `call["system"].startswith(...)`, `assertEqual(call["system"], BASE_SYSTEM_PROMPT)` or `in kw["system"]`. A list breaks them, so the helper's off state must return a string
   and the tests must run caching off, or read a joined text.
2. **Token budgets under-count.** `council.Budget.charge(in_tokens, ...)` uses `usage.input_tokens`, which excludes cached tokens, so the `max_input` ceiling would stop protecting. Charge
   `input + cache_write + cache_read`. The same applies to the executor and the token ledger.
3. **Cost stays flat**, so caching cannot show a dollar saving until per-token prices exist (section 4).
4. **Dynamic text before the breakpoint** (memory, RAG) would defeat caching silently. Add a test that the cached block is identical across two different queries.
5. **Concurrent calls** with the same prefix may each write the cache rather than read it (general API behaviour, not verified here). Council seats differ, so this is minor.
6. **Haiku-tier floors** (COO executor, Dr. Aqua) may sit above the prompt size. Measure with real `cache_*` usage fields before assuming any saving.
7. **Prompt edits** (including COO tool-list changes) invalidate the cache once; it then refills at the cost of one write.
