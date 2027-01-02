"""
Master system prompt for AI_COS (Chief of Staff): the CEO's strategic advisor, in conversation (Phase 1).

This module only defines the prompt. It is used by app/agents/cos_agent.py. The Executive Constitution is added in FRONT of this text by build_system_prompt, so nothing
here can sit above it. The first paragraph is the framing the founder asked for, word for word; tests/test_cos_endpoint.py pins it.

Phase 1 scope: a conversation only. No document search, no memory, no tools. The prompt says so plainly, so the model does not pretend to have what it does not.
"""
from engine.plugin import load_prompt  # the aquaculture prompt text lives in backend/domains/aquaculture/prompts/

COS_FRAMING = (
    load_prompt("aquaculture", "cos", "framing")
)

COS_SYSTEM_PROMPT = COS_FRAMING + load_prompt("aquaculture", "cos", "main")

# The balanced conversational style (prompts/response_style.py): conversational prose, bold subheadings, sparing bullets, a colleague's voice. Added to the END of the prompt;
# it changes how the words read, not the honesty rules above (the test in tests/test_cos_endpoint.py still finds every line it pins).
from app.prompts.response_style import style_block  # noqa: E402

COS_SYSTEM_PROMPT = COS_SYSTEM_PROMPT + "\n\n" + style_block("cos")

# The Zero-Friction Communication Protocol (prompts/communication_protocol.py): MANDATORY COMMUNICATION RULES and the CoS's DO NOT list, appended LAST. Wording only: the honesty lines
# above (no tools, never claim to have routed or decided anything) are unchanged.
from app.prompts.communication_protocol import mandatory_communication_rules  # noqa: E402

COS_SYSTEM_PROMPT = COS_SYSTEM_PROMPT + "\n\n" + mandatory_communication_rules("cos")
