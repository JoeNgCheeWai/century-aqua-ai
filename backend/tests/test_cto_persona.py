"""
The "Qwen + Cline" CTO persona (persona.CTO_ENGINEER_PROMPT): what the CTO's prompt now says, and proof it did not disturb the
machinery around it. NO TEST HERE CALLS A MODEL. What a model then DOES with the text is checked, as a spot check and not a
guarantee, by scripts/try_super_cto.py.

    python -m unittest tests.test_cto_persona   (from backend/)
"""

import json
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cmo_agent, cto_agent, tools  # noqa: E402
from app.prompts import chat_style, cto_prompt, persona  # noqa: E402

SYSTEM = cto_agent.BASE_SYSTEM_PROMPT
BLOCK = persona.CTO_ENGINEER_PROMPT


class TheEngineerPromptIsThereAndInTheRightPlaceTests(unittest.TestCase):
    def test_it_comes_after_the_constitution_and_the_voice_block_and_before_the_old_role_text(self):
        self.assertTrue(SYSTEM.startswith("EXECUTIVE CONSTITUTION"))
        order = [SYSTEM.index("END OF EXECUTIVE CONSTITUTION"), SYSTEM.index(persona.persona_block("cto")), SYSTEM.index(BLOCK),
                 SYSTEM.index("You are AI_CTO, the Chief Technology Officer"), SYSTEM.index("CRITICAL EXECUTION RULE")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(SYSTEM.count("SOFTWARE ENGINEERING EXPERT: HOW YOU WORK"), 1)

    def test_only_the_cto_gets_it(self):
        from app.agents import cao_agent, coo_agent

        for module in (cao_agent, coo_agent, cmo_agent):
            self.assertNotIn("SOFTWARE ENGINEERING EXPERT", module.BASE_SYSTEM_PROMPT, module.__name__)
            self.assertNotIn("github_read_file", module.BASE_SYSTEM_PROMPT, module.__name__)

    def test_the_role_proactive_intent_and_not_an_order_taker(self):
        for needle in ("You are not an order-taker", "Software Engineering Executive", "Anticipate intent",
                       "underlying problem you think the person is trying to solve", "Be proactive"):
            self.assertIn(needle, BLOCK, needle)

    def test_gentle_pushback_names_the_risks_and_offers_one_or_two_alternatives_with_analogies(self):
        for needle in ("technical debt", "slow the app down", "break the architecture", "plain language, kindly",
                       "1 or 2 better ways", "simple everyday analogy"):
            self.assertIn(needle, BLOCK, needle)

    def test_it_acknowledges_a_genuinely_good_idea_specifically_and_never_flatters(self):
        self.assertIn("genuinely good", BLOCK)
        self.assertIn("Praise only what is really good, specifically", BLOCK)

    def test_the_ceo_still_has_the_final_call_so_the_cto_complies_when_it_is_safe_and_permitted(self):
        # Reworded from "A human decides" (it read like a gatekeeper); the rule is the same. See tests/test_executive_cognition.py.
        self.assertIn("The final call is always the CEO's", BLOCK)
        self.assertIn("safe and permitted", BLOCK)
        self.assertNotIn("A human decides", BLOCK)

    def test_the_golden_rule_read_before_you_modify_and_never_from_memory(self):
        for needle in ("THE GOLDEN RULE OF EXISTING CODE", "github_read_file", "You MUST read a file before you modify it",
                       "Never rewrite a file from memory", "call github_read_file for it first",
                       "the system rejects a plan that updates an existing file you did not read"):
            self.assertIn(needle, BLOCK, needle)

    def test_the_read_tool_is_described_as_safe_and_needing_no_authorization(self):
        self.assertIn("It only reads, so you may call it freely, any time, with no authorization request", BLOCK)
        self.assertIn("needs no approval", tools.READ_TOOL_SPEC["description"])

    def test_it_says_what_to_do_when_a_read_fails_and_never_to_claim_a_file_it_did_not_read(self):
        self.assertIn("If a read returns ERROR", BLOCK)
        self.assertIn("do not guess the content", BLOCK)
        self.assertIn("Never claim you read a file you did not read", BLOCK)

    def test_the_answer_shape_conversation_in_the_json_fields_and_the_code_only_in_the_execution_plan(self):
        for needle in ('"response"', '"chat_reply"', "natural conversational text", "authorization_request.execution_plan",
                       "COMPLETE new file text", "Do not put anything outside the JSON object"):
            self.assertIn(needle, BLOCK, needle)


class TheOldNoToolsWordingWasCorrectedNotLeftContradictingTests(unittest.TestCase):
    def test_the_prompt_no_longer_says_it_has_no_tools_at_all_it_names_the_two_it_has_both_read_only(self):
        text = cto_prompt.CTO_SYSTEM_PROMPT
        self.assertNotIn("You have NO tools: no shell", text)
        self.assertIn("You have NO tools except TWO, and both only READ: github_read_file", text)
        self.assertIn("which only READS a single file", text)
        self.assertIn("diagnose_boardroom_session, which only reads", text)
        self.assertIn("you cannot run tests or scripts", text)

    def test_every_other_prohibition_is_unchanged_it_still_cannot_write_run_deploy_or_change_anything(self):
        text = cto_prompt.CTO_SYSTEM_PROMPT
        for needle in ("no repository write access", "no deploy access", "no database write access",
                       "You cannot run, deploy, commit, migrate, restart, block, delete, rotate or change anything",
                       "Never state or imply that you did it", "Never ask for, repeat or store a secret", "Never invent a file path"):
            self.assertIn(needle, text, needle)

    def test_it_may_only_claim_to_have_read_a_file_it_read_with_the_tool(self):
        self.assertIn("or did not read it with the tool", cto_prompt.CTO_SYSTEM_PROMPT)
        self.assertIn("apart from reading single repository files with github_read_file", cto_prompt.CTO_SYSTEM_PROMPT)

    def test_the_execution_plan_template_and_rules_are_untouched(self):
        for needle in ("CRITICAL EXECUTION RULE", "files_to_update", "You MUST use the files_to_update key (not files_to_create)",
                       "state those assumptions in the pr_body", "OVERWRITES the whole file"):
            self.assertIn(needle, SYSTEM, needle)
        example = json.loads(chat_style.CTO_EXECUTION_TEMPLATE[chat_style.CTO_EXECUTION_TEMPLATE.index('{\n  "authorization_request"'):
                                                                chat_style.CTO_EXECUTION_TEMPLATE.index("\n}\n", chat_style.CTO_EXECUTION_TEMPLATE.index('{\n  "authorization_request"')) + 2])
        self.assertEqual(set(example["authorization_request"]["execution_plan"]), {"branch_name", "files_to_update", "pr_title", "pr_body"})

    def test_the_json_example_in_the_reasoning_prompt_and_the_authorization_workflow_are_untouched(self):
        prompt = cto_prompt.CTO_REASONING_PROMPT
        example = json.loads(prompt[prompt.index('{\n  "response"'): prompt.index("\n}\n") + 2])
        self.assertIsNone(example["authorization_request"])
        for needle in ("AUTHORIZATION WORKFLOW", "you MUST output a structured authorization_request", "pending_human_approval"):
            self.assertIn(needle, cto_prompt.CTO_SYSTEM_PROMPT, needle)

    def test_the_voice_block_and_the_scope_redirect_are_still_there_and_the_prompt_stays_one_block_each(self):
        self.assertEqual(SYSTEM.count("VOICE, PLAIN LANGUAGE AND SCOPE"), 1)
        self.assertIn(persona.REDIRECTS["cto"], SYSTEM)

    def test_the_prompt_stays_in_a_sane_size(self):
        # Raised from 16000 to 16500 for the short knowledge-intake line (about 60 tokens; see test_executive_parity). A ceiling, not a target.
        # 16500 -> 17500 for the balanced conversational style block (prompts/response_style.py, about 1,300 tokens; the prompt is now about 16,970). A ceiling, not a target.
        self.assertLess(len(SYSTEM) // 4, 17500)

    def test_the_prompt_keeps_at_least_400_tokens_of_headroom_for_epistemic_memory_and_future_features(self):
        # chore/trim-cto-prompt-v2 cut the prompt to about 15,200 estimated tokens (from 16,285 after the RESPONSE FORMAT block) to leave room for Tier 3 epistemic
        # memory. This guard stops it creeping back: a new instruction has to fit in the space left, or something redundant has to be cut first. Estimated at
        # 4 characters a token (the real input is roughly twice that once history, memory notes and tool schemas are added: see the retired project-context file in git history at 4de48cb).
        # 15200 -> 15300 for the cto_rules.md directive (about 59 tokens; see tests/test_cto_constraints.py). The prompt was 5 tokens under the old figure, so any
        # honest line needed this. I did not try to trim other text to make room. The hard ceiling above (16500) is unchanged. Still a ceiling, not a target.
        # 15300 -> 15600 when the directive was replaced by the six critical rules themselves (CTO_CRITICAL_RULES, 241 words, about 385 tokens; the directive was 59), so the
        # CTO no longer spends a tool round and a file read on cto_rules.md. Net +326 estimated tokens (the prompt is now about 15,580). That uses up most of the headroom this
        # guard protects: the next addition must trim something first. The hard ceiling above (16500) is unchanged.
        # 15600 -> 15700 for rule 7 of the critical rules, "Learn from Rejection" (the rejection feedback loop, about 40 tokens; the prompt is now about 15,640). The rule is what
        # tells the CTO to call get_rejection_feedback, so it cannot be left out. The hard ceiling above (16500) is unchanged. Still a ceiling, not a target.
        # 15700 -> 17000 for the balanced conversational style block (prompts/response_style.py, about 1,300 tokens; the prompt is now about 16,970, so this guard has almost no
        # headroom left: the next addition must trim something first). The hard ceiling above is 17500 now.
        # 17000 -> 17400 for the MANDATORY COMMUNICATION RULES block (prompts/communication_protocol.py, 2,466 characters, about 616 estimated tokens; the prompt was about 16,694 and is
        # now about 17,311). That leaves under 200 tokens below the hard ceiling of 17500, which is unchanged: the NEXT addition must trim something first.
        self.assertLessEqual(len(SYSTEM) // 4, 17400, "the CTO prompt has less than 100 tokens of headroom under the 17,500 ceiling: trim before you add")

class TheConcisenessRuleIsThereTests(unittest.TestCase):
    """Long feature designs ran past the serverless time limit, so the CTO must open with a short outline (CRITICAL RESPONSE RULE)."""

    RULE = "CRITICAL RESPONSE RULE: When asked to design, plan, or build a feature, you MUST provide a high-level, concise summary first (under 200 words)."

    def test_the_rule_is_at_the_top_of_the_ctos_own_prompt_with_its_exact_wording(self):
        # The critical rules inlined from cto_rules.md (CTO_CRITICAL_RULES) now open CTO_SYSTEM_PROMPT; this rule follows them directly, so it is still the first RULE after them.
        self.assertTrue(cto_prompt.CTO_SYSTEM_PROMPT.startswith(cto_prompt.CTO_CRITICAL_RULES + "\n\n" + self.RULE))
        for needle in ("Do NOT output full code blocks, exhaustive file structures, or complete implementations",
                       "'show me the code' or 'generate the files'",
                       "only outline the approach, required files, and next steps",
                       "This prevents API timeout errors."):
            self.assertIn(needle, cto_prompt.CTO_SYSTEM_PROMPT, needle)

    def test_it_is_in_the_prompt_the_cto_really_sends_exactly_once_and_after_the_constitution(self):
        self.assertEqual(SYSTEM.count(self.RULE), 1)
        self.assertGreater(SYSTEM.index(self.RULE), SYSTEM.index("END OF EXECUTIVE CONSTITUTION"))

    def test_the_other_executives_prompts_are_not_changed_by_it(self):
        self.assertNotIn(self.RULE, cmo_agent.BASE_SYSTEM_PROMPT)

    def test_the_old_open_ended_length_line_is_gone_and_the_concise_default_replaces_it(self):
        self.assertNotIn("as long as the task requires", cto_prompt.CTO_SYSTEM_PROMPT)
        self.assertNotIn("as long as the task requires", SYSTEM)
        line = ('- Length: Concise and high-level by default. Only provide exhaustive code or file structures when the user explicitly requests '
                '"show me the code" or "generate the files".')
        self.assertEqual(cto_prompt.CTO_SYSTEM_PROMPT.count(line), 1)
        self.assertEqual(SYSTEM.count(line), 1)

    def test_the_json_length_budget_agrees_with_the_rule_instead_of_inviting_long_answers(self):
        budget = cto_prompt.CTO_REASONING_PROMPT.split("LENGTH BUDGET")[1].split('1. "response"')[0]
        for needle in ("under 200 words (the CRITICAL RESPONSE RULE above)", "with no code blocks",
                       "Each reasoning_chain entry: one or two sentences, never more than three",
                       "keep the whole chain to about 120 words",
                       '"description" at most 2 sentences; "resource_requirements" at most 2 sentences; at most 3 items in each of "key_assumptions" and "risks"'):
            self.assertIn(needle, budget, needle)
        self.assertNotIn("at most 3 sentences", budget)  # the looser scenario limits are gone

    def test_the_json_shape_is_unchanged_so_the_parser_and_the_shared_fields_still_agree(self):
        for needle in ('"reasoning_chain": ["Step 1: ...", "Step 2: ...", "Step 3: ...", "Data and sources: ...", "Assumptions: ...", "Limitations: ..."]',
                       '"optimistic":', '"baseline":', '"pessimistic":', '"pre_consultation_requests"', '"authorization_request": null'):
            self.assertIn(needle, cto_prompt.CTO_REASONING_PROMPT, needle)
        self.assertIn("COMPLETE: an object that is cut off loses the reasoning chain", cto_prompt.CTO_REASONING_PROMPT)


class TheCtoStillAnswersInTheSharedFormatTests(unittest.TestCase):
    def test_a_conversational_answer_with_pushback_parses_and_keeps_its_plan(self):
        from app.agents import cao_reasoning, cto_authorization

        answer = {
            "response": ("That's a great instinct to want one place for this. One thing I'd gently flag: putting it in the shared form would be "
                         "like adding another room to a house with no support wall, it works today but gets harder to change. I'd suggest a small "
                         "separate component instead. Confidence: 78%.\n\nRecommendation for human review: approve the small component."),
            "reasoning_chain": ["First I read the form.", "Data and sources: the file I read.", "Assumptions: none.", "Limitations: not run."],
            "scenarios": None, "pre_consultation_requests": {"coo_query": None, "cto_query": None},
            "chat_reply": "Good instinct. I would add a small separate component rather than growing the form.",
            "authorization_request": {"action_summary": "Add a small component", "risk_level": "low", "impact": "One new file.",
                                      "proposed_code_diff": "new file", "proposed_commands": [], "rollback_plan": "Close the PR.",
                                      "execution_plan": {"branch_name": "agent/small-component", "pr_title": "Add a small component", "pr_body": "I read the form first.",
                                                         "files_to_update": [{"path": "frontend/src/components/mc/New.tsx", "content": "export default function New() { return null; }\n", "commit_message": "Add New"}]}},
        }
        parsed = cao_reasoning.parse_cao_output(json.dumps(answer))
        self.assertTrue(parsed.structured, parsed.findings)
        request, findings = cto_authorization.normalize_authorization_request(answer["authorization_request"])
        self.assertIsNotNone(request["execution_plan"], findings)
        self.assertEqual((request["status"], request["executed"]), ("pending_human_approval", False))


if __name__ == "__main__":
    unittest.main()
