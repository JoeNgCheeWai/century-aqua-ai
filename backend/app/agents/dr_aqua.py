import os
from anthropic import AsyncAnthropic

from app.agents import llm_cache
from app.prompts.persona import persona_block
from app.prompts.response_style import style_block
from app.rag.knowledge_retriever import with_knowledge
from engine.plugin import load_prompt  # the aquaculture prompt text lives in backend/domains/aquaculture/prompts/

SPECIALIST_MODEL = os.getenv("SPECIALIST_MODEL", "claude-sonnet-5-5")

# The shared voice / plain-language / scope directives (the "Dr. Aqua standard") come FIRST. The product facts and safety
# rules below are unchanged. The Gatekeeper still turns away off-topic questions before this prompt is ever used; the
# redirect inside the directives covers a request that gets past it.
_CORE_PROMPT = load_prompt("aquaculture", "dr_aqua", "main")

# The balanced conversational style (prompts/response_style.py) goes at the END, so the persona block stays the first thing in the prompt (tests/test_persona.py) and the 300-word rule,
# the product facts and the safety rules above are kept word for word. The style block says that the 300-word limit and the airlock's closing confidence line still win.
SYSTEM_PROMPT = persona_block("dr_aqua") + "\n\n" + _CORE_PROMPT + "\n\n" + style_block("dr_aqua")

# AIRLOCK MODE (POST /api/dr_aqua, app/api/dr_aqua.py). Opt-in: get_aquaculture_answer(..., airlock=True). The model is HARDCODED here, not read from SPECIALIST_MODEL, HAIKU_MODEL or the
# request, so the public agent can never be moved to Sonnet or Opus by a setting or a caller. The suffix only ADDS rules (no "I don't know", a closing confidence line) after the
# unchanged prompt above; with airlock off (every existing caller, including POST /api/chat) the request is exactly what it always was.
DR_AQUA_MODEL = "claude-haiku-5-5"
DR_AQUA_MAX_TOKENS = 1500  # above the registry's 1000: a Haiku reply that spends some tokens on hidden reasoning was cut off at 1000 (SYSTEM_MANUAL.md, Section 12.5). The 300-word rule still keeps answers short.
AIRLOCK_SUFFIX = load_prompt("aquaculture", "dr_aqua", "airlock_suffix")

_client: AsyncAnthropic | None = None

def _get_client() -> AsyncAnthropic:
    global _client
    if _client is None:
        _client = AsyncAnthropic()
    return _client

async def get_aquaculture_answer(query: str, history: list[dict] = None, *, airlock: bool = False) -> str:
    """Generate an expert aquaculture response using conversation history. ``airlock=True`` (POST /api/dr_aqua only) runs the public mode: always DR_AQUA_MODEL (Haiku), DR_AQUA_MAX_TOKENS, plus AIRLOCK_SUFFIX."""
    print("DEBUG 4: Inside get_aquaculture_answer function.")
    
    # Build the messages array for the API
    messages = []
    
    # Add conversation history (limit to last 20 messages to keep it efficient)
    if history:
        for msg in history[-20:]:
            messages.append({
                "role": msg["role"],
                "content": msg["content"]
            })
    
    # Add the current user question
    messages.append({"role": "user", "content": query})
    
    print(f"DEBUG 5: Sending request to Anthropic API with {len(messages)} messages.")
    
    # The knowledge_base namespace, filtered to chunks that list "dr_aqua" in agent_access_list, appended AFTER the prompt so the cached prefix is unchanged. With nothing found
    # the prompt is returned as is (never raises). Both modes get it: the chunks tagged for Dr. Aqua are the ones cleared for the public agent.
    if airlock:
        full, _ = await with_knowledge(SYSTEM_PROMPT + AIRLOCK_SUFFIX, "dr_aqua", query)  # Dr. Aqua returns plain text, so there is no sources field to merge into
        model, max_tokens, system = DR_AQUA_MODEL, DR_AQUA_MAX_TOKENS, llm_cache.cacheable(full, SYSTEM_PROMPT)  # the prompt stays the cached prefix
    else:
        full, _ = await with_knowledge(SYSTEM_PROMPT, "dr_aqua", query)
        model, max_tokens, system = SPECIALIST_MODEL, 4096, llm_cache.cacheable(full, SYSTEM_PROMPT)  # the base prompt stays the cached prefix

    response = await llm_cache.create(
        _get_client(),
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=messages,
    )
    
    print("DEBUG 6: Anthropic API responded!")
    
    # Extract the text from the response
    return "".join(block.text for block in response.content if block.type == "text")