"""
Tests for the balanced conversational style block (app/prompts/response_style.py) and for its place in all seven agent prompts.

What is pinned: every agent's prompt carries the seven rules, its own personality guide and the example structure, AT THE END, exactly once; the text is safe for
str.format and has no braces; and the things the style must NOT disturb are still there (the Executive Constitution FIRST, the CSO's five sections, Dr. Aqua's 300-word rule
and persona-first order, the CTO's concise RESPONSE FORMAT, the CoS's honesty lines, the JSON output formats). It checks the TEXT of the prompts; whether a model follows
them is not testable without a model.

    backend\\venv\\Scripts\\python.exe -m unittest tests.test_response_style -v
"""

from __future__ import annotations

import unittest

from app.agents import cao_agent, cmo_agent, coo_agent, cos_agent, cso_agent, cto_agent, dr_aqua
from app.orchestration import llm_executor
from app.prompts import cao_prompt, cmo_prompt, coo_prompt, cos_prompt, cso_prompt, cto_prompt, response_style
from app.prompts.response_style import AGENT_IDS, style_block

HEADING = "RESPONSE FORMAT AND TONE (BALANCED CONVERSATIONAL STYLE)"
RULE_NAMES = ("1. CONVERSATIONAL FLOW", "2. BOLDED SUBHEADINGS", "3. STRATEGIC BULLET POINTS", "4. NO ANNOUNCED SOURCES", "5. COLLEAGUE-TO-COLLEAGUE TONE",
              "6. SUBSTANTIVE RESPONSES", "7. TECHNICAL DEPTH IN PROSE")
PERSONALITY = {  # a phrase from each agent's own guide: the brief's one-line personality
    "cao": "passionate about biological innovation",
    "cto": "technical but accessible",
    "cmo": "strategic and market-aware",
    "coo": "process-oriented",
    "cso": "scientific rigour",
    "cos": "strategic synthesiser",
    "dr_aqua": "friendly and accessible to the public",
}
PROMPTS = {
    "cao": cao_prompt.CAO_SYSTEM_PROMPT, "cto": cto_prompt.CTO_SYSTEM_PROMPT, "cmo": cmo_prompt.CMO_SYSTEM_PROMPT, "coo": coo_prompt.COO_SYSTEM_PROMPT,
    "cso": cso_prompt.CSO_SYSTEM_PROMPT, "cos": cos_prompt.COS_SYSTEM_PROMPT, "dr_aqua": dr_aqua.SYSTEM_PROMPT,
}


class StyleBlockTests(unittest.TestCase):
    def test_there_is_a_block_for_each_of_the_seven_agents_and_only_those(self):
        self.assertEqual(set(AGENT_IDS), set(PERSONALITY))
        self.assertEqual(set(response_style._GUIDES), set(AGENT_IDS))
        with self.assertRaises(KeyError):
            style_block("nobody")

    def test_every_block_carries_the_seven_rules_in_order_the_example_and_its_own_personality(self):
        for agent in AGENT_IDS:
            block = style_block(agent)
            self.assertTrue(block.startswith(HEADING), agent)
            positions = [block.index(name) for name in RULE_NAMES]
            self.assertEqual(positions, sorted(positions), agent)
            self.assertIn("EXAMPLE STRUCTURE", block, agent)
            self.assertIn(PERSONALITY[agent], block, agent)

    def test_the_rules_say_what_the_brief_asked_for(self):
        block = style_block("cao")
        for needle in ("natural prose, not dry bullet-point lists", "**bold subheadings**", "**Key Risks to Watch**", "**Strategic Options**", "**My Recommendation**",
                       "**Production Cycle Advantage**", "3 to 5 critical items", "Never write \"Based on the retrieved documents...\"", "Here's what I'm thinking...",
                       "The way I see it...", "We should probably...", "My concern is...", "senior colleague advising the CEO", "at least two or three paragraphs",
                       "never a one-liner", "Keep the technical detail"):
            self.assertIn(needle, block, needle)

    def test_the_text_has_no_braces_so_no_format_call_can_break_it(self):
        for agent in AGENT_IDS:
            self.assertNotIn("{", style_block(agent), agent)
            self.assertNotIn("}", style_block(agent), agent)
            self.assertEqual(style_block(agent), style_block(agent).format(), agent)  # str.format leaves it unchanged

    def test_the_block_does_not_ask_the_model_to_hide_its_thinking(self):
        from app.agents.plan_checks import REFUSED_WORDING

        for agent in AGENT_IDS:
            for phrase in REFUSED_WORDING:
                self.assertNotIn(phrase, style_block(agent).lower(), (agent, phrase))

    def test_the_citation_rule_is_adapted_so_the_audit_trail_and_the_score_still_work(self):
        block = style_block("cao")
        for needle in ("Bracketed markers like [1]", "\"Data and sources:\"", "put none in \"chat_reply\"", "Where a rule says to attribute a claim to the document it came from"):
            self.assertIn(needle, block, needle)


class EveryPromptCarriesTheStyleTests(unittest.TestCase):
    def test_all_seven_prompts_end_with_their_own_block_exactly_once(self):
        # The six executives now carry the MANDATORY COMMUNICATION RULES (prompts/communication_protocol.py) AFTER the style block, so for them the style block is the last thing
        # BUT that one wording-only block; Dr. Aqua has no such block and still ends with the style block itself.
        from app.prompts.communication_protocol import mandatory_communication_rules

        for agent, prompt in PROMPTS.items():
            with self.subTest(agent=agent):
                tail = style_block(agent) + ("" if agent == "dr_aqua" else "\n\n" + mandatory_communication_rules(agent))
                self.assertTrue(prompt.endswith(tail), "the style block is the last thing in the prompt, followed only by the communication rules for an executive")
                self.assertEqual(prompt.count(HEADING), 1)
                self.assertEqual(sum(prompt.count(name) for name in RULE_NAMES), len(RULE_NAMES))

    def test_the_prompts_reach_the_model_through_the_agents_and_the_executor(self):
        modules = {"cao": cao_agent, "cto": cto_agent, "cmo": cmo_agent, "coo": coo_agent, "cso": cso_agent, "cos": cos_agent}
        for agent, module in modules.items():
            with self.subTest(agent=agent):
                self.assertEqual(module.BASE_SYSTEM_PROMPT.count(HEADING), 1)
                self.assertEqual(llm_executor.system_prompt_for(agent).count(HEADING), 1)
        self.assertEqual(llm_executor.system_prompt_for("dr_aqua").count(HEADING), 1)

    def test_the_constitution_still_comes_first_in_every_executive(self):
        for module in (cao_agent, cto_agent, cmo_agent, coo_agent, cso_agent, cos_agent):
            self.assertTrue(module.BASE_SYSTEM_PROMPT.startswith("EXECUTIVE CONSTITUTION"), module.__name__)
        self.assertFalse(dr_aqua.SYSTEM_PROMPT.startswith("EXECUTIVE CONSTITUTION"))  # the public agent has none, as before

    def test_every_agent_is_told_a_length_limit_it_already_had_still_wins(self):
        self.assertIn("any length limit stated for you in this prompt, which still binds", style_block("coo"))
        self.assertIn("within about 900 words", style_block("coo"))
        self.assertIn("inside its stated length budget", style_block("cmo"))
        self.assertIn("Your word limit (300 words)", style_block("dr_aqua"))
        self.assertIn("3000 characters", style_block("cto"))


class WhatMustNotChangeTests(unittest.TestCase):
    def test_the_ctos_json_output_format_is_untouched_and_the_others_reasoning_prompts_are_gone(self):
        # CAO_REASONING_PROMPT, COO_REASONING_PROMPT and CMO_REASONING_PROMPT were REMOVED ENTIRELY on 11 Dec 2026 (see
        # cao_prompt.py): their wording made the real model refuse the whole prompt outright. Only the CTO's reasoning
        # prompt was never touched (the live model never refused it).
        reasoning = cto_prompt.CTO_REASONING_PROMPT
        self.assertIn("MANDATORY OUTPUT FORMAT", reasoning)
        self.assertNotIn(HEADING, reasoning)  # the format prompt is a separate string and was not edited
        self.assertIn("pre_consultation_requests", reasoning)
        self.assertFalse(hasattr(cao_prompt, "CAO_REASONING_PROMPT"))
        self.assertFalse(hasattr(coo_prompt, "COO_REASONING_PROMPT"))
        self.assertFalse(hasattr(cmo_prompt, "CMO_REASONING_PROMPT"))

    def test_the_cso_keeps_its_five_sections_in_order_and_the_style_adds_no_competing_heading(self):
        self.assertEqual(cso_prompt.SECTIONS, ("Diagnosis / Assessment", "Scientific Evidence", "Recommended Actions / R&D Pathways", "Confidence Level", "Required Human Review"))
        positions = [cso_prompt.CSO_FORMAT_PROMPT.index(f"**{title}**") for title in cso_prompt.SECTIONS]
        self.assertEqual(positions, sorted(positions))
        self.assertTrue(cso_prompt.CSO_SYSTEM_PROMPT.startswith(cso_prompt._CSO_ROLE))
        self.assertIn("Those five ARE your bold subheadings", style_block("cso"))
        self.assertEqual(cso_prompt.CSO_SYSTEM_PROMPT.count("**Diagnosis / Assessment**"), 1)  # not repeated by the style block
        self.assertEqual(cso_agent.missing_sections(cso_prompt.ENGINEERING_REDIRECT), [])  # the no-model redirect is unchanged and still well-formed

    def test_dr_aqua_keeps_its_persona_first_and_its_300_word_rule_and_product_facts(self):
        text = dr_aqua.SYSTEM_PROMPT
        self.assertTrue(text.startswith("VOICE, PLAIN LANGUAGE AND SCOPE"))
        for kept in ("SND Probiotic", "National University of Singapore", "Never give dangerous or unverified advice", "Keep responses under 300 words"):
            self.assertIn(kept, text)
        self.assertIn("the out-of-scope redirect stays word for word", style_block("dr_aqua").lower())

    def test_the_cto_keeps_its_critical_rules_first_and_its_concise_plan_format(self):
        text = cto_prompt.CTO_SYSTEM_PROMPT
        self.assertTrue(text.startswith(cto_prompt.CTO_CRITICAL_RULES))
        self.assertIn("RESPONSE FORMAT (for a plan or a change", text)
        self.assertIn("the RESPONSE FORMAT in this prompt still wins", style_block("cto"))

    def test_the_cos_keeps_its_framing_and_the_honest_no_documents_lines(self):
        text = cos_prompt.COS_SYSTEM_PROMPT
        self.assertTrue(text.startswith(cos_prompt.COS_FRAMING))
        for needle in ("No document library", "no tools", "Never invent"):
            self.assertIn(needle, text)

    def test_the_coo_and_cao_keep_their_required_sections_in_the_style_block(self):
        # COO_REASONING_PROMPT and CAO_REASONING_PROMPT were REMOVED ENTIRELY on 11 Dec 2026 (see cao_prompt.py); the
        # style block (response_style.py), which was never touched, still names both required sections.
        self.assertIn("Stress test of the CAO plan", style_block("coo"))
        self.assertIn("Forecast watch-list", style_block("cao"))
        self.assertFalse(hasattr(coo_prompt, "COO_REASONING_PROMPT"))
        self.assertFalse(hasattr(cao_prompt, "CAO_REASONING_PROMPT"))

    def test_none_of_the_style_text_leaks_into_the_council_role_cards(self):
        from app.prompts import council_prompts

        for agent in ("cao", "coo", "cto", "cmo", "cso"):
            self.assertNotIn(HEADING, council_prompts.role_card(agent), agent)  # the boardroom's compact prompts are a separate, size-capped thing


if __name__ == "__main__":
    unittest.main()

