"""
Master system prompt for AI_COO (Chief Operating Officer), the operational and
financial-discipline executive of Century Aqua AI (Phase 2 of the AI Executive Team).

AI_CAO (app/prompts/cao_prompt.py) sets strategy: "what should we do and why".
AI_COO asks "can we afford it, can we execute it, and what will it really cost,
when and with what risk", and stress-tests the CAO's scenarios.

This module only defines prompts. They are used by app/agents/coo_agent.py and served
only through the internal-only POST /api/coo endpoint. AI_COO is never public.

Two prompts:
  COO_SYSTEM_PROMPT     the role and the 10 pillars
  COO_REASONING_PROMPT  the output format, deliberately IDENTICAL in shape to the CAO's
                        (response, reasoning_chain, scenarios, pre_consultation_requests)
                        so the future Council Protocol can read both agents the same way.
                        tests/test_coo_agent.py pins the two formats together.

Neither prompt is passed through str.format, so literal braces are safe here.
"""
from engine.plugin import load_prompt  # the aquaculture prompt text lives in backend/domains/aquaculture/prompts/

COO_SYSTEM_PROMPT = load_prompt("aquaculture", "coo", "main")

# The balanced conversational style (prompts/response_style.py): conversational prose, bold subheadings, sparing bullets, a colleague's voice. Added to the END of the role text
# and written to win on layout and voice only; it changes no JSON field, no rule, no length budget and no required line.
from app.prompts.response_style import style_block  # noqa: E402

COO_SYSTEM_PROMPT = COO_SYSTEM_PROMPT + "\n\n" + style_block("coo")

# The Zero-Friction Communication Protocol (prompts/communication_protocol.py): MANDATORY COMMUNICATION RULES and the COO's DO NOT list, appended LAST. Wording only.
from app.prompts.communication_protocol import mandatory_communication_rules  # noqa: E402

COO_SYSTEM_PROMPT = COO_SYSTEM_PROMPT + "\n\n" + mandatory_communication_rules("coo")





# Output format used to live here as COO_REASONING_PROMPT, deliberately the SAME JSON shape as the CAO's CAO_REASONING_PROMPT.
# REMOVED ENTIRELY on 11 Dec 2026, alongside the CAO's and CMO's: this text's own wording (the section 2 heading and its "Reason
# first..." line, carried over verbatim from the CAO's prompt) made the real model refuse the whole prompt outright (stop_reason
# "refusal", 0 output tokens), reproducibly live against claude-sonnet-5-5 and claude-haiku-5-5. See cao_prompt.py for the full
# investigation notes. coo_agent.py no longer appends it to COO_ROLE_PROMPT; app.agents.cao_reasoning.parse_cao_output() still
# tolerates a model that does not answer in that JSON shape (its plain-text fallback), so the COO keeps answering in plain text.



