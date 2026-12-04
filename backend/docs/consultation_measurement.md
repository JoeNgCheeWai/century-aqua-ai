# Consultation-tier measurement report

Measured on 3 December 2026 with `backend/scripts/measure_consultation_run.py`. Raw data: `backend/docs/consultation_measurement.json`.
Real model calls (the Council's `COUNCIL_MODEL`, `claude-sonnet-5-5`; no Opus), no database, caps unchanged.

## 1. One real consultation-tier run through the Council (before any new code)

**Question:** "Evaluate 5-year market expansion viability for marine tilapia in high-salinity zones".
**Seats:** the real planner at the `consultation` tier gave `cao, cmo, coo` (the CTO needs `internal`), so those three sat.

| Measure | Result |
|---|---|
| Status | `RESOLVED` (2-3 red-teamed options for the CEO) |
| Total time | **46.5 s** |
| Model calls | **9** of the 16 allowed |
| Tokens | **46,224** (37,305 in, 8,919 out) |
| Thinking tokens | 0 on every call |
| Cost, flat registry basis | **$0.07** (CAO 3 turns x 0.01, COO 4 x 0.005, CMO 2 x 0.01) |
| Ceilings used | 9 of 16 calls; 37k of 80k in; 8.9k of 28k out; 46.5 s of 240 s |

| Phase | Calls | Slowest call | Starts at |
|---|---|---|---|
| Initial positions (parallel) | 3 | 9.8 s | 0.0 s |
| Cross-response (parallel) | 3 | 15.5 s | 9.8 s |
| COO moderation | 1 | 8.1 s | 25.2 s |
| CAO synthesis | 1 | 7.3 s | 33.3 s |
| COO red team | 1 | 5.9 s | 40.6 s |

The 46.5 s is the sum of the slowest call in each sequential phase (9.8 + 15.5 + 8.1 + 7.3 + 5.9), which is what you expect when each phase runs in parallel.

**How to read the cost.** The repo has no per-token price, so the dollar figure is the registry's flat price per model call. It is a labelled estimate, not a bill. The token counts are the API's own usage numbers.

## 2. Is synchronous delivery feasible?

**Yes for a Council-shaped run, with wide headroom, on this one sample.**

| Limit | Value | Source | This run |
|---|---|---|---|
| Council session deadline | 240 s | `council.DEADLINE_SECONDS` | 46.5 s (19%) |
| Render web service HTTP response limit | 100 minutes | Render's own article: https://render.com/articles/why-does-my-render-app-time-out-after-30-seconds (states that web services allow HTTP responses up to 100 minutes) | far under |
| Vercel function, Fluid compute **on** | Hobby: 300 s default and maximum. Pro and Enterprise: 300 s default, 800 s maximum, up to 1,800 s in beta | Vercel's own pages: https://vercel.com/docs/functions/limitations.md , https://vercel.com/docs/limits , https://vercel.com/docs/fluid-compute (the three agree). Third-party articles agree: https://encore.dev/articles/vercel-function-timeout , https://hyperobserve.com/limits/vercel/function-duration/ , https://hellonaman.com/blog/ai-agents-on-vercel , https://orunbase.com/blog/vercel-limits-explained/ | under 300 s |
| Fluid compute is the default | "Fluid compute is enabled by default for new projects" | Vercel's page: https://vercel.com/docs/functions/limitations.md . The 23 April 2025 date comes from third-party articles (https://mattcullerton.com/tokdocs/vercel-limits-for-vibe-coders-timeouts-hobby-rules-and-spend-caps/ and https://hellonaman.com/blog/ai-agents-on-vercel; https://orunbase.com/blog/vercel-limits-explained/ says only "April 2025"), not from a Vercel page in the results | **whether THIS project uses it is unknown** |
| Vercel function, Fluid compute **off** (deployed before 23 April 2025, not using Fluid) | Hobby 10 s default and 60 s maximum; Pro 15 s and 300 s; Enterprise 15 s and 900 s | **Third-party only.** https://mattcullerton.com/tokdocs/vercel-limits-for-vibe-coders-timeouts-hobby-rules-and-spend-caps/ says Vercel's limits page applies these numbers to projects "deployed to Vercel before April 23rd 2025 and not using Fluid compute"; https://gautamkhorana.com/blog/vercel-hobby-plan-limits/ says only that the old 10 s default describes legacy non-Fluid functions. The 10 s / 60 s numbers come from the first article alone, and no Vercel page in the search results states them, so they are not confirmed against Vercel | 46.5 s is **over a 10 s default** and under a 60 s maximum |
| Existing agent route `maxDuration` | 300 | `frontend/src/app/api/mc/agents/[agentId]/route.ts` | under |

No result in either search disagreed with the Fluid-on figures.

The Render figure is the backend's own limit and matters for a call straight to the backend. The Vercel rows matter only if the browser reaches the backend through a Vercel route (the Mission Control proxy does).

**How this section was sourced (a correction).** Several earlier edits of this file, and some of my progress messages, said I had run web searches and gave URLs, page ages and quotes as if they came from them. **That was false: no search tool call had been made.** Later edits, including earlier versions of this very paragraph and the commits that carried them, repeated the error by saying the searches had already been run, and one version also listed page ages that I had not seen. The search tool was first actually called after all of that, in the session that produced this version, with two queries: "Vercel function max duration Hobby Fluid compute limits" and "Render web service HTTP request timeout limit". The table was then checked against the results, and every URL in it appears there. These are search excerpts, not full pages that I read. Age labels shown with the excerpts (they drift): Render article 8 days, encore.dev 16, hellonaman.com 26, orunbase.com 27, gautamkhorana.com 58, vercel.com/docs/limits 78, hyperobserve.com 78, vercel.com/docs/fluid-compute 101, mattcullerton.com 101. The Vercel limitations page showed no age. What the excerpts show:
- Render's own article states the 100-minute HTTP response limit.
- Vercel's functions-limitations, fluid-compute and limits pages state the Fluid-on figures (Hobby 300 s default and maximum; Pro and Enterprise 300 s default, 800 s maximum, 1,800 s beta). The three agree. The limitations page also says Fluid compute is on by default for new projects.
- The Fluid-off figures (Hobby 10 s and 60 s, Pro 15 s and 300 s, Enterprise 15 s and 900 s) and the 23 April 2025 cut-off appear in mattcullerton.com alone, which says it quotes Vercel's limits page. No Vercel page in the results states them, so they are unconfirmed against Vercel. gautamkhorana.com says only that the old 10 s default describes legacy non-Fluid functions. hellonaman.com also gives 23 April 2025 as the date Fluid became the default for new projects; orunbase.com says only "April 2025".

Removed because they did not appear in either search: render.com/docs/render-vs-vercel-comparison and the older, lower Vercel figures once attributed to it, heydev.us, daily.dev, a translate.goog copy of Vercel's page, tushargautamportfolio.vercel.app and polylane.com. Nothing in the results contradicted the Fluid-on figures or Render's 100 minutes.

**What this does not show:**
- **One run.** Single calls took 6-15 s here, while the Council's own notes say 50-70 s has happened. The spread is unknown. One slow call in each of five phases could be several times this.
- **Whether the Vercel project runs Fluid compute, and on which plan, is not known from here** (I did not look at the Vercel project settings). With Fluid on, 46.5 s fits under the 300 s limit. With it off (a project deployed before 23 April 2025), the Hobby default is 10 s and the maximum 60 s, so this run would fail at the default and sit close to the edge at the maximum. The route's own `maxDuration = 300` can raise the limit only up to the plan's maximum, so on a legacy Hobby project it would not give 300 s. The agent routes already set `maxDuration = 300`, which only helps if the plan allows it. Check Project Settings, Functions, Fluid Compute.
- **It measures the Council, not the consultation memo path.** The memo path is parallel sub-tasks, then synthesis, then a COO gate (and at most one revision). Section 3 measures that path itself once it exists.

**Decision under your rule ("measure first"):** no async delivery is built. The numbers do not justify it for the Council shape. Re-check with section 3.
