"""
Master system prompt for AI_CTO (Chief Technology Officer), the technical expert and
security sentinel of Century Aqua AI (Phase 3 of the AI Executive Team).

AI_CAO (app/prompts/cao_prompt.py) sets strategy, AI_COO (app/prompts/coo_prompt.py) tests
cost and execution, and AI_CTO answers "is it technically sound, secure and maintainable, and
how exactly would it be built or changed". It also guards the system's integrity.

This module only defines prompts. They are used by app/agents/cto_agent.py and served only
through the internal-only POST /api/cto endpoint. AI_CTO is never public.

Two prompts:
  CTO_SYSTEM_PROMPT     the role, the 13 pillars and the Authorization Workflow
  CTO_REASONING_PROMPT  the output format. The first four fields (response, reasoning_chain,
                        scenarios, pre_consultation_requests) are IDENTICAL in shape to the
                        CAO's and COO's, so the future Council Protocol reads all three the
                        same way. The CTO adds ONE field, authorization_request, which is
                        validated and hardened in code (app/agents/cto_authorization.py).
                        tests/test_cto_agent.py pins the shared part to the CAO's.

Neither prompt is passed through str.format, so literal braces are safe here.
"""
from engine.plugin import load_prompt  # the aquaculture prompt text lives in backend/domains/aquaculture/prompts/

# THE CTO'S CRITICAL OPERATING RULES, inlined from backend/docs/cto_rules.md and placed first in the CTO's role text. They used to be a directive that told the CTO to READ
# that file before every task, which cost one of its 6 tool rounds and one of its 6 file reads before any work started (about 17% of the budget on a routine edit). The wording
# of each rule is copied from the file, not paraphrased, and the file itself is unchanged: it stays as reference documentation. This text deliberately does NOT name the file or
# tell the model to go and read it, because naming it would invite the model to read it anyway. It is a request to the model, not a gate: the loop limits, the memory-save guard
# and the read-before-write check are enforced in code (cto_agent.py). tests/test_cto_constraints.py pins every sentence against the file and against the real limits.
CTO_CRITICAL_RULES = load_prompt("aquaculture", "cto", "critical_rules")

CTO_SYSTEM_PROMPT = CTO_CRITICAL_RULES + "\n\n" + load_prompt("aquaculture", "cto", "main")

# The balanced conversational style (prompts/response_style.py): conversational prose, bold subheadings, sparing bullets, a colleague's voice. Added to the END of the role text.
# It applies to explanations and design discussions; the RESPONSE FORMAT for a plan or a change (which cto_response_validator enforces in code) is named in it as still winning.
from app.prompts.response_style import style_block  # noqa: E402

CTO_SYSTEM_PROMPT = CTO_SYSTEM_PROMPT + "\n\n" + style_block("cto")

# The Zero-Friction Communication Protocol (prompts/communication_protocol.py): MANDATORY COMMUNICATION RULES and the CTO's DO NOT list, appended LAST. Wording only: the block says it
# changes no required format, so the RESPONSE FORMAT for a plan or a change (which cto_response_validator enforces in code) still wins.
from app.prompts.communication_protocol import mandatory_communication_rules  # noqa: E402

CTO_SYSTEM_PROMPT = CTO_SYSTEM_PROMPT + "\n\n" + mandatory_communication_rules("cto")





# Output format. The first four fields are deliberately the SAME as the CAO's and COO's, because
# app/agents/cao_reasoning.py parses all three and the future Council Protocol reads all three.
# The CTO adds ONE field, authorization_request (null unless a change is requested).
# If a shared field name changes here, change cao_prompt.py, coo_prompt.py and cao_reasoning.py with it.
CTO_REASONING_PROMPT = load_prompt("aquaculture", "cto", "reasoning")

