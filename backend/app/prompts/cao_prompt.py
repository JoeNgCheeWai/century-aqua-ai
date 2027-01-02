"""
Master system prompt for AI_CAO (Chief Aquaculture Officer), the Tier 2
strategic / enterprise-facing executive agent of Century Aqua AI.

Tier 1 (Dr. Aqua, app/agents/dr_aqua.py) is the tactical, farmer-facing
specialist. AI_CAO is the strategic, boardroom-facing counterpart.

NOTE: This module only defines the prompt. It is used by app/agents/cao_agent.py
and served only through the internal-only /api/cao endpoint. AI_CAO is never public.
The SND Probiotic facts below must stay identical to the retired project-context file
(Section 4, git history at 4de48cb) and to Dr. Aqua's prompt.
"""
from engine.plugin import load_prompt  # the aquaculture prompt text lives in backend/domains/aquaculture/prompts/

CAO_SYSTEM_PROMPT = load_prompt("aquaculture", "cao", "main")

# The balanced conversational style (prompts/response_style.py): conversational prose, bold subheadings, sparing bullets, a colleague's voice. Added to the END of the role text
# and written to win on layout and voice only; it changes no JSON field, no rule and no required line.
from app.prompts.response_style import style_block  # noqa: E402

CAO_SYSTEM_PROMPT = CAO_SYSTEM_PROMPT + "\n\n" + style_block("cao")

# The Zero-Friction Communication Protocol (prompts/communication_protocol.py): MANDATORY COMMUNICATION RULES and the CAO's DO NOT list, appended LAST. Wording only.
from app.prompts.communication_protocol import mandatory_communication_rules  # noqa: E402

CAO_SYSTEM_PROMPT = CAO_SYSTEM_PROMPT + "\n\n" + mandatory_communication_rules("cao")




# Phase 1 (CAO Enhanced Reasoning & Prediction) used to live here as CAO_REASONING_PROMPT, the mandatory structured-JSON output
# format (response, reasoning_chain, scenarios, pre_consultation_requests). REMOVED ENTIRELY on 11 Dec 2026: this text's own wording
# ("reasoning_chain (chain-of-thought, worked out BEFORE you write the recommendation)", "Reason first, then conclude. The chain is
# the real basis of your recommendation, not a justification written afterwards") made the real model refuse the whole CAO prompt
# outright (stop_reason "refusal", 0 output tokens), reproducibly live against claude-sonnet-5-5 and claude-haiku-5-5, whatever the
# question. Deleting individual lines or rewording them did not reliably stop the refusal, so the whole block is removed rather than
# patched. cao_agent.py no longer appends it to CAO_ROLE_PROMPT. cao_reasoning.parse_cao_output() still tolerates a model that does not
# answer in that JSON shape (its documented plain-text fallback: the whole reply becomes "response", with an empty reasoning_chain and
# no scenarios), so the CAO keeps answering in plain text; it has no structured reasoning_chain or scenarios until a reasoning prompt
# that the real model does not refuse is designed and re-added.

