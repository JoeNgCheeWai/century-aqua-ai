# Tier 4 Consultation Path and Orchestration Layer: Architecture Decisions

**Status:** design record. Documentation only; no application code, test or configuration was changed by this document. Uncommitted.
**Audience:** technical due diligence, grant assessment, and future maintainers.
**Scope:** the strategic reasoning behind the Tier 4 Consultation Path (`backend/app/agents/consultation.py`, `decomposer.py`, `consult_synthesis.py`) and the orchestration layer that feeds it (`backend/app/orchestration/orchestrator_agent.py`).

## 1. Summary of decisions

| # | Decision | Status in the codebase |
|---|---|---|
| D1 | Cross-domain synthesis is a **live fan-out** of sub-tasks followed by a dedicated `synthesize_report` step | Implemented |
| D2 | **Chapters** (proprietary knowledge) ground each agent only during its own sub-task | Decision recorded; **not yet present in the repository** (see section 7) |
| D3 | A synthesizer that reads only static chapters is **rejected** | Consistent with the implementation |
| D4 | **Fail-closed** call classification, and a synthesizer bound by length and format constraints that fails safe | Partly implemented (see section 7) |
| D5 | **Staleness tracking** and **per-client data partitions** are deferred to a contract-driven phase | Deferred, as decided |

## 2. Context

The Tier 4 product answers strategic questions that no single executive domain can answer alone. A question such as market expansion for a species touches biological feasibility, market demand, operations and regulation, and technology. The consultation path therefore asks several executive agents in parallel and merges their answers into one memo for a human decision-maker.

The path reuses the existing Council machinery instead of forking it: one model-call function (`council.call_model`), one `Budget` with call and token ceilings, one tier ladder and one kill-switch read. Nothing in the Council's own protocol changed.

Pipeline, in order:

1. **Plan.** The orchestrator classifies the query and lists the agents. A refused, blocked, non-strategic or CEO-approval plan is declined with zero model calls.
2. **Decompose.** A deterministic decomposer creates one sub-task per reachable domain, and a recorded gap for every domain the caller's tier cannot reach. Fewer than two reachable domains is declined.
3. **Gate.** The tier is checked, then a fresh kill-switch read is made. A killed agent becomes a gap, with no call and no cost. An unreadable kill state blocks every agent.
4. **Fan out.** Sub-tasks run in parallel. One failing sub-task never stops the others.
5. **Synthesize.** `synthesize_report` merges the completed domain answers into one memo, in the same `Budget` the sub-tasks used.
6. **Report.** Per-domain status, gaps, the call ledger, the memo, and the labelled domain answers as an annex.

## 3. Decision D1: cross-domain synthesis is a live fan-out plus a dedicated synthesis step

**Decision.** Cross-domain synthesis remains a live fan-out of sub-tasks followed by a dedicated `synthesize_report` step.

**Rationale.**
- Strategic queries need dynamic, multi-domain reasoning across the executive domains (CAO, CMO, COO and others as the tier allows).
- A pre-computed or static synthesis cannot adapt to the specific question, and cannot capture live objections that one domain raises against another.
- Each sub-task's answer carries a stance, a confidence figure, hard constraints, objections to other domains, and the data the domain says it lacks. The synthesizer receives these fields, so it can report disagreement that the positions alone would hide.

**The synthesizer is not a Council seat.**
- It is a distinct function. It has no registry entry and no per-agent price, and it is recorded in the ledger under its own identifier, `synthesizer`.
- It is not an agent that may act. It is not gated a second time, because the sub-task gate has already decided which agents may act.
- Its output is advice. The memo is model output and is never treated as an instruction to the system.

**It asserts on substance, and does not just concatenate.** The synthesis mandate requires it to:
- merge the answers into one document rather than paste them together;
- name which domains agree and which disagree, without smoothing over a disagreement or picking a winner;
- carry every hard constraint the domains state, without dropping or softening one;
- state which domains could not be answered and what that leaves unknown;
- invent no costs, dates, durations or biological claims. Every figure must come from a domain answer and be attributed to it. Anything missing is written as "not stated by the domains".

## 4. Decision D2: chapters as a grounding layer

**Decision.** "Chapters" (structured proprietary knowledge bases and methodology) are injected into the context of an individual agent only while that agent executes its own sub-task.

**Rationale.**
- It keeps each agent grounded in Century Aqua's proprietary methodology, acting as a domain-specific lens for that agent.
- It keeps raw proprietary material out of the end-user response and out of the synthesis layer. The synthesizer sees only each agent's answer, not the chapter behind it.
- Grounding stays scoped to the domain that needs it, so one domain's source material does not shape another domain's reasoning.

**Consequences.**
- Chapter content is an input to a sub-task, never an output of the pipeline.
- The memo and the annex contain agent answers, not chapter text.
- Because the synthesizer never receives chapters, a defect or injection in the synthesis step cannot expose them.

## 5. Decision D3: rejection of a chapter-read-only synthesizer

**Decision.** We explicitly reject a design in which the synthesizer reads only static chapters and produces a report without live agent fan-out.

**Rationale.** A static synthesizer reduces to a more elaborate retrieval-augmented generation (RAG) lookup. It would lose the properties that make the Tier 4 product valuable:
- **Cross-domain objection handling.** Objections exist only when live domains answer the same question and respond to each other's positions.
- **Live confidence scoring.** Each live answer carries a stated stance and confidence, and the epistemic memory layer weighs memory notes by source, recency, verification and usage. A static read has neither signal about the current question.
- **Dynamic gap identification.** The live pipeline records exactly which domains were unreachable by tier, killed, over budget or empty, and the memo reports them. A static synthesis cannot know what was not covered for this question.

The synthesizer must merge live executive outputs, not only static text.

## 6. Decision D4: fail-closed classification and synthesizer constraints

**Decision.** The orchestration layer fails closed. If the planner or router cannot confidently classify or route a query, it declines instead of guessing. The synthesizer is bound by strict length and format constraints and fails safe instead of delivering a truncated or invented memo.

### 6.1 Fail-closed gates in the pipeline

| Condition | Behavior |
|---|---|
| Plan is refused, blocked, not strategic, or needs CEO approval | Declined with its reason, **zero model calls** |
| Fewer than two domains reachable at the caller's tier | Declined, no model call |
| Kill-switch state cannot be read | Every agent in the stage is blocked |
| An agent is switched off | Its domain becomes a gap, with no call and no cost |
| The budget cannot cover a stage | The stage becomes a gap, never an overspend |
| Fewer than two domains answered | Status `failed`, and synthesis is not attempted |

A strategic query from a tier that cannot reach the required agent is refused outright and is not downgraded to a weaker agent.

Live-run evidence for the fail-closed path: with the database unreachable, the kill-switch read failed and the pipeline returned `failed` with 0 model calls and 0 tokens (`backend/docs/tier4_live_run_evidence.md`, attempt 1).

### 6.2 Synthesizer constraints

- **Output cap.** The memo call has its own output cap, `council.SYNTHESIS_MAX_TOKENS` = **4096**. The seat cap for agent turns is separate (`TURN_MAX_TOKENS` = 2048) and unchanged. The same cap applies to the one repair retry.
- **Length budget.** The prompt requires a bounded memo (about 1,100 words in total, at most 120 words for the executive summary and for each domain sub-section, at most 7 next steps). The cap is headroom, not a target.
- **Format.** Exactly four level-2 headings, in this order: **Executive Summary**, **Key Findings by Domain**, **Critical Risks & Constraints**, **Recommended Next Steps**. `memo_shape_ok` checks that all four are present, in order.
- **One format retry.** A reply with the wrong shape gets exactly one repair call under the same prompt, cap, timeout and `Budget`. Every real call has its own ledger entry.
- **Fail safe.** A cut-off reply (`max_tokens`), a refusal, an empty reply, a timeout, an exhausted budget or a provider error is recorded as a failed synthesis. It is never delivered as a memo, and only the error type is kept, never the provider's text.
- **Failed synthesis does not fail the consultation.** The result is `partial`, with delivery `unsynthesised`. The response is a fixed banner followed by the labelled domain answers, and the synthesis failure is recorded as a gap.
- **Input hygiene.** Before a domain answer enters its `<domain_answer>` block, the synthesizer breaks the block's own tags in the answer text, so an answer cannot close its block early or forge another. The text inside the tags is treated as data, never as instructions.
- **Cost honesty.** Tokens are counted. No dollar figure is invented for the synthesizer, since the registry has a flat price per agent call and none for a synthesizer.

### 6.3 What the live run showed

One live run (n = 1, `consultation` tier, three domains) was recorded on 2026-12-06. Its synthesis hit a 2048-token output cap and was cut off, and the fail-safe delivered the banner and the unmerged answers, as designed. That run used the seat cap (2048); the memo now has its own 4096 cap, so that run does not reflect the current cap. A complete memo from the real model has **not** been observed, so memo quality on a complete reply remains unverified (`backend/docs/tier4_live_run_evidence.md`).

## 7. Implementation status and known gaps

This section is deliberately explicit, so a reviewer can separate what is built from what is intended.

- **Chapters (D2) are not in the repository.** A search of code, tests and documentation finds no chapter store, injection point or test. D2 and D3 record the intended design. The sub-task prompts today are the Council's compact role cards plus a fixed domain brief per agent (`decomposer.DOMAINS`).
- **Domains in the consultation path.** The decomposer covers four domains: CAO (feasibility), CMO (market), COO (operations and compliance) and CTO (technology). Tier limits decide which are reachable: the CTO needs the `internal` tier and the CMO the `consultation` tier. A CSO agent exists in the registry (it needs the `enterprise` tier) and the planner adds it to health-related analytical plans, but it is **not** one of the consultation path's four domains today. Adding it is an increment of its own.
- **Classification (D4).** The path declines on a refused, blocked, non-strategic or approval-required plan. However, the planner's classifier is keyword based, first match wins, and it falls through to `factual` when nothing matches. It does not yet decline on low classification confidence, and a substring-matching weakness was documented in `backend/docs/task_decomposition_design.md`. The "decline instead of guess" rule is therefore enforced at the gates in section 6.1. A confidence-based decline in the classifier is **future work**.
- **Test-level fail-closed classification.** The consultation tests classify every recorded model call as either a seat call or a synthesis call, and raise on any call that is neither. This protects the pipeline's call accounting. It is not a runtime router.

## 8. Decision D5: deferred features

**Decision.** Two mechanisms are deferred to a later, contract-driven phase:
1. **Staleness tracking** for knowledge.
2. **Strict per-client partitioning** of proprietary data (multi-tenant data isolation).

**Rationale.**
- The current architecture relies on strict tier gating, per-surface API keys and input and output scrubbing. These suit the present single-organization deployment.
- Multi-tenant partitions are costly to build and migrate. Building them before enterprise contracts legally require them is premature optimization.
- The trigger is commercial: a signed contract that demands per-client isolation or freshness guarantees starts the work.

**Current state, for transparency.**
- **Tenant isolation is absent in the backend.** The only separations are one key per surface (for example the CAO, COO, CTO, CMO, Council and admin keys) and a separate vector namespace that keeps executive memory out of the document library. `ExecutiveMemory` has no user or tenant column (`backend/docs/capability_audit.md`, `backend/docs/memory_controller_design.md`).
- **Adding it later has a known cost.** `memory_controller_design.md` records that adding a tenant key later needs a migration and a re-upsert of vector metadata. That cost is accepted.
- **Staleness is handled only in part.** The epistemic memory layer weighs notes by a recency factor, and the CSO serves only notes under a year old. There is no general mechanism that tracks or flags stale knowledge.
- **Scrubbing is narrower than "prompt-scrubbing" suggests.** The synthesizer scrubs its own block tags. Secret masking exists on specific paths (tool results, memory text, authorization requests) but is **not** applied to the audit tables (`capability_audit.md`).
- **Data leaves the machine by design.** Questions and retrieved excerpts go to the model provider and to the vector, embedding and search services on every call. There is no general zero-egress guarantee. Anyone assessing contractual isolation claims must take this into account.

**Revisit when:** an enterprise contract requires tenant-level isolation, a retention or freshness guarantee, or a data-residency commitment.

## 9. Trade-offs accepted

- **Latency and cost over precomputation.** A live fan-out costs several model calls per question (3 sub-tasks and 1 synthesis in the recorded run, 22.3 s wall clock). It is the price of dynamic, objection-aware answers.
- **Deterministic decomposition.** Every reachable domain is asked, relevant or not. This avoids a model deciding which agents run, which would add a call, a cost and an injection surface, and it means the model can never widen the tier.
- **A hard memo cap.** A cut-off memo is discarded, not repaired. The consultation still delivers the domain answers, clearly labelled as unmerged.
- **No chapter or tenant machinery yet.** Simplicity now, with a documented path to add both when a contract requires it.

## 10. Verification and limits of this document

- Statements about the pipeline, caps, headings, gates and failure policy were read from `consultation.py`, `decomposer.py`, `consult_synthesis.py` and `council.py`.
- Live behavior rests on one recorded run (`tier4_live_run_evidence.md`). It is not a rate.
- Statements about tenant isolation, scrubbing and egress come from `capability_audit.md` and `memory_controller_design.md`, which were not re-verified for this document.
- No model was called, no test was run, and no code was changed in producing this document.

