# Porting guide: the engine and a domain plugin

## 1. What the architecture is

The backend is split in two.

- **`backend/engine/`** is the portable core. It holds no field-specific wording. It has the request pipeline (`AgentOrchestrator`), a tool loop, a four-tier immune screen, cost and tier governance, an audit log, three kinds of memory, a retrieval layer, a just-in-time literature core with source adapters, and a tone polisher with citation rules.
- **`backend/domains/<name>/`** is a domain plugin. It is plain files: YAML for settings and tools, Markdown for prompts. Aquaculture (`domains/aquaculture/`) is the reference plugin. `domains/ironwall_mock/` is a small second plugin that proves the engine runs something else.

The engine learns what a domain is in one place, `engine/plugin.py`. Everything a domain supplies goes through the files below.

```
backend/domains/<name>/
  config.yaml                  name, title, tiers (lowest first), domains, budget, agents, [model], [host_app]
  prompts/<agent>.md           one file per agent; section "main" is its system prompt
  tools/tools.yaml             tool definitions and which role gets which tool
  tools/tool_handlers/*.py     handler factories named by tools.yaml
  rag/namespace_config.yaml    vector namespace, embedding model
  jit/sources.yaml             external sources, scope clauses
```

### What is and is not moved out of code

Read this before you plan a port. The split is partial, and production is unchanged: `app/` still serves aquaculture, and `backend/main.py` serves it when `DOMAIN` is unset.

| Part | State |
|---|---|
| Prompt text for CAO, COO, CTO, CoS, CSO, Dr. Aqua | In `prompts/*.md`. The Python modules load it and still append the shared style and protocol blocks. A test pins every full prompt byte for byte against its value before the move. |
| Plain read tools and the JIT tool | In `tools/tools.yaml`. Tools that another module defines in code (plan submission, COO approval, emergency tools, queue manager, memory tools) are still defined there. |
| JIT scope clauses, arXiv domains, the JIT agent map, the RAG namespace | In YAML, read by `app/` at import. |
| Tier ladder and budget numbers | In `config.yaml`, and the engine reads them. **The aquaculture host still uses its own constants** (`app/shared/constants.py`, `app/governance/cost_governance.py`, environment variables). A test pins that the tier ladder in `config.yaml` matches the code. The budget numbers in `config.yaml` are documentation for aquaculture: the host does not read them. |
| Aquaculture's model calls, immune tiers 2 to 4, memory stores | Still in `app/`. The engine has portable versions that take an injected model or store. |
| The 87 HYBRID files in `docs/engine_domain_audit.md` | **Not refactored.** Only the files named above were changed. The audit is the list for later. |

## 2. Create a new domain plugin

1. **Create the folder.** `backend/domains/<name>/`. The name is lower-case letters, digits and underscores, starting with a letter. The folder name must equal `name:` in `config.yaml`.
2. **`config.yaml`.** Required keys: `name`, `domains` (non-empty list), `tiers` (non-empty, distinct, lowest first), `budget` (a mapping with `daily_usd`, each value a number of dollars, 0 or more). A tier name the plugin does not know ranks lowest, so a caller cannot be promoted by a name from another domain.
3. **`prompts/`.** One Markdown file per agent, named after the agent id. Wrap the prompt in a section marker:
   ```
   # Title (ignored: a human header)

   <!-- section: main -->
   You are ...
   ```
   A file can hold several sections. Files are read with universal newlines, so CRLF and LF give the same prompt.
4. **`tools/tools.yaml`.** Define each tool once and list which role gets it (example below). A role that lists an undefined tool is an error at load time.
5. **`tools/tool_handlers/<module>.py`.** A handler is `build_handler(role) -> callable(args: dict) -> str`. Name it in `tools.yaml` as `<module>.build_handler`. The role is fixed when the handler is built and is never taken from the model's arguments.
6. **`rag/namespace_config.yaml`.** `namespace` (required), `embedding_model`, `access_field`.
7. **`jit/sources.yaml`.** `sources:` lists the sources; the first is always searched. Each source can have `default_scope` and a `domain_scope` map. Another source is searched only for the domains under `<source>_domains`.
8. **Optional.** `model:` with `provider: rules` for a deterministic test model. `host_app: package.module:attribute` if an existing application serves this domain.

## 3. Example: porting to IronWall

Start from `domains/ironwall_mock/`, the smallest working plugin.

```
backend/domains/ironwall/
  config.yaml
  prompts/ciso.md
  prompts/threat_hunter.md
  tools/tools.yaml
  tools/tool_handlers/scanner.py
  tools/tool_handlers/cve.py
  rag/namespace_config.yaml
  jit/sources.yaml
```

`config.yaml`:

```yaml
name: ironwall
title: IronWall
tiers: [free, pro, enterprise, socteam]
domains:
  - {key: threat_intel, label: Threat intelligence}
  - {key: incident_response, label: Incident response}
budget:
  daily_usd: 5.0
agents:
  ciso: {title: CISO, min_tier: pro}
  threat_hunter: {title: Threat Hunter, min_tier: enterprise}
```

`prompts/ciso.md`:

```
<!-- section: main -->
You are the CISO agent of an analyst team. You advise on assets, vulnerabilities and incidents.
Use only the tools you are offered. Never invent a scan result or a CVE. Say what you could not check.
```

`prompts/threat_hunter.md`:

```
<!-- section: main -->
You are the Threat Hunter agent. You look for indicators of compromise in data you are given.
Say plainly when you found none. You never run anything against a live system without a human's approval.
```

`tools/tools.yaml`:

```yaml
tools:
  scan_asset:
    handler: scanner.build_handler
    read_only: true
    description: Scan one asset and return open ports and findings. Read-only.
    parameters:
      target: {type: string, description: "The asset's IPv4 address"}
    required: [target]
  query_cve:
    handler: cve.build_handler
    read_only: true
    description: Look up one CVE by id. Read-only.
    parameters:
      cve_id: {type: string, description: "For example CVE-2024-12345"}
    required: [cve_id]
roles:
  ciso: [scan_asset, query_cve]
  threat_hunter: [query_cve]
```

Write each handler so it validates its own input (`domains/ironwall_mock/tools/tool_handlers/scanner.py` accepts only a plain IPv4 address). `jit/sources.yaml` would list `nvd` and `mitre` with their scope clauses; the mock shows the shape. Run it with `DOMAIN=ironwall python backend/main.py`.


Things you must supply that this repository cannot:

- **A real model.** Pass `model=` to `build_system`. Without one, a plugin's agents work only with the `rules` test model. The engine's `ModelTurn` and `ToolCall` types are the shape a model adapter returns.
- **Real tool handlers.** The mock's scanner scans nothing.
- **Your own vector store.** Pass `search(namespace, agent, query, top_k)` to `build_system`.
- **Tiers 2 to 4 of the immune screen.** Tier 1 (regex) is always on. The others need a classifier function you inject.
- **A durable audit sink and memory store.** The engine's are in memory and per process.

## 4. Checklist

- [ ] `domains/<name>/__init__.py` and `tools/tool_handlers/__init__.py` exist (the handler loader imports by package path).
- [ ] `config.yaml` has `name` (equal to the folder), `domains`, `tiers`, `budget.daily_usd`.
- [ ] One `prompts/<agent>.md` per agent in `config.yaml`, each with a `main` section.
- [ ] `tools/tools.yaml` defines every tool a role lists.
- [ ] Every `<module>.build_handler` named there exists.
- [ ] `rag/namespace_config.yaml` has `namespace`.
- [ ] `jit/sources.yaml` lists `sources`.
- [ ] `backend/Dockerfile` copies `domains` (it already does).
- [ ] No wording from another domain in the prompts, tool text or config.

## 5. Test a new domain

1. **Load it.** `python -c "from engine.plugin import load_domain; print(load_domain('<name>').tiers)"`. Errors name the file and the problem.
2. **Serve it.** `DOMAIN=<name> python backend/main.py --port 8001`, then `GET /health` and `POST /api/agent` with `{"agent": "...", "message": "...", "user_tier": "..."}`.
3. **Copy the portability test.** `backend/tests/test_ironwall_mock.py` checks the tier gate, the immune block, the budget, the audit log and that no other domain's wording appears. Point a copy at your plugin.
4. **Run the engine's own tests.** `python -m unittest tests.test_engine_core tests.test_engine_plugin`. The second fails if engine code starts to mention a domain or imports from `app/`.

## 6. Running

```
python backend/main.py                       # aquaculture: serves the production app (app.main:app)
DOMAIN=ironwall_mock python backend/main.py  # the generic engine app for that plugin
python backend/main.py --domain ironwall_mock --port 8001
uvicorn app.main:app                         # what the Dockerfile and Render still run
```

Set `ENGINE_API_KEY` to require an `X-Engine-Key` header on `POST /api/agent`. With none set the generic server is open: use it locally or behind your own gateway.

## 7. Known limits

- The engine's immune system, memory and audit log are portable interfaces with in-memory defaults. The aquaculture host keeps its own, richer ones in `app/`. The two are kept in step only where a test pins them (the Tier 1 patterns and the confidence score).
- The CTO's self-edit tools (`hotfix_support.ALLOWED_PREFIXES`, `execution_plan.PROTECTED_PREFIXES`) were not changed, so an agent still cannot edit `engine/` or `domains/` (they fall outside its allowed paths). The sandbox copy (`hotfix_io.COPY_DIRS`) now includes both folders so the tests can import them.
- Render builds from `backend/`, so the Dockerfile copies `engine` and `domains`. If you add another top-level folder, add a COPY line.

