# Fetcher Sprint 2: summary and baseline (closed 2026-12-30)

The live numbers below are from `GET /api/diagnostics/fetcher-stats?days=30` on production, called with the CEO key on 2026-12-30. The raw response is saved as
`docs/fetcher_sprint_2_baseline.json`. Counts only: the endpoint returns no address, key or URL.

## What Sprint 2 changed

- The three manual PubMed fetchers now tag papers with registered domain keys (`fish_health`, `aquaculture_technology`, `climate_change`). New `fetch_scholar_academic.py` (`scholar_academic`).
- `domain_registry.py` gained 13 search topics (6 `fish_health`, 7 `aquaculture_technology`). The arXiv targets in `ingest_tech_literature.py` were sharpened.
- The CEO diagnostic gained an `audited` section. Fetching logic and relevance thresholds were not changed.
- Data work, done outside the repo: `IngestionAudit` backfilled for the PubMed papers; legacy rows re-tagged with `backend/scripts/retag_legacy_domains.py`; one orchestrator cycle triggered; tech literature run locally.

## Final vector counts (Pinecone, 542 chunks in all)

| Namespace | Chunks |
|---|---|
| `knowledge_base` | 342 |
| `__default__` | 156 |
| `tech_literature` | 36 |
| `executive_memory` | 7 |
| `century_internal_rag` | 1 |

Before the sprint's ingestion the total was 399 (538 before the last tech run).

## Final audited papers per domain (`IngestionAudit`, 313 papers, 325 chunks)

| Domain | Vocabulary | Papers | Chunks |
|---|---|---|---|
| `scholar_academic` | registry | 107 | 112 |
| `fish_health` | registry | 50 | 52 |
| `aquaculture_technology` | registry | 50 | 51 |
| `climate_change` | registry | 50 | 52 |
| `fish_microbiology` | unknown (legacy) | 37 | 39 |
| `aquaculture_operations` | unknown (legacy) | 15 | 15 |
| `ai_safety` | tech_literature | 4 | 4 |

The web fetcher's own table (`documents`) is separate: 58 pages, 61 chunks, newest ingested 2026-12-15, nine or ten per domain (`aquaculture_general`, `fish_health`, `aquaculture_technology`, `geopolitics`, `climate_change`, `aqua_economics`). PubMed papers are not in that table by design.

## Targets

| Target | Result |
|---|---|
| `scholar_academic`: 107 papers | Met |
| `fish_health`, `aquaculture_technology`, `climate_change`: 50 papers each | Met |
| `tech_literature`: 50 or more | **36. Accepted as final for this sprint** (target not reached) |

## Tech literature and the 0.7 relevance threshold

- `RELEVANCE_THRESHOLD = 0.7` in `backend/scripts/ingest_tech_literature.py` is unchanged on `main`. The run took no flag to lower it. A paper below it, or one the model cannot score, is skipped.
- The tech run was done locally by the owner. The 32 to 36 chunk increase is consistent with a strict filter, and arXiv timeouts were noted. **This repository holds no run log**, so the number of candidates rejected is not recorded here.
- Only 4 papers (`ai_safety`) are in `IngestionAudit`. The earlier 32 `tech_literature` papers were never backfilled: the backfill script reads only the `knowledge_base` namespace. Recorded as debt.

## Accepted technical debt

1. **52 legacy papers keep their old labels** in `IngestionAudit`: 37 `fish_microbiology` and 15 `aquaculture_operations`. They show as `unknown_domain_papers: 52` in the diagnostic. `retag_legacy_domains.py` (dry run by default, `--apply --expect-rows N`) maps them, and it can be run again once the count is checked. The Pinecone vector metadata of every re-tagged paper still carries the old `domain`, so a domain-filtered vector search does not see them yet.
2. **3 requests failed with `search_failed`.** Request queue in the window: 12 DONE, 9 PENDING, 3 FAILED, a failure rate of **0.2** (not 0). All three failures are the web search step, no error type recorded; the likely cause is the Tavily quota or network, **not confirmed**. The `fetch_cycle` audit rows count `failed: 0`, because a failed search fails the request, not the cycle.
3. **The orchestrator cycle triggered on 2026-12-30 ingested nothing.** `documents` stayed at 58 and the last web ingest is still 2026-12-15. The 9 PENDING requests have not run.
4. The `climate_change` mapping from `sustainability_climate` is lossy (that script held four topics under one tag).

## Automation (how fetching is scheduled today)

There is no APScheduler. Three triggers exist and none was changed in this close-out:

| Trigger | When | What it runs | Respects `KNOWLEDGE_INGEST` |
|---|---|---|---|
| GitHub Actions `daily-fetch.yml` | daily, 03:17 UTC | `POST /api/fetch-orchestration/run` (the four core domains) | Yes: answers `started: false` with a reason |
| In-process job `fetch_scheduler.py` | every 48 hours, first run 48 hours after start | `run_full_sweep` (geopolitics, climate_change, aqua_economics) | Yes: prints "skipped: fetching is switched OFF" |
| Render cron `caip-sustainable-fetcher` | Tuesday and Friday, 02:00 UTC | `sustainable_fetcher.py --once` (PubMed) | **No**: it never reads the switch |

- `render.yaml` now sets `KNOWLEDGE_INGEST: "true"` on `caip-backend`. Staging is `"false"` on purpose and the cron job carries no entry. Fetching also needs `TAVILY_API_KEY`, a dashboard secret.
- The in-process clock is in memory and the backend is on the free plan, so a sleeping or restarted instance may never reach 48 hours. The daily GitHub workflow is the dependable trigger.
