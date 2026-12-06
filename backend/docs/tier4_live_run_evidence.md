# Tier 4 consultation path: live sandbox run (evidence)

- **Date:** 2026-12-06, 02:28 UTC. **Tree:** branch `feat/tier4-consult-api` at `b1824bd` (committed; no app code or tests were touched for this run).
- **Model:** the real `council.call_model` (`claude-sonnet-5-5`). **Tier:** `consultation`. **Session id:** `sandbox_live_run`.
- **Query:** "Assess the risks and opportunities of expanding marine tilapia production in Singapore over the next 5 years under the 30-by-30 food-security policy."
- **Scope of evidence:** ONE successful run (n = 1). A real model is not deterministic, so nothing below is a rate.

## Verdict in one paragraph

The pipeline ran end to end with the real model and its governance held: the kill-switch gate ran once, the three domains answered, the budget stayed far under its ceiling, and every call was ledgered and audited. **But the synthesis call hit the 2048-token output cap and was cut off, so no memo was delivered.** The failure policy did its job (status `partial`, delivery `unsynthesised`, the exact banner, the three domain answers as the annex), but a paid engagement got the unmerged answers. This is an app-level defect for the owner to decide on (D1 below); it was not fixed here.

## How it was run

- A scratch harness (`backend/sandbox_live_run.py`, deleted afterwards) called `consultation.run_consultation` from the committed tree. It only OBSERVED: it wrapped `council.call_model` (per-call stop_reason and tokens), `synthesize_report` (to reach the context) and the two audit writers; each wrapper called the real function.
- `run_consultation` has no budget parameter, so the `council.Budget` it creates came from a factory returning the real class with hard ceilings: **10 calls, 60,000 input tokens, 20,000 output tokens** (the Council default is 16 calls). One Budget was created and used for all four calls.
- **Attempt 1 was blocked, and cost nothing.** The only configured database (`backend/.env`, local `prisma dev` at 127.0.0.1:51239) was not running, so the kill-switch read failed and the pipeline failed closed: status `failed`, "only 0 domain(s) answered", **0 model calls, 0 tokens**.
- The repo documents the start command (`npx prisma dev start caip-local`, from `frontend/`). It was started, the kill-switch read was confirmed to succeed (nothing killed), and the run below is **Attempt 2**, with the real gate and local audit rows.
- **Persisted (local database only):** 1 `AdminAuditLog` row (id 3070, `council_governance`, targetId `sandbox_live_run`) and 3 `AgentAuditLog` rows (ids 1321 to 1323, `orchestration_id` `sandbox_live_run`). The synthesis call has no `AgentAuditLog` row by design; it is in the session row's ledger.

## Run summary

| Item | Value |
|---|---|
| status / delivery | `partial` / `unsynthesised` |
| banner | `Synthesis failed: cut off at the token cap. Domain answers below are unmerged.` |
| domains answered | CAO (conditional, 62), CMO (conditional, 40), COO (conditional, 45); the CTO is a tier gap |
| gaps | CTO (`tier`, decomposition); synthesis (`failed`, "cut off at the token cap") |
| model calls | 4 (3 sub-tasks + 1 synthesis); format retry did **not** fire |
| wall clock | 22.3 s (sub-tasks in parallel about 9 s, then the synthesis 13.1 s) |
| `governance_audited` | true |

## Watchlist verdicts

**(a) Shape: PASS on the first attempt.** The reply had all four required `##` headings, in order, nothing before the first one, and the retry did not fire. It also used `###` sub-sections (one per domain, plus "Agreement and disagreement"), which the prompt asks for. Note: `memo_shape_ok` is also true on the truncated text, because the cut came after all four headings; the pipeline caught the cut by `stop_reason`, not by shape.

**(b) Cap: HIT, and it cost the memo.** `stop_reason` was `max_tokens` and output was exactly **2048** (the cap). The memo is 6,034 characters and stops mid-sentence in step 2 of "Recommended Next Steps" ("...as the CMO pro"). The character guard in `call_model` (8,192) was not what fired; the API stopped it. The pipeline treated it as a failed synthesis, correctly did not retry (a cut-off is not a format failure), and delivered the banner plus annex. How many more tokens the memo needed is not known from this run.

**(c) Drift: NONE seen.** No "Option 1 / Option 2" style content (the word "option" does not appear in the memo), no preamble, and the memo format was followed. The numbers in the memo are the three confidence scores (62, 40, 45), "30" from "30-by-30", and list numbers; every one traces to the sources. No money figures and no dates appear. The domain-attribution claims I checked against the answers (survival metric, land-based energy cost, policy support not to be relied on, staged pilot) all hold. One fidelity gap is recorded as D2.

**(d) Spend: real tokens (input includes cache writes).**

| Call | Input | Output | Cache write / read | Seconds | stop_reason |
|---|---|---|---|---|---|
| CAO | 3,660 | 834 | 2,456 / 0 | 8.98 | end_turn |
| CMO | 3,640 | 688 | 2,445 / 0 | 7.22 | end_turn |
| COO | 3,655 | 846 | 2,453 / 0 | 8.78 | end_turn |
| Synthesizer | 2,041 | 2,048 | 1,109 / 0 | 13.11 | **max_tokens** |
| **Total** | **12,996** | **4,416** | | | |

That is 17,412 tokens in all, against ceilings of 60,000 in, 20,000 out and 10 calls (4 used). No thinking tokens. No dollar figure is given: the repo has no per-token price, and the ledger's flat cost (0.025) is the registry's flat price per agent call, not what was billed. There were no cache reads (each call has a different system prompt), so the 1,109 tokens written for the synthesis prompt bought nothing in this run.

## Findings for the owner (NOT fixed in this task)

**D1. The synthesis cap is too small for the memo it asks for (defect, observed once).**
The mandate asks for four sections with a sub-section per domain, and the model complied. With only three domains answering it used all 2048 output tokens and stopped part-way through "Recommended Next Steps". The memo was discarded, so the 4,089 tokens (2,041 in, 2,048 out) bought nothing the client received. A fourth domain (the internal tier) would make this worse. By design a cut-off is not retried, so this will repeat on any run of this size. The options are the owner's: raise the cap for the synthesis call only (the earlier rule was that caps are not raised, so this needs an explicit decision), shorten the memo format in `SYNTHESIS_SYSTEM_PROMPT`, or accept unsynthesised delivery. One run cannot say how often it happens. Re-running is the only way to measure that.

**D2. The synthesizer does not see the domains' own objections (design observation).**
`_domain_block` passes only stance, confidence, position and hard constraints. The raw replies also carry `objections` and `missing_critical_data` (see the verbatim replies below), including cross-objections between domains: the CAO to the COO and the CMO, the CMO to the CAO and the COO, and the COO to the CMO. The memo says there is "no direct disagreement on the recommendation" and calls the differences a "difference in focus", which is fair to the positions it was shown, but it could not report the objections the domains recorded against each other. If surfacing disagreement matters to the mandate, those fields are inputs the memo never gets.

**D3. A sub-task claim I could not verify.** The CAO's position names "Oreochromis spathulatus-type lines" as salt-tolerant strains. I cannot confirm that from the repo or from memory; a domain expert should check it. The memo is not at fault: it repeats the claim and attributes it to the CAO, as its rules require. Nothing in the pipeline checks a domain's biology.

**D4. Environment anomaly: the database variable differs between my commands.** `GOVERNANCE_DATABASE_URL` is set only in `backend/.env` (local `prisma dev`, 127.0.0.1:51239); it is unset at user and machine level. Yet in some of my probe commands the shell environment held it pointing at the Neon host, and in others it did not. The harness used `load_dotenv` without override, so a value already in the environment would have taken precedence over `.env`. For this run the rows were found in the LOCAL database (1 `AdminAuditLog` row, 3 `AgentAuditLog` rows, all under `sandbox_live_run`), and a pre-run check had found 0 such rows there, so the harness used the local URL and wrote nothing to Neon. **Disclosure:** one of my later read-only verification probes picked up the Neon URL from the shell and tried to connect to it. It failed during authentication (the known `pg8000` `ScramException`) before any statement ran, so nothing was read from or written to Neon. The probe was then rewritten to refuse any non-local host. Worth finding out where that shell variable comes from, because the harness would have used it had it been set at that moment.

## What held (checked in this run)

- **Fail closed:** attempt 1, with no database, made 0 model calls and spent 0 tokens.
- **One gate:** one kill-switch read (stage `subtask`); the synthesis added none.
- **Budget:** one `Budget` for all four calls, far under its ceilings (4 of 10 calls; 12,996 of 60,000 in; 4,416 of 20,000 out).
- **Ledger and audit:** all four calls are in the ledger; the audit row carries ids, statuses and numbers.
- **Failure policy:** no raise; `partial` with the exact banner; response = banner + annex; domain answers intact; synthesis gap present.
- **Provider text:** none appears in any field. This run had no provider error to leak.

## Not covered by this run

A single run, tier `consultation` only (CAO, CMO and COO; the CTO is gated off by tier). Not exercised live: the `internal` tier with four domains, the format-retry path, a refusal, a timeout, and the kill switch being ON for a domain. A cut-off memo, not a good memo, is the only synthesis outcome observed, so the memo's quality on a complete reply is **unverified**. The partial memo is above for a person to read.

---

# Appendix: raw capture

# Raw capture: tier `consultation`, session `sandbox_live_run`

Started 2026-12-06 02:28:51 UTC. Wall clock: **22.3 s**.

## Query

```
Assess the risks and opportunities of expanding marine tilapia production in Singapore over the next 5 years under the 30-by-30 food-security policy.
```

Hard ceiling per run: {'max_calls': 10, 'max_input': 60000, 'max_output': 20000}. Budgets the pipeline created: 1.

## Result

- status: `partial`
- delivery: `unsynthesised`
- reason: `None`
- tier: `consultation`
- session_id: `sandbox_live_run`
- model_calls (ledger rows): 4
- governance_audited (AdminAuditLog row written): True
- synthesis_banner: `Synthesis failed: cut off at the token cap. Domain answers below are unmerged.`
- elapsed_seconds (pipeline): 22.2

### totals

```json
{
  "calls": 4,
  "input_tokens": 12996,
  "output_tokens": 4416,
  "thinking_tokens": 0,
  "flat_cost_usd": 0.025,
  "cost_basis": "registry cost_per_query_usd per model call (not token pricing)"
}
```

### by_agent

```json
{
  "cmo": {
    "calls": 1,
    "input_tokens": 3640,
    "output_tokens": 688,
    "cost_usd": 0.01
  },
  "cao": {
    "calls": 1,
    "input_tokens": 3660,
    "output_tokens": 834,
    "cost_usd": 0.01
  },
  "coo": {
    "calls": 1,
    "input_tokens": 3655,
    "output_tokens": 846,
    "cost_usd": 0.005
  },
  "synthesizer": {
    "calls": 1,
    "input_tokens": 2041,
    "output_tokens": 2048,
    "cost_usd": 0.0
  }
}
```

### ctx.synthesis (the full dict)

```json
{
  "status": "failed",
  "text": null,
  "error": "cut off at the token cap",
  "agents": [
    "cao",
    "cmo",
    "coo"
  ],
  "model": "claude-sonnet-5-5",
  "stop_reason": "max_tokens",
  "input_tokens": 2041,
  "output_tokens": 2048,
  "thinking_tokens": 0,
  "cache_creation_input_tokens": 1109,
  "cache_read_input_tokens": 0,
  "seconds": 13.11,
  "calls": 1,
  "total_tokens": 4089
}
```

### Ledger (ctx.ledger)

| # | stage | agent_id | status | input | output | thinking | flat_cost_usd | seconds |
|---|---|---|---|---|---|---|---|---|
| 1 | subtask | cmo | ok | 3640 | 688 | 0 | 0.01 | 7.22 |
| 2 | subtask | cao | ok | 3660 | 834 | 0 | 0.01 | 8.98 |
| 3 | subtask | coo | ok | 3655 | 846 | 0 | 0.005 | 8.78 |
| 4 | synthesis | synthesizer | failed | 2041 | 2048 | 0 | 0.0 | 13.11 |

### Per-call observations (the real council.call_model, in start order)

| n | agent | outcome | stop_reason | truncated | input | output | thinking | cache write/read | max_tokens | seconds |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | cao | reply | end_turn | False | 3660 | 834 | 0 | 2456/0 | 2048 | 8.98 |
| 2 | cmo | reply | end_turn | False | 3640 | 688 | 0 | 2445/0 | 2048 | 7.22 |
| 3 | coo | reply | end_turn | False | 3655 | 846 | 0 | 2453/0 | 2048 | 8.78 |
| 4 | synthesizer | reply | max_tokens | True | 2041 | 2048 | 0 | 1109/0 | 2048 | 13.11 |

### Gaps

- domain `technology and data infrastructure` agent `cto` reason `tier` stage `decomposition` detail `needs the internal tier`
- domain `synthesis` agent `synthesizer` reason `failed` stage `synthesis` detail `cut off at the token cap`

### Domains

| agent | domain | status | stance | confidence | audit_id | error |
|---|---|---|---|---|---|---|
| cao | biological and technical feasibility | completed | conditional | 62 | 1322 | None |
| cmo | market demand and competition | completed | conditional | 40 | 1321 | None |
| coo | operations and regulatory compliance | completed | conditional | 45 | 1323 | None |

### Stage gates

```json
[
  {
    "stage": "subtask",
    "allowed": [
      "cao",
      "cmo",
      "coo"
    ],
    "blocked": {}
  }
]
```

### Watchlist facts (computed)

```json
{
  "synthesis_calls": 1,
  "first_attempt_shape_ok": true,
  "retry_fired": false,
  "calls_with_max_tokens_stop": [
    4
  ],
  "synthesis_output_tokens": [
    2048
  ],
  "turn_max_tokens": 2048,
  "first_attempt_headings": [
    "## Executive Summary",
    "## Key Findings by Domain",
    "### CAO (biological and technical feasibility; stance: conditional; confidence: 62)",
    "### CMO (market demand and competition; stance: conditional; confidence: 40)",
    "### COO (operations and regulatory compliance; stance: conditional; confidence: 45)",
    "### Agreement and disagreement",
    "## Critical Risks & Constraints",
    "## Recommended Next Steps"
  ],
  "text_before_first_heading": false,
  "option_style_hits": [],
  "final_memo_headings": []
}
```

### Persistence (what the pipeline wrote, keyed by the sandbox session id)

```json
{
  "session_rows": [
    {
      "session_id": "sandbox_live_run",
      "written": true
    }
  ],
  "agent_rows": [
    {
      "agent_id": "cmo",
      "stage": "subtask",
      "status": "success",
      "audit_id": 1321
    },
    {
      "agent_id": "cao",
      "stage": "subtask",
      "status": "success",
      "audit_id": 1322
    },
    {
      "agent_id": "coo",
      "stage": "subtask",
      "status": "success",
      "audit_id": 1323
    }
  ]
}
```

## Final response text (`report['response']`), verbatim

<!-- BEGIN VERBATIM RESPONSE -->
Synthesis failed: cut off at the token cap. Domain answers below are unmerged.

## CAO: biological and technical feasibility
Stance: conditional | Confidence: 62
Expansion is biologically feasible but only with salt-tolerant strains such as red hybrids or Oreochromis spathulatus-type lines, and only if we manage the known risks. The biggest risks in open cages are plankton blooms and oxygen crashes that can wipe out a crop in days, plus disease spread at high density (Streptococcus and tilapia lake virus). Land-based RAS removes most weather and water risks but raises energy cost and needs tight water-quality control (ammonia, nitrite, oxygen). I would support a staged plan: prove survival, growth rate and feed conversion in a small trial before scaling.
Hard constraints: Fish farming needs a licence and must meet Singapore's farm and fish-health rules; Tilapia growth and survival depend on salinity tolerance of the chosen strain

## CMO: market demand and competition
Stance: conditional | Confidence: 40
I support expansion only if buyers are shown to pay a local, fresh premium over imported frozen tilapia. Today I cannot say that premium exists, because I have no price, volume or competitor data. I would test it first with a small paid pilot with two or three supermarket or caterer buyers before committing to larger capacity. Policy support helps with credibility and possibly grants, but it does not guarantee sales.
Hard constraints: none stated

## COO: operations and regulatory compliance
Stance: conditional | Confidence: 45
I support expansion only as a staged plan: a pilot at one site, then scale once cost per kilo and survival rates are proven. Operationally the limits are licensed sea or land space, imported feed, power costs for land-based tanks, and trained staff; none can be sized until we have our own numbers. On compliance, any new or enlarged farm will need SFA licensing and probably environmental review, and I would want that cleared before we spend on equipment. Under the policy, support schemes may help with funding, but I can't confirm current terms and would not count them in the budget yet.
Hard constraints: Fish farming needs a valid SFA licence and approval for each site or expansion; Any capital plan must fit the CEO's approved budget cap

## Not covered: technology and data infrastructure
Reason: tier (needs the internal tier)
<!-- END VERBATIM RESPONSE -->

## Verbatim reply of every model call

### Call 1 (cao): stop_reason `end_turn`, 834 output tokens

```
{"reasoning": "The real question is whether tilapia can be raised reliably and profitably at larger scale in Singapore's marine waters or on land. Options weighed: expand open-net coastal cages, move to land-based recirculating systems (RAS), or a hybrid with RAS nurseries feeding sea grow-out. Tilapia is a hardy species and tolerates salinity, but pure marine conditions are not its home, so strain choice matters. The coastal Straits are crowded and prone to plankton blooms and low-oxygen events, which have caused mass fish deaths there in the past. A staged expansion, starting with a hybrid or RAS and proving survival and growth first, seems most sound. I have no Century Aqua trial data in front of me, so my view rests on general aquaculture knowledge.", "stance": "conditional", "position": "Expansion is biologically feasible but only with salt-tolerant strains such as red hybrids or Oreochromis spathulatus-type lines, and only if we manage the known risks. The biggest risks in open cages are plankton blooms and oxygen crashes that can wipe out a crop in days, plus disease spread at high density (Streptococcus and tilapia lake virus). Land-based RAS removes most weather and water risks but raises energy cost and needs tight water-quality control (ammonia, nitrite, oxygen). I would support a staged plan: prove survival, growth rate and feed conversion in a small trial before scaling.", "hard_constraints": [{"constraint": "Fish farming needs a licence and must meet Singapore's farm and fish-health rules", "source": "Singapore Food Agency licensing"}, {"constraint": "Tilapia growth and survival depend on salinity tolerance of the chosen strain", "source": "fish biology"}], "confidence": 62, "sources": ["general aquaculture knowledge", "SFA regulations (general)"], "objections": [{"to": "coo", "point": "Do not assume open-cage sites stay safe; plankton and oxygen crashes are a real recurring loss risk, so cost plans must include them."}, {"to": "cmo", "point": "Do not promise a premium 'local marine tilapia' product until trials show consistent fish quality and taste."}], "missing_critical_data": ["Which tilapia strain does Century Aqua use, and what survival and growth did its trials show at marine salinity?", "Is the plan open sea cages, land-based RAS, or both, and at what target tonnage?"], "proposed_action": null}
```

### Call 2 (cmo): stop_reason `end_turn`, 688 output tokens

```
{"reasoning": "The real question for my domain is whether buyers in Singapore will pay enough for locally farmed marine tilapia to justify expansion, and who already sells to them. Options weighed: (1) sell fresh whole fish to wet markets and supermarkets, (2) sell to restaurants and caterers, (3) sell to institutional buyers and processors. I lean towards leading with supermarkets and caterers because they value a local, traceable and fresh label, but I have no price, volume or competitor data. Imported frozen tilapia is cheap and is likely the main competitor, and other local farms (some already sell to supermarkets) compete for the same shelf space, so the fish probably needs a clear 'local and fresh' reason to cost more. The main risk is that the 30-by-30 policy creates a supply push, not a proven customer pull. My position is conditional on evidence of willingness to pay.", "stance": "conditional", "position": "I support expansion only if buyers are shown to pay a local, fresh premium over imported frozen tilapia. Today I cannot say that premium exists, because I have no price, volume or competitor data. I would test it first with a small paid pilot with two or three supermarket or caterer buyers before committing to larger capacity. Policy support helps with credibility and possibly grants, but it does not guarantee sales.", "hard_constraints": [], "confidence": 40, "sources": ["general knowledge", "30-by-30 policy (public)"], "objections": [{"to": "cao", "point": "Policy targets are not demand; please do not treat 30-by-30 as proof that customers will buy our fish."}, {"to": "coo", "point": "Capacity plans should be tied to signed buyer volumes, not to the policy target alone."}], "missing_critical_data": ["What do we currently sell per kg to our buyers, who are they, and what do they pay for imported or other local tilapia?", "Which Singapore buyers (supermarkets, caterers, restaurants) have shown interest in a local fresh supply, and in what weekly volumes?"], "proposed_action": null}
```

### Call 3 (coo): stop_reason `end_turn`, 846 output tokens

```
{"reasoning": "The real question is whether a marine tilapia expansion in Singapore can be run within its licensing, cost and staffing limits, not only whether the policy is supportive. Options weighed: (1) scale existing coastal net-cage farms, (2) move to land-based recirculating systems (RAS, tanks that clean and reuse water) or offshore sites, (3) a small pilot first. I lean to a staged pilot, because I have no verified data on our current farm, capex, licences or available sea space, and I will not invent figures. Main operational risks: sea space is scarce and licensed by the Singapore Food Agency (SFA), plankton blooms and low-oxygen events have caused mass fish deaths in the Johor Strait, feed and energy are imported, and skilled labour is tight. Compliance risk: a new site or an expansion may need SFA licence changes and environmental approvals, which I cannot confirm from here.", "stance": "conditional", "position": "I support expansion only as a staged plan: a pilot at one site, then scale once cost per kilo and survival rates are proven. Operationally the limits are licensed sea or land space, imported feed, power costs for land-based tanks, and trained staff; none can be sized until we have our own numbers. On compliance, any new or enlarged farm will need SFA licensing and probably environmental review, and I would want that cleared before we spend on equipment. Under the policy, support schemes may help with funding, but I can't confirm current terms and would not count them in the budget yet.", "hard_constraints": [{"constraint": "Fish farming needs a valid SFA licence and approval for each site or expansion", "source": "Singapore Food Agency licensing rules (to be verified)"}, {"constraint": "Any capital plan must fit the CEO's approved budget cap", "source": "company budget (figure not provided)"}], "confidence": 45, "sources": ["general knowledge", "Singapore 30-by-30 policy"], "objections": [{"to": "cmo", "point": "Do not assume buyers will pay a local premium for farmed marine tilapia until demand evidence is shown."}, {"to": "cto", "point": "A land-based tank system looks resilient, but its power and staffing costs must be shown before we recommend it over sea cages."}], "missing_critical_data": ["What are our current output, cost per kilo, licensed capacity and available capital for expansion?", "Is the target a new site, a larger existing site, or a move to land-based tanks, and what is the timeline and budget cap?"], "proposed_action": null}
```

### Call 4 (synthesizer): stop_reason `max_tokens`, 2048 output tokens

```
## Executive Summary

The CAO, CMO and COO each give a conditional "yes": expanding marine tilapia production in Singapore under the 30-by-30 policy is worth pursuing only as a staged plan. The main point of agreement is that a small pilot should come before scaling. The CAO would prove survival, growth rate and feed conversion; the CMO would test whether buyers pay a local, fresh premium; the COO would prove cost per kilo and survival at one site. No domain states a figure that settles the case for or against expansion, and confidence is modest (CAO 62, CMO 40, COO 45). There is no direct disagreement on the recommendation. The domains differ in what they say must be proven first and in how much they can say today. The CAO judges expansion biologically feasible with salt-tolerant strains, while the CMO says it cannot confirm that a market premium exists. The CTO domain is not covered.

## Key Findings by Domain

### CAO (biological and technical feasibility; stance: conditional; confidence: 62)
- Expansion is biologically feasible, but only with salt-tolerant strains such as red hybrids or Oreochromis spathulatus-type lines, and only if known risks are managed.
- Open-cage risks: plankton blooms and oxygen crashes that can wipe out a crop in days, plus disease spread at high density (Streptococcus and tilapia lake virus).
- Land-based RAS removes most weather and water risks but raises energy cost and needs tight control of ammonia, nitrite and oxygen.
- Supports a staged plan: prove survival, growth rate and feed conversion in a small trial before scaling.

### CMO (market demand and competition; stance: conditional; confidence: 40)
- Supports expansion only if buyers are shown to pay a local, fresh premium over imported frozen tilapia.
- Cannot say whether that premium exists: it has no price, volume or competitor data.
- Would test it first with a small paid pilot with two or three supermarket or caterer buyers before committing to larger capacity.
- Policy support helps with credibility and possibly grants but does not guarantee sales.

### COO (operations and regulatory compliance; stance: conditional; confidence: 45)
- Supports expansion only as a staged plan: a pilot at one site, then scale once cost per kilo and survival rates are proven.
- Operational limits: licensed sea or land space, imported feed, power costs for land-based tanks, and trained staff. None can be sized until the organisation has its own numbers.
- Compliance: any new or enlarged farm will need SFA licensing and probably environmental review; the COO wants this cleared before equipment spend.
- Support schemes under the policy may help with funding, but the COO cannot confirm current terms and would not count them in the budget yet.

### Agreement and disagreement
- **Agreement:** CAO, CMO and COO all give a conditional stance and all favour a small, staged pilot before scaling. CAO and COO both name survival as a metric to prove; CAO and COO both flag that land-based systems carry an energy or power cost burden. CMO and COO both caution that policy support should not be relied on (grants "possibly" per the CMO; funding terms unconfirmed and not to be budgeted per the COO).
- **Difference in focus, not a stated conflict:** each domain defines a different gate. The CAO gates on survival, growth rate and feed conversion; the CMO on a proven local fresh premium; the COO on cost per kilo, survival and licensing clearance. The domains do not say which gate comes first or whether one can fail while the others pass. Settling this needs a decision on sequencing, which the domains did not provide.
- **Gap in evidence:** the CAO states the strain-dependent feasibility, while the CMO has no market data. The memo therefore cannot say whether the biological case and the commercial case line up.

## Critical Risks & Constraints

**Risks (from the domains)**
- CAO: plankton blooms and oxygen crashes in open cages that can wipe out a crop in days; disease spread at high density (Streptococcus and tilapia lake virus); higher energy cost and tight water-quality control (ammonia, nitrite, oxygen) in land-based RAS.
- CMO: no price, volume or competitor data; the local fresh premium over imported frozen tilapia is unproven; policy support does not guarantee sales.
- COO: limits on licensed sea or land space, imported feed, power costs for land-based tanks and trained staff, none yet sized; the terms of policy support schemes are unconfirmed.

**Hard constraints**
- Fish farming needs a licence and must meet Singapore's farm and fish-health rules (CAO).
- Tilapia growth and survival depend on the salinity tolerance of the chosen strain (CAO).
- Fish farming needs a valid SFA licence and approval for each site or expansion (COO).
- Any capital plan must fit the CEO's approved budget cap (COO). The cap's value is not stated by the domains.
- CMO states no hard constraints.

**Points still in dispute or unresolved**
- Which gate (biological, commercial or cost/compliance) should be passed first, and whether open cages or land-based RAS is preferred: not stated by the domains.
- Whether a local fresh premium exists: not known (CMO).
- Whether environmental review will be required: the COO says "probably".

**Domains not covered**
- Technology and data infrastructure (CTO) could not be answered because it needs the internal tier. This leaves unknown any technology or data requirements for monitoring, water-quality control or operations, and any related cost or capacity.

**Not stated by the domains:** budget figures, costs, prices, volumes, timelines and the 5-year phasing, and the current terms of any 30-by-30 support schemes.

## Recommended Next Steps

1. Run a small biological trial with a salt-tolerant strain to measure survival, growth rate and feed conversion, as the CAO proposes, before any scaling.
2. Run a small paid pilot with two or three supermarket or caterer buyers to test whether a local, fresh premium over imported frozen tilapia exists, as the CMO pro
```

## Annex (labelled domain answers)

## CAO: biological and technical feasibility
Stance: conditional | Confidence: 62
Expansion is biologically feasible but only with salt-tolerant strains such as red hybrids or Oreochromis spathulatus-type lines, and only if we manage the known risks. The biggest risks in open cages are plankton blooms and oxygen crashes that can wipe out a crop in days, plus disease spread at high density (Streptococcus and tilapia lake virus). Land-based RAS removes most weather and water risks but raises energy cost and needs tight water-quality control (ammonia, nitrite, oxygen). I would support a staged plan: prove survival, growth rate and feed conversion in a small trial before scaling.
Hard constraints: Fish farming needs a licence and must meet Singapore's farm and fish-health rules; Tilapia growth and survival depend on salinity tolerance of the chosen strain

## CMO: market demand and competition
Stance: conditional | Confidence: 40
I support expansion only if buyers are shown to pay a local, fresh premium over imported frozen tilapia. Today I cannot say that premium exists, because I have no price, volume or competitor data. I would test it first with a small paid pilot with two or three supermarket or caterer buyers before committing to larger capacity. Policy support helps with credibility and possibly grants, but it does not guarantee sales.
Hard constraints: none stated

## COO: operations and regulatory compliance
Stance: conditional | Confidence: 45
I support expansion only as a staged plan: a pilot at one site, then scale once cost per kilo and survival rates are proven. Operationally the limits are licensed sea or land space, imported feed, power costs for land-based tanks, and trained staff; none can be sized until we have our own numbers. On compliance, any new or enlarged farm will need SFA licensing and probably environmental review, and I would want that cleared before we spend on equipment. Under the policy, support schemes may help with funding, but I can't confirm current terms and would not count them in the budget yet.
Hard constraints: Fish farming needs a valid SFA licence and approval for each site or expansion; Any capital plan must fit the CEO's approved budget cap

## Not covered: technology and data infrastructure
Reason: tier (needs the internal tier)

## Warnings and errors logged during the run

- `ERROR app.agents.consult_synthesis: consult synthesis sandbox_live_run: no memo (cut off at the token cap)`
## Live Run 2: Production Synthesis Validation
- **Environment:** Production Render deployment (`caip-backend-wr3i.onrender.com`), `main` branch (post D4 boot-guard and orchestration ID fixes).
- **Query:** "Evaluate 5-year market expansion viability for marine tilapia in Vietnam." (Tier: `consultation`)
- **Outcome:** `status: partial`, `delivery: synthesised`.
- **Synthesis Metrics:** Status `ok`, 1 call (no retry), 1,694 output tokens, 11.59s elapsed.
- **Totals:** 4 model calls, 13,555 input tokens, 4,034 output tokens, $0.025 flat cost.
- **Validation:**
  - Produced a complete, 4-heading memo without truncation (safely under the 4096 cap).
  - Explicitly surfaced cross-domain objections (CAO vs CMO sequencing dispute).
  - Carried hard biological and financial constraints verbatim.
  - Correctly gapped the CTO (internal tier required) and listed downstream impacts.
  - D3 finding validated: The CAO no longer asserts an unverified strain name; it asks for the user's specific strain data.