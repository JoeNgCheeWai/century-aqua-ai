"""
Master system prompt for AI_CSO (Chief Science Officer): the executive for aquatic pathology, immunology, vaccinology, diagnostics, biosecurity and the synthesis
of the scientific literature, including vaccine development pathways and novel delivery systems such as oral vaccines.

This module only defines prompts. They are used by app/agents/cso_agent.py, and by app/orchestration/llm_executor.py, which looks up ``CSO_SYSTEM_PROMPT`` by the
agent's id like every other agent (so that name holds the whole prompt, the output format included). The constitution is added in FRONT of this text by
build_system_prompt; nothing here can sit above it.

Three things are defined here and nowhere else: the five SECTIONS the CSO must answer in (cso_agent.py checks for them in code and adds what is missing, so the
format does not depend on the model), the ENGINEERING_REDIRECT text cso_agent.py returns, with no model call, for a pure farm-engineering question, and the
prompt itself.
"""
from engine.plugin import load_prompt  # the aquaculture prompt text lives in backend/domains/aquaculture/prompts/

# The five headings of every CSO answer, in order. cso_agent.py and the tests read this tuple, so the prompt and the checks cannot drift apart.
SECTIONS = (
    "Diagnosis / Assessment",
    "Scientific Evidence",
    "Recommended Actions / R&D Pathways",
    "Confidence Level",
    "Required Human Review",
)

_CSO_ROLE = load_prompt("aquaculture", "cso", "role")

_CSO_SCIENCE = load_prompt("aquaculture", "cso", "science")


CSO_FORMAT_PROMPT = load_prompt("aquaculture", "cso", "format")

# The whole prompt under the name llm_executor looks up (app.prompts.<agent>_prompt.<AGENT>_SYSTEM_PROMPT): the role, the science and rules, then the format.
from app.prompts.response_style import style_block  # noqa: E402

# The balanced conversational style (prompts/response_style.py) goes last. For the CSO it works INSIDE the five required sections (code checks their headings): it asks for
# connected prose and natural citation within them, and adds no heading of its own. CSO_FORMAT_PROMPT itself is unchanged.
# The short static novelty rule (orchestration/novelty_protocol.py) goes between the format and the style block, so the style block and the communication rules stay the LAST things (a test pins that).
from app.orchestration.novelty_protocol import NOVELTY_PROMPT  # noqa: E402

CSO_SYSTEM_PROMPT = _CSO_ROLE + "\n" + _CSO_SCIENCE + "\n" + CSO_FORMAT_PROMPT + "\n\n" + NOVELTY_PROMPT + "\n\n" + style_block("cso")

# The Zero-Friction Communication Protocol (prompts/communication_protocol.py): MANDATORY COMMUNICATION RULES and the CSO's DO NOT list, appended LAST. Wording only: the block says it
# changes no required section, and CSO_FORMAT_PROMPT (the five headings code checks for) is untouched.
from app.prompts.communication_protocol import mandatory_communication_rules  # noqa: E402

CSO_SYSTEM_PROMPT = CSO_SYSTEM_PROMPT + "\n\n" + mandatory_communication_rules("cso")

# What the CSO returns, with NO model call, for a question that is pure farm engineering. It is written in the same five sections as every other CSO answer, so it
# carries the Required Human Review line and a stated confidence, and the constitutional score reads it like any other answer.
ENGINEERING_REDIRECT = load_prompt("aquaculture", "cso", "engineering_redirect")

