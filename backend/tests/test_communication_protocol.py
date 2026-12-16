"""
Tests for the Zero-Friction Communication Protocol (app/prompts/communication_protocol.py) and its place in the six executive prompts.

    cd backend; python -m unittest tests.test_communication_protocol -v

What is pinned: the five rules are one shared constant; every executive's REAL prompt (the BASE_SYSTEM_PROMPT the model is sent, constitution first) carries the block exactly once,
LAST, under the MANDATORY COMMUNICATION RULES heading, with a DO NOT list naming every banned phrase and its own role's hand-offs; the COO is told never to ask for figures to cost;
the block asks for nothing the real model once refused and has no braces; and it does not disturb what must not change (the constitution first, the CSO's five sections, the CTO's
RESPONSE FORMAT, the CoS's honesty lines, the required lines). It checks the TEXT: whether a model obeys it is not testable without a model (scripts/try_executive_parity.py does that live).
"""

from __future__ import annotations

import unittest

from app.agents import cao_agent, cmo_agent, coo_agent, cos_agent, cso_agent, cto_agent
from app.prompts import cao_prompt, cmo_prompt, communication_protocol as cp, coo_prompt, cos_prompt, cso_prompt, cto_prompt

AGENTS = {"cao": cao_agent, "coo": coo_agent, "cmo": cmo_agent, "cso": cso_agent, "cto": cto_agent, "cos": cos_agent}
PROMPTS = {"cao": cao_prompt.CAO_SYSTEM_PROMPT, "coo": coo_prompt.COO_SYSTEM_PROMPT, "cmo": cmo_prompt.CMO_SYSTEM_PROMPT, "cso": cso_prompt.CSO_SYSTEM_PROMPT,
           "cto": cto_prompt.CTO_SYSTEM_PROMPT, "cos": cos_prompt.COS_SYSTEM_PROMPT}
HEADING = "MANDATORY COMMUNICATION RULES"
RULE_NAMES = ("1. CONCRETE ARTIFACT FIRST", "2. ZERO HAND-OFFS", "3. NO ROBOTIC WORDING", "4. AUDIENCE-AWARE DELIVERY", "5. ACTION-ORIENTED")
# Rule 4 as the CEO locked it in (it replaced "PROFESSIONAL COLLEAGUE TONE"), and the line each role's DO NOT list gained with it.
OLD_RULE_FOUR = ("PROFESSIONAL COLLEAGUE TONE", "Direct, confident and concise, at the seniority of a C-suite executive", "No fluff, no sycophancy")
NEW_RULE_FOUR = ("4. AUDIENCE-AWARE DELIVERY. Match the user's operational level, not their emotion.",
                 "- Tier 1/2 (farm operators, managers): Use clear, conversational, highly actionable language.",
                 'If a technical term is necessary, define it in 3 words or fewer (e.g., "DO (dissolved oxygen)"). Lead with the action, then briefly explain why.',
                 "- Tier 3/4 (executives, scientists, consultants): Use precise, concise, domain-specific terminology. Assume they know the jargon. Lead with the conclusion, then the technical justification.",
                 "- Never mirror panic, casualness, or verbosity with robotic empathy.", 'Do not say "I understand you are worried" or "I\'d be happy to help."',
                 "Respond to urgency with calm, direct, authoritative action steps.",
                 "- The substance remains rigorous. Accessibility does not mean dumbing down the science. Thresholds, logic, and safety protocols must remain 100% accurate regardless of the user's tier.")
AUDIENCE_DO_NOT = {
    "cao": "Do not mirror the farmer's panic with empathy phrases. Respond to urgency with calm, direct action steps.",
    "coo": "Do not mirror casual tone. Match the operational level of the user.",
    "cmo": "Do not match marketing fluff or hype. Keep copy grounded and credible regardless of audience.",
    "cso": "Do not mirror academic verbosity. Match the user's operational level.",
    "cto": "Do not mirror the user's technical inexperience with condescension. Explain clearly without dumbing down.",
    "cos": "Do not mirror the CEO's emotion or stress. Respond with calm, structured strategic clarity.",
}


class TheProtocolTextTests(unittest.TestCase):
    def test_it_has_the_five_rules_in_order(self):
        positions = [cp.ZERO_FRICTION_PROTOCOL.index(name) for name in RULE_NAMES]
        self.assertEqual(positions, sorted(positions))
        self.assertTrue(cp.ZERO_FRICTION_PROTOCOL.startswith(RULE_NAMES[0]))

    def test_the_briefs_wording_is_there(self):
        text = cp.ZERO_FRICTION_PROTOCOL
        for needle in ("Lead with the actual deliverable", "the actual protocol, with thresholds, doses and timings", "the actual schedule or costed plan",
                       'labelled illustrative assumption (for example "Assuming $X/ton based on Q3 averages")', 'NEVER say "send me the figures and I will cost it"',
                       "the actual copy or draft, written immediately", "The expert never hands routine work to someone else",
                       'Do not say "I can ask the COO to cost this" unless it is a genuine, non-routine cross-departmental dependency',
                       "End with the next concrete step or the decision required, never with a generic offer to help"):
            self.assertIn(needle, text, needle)

    def test_rule_four_is_audience_aware_delivery_word_for_word_and_the_old_rule_four_is_gone(self):
        for needle in NEW_RULE_FOUR:
            self.assertIn(needle, cp.ZERO_FRICTION_PROTOCOL, needle)
        for old in OLD_RULE_FOUR:
            self.assertNotIn(old, cp.ZERO_FRICTION_PROTOCOL, old)
            for agent in cp.AGENT_IDS:
                self.assertNotIn(old, cp.mandatory_communication_rules(agent), (agent, old))
        rule = cp.ZERO_FRICTION_PROTOCOL.split("4. AUDIENCE-AWARE DELIVERY")[1].split("5. ACTION-ORIENTED")[0]
        self.assertEqual(rule.count("\n- "), 4)  # the four bullets: tier 1/2, tier 3/4, never mirror, rigorous substance

    def test_rules_one_two_three_and_five_are_exactly_as_they_were(self):
        text = cp.ZERO_FRICTION_PROTOCOL
        before_four, after_four = text.split("4. AUDIENCE-AWARE DELIVERY")[0], text.split("5. ACTION-ORIENTED")[1]
        for needle in ("1. CONCRETE ARTIFACT FIRST. Lead with the actual deliverable, never with a description of what you could produce.",
                       "- CoS: your actual view: the recommendation, the trade-off and the decision the CEO has to make.",
                       "2. ZERO HAND-OFFS. The expert never hands routine work to someone else.",
                       'is not a hand-off: say it once, plainly, and still do your own part.',
                       '3. NO ROBOTIC WORDING. Strictly banned: "As an AI...", "I can draft that if you like", "Let me know if you need more help", "I am here to assist", "Would you like me to...".'):
            self.assertIn(needle, before_four, needle)
        self.assertEqual(after_four, ". End with the next concrete step or the decision required, never with a generic offer to help.")

    def test_every_banned_phrase_is_in_rule_three(self):
        rule = cp.ZERO_FRICTION_PROTOCOL.split("3. NO ROBOTIC WORDING")[1].split("4. AUDIENCE-AWARE")[0]
        self.assertEqual(len(cp.BANNED_PHRASES), 5)
        for phrase in cp.BANNED_PHRASES:
            self.assertIn(f'"{phrase}"', rule, phrase)

    def test_it_names_each_of_the_six_roles_artifact(self):
        for label in ("- CAO:", "- COO:", "- CMO:", "- CSO:", "- CTO:", "- CoS:"):
            self.assertIn(label, cp.ZERO_FRICTION_PROTOCOL, label)

    def test_the_law_is_not_a_hand_off(self):
        self.assertIn("A requirement the law or a regulator sets (a notifiable disease, a statutory filing, a legal review) is not a hand-off", cp.ZERO_FRICTION_PROTOCOL)

    def test_there_is_a_block_for_each_of_the_six_agents_and_only_those(self):
        self.assertEqual(set(cp.AGENT_IDS), set(AGENTS))
        for other in ("dr_aqua", "ceo", "nobody"):
            with self.assertRaises(KeyError):
                cp.do_not_section(other)

    def test_the_text_has_no_braces_so_no_format_call_can_break_it(self):
        for agent in cp.AGENT_IDS:
            block = cp.mandatory_communication_rules(agent)
            self.assertNotIn("{", block, agent)
            self.assertNotIn("}", block, agent)
            self.assertEqual(block, block.format(), agent)

    def test_it_asks_for_nothing_the_real_model_once_refused(self):
        from app.agents.plan_checks import REFUSED_WORDING

        for agent in cp.AGENT_IDS:
            for phrase in REFUSED_WORDING:
                self.assertNotIn(phrase, cp.mandatory_communication_rules(agent).lower(), (agent, phrase))

    def test_the_block_says_it_changes_wording_only_and_the_constitution_outranks_it(self):
        block = cp.mandatory_communication_rules("cao")
        self.assertTrue(block.startswith(HEADING))
        for needle in ("govern your wording only", "no required output format, heading, JSON field, tool, safety rule or length limit",
                       "nothing here outranks the Executive Constitution", "labelled as sourced, a standard range or an assumption"):
            self.assertIn(needle, block, needle)


class TheDoNotSectionsTests(unittest.TestCase):
    def test_every_agents_do_not_list_names_every_banned_phrase(self):
        for agent in cp.AGENT_IDS:
            section = cp.do_not_section(agent)
            self.assertTrue(section.startswith("DO NOT\n"), agent)
            for phrase in cp.BANNED_PHRASES:
                self.assertIn(f'"{phrase}"', section, f"{agent}: {phrase}")

    def test_the_coo_is_specifically_banned_from_asking_for_figures_to_cost(self):
        section = cp.do_not_section("coo")
        for needle in ('Do not say "send me the figures and I will cost it"', "do not ask for figures before you have costed the plan", "labelled illustrative assumption",
                       '"ask your operations manager"', '"check with finance"', '"get an accountant"'):
            self.assertIn(needle, section, needle)

    def test_each_role_is_banned_from_its_own_hand_offs(self):
        expect = {"cao": ('"consult a fish vet"', '"ask a biologist"', '"get an aquaculture consultant"', "I can ask the COO to cost this"),
                  "cmo": ('"hire an agency"', '"ask a copywriter"', '"brief your marketing team"', "do not ask for a brief before drafting"),
                  "cso": ('"ask a researcher"', '"commission a literature review"', "not hand-offs"),
                  "cto": ('"get a developer"', '"ask an engineer"', '"involve your IT team"', "Do not wait for permission"),
                  "cos": ('"ask the CAO"', '"brief the COO"', '"loop in the CMO"', "never say you asked, sent or dispatched anything")}
        for agent, needles in expect.items():
            for needle in needles:
                self.assertIn(needle, cp.do_not_section(agent), f"{agent}: {needle}")

    def test_every_agents_do_not_list_has_its_own_audience_aware_prohibition(self):
        self.assertEqual(set(AUDIENCE_DO_NOT), set(cp.AGENT_IDS))
        for agent, line in AUDIENCE_DO_NOT.items():
            section = cp.do_not_section(agent)
            self.assertIn(f"- {line}", section, agent)  # a bullet of its own, word for word
            self.assertEqual(section.count(line), 1, agent)
            for other, other_line in AUDIENCE_DO_NOT.items():
                if other != agent:
                    self.assertNotIn(other_line, section, f"{agent} carries {other}'s audience line")
            self.assertEqual(len(section.splitlines()), 6, agent)  # DO NOT, the banned phrases, the role's three hand-off bans, and the one new line

    def test_the_audience_lines_are_in_the_prompts_the_model_is_really_sent(self):
        for agent, line in AUDIENCE_DO_NOT.items():
            self.assertEqual(PROMPTS[agent].count(line), 1, agent)
            self.assertEqual(AGENTS[agent].BASE_SYSTEM_PROMPT.count(line), 1, agent)
            self.assertEqual(AGENTS[agent].BASE_SYSTEM_PROMPT.count("4. AUDIENCE-AWARE DELIVERY"), 1, agent)
            self.assertNotIn("PROFESSIONAL COLLEAGUE TONE", AGENTS[agent].BASE_SYSTEM_PROMPT, agent)

    def test_no_role_is_given_another_roles_hand_off_list(self):
        self.assertNotIn('"consult a fish vet"', cp.do_not_section("coo"))
        self.assertNotIn('"get an accountant"', cp.do_not_section("cao"))
        self.assertNotIn('"hire an agency"', cp.do_not_section("cto"))

    def test_the_banned_phrases_are_only_ever_forbidden_never_instructed(self):
        for agent in cp.AGENT_IDS:
            for line in cp.mandatory_communication_rules(agent).splitlines():
                for phrase in cp.BANNED_PHRASES:
                    if phrase in line:
                        self.assertTrue(any(w in line for w in ("banned", "Do not", "NEVER", "Never")), f"{agent}: {line[:100]}")


class TheBlockIsInEveryRealPromptTests(unittest.TestCase):
    def test_every_executives_prompt_ends_with_its_own_block_exactly_once(self):
        for agent, prompt in PROMPTS.items():
            with self.subTest(agent=agent):
                self.assertTrue(prompt.endswith(cp.mandatory_communication_rules(agent)))
                self.assertEqual(prompt.count(HEADING), 1)
                self.assertEqual(prompt.count(cp.ZERO_FRICTION_PROTOCOL), 1)
                self.assertEqual(prompt.count("\nDO NOT\n"), 1)

    def test_the_prompt_the_model_is_really_sent_carries_it_exactly_once_after_the_constitution(self):
        for agent, module in AGENTS.items():
            with self.subTest(agent=agent):
                system = module.BASE_SYSTEM_PROMPT
                self.assertTrue(system.startswith("EXECUTIVE CONSTITUTION"))
                self.assertEqual(system.count(HEADING), 1)
                self.assertGreater(system.index(HEADING), system.index("END OF EXECUTIVE CONSTITUTION"))

    def test_the_protocol_comes_after_the_style_block_so_it_is_read_last(self):
        from app.prompts.response_style import style_block

        for agent, prompt in PROMPTS.items():
            self.assertLess(prompt.index(style_block(agent)), prompt.index(HEADING), agent)

    def test_each_prompt_carries_only_its_own_do_not_list(self):
        for agent, prompt in PROMPTS.items():
            for other in cp.AGENT_IDS:
                if other != agent:
                    for line in cp.do_not_section(other).splitlines()[2:]:
                        self.assertNotIn(line, prompt, f"{agent} carries {other}'s DO NOT line")

    def test_the_existing_communication_protocol_blocks_are_not_duplicated(self):
        # role_protocols.py holds the older COMMUNICATION PROTOCOL heading (test_executive_parity counts it once for the CAO, COO and CMO). The new block must not add a second
        # one, and the CSO and CoS, which have no older block, must still have none. (The CTO's own prompt names its protocol in several places: it is not counted.)
        for agent in cp.AGENT_IDS:
            self.assertNotIn("COMMUNICATION PROTOCOL", cp.mandatory_communication_rules(agent), agent)
        for agent in ("cao", "coo", "cmo"):
            self.assertEqual(AGENTS[agent].BASE_SYSTEM_PROMPT.count("COMMUNICATION PROTOCOL"), 1, agent)
        for agent in ("cso", "cos"):
            self.assertEqual(AGENTS[agent].BASE_SYSTEM_PROMPT.count("COMMUNICATION PROTOCOL"), 0, agent)


class WhatMustNotChangeTests(unittest.TestCase):
    def test_the_cso_keeps_its_five_sections_and_the_required_lines(self):
        for title in cso_prompt.SECTIONS:
            self.assertEqual(cso_prompt.CSO_SYSTEM_PROMPT.count(f"**{title}**"), 1, title)
        self.assertIn(cso_prompt.CSO_FORMAT_PROMPT, cso_prompt.CSO_SYSTEM_PROMPT)  # the format text itself is untouched, word for word
        self.assertIn('"Recommendation for human review:"', cso_prompt.CSO_FORMAT_PROMPT)

    def test_the_cto_keeps_its_response_format_and_its_length_rule(self):
        self.assertEqual(cto_prompt.CTO_SYSTEM_PROMPT.count("RESPONSE FORMAT (for a plan or a change"), 1)
        self.assertIn("CRITICAL RESPONSE RULE", cto_prompt.CTO_SYSTEM_PROMPT)
        self.assertIn("Where a format fixes the order of an answer, follow it", cp.mandatory_communication_rules("cto"))

    def test_the_cos_keeps_its_framing_and_its_honest_no_tools_lines(self):
        text = cos_prompt.COS_SYSTEM_PROMPT
        self.assertTrue(text.startswith(cos_prompt.COS_FRAMING))
        for needle in ("No document library", "no tools", "Never invent", "you never say that you did"):
            self.assertIn(needle, text, needle)

    def test_the_constitution_is_untouched(self):
        from app.agents import base_constitution as bc

        self.assertEqual(bc.clause_numbers(), list(range(16)))


if __name__ == "__main__":
    unittest.main()
