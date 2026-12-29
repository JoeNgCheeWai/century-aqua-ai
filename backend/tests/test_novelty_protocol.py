"""
THE AGENT-LEVEL NOVELTY AND FIRST-PRINCIPLES PROTOCOL (app/orchestration/novelty_protocol.py), tested with NO network, NO database and NO real model: the specialists' Anthropic clients and the
retrieval step are scripted fakes, and the REAL agent functions, parallel executor and memory read gate run.

    cd backend; python -m unittest tests.test_novelty_protocol

What is proven: detect_novelty tells a novel question from a standard one (a two-key rule: an indicator in the question AND weak retrieval; either alone never fires it; retrieval that did not run is
never novelty); apply_protocol builds a deterministic record whose framing names only the documents really retrieved, whose confidence ceiling is below the High band and whose memory layers follow
the user's tier; each of the five agents adds the block AFTER its cached prefix for a novel question and adds nothing for a standard one, with the switch off, for a cross-check or with RAG off; the audit
logs labels only; a boardroom-style parallel run gives every specialist the block. NOT proven: that a real model follows the block, or that the numbers in POLICY are right (they are provisional).
"""

import asyncio
import contextlib
import io
import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent, cso_agent, cto_agent  # noqa: E402
from app.agents.llm_cache import text_of  # noqa: E402
from app.orchestration import novelty_protocol as n  # noqa: E402
from app.orchestration import parallel_executor as pe  # noqa: E402
from app.orchestration.shared_context import BAND_HIGH, stated_confidence  # noqa: E402
from app.rag.retrieval import PUBLIC_LITERATURE_TYPE, RetrievalResult, RetrievedSource  # noqa: E402

NP = n.NoveltyProtocol
NOVEL_Q = "What is the 5-10 year outlook for marine tilapia farming in Vietnam?"
STANDARD_Q = "What is the ideal pH for tilapia?"
BLOCK_HEAD = "NOVELTY PROTOCOL FOR THIS QUESTION"  # the dynamic block's first words (the static rule says "NOVELTY & FIRST-PRINCIPLES PROTOCOL")
NO_DB = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY", "ENABLE_STRATEGIC_LAYER", "ENABLE_CONSCIOUS_LAYER", "ENABLE_NOVELTY_PROTOCOL")


def src(name, score, kind="trial_data", **extra):
    return RetrievedSource(name, kind, 1, "H", score, **extra)


WEAK_SOURCES = [src("NUS_trial.pdf", 0.52), src("Biofloc freshwater tilapia.pdf", 0.47)]
WEAK = {"ran": True, "sources": WEAK_SOURCES}
NAMING = {"ran": True, "sources": [src("Marine Tilapia_Aquaculture Asia Pacific.pdf", 0.81, "market_report"), src("Marine tilapia trial.pdf", 0.74)]}
EMPTY = {"ran": True, "sources": []}
FRAMED = ("This is a novel concept with limited direct historical literature. Based on first-principles reasoning and analogous systems (NUS_trial.pdf), the system projects a slow ramp. "
          "While direct peer-reviewed validation is pending, the biological and operational constraints suggest staged entry.\n\nConfidence: 50%.")


class DetectionTests(unittest.TestCase):
    def test_a_novel_question_with_weak_retrieval_is_novel_and_a_standard_one_is_not(self):
        self.assertTrue(NP.detect_novelty(NOVEL_Q, WEAK))
        self.assertFalse(NP.detect_novelty(STANDARD_Q, WEAK))  # no indicator: a poor search alone is not novelty
        self.assertFalse(NP.detect_novelty(STANDARD_Q, EMPTY))

    def test_a_novel_looking_question_the_library_answers_directly_is_not_novel(self):
        self.assertFalse(NP.detect_novelty(NOVEL_Q, NAMING))  # indicator present, but the retrieved documents name the concept and are strong

    def test_strong_documents_that_only_cover_analogous_systems_still_make_it_novel(self):
        analogous = {"ran": True, "sources": [src("Brackish tilapia culture.pdf", 0.82), src("Salinity tolerance of Oreochromis.pdf", 0.77)]}
        result = n._assess(NOVEL_Q, analogous)
        self.assertTrue(result["novel"])
        self.assertEqual(result["weak_reasons"], ["only_analogous_documents"])

    def test_retrieval_that_did_not_run_is_never_novelty(self):
        for retrieved in (None, {}, {"ran": False, "sources": WEAK_SOURCES}, "x", 5):
            self.assertFalse(NP.detect_novelty(NOVEL_Q, retrieved), repr(retrieved))

    def test_the_indicator_kinds(self):
        for question, kind in ((NOVEL_Q, "concept_phrase"), ("Is this novel feed additive viable for tilapia ponds?", "novelty_word"), ("Outlook for tilapia aquaculture over the next 10 years", "long_horizon")):
            self.assertEqual(n._assess(question, WEAK)["indicator"], kind, question)

    def test_words_that_look_novel_outside_aquaculture_do_not_count(self):
        for question in ("Add an experimental feature to the dashboard", "Our emerging marketing channel needs a 5 year budget", "Review the new login flow"):
            self.assertFalse(NP.detect_novelty(question, EMPTY), question)

    def test_a_horizon_that_looks_back_is_not_novelty(self):
        for question in ("What did tilapia farming look like over the last 10 years?", "Tilapia disease outbreak happened 10 years ago, what changed?"):
            self.assertFalse(NP.detect_novelty(question, EMPTY), question)
        self.assertTrue(NP.detect_novelty("Outlook for tilapia aquaculture over the next 10 years", EMPTY))

    def test_century_s_own_sea_tilapia_strain_is_not_a_frontier_concept(self):
        self.assertFalse(NP.detect_novelty("How does our Sea Tilapia Strain perform?", EMPTY))

    def test_separators_in_a_concept_or_a_file_name_do_not_hide_it(self):
        self.assertTrue(NP.detect_novelty("Plan for marine-tilapia hatcheries", EMPTY))
        named = {"ran": True, "sources": [src("Marine_Tilapia_report.pdf", 0.8), src("marine-tilapia-trial.pdf", 0.7)]}
        self.assertFalse(NP.detect_novelty("Plan for marine tilapia hatcheries", named))

    def test_knowledge_chunks_count_and_a_document_that_comes_back_in_pieces_counts_once(self):
        pieces = {"ran": True, "chunks": [{"score": s, "metadata": {"document_name": "Guide.docx"}} for s in (0.6, 0.7, 0.8)]}
        result = n._assess(NOVEL_Q, pieces)
        self.assertEqual(len(result["relevant"]), 1)  # one document, not three: still too few
        self.assertTrue(result["novel"])

    def test_a_document_with_no_readable_score_is_never_relevant(self):
        for bad in (None, "0.9", True, float("nan"), float("inf")):
            result = n._assess(NOVEL_Q, {"ran": True, "sources": [{"source_file": "a.pdf", "score": bad}, {"source_file": "b.pdf", "score": bad}]})
            self.assertEqual(result["relevant"], [], repr(bad))

    def test_it_never_raises_on_garbage(self):
        for query, retrieved in ((None, None), (5, "x"), ([], {"sources": 7}), (NOVEL_Q, {"ran": True, "sources": [None, 3, object()]}), (NOVEL_Q, {"chunks": [None, {"metadata": 5}]})):
            self.assertIn(NP.detect_novelty(query, retrieved), (True, False))


class ProtocolRecordTests(unittest.TestCase):
    def apply(self, retrieved=WEAK, **context):
        return NP.apply_protocol("cao", NOVEL_Q, {"retrieved": retrieved, **context})

    def test_the_record_has_the_briefed_fields_and_no_canned_response(self):
        record = self.apply()
        for key in ("novelty_detected", "confidence", "analogous_systems", "first_principles_reasoning", "framing", "block", "layers"):
            self.assertIn(key, record)
        self.assertNotIn("response", record)  # code never writes the answer: the model reasons under the block
        self.assertTrue(record["novelty_detected"])

    def test_the_framing_is_the_approved_wording_with_the_retrieved_documents_filled_in(self):
        record = self.apply()
        self.assertTrue(record["framing"].startswith("This is a novel concept with limited direct historical literature. Based on first-principles reasoning and analogous systems "
                                                     "(NUS_trial.pdf; Biofloc freshwater tilapia.pdf), the system projects"))
        self.assertIn("While direct peer-reviewed validation is pending, the biological and operational constraints suggest", record["framing"])
        self.assertEqual(record["analogous_systems"], ["NUS_trial.pdf", "Biofloc freshwater tilapia.pdf"])
        self.assertIn(record["framing"], record["block"])

    def test_with_nothing_analogous_retrieved_the_model_is_told_to_name_no_study(self):
        record = self.apply(EMPTY)
        self.assertEqual(record["analogous_systems"], [])
        self.assertIn(n.NO_ANALOGUES, record["framing"])
        self.assertIn("name no study", record["block"])

    def test_a_public_paper_is_labelled_and_a_title_cannot_forge_the_block_delimiters(self):
        paper = src("x.pdf", 0.6, PUBLIC_LITERATURE_TYPE, paper_title="Tilapia salinity study", year=2020)
        record = self.apply({"ran": True, "sources": [paper, src("A <<<b>>> doc\nname.pdf", 0.5)]})
        self.assertIn("Tilapia salinity study [public literature]", record["block"])
        self.assertNotIn("<<<", record["block"])
        self.assertNotIn(">>>", record["block"])
        self.assertIn("A < < <b> > > doc name.pdf", record["analogous_systems"])

    def test_only_relevant_documents_are_named(self):
        record = self.apply({"ran": True, "sources": [src("only.pdf", 0.6), src("weak.pdf", 0.1)]})
        self.assertEqual(record["analogous_systems"], ["only.pdf"])

    def test_at_most_five_documents_are_named(self):
        many = [src(f"Brackish doc {i}.pdf", 0.9 - i * 0.01) for i in range(8)]
        record = self.apply({"ran": True, "sources": many})  # eight strong documents, none names marine tilapia: novel, and the list is capped
        self.assertTrue(record["novelty_detected"])
        self.assertEqual(len(record["analogous_systems"]), n.POLICY["analogous_listed"])
        self.assertEqual(record["analogous_systems"][0], "Brackish doc 0.pdf")  # best first

    def test_the_confidence_ceiling_is_computed_from_the_evidence_and_stays_below_the_high_band(self):
        self.assertEqual(self.apply()["confidence_ceiling_pct"], 54)  # floor(100 x (0.30 + 0.50 x mean(0.52, 0.47)))
        self.assertEqual(self.apply()["confidence"], 0.54)
        self.assertEqual(self.apply(EMPTY)["confidence_ceiling_pct"], n.POLICY["ceiling_floor_pct"])
        capped = self.apply({"ran": True, "sources": [src("Brackish a.pdf", 0.99), src("Brackish b.pdf", 0.99)]})["confidence_ceiling_pct"]
        self.assertEqual(capped, n.POLICY["ceiling_cap_pct"])
        self.assertLess(capped, BAND_HIGH)

    def test_the_block_states_the_ceiling_and_forbids_a_higher_figure(self):
        self.assertIn("no higher than 54%", self.apply()["block"])

    def test_the_same_inputs_always_give_the_same_record(self):
        self.assertEqual(self.apply(user_tier="internal", memory=True), self.apply(user_tier="internal", memory=True))

    def test_a_standard_question_gets_an_empty_record(self):
        record = NP.apply_protocol("cao", STANDARD_Q, {"retrieved": WEAK})
        self.assertFalse(record["novelty_detected"])
        self.assertEqual((record["block"], record["framing"], record["confidence"], record["analogous_systems"], record["layers"]), ("", "", None, [], {}))

    def test_it_never_raises_on_a_bad_call(self):
        for args in ((None, None, None), ("cao", NOVEL_Q, "x"), ("cao", 5, {"retrieved": WEAK})):
            self.assertFalse(NP.apply_protocol(*args)["novelty_detected"], args)


class MemoryLayerTests(unittest.TestCase):
    """The four memory layers: semantic (the documents), episodic (the user's tier, through the REAL read gate), epistemic (the ceiling) and predictive (only when the tool is on offer)."""

    def apply(self, **context):
        return NP.apply_protocol("cao", NOVEL_Q, {"retrieved": WEAK, **context})

    def test_semantic_and_epistemic_are_always_in_play(self):
        layers = self.apply()["layers"]
        self.assertTrue(layers["semantic"] and layers["epistemic"])
        self.assertEqual(set(layers), {"semantic", "episodic", "epistemic", "predictive"})

    def test_episodic_memory_follows_the_users_tier_and_whether_memory_is_on(self):
        for tier, memory, expected in (("internal", True, True), ("enterprise", True, True), ("pro", True, True), ("free", True, False), ("bogus", True, False), ("internal", False, False)):
            self.assertEqual(self.apply(user_tier=tier, memory=memory)["layers"]["episodic"], expected, (tier, memory))

    def test_a_user_who_may_read_episodic_memory_is_told_to_ground_the_projection_in_their_own_notes(self):
        block = self.apply(user_tier="internal", memory=True)["block"]
        self.assertIn("THIS USER'S SITUATION. Ground the projection in the user's own situation", block)
        self.assertIn("[M#] handle", block)

    def test_a_free_user_or_a_call_without_memory_is_told_no_personal_memory_exists_and_to_state_assumptions(self):
        for context in ({"user_tier": "free", "memory": True}, {"user_tier": "internal", "memory": False}, {}):
            block = self.apply(**context)["block"]
            self.assertIn("No personal memory is available for this call", block, context)
            self.assertNotIn("[M#]", block, context)

    def test_a_gate_that_cannot_be_asked_means_no_episodic_memory(self):
        from app.memory import controller

        with mock.patch.object(controller, "decide_read", side_effect=RuntimeError("boom")):
            self.assertFalse(self.apply(user_tier="internal", memory=True)["layers"]["episodic"])

    def test_the_predictive_layer_is_mentioned_only_when_record_prediction_is_really_on_offer(self):
        offered = self.apply(predictions_offered=True)
        self.assertTrue(offered["layers"]["predictive"])
        self.assertIn("record_prediction", offered["block"])
        absent = self.apply(predictions_offered=False)
        self.assertFalse(absent["layers"]["predictive"])
        self.assertNotIn("record_prediction", absent["block"])

    def test_the_rules_are_numbered_without_a_gap_whichever_layers_are_on(self):
        for context in ({}, {"predictions_offered": True}, {"user_tier": "internal", "memory": True, "predictions_offered": True}):
            numbers = [line.split(".")[0] for line in self.apply(**context)["block"].splitlines()[1:]]
            self.assertEqual(numbers, [str(i) for i in range(1, len(numbers) + 1)], context)


class SwitchAndWiringHelperTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in NO_DB}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, system="BASE PROMPT", query=NOVEL_Q, **kwargs):
        return n.with_novelty(system, query, "cao", retrieved=kwargs.pop("retrieved", WEAK), **kwargs)

    def test_it_is_off_unless_exactly_on_true_1_or_yes(self):
        for value, expected in (("on", True), ("TRUE", True), (" 1 ", True), ("yes", True), ("", False), ("false", False), ("off", False), ("0", False), ("tru", False), ("enabled", False)):
            with mock.patch.dict(os.environ, {"ENABLE_NOVELTY_PROTOCOL": value}):
                self.assertEqual(n.enabled(), expected, value)
        self.assertFalse(n.enabled())  # unset

    def test_switched_off_nothing_changes(self):
        self.assertEqual(self.call(), ("BASE PROMPT", None))

    def test_switched_on_a_novel_question_gets_the_block_after_the_existing_prompt(self):
        with mock.patch.dict(os.environ, {"ENABLE_NOVELTY_PROTOCOL": "true"}):
            system, record = self.call()
        self.assertTrue(system.startswith("BASE PROMPT\n\n" + BLOCK_HEAD))
        self.assertEqual(system, "BASE PROMPT\n\n" + record["block"])
        self.assertTrue(record["novelty_detected"])

    def test_switched_on_a_standard_question_gets_nothing(self):
        with mock.patch.dict(os.environ, {"ENABLE_NOVELTY_PROTOCOL": "true"}):
            self.assertEqual(self.call(query=STANDARD_Q), ("BASE PROMPT", None))

    def test_an_internal_call_never_gets_the_block_so_a_cross_check_stays_a_bare_verdict(self):
        with mock.patch.dict(os.environ, {"ENABLE_NOVELTY_PROTOCOL": "true"}):
            self.assertEqual(self.call(internal_call=True), ("BASE PROMPT", None))

    def test_a_prompt_that_is_not_text_is_returned_unchanged(self):
        blocks = [{"type": "text", "text": "x"}]
        with mock.patch.dict(os.environ, {"ENABLE_NOVELTY_PROTOCOL": "true"}):
            self.assertIs(self.call(system=blocks)[0], blocks)
            self.assertEqual(self.call(query=None), ("BASE PROMPT", None))

    def test_a_failure_inside_the_protocol_leaves_the_prompt_as_it_was(self):
        with mock.patch.dict(os.environ, {"ENABLE_NOVELTY_PROTOCOL": "true"}), mock.patch.object(NP, "apply_protocol", side_effect=RuntimeError("boom")):
            self.assertEqual(self.call(), ("BASE PROMPT", None))


class AuditTests(unittest.TestCase):
    def record(self):
        return NP.apply_protocol("cao", NOVEL_Q, {"retrieved": WEAK})

    def test_an_answer_that_uses_the_framing_and_stays_under_the_ceiling_is_clean(self):
        audit = n.audit_answer(FRAMED, self.record())
        self.assertEqual((audit["framing_used"], audit["stated_confidence"], audit["ceiling"], audit["over_ceiling"], audit["confidence_missing"], audit["stated_band"]), (True, 50, 54, False, False, "Medium"))

    def test_a_confidence_above_the_ceiling_is_flagged(self):
        audit = n.audit_answer(FRAMED.replace("50%", "90%"), self.record())
        self.assertTrue(audit["over_ceiling"])
        self.assertEqual(audit["stated_band"], "High")

    def test_a_missing_framing_and_a_missing_confidence_are_flagged(self):
        audit = n.audit_answer("Marine tilapia will do well.", self.record())
        self.assertFalse(audit["framing_used"])
        self.assertTrue(audit["confidence_missing"])

    def test_a_threshold_is_not_taken_for_a_stated_confidence(self):
        audit = n.audit_answer(FRAMED.replace("Confidence: 50%.", "Confidence would fall below 30% if salinity spikes. Overall confidence is 52%."), self.record())
        self.assertEqual(audit["stated_confidence"], 52)

    def test_it_audits_nothing_when_the_protocol_was_not_applied(self):
        for record in (None, {}, NP.apply_protocol("cao", STANDARD_Q, {"retrieved": WEAK})):
            self.assertIsNone(n.audit_answer(FRAMED, record))
            self.assertIsNone(n.log_audit("cao", record, FRAMED))

    def test_it_never_raises_on_a_bad_answer(self):
        for text in (None, 5, [], b"x"):
            self.assertIn("framing_used", n.audit_answer(text, self.record()))

    def test_the_log_line_holds_labels_and_numbers_only(self):
        with self.assertLogs("app.orchestration.novelty_protocol", level="INFO") as logs:
            n.log_audit("cao", self.record(), FRAMED.replace("50%", "90%"))
        self.assertEqual(len(logs.output), 1)
        line = logs.output[0]
        for expected in ("role=cao", "indicator=concept_phrase", "ceiling=54", "stated=90", "problems=confidence_over_ceiling"):
            self.assertIn(expected, line)
        for secret in ("NUS_trial", "Biofloc", "Vietnam", "marine tilapia", "slow ramp", "staged entry"):
            self.assertNotIn(secret, line)


# ----------------------------------------------------------------------------------------------------------- the five REAL agents
AGENTS = {"cao": (cao_agent, "get_cao_answer"), "coo": (coo_agent, "get_coo_answer"), "cmo": (cmo_agent, "get_cmo_answer"), "cto": (cto_agent, "get_cto_answer"), "cso": (cso_agent, "get_cso_answer")}


def run(coro):
    return asyncio.run(coro)


def fake_client(reply, calls):
    async def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)], stop_reason="end_turn")

    return SimpleNamespace(messages=SimpleNamespace(create=create))


class AgentCase(unittest.TestCase):
    """A real agent function with the model, the retrieval and the audit write replaced by fakes. Retrieval returns ``sources`` (the RAG result the agent would have used)."""

    env_on = {"ENABLE_NOVELTY_PROTOCOL": "true"}

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {**{k: v for k, v in os.environ.items() if k not in NO_DB}, "ANTHROPIC_API_KEY": "test", **self.env_on}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, agent, query=NOVEL_Q, *, sources=None, reply=FRAMED, use_rag=True, audit=True):
        module, fn = AGENTS[agent]
        found = WEAK_SOURCES if sources is None else sources
        calls = []

        async def fake_build(q, rag, *args, **kwargs):
            return module.BASE_SYSTEM_PROMPT, (list(found) if rag else [])

        async def fake_knowledge(system, *args, **kwargs):
            return system, []

        recorded = mock.AsyncMock(return_value=(5, SimpleNamespace(score=90, needs_review=False, findings=[])))
        patches = [mock.patch.object(module, "_client", fake_client(reply, calls)), mock.patch.object(module, "_build_system_prompt", fake_build),
                   mock.patch.object(module, "with_knowledge", fake_knowledge), mock.patch.object(module.audit_module, "record_response", recorded)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        answer = getattr(module, fn)(query, None, use_rag=use_rag, audit=audit, user_id="u1")
        text = run(answer)
        return text_of(calls[0]["system"]), calls[0]["system"], text

    def blocks_after_prefix(self, agent, raw):
        """The cached prefix is exactly BASE_SYSTEM_PROMPT; whatever follows it is dynamic. Handles caching on (a list of blocks) and off (one string)."""
        base = AGENTS[agent][0].BASE_SYSTEM_PROMPT
        if isinstance(raw, list):
            self.assertEqual(raw[0]["text"], base)
            self.assertIn("cache_control", raw[0])
            return "\n\n".join(b["text"] for b in raw[1:])
        self.assertTrue(raw.startswith(base))
        return raw[len(base):]


class EveryAgentUsesTheProtocolForANovelQuestionTests(AgentCase):
    def test_each_agent_gets_the_block_after_its_cached_prefix(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                text, raw, _ = self.ask(agent)
                dynamic = self.blocks_after_prefix(agent, raw)
                self.assertIn(BLOCK_HEAD, dynamic)
                self.assertNotIn(BLOCK_HEAD, AGENTS[agent][0].BASE_SYSTEM_PROMPT)  # never in the cached part
                self.assertIn("NUS_trial.pdf", dynamic)  # the retrieved analogous documents it may name
                self.assertIn("no higher than 54%", dynamic)

    def test_the_block_names_only_what_this_agent_retrieved(self):
        _, raw, _ = self.ask("cmo", sources=[src("CMO market report.pdf", 0.6, "market_report")])
        dynamic = self.blocks_after_prefix("cmo", raw)
        self.assertIn("CMO market report.pdf", dynamic)
        self.assertNotIn("NUS_trial.pdf", dynamic)

    def test_each_agents_reply_is_returned_as_the_model_wrote_it_the_protocol_does_not_rewrite_answers(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                *_, reply = self.ask(agent)
                self.assertIn("novel concept with limited direct historical literature", reply)
                self.assertIn("staged entry", reply)

    def test_each_agent_logs_one_audit_line_without_the_question_or_the_answer(self):
        for agent in AGENTS:
            with self.subTest(agent=agent), self.assertLogs("app.orchestration.novelty_protocol", level="INFO") as logs:
                self.ask(agent)
            lines = [line for line in logs.output if "novelty protocol: role=" in line]
            self.assertEqual(len(lines), 1)
            self.assertIn(f"role={agent}", lines[0])
            self.assertNotIn("Vietnam", lines[0])
            self.assertNotIn("staged entry", lines[0])


class EveryAgentLeavesAStandardCallAloneTests(AgentCase):
    """With the switch ON, every other kind of call is exactly what it was: nothing after the cached prefix, no log line."""

    def assert_untouched(self, agent, **kwargs):
        with self.assertNoLogs("app.orchestration.novelty_protocol", level="INFO"):
            text, raw, _ = self.ask(agent, **kwargs)
        self.assertEqual(text, AGENTS[agent][0].BASE_SYSTEM_PROMPT, agent)

    def test_a_standard_question_gets_no_block_even_when_retrieval_is_poor(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assert_untouched(agent, query=STANDARD_Q)
                self.assert_untouched(agent, query=STANDARD_Q, sources=[])

    def test_a_novel_looking_question_the_library_answers_directly_gets_no_block(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assert_untouched(agent, sources=NAMING["sources"])

    def test_a_question_asked_with_retrieval_off_gets_no_block_because_nothing_is_known_about_the_library(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assert_untouched(agent, use_rag=False)

    def test_a_cross_check_call_gets_no_block_so_its_verdict_stays_a_bare_verdict(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assert_untouched(agent, audit=False)


class WithTheSwitchOffEveryAgentIsExactlyWhatItWasTests(AgentCase):
    env_on = {}  # ENABLE_NOVELTY_PROTOCOL unset

    def test_a_novel_question_gets_no_block_and_no_log_line(self):
        for agent in AGENTS:
            with self.subTest(agent=agent), self.assertNoLogs("app.orchestration.novelty_protocol", level="INFO"):
                text, raw, reply = self.ask(agent)
                self.assertEqual(text, AGENTS[agent][0].BASE_SYSTEM_PROMPT)
                self.assertIn("staged entry", reply)  # the answer itself is unaffected


class TheStaticRuleIsInEveryRolePromptTests(unittest.TestCase):
    def test_the_five_numbered_points_are_in_each_agents_prompt_exactly_once(self):
        for agent, (module, _) in AGENTS.items():
            with self.subTest(agent=agent):
                self.assertEqual(module.BASE_SYSTEM_PROMPT.count(n.NOVELTY_PROMPT), 1)
        for needle in ("NOVELTY & FIRST-PRINCIPLES PROTOCOL:", "you MUST:", "This is a novel concept with limited direct historical literature.", "Cite analogous systems from the knowledge base.",
                       "Apply first-principles reasoning to project outcomes.", "Provide a confidence score for your reasoning.", "Never invent sources or claim findings were truncated if they weren't."):
            self.assertIn(needle, n.NOVELTY_PROMPT)

    def test_the_static_rule_is_in_the_cached_prefix_and_the_dynamic_block_is_not(self):
        for module, _ in AGENTS.values():
            self.assertIn("NOVELTY & FIRST-PRINCIPLES PROTOCOL", module.BASE_SYSTEM_PROMPT)
            self.assertNotIn(BLOCK_HEAD, module.BASE_SYSTEM_PROMPT)

    def test_the_csos_executor_prompt_and_agent_prompt_are_one_and_the_same(self):
        from app.orchestration import llm_executor

        self.assertEqual(llm_executor.system_prompt_for("cso"), cso_agent.BASE_SYSTEM_PROMPT)
        self.assertIn(n.NOVELTY_PROMPT, llm_executor.system_prompt_for("cso"))

    def test_the_rule_is_short_enough_for_the_ctos_prompt_budget(self):
        self.assertLess(len(n.NOVELTY_PROMPT), 800)
        for agent, (module, _) in AGENTS.items():
            self.assertLess(len(module.BASE_SYSTEM_PROMPT) // 4, 17_500, agent)  # the pin other suites hold: the CTO has the least room left

    def test_the_static_rule_does_not_disturb_the_csos_required_headings_or_its_ending(self):
        from app.prompts import cso_prompt
        from app.prompts.communication_protocol import mandatory_communication_rules
        from app.prompts.response_style import style_block

        self.assertTrue(cso_prompt.CSO_SYSTEM_PROMPT.endswith(style_block("cso") + "\n\n" + mandatory_communication_rules("cso")))
        for heading in cso_prompt.SECTIONS:
            self.assertEqual(cso_prompt.CSO_SYSTEM_PROMPT.count(f"**{heading}**"), 1, heading)


class TheSwitchIsDeclaredOffEverywhereTests(unittest.TestCase):
    def test_render_yaml_declares_it_true_on_production_and_staging_since_the_owner_decided_the_core_flags_run_by_default(self):
        text = (REPO_DIR / "render.yaml").read_text(encoding="utf-8")  # was "false" until 2026-12-29: a dashboard-only change was reset by every deploy (SYSTEM_MANUAL 8.19). The CODE default is still off (test above).
        self.assertEqual(len(__import__("re").findall(r'- key: ENABLE_NOVELTY_PROTOCOL\s*\r?\n\s*value: "true"', text)), 2)

    def test_the_env_example_declares_it_false(self):
        text = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        self.assertEqual(text.count("\nENABLE_NOVELTY_PROTOCOL=false"), 1)

    def test_the_new_files_keep_pure_crlf_line_endings(self):
        for path in (BACKEND_DIR / "app" / "orchestration" / "novelty_protocol.py", Path(__file__)):
            raw = path.read_bytes()
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), path.name)

    def test_the_public_literature_label_agrees_with_the_retriever(self):
        from app.rag import retrieval

        self.assertEqual(n.PUBLIC_LITERATURE_TYPE, retrieval.PUBLIC_LITERATURE_TYPE)


# ----------------------------------------------------------------------------------------------------------- a boardroom-style run
def sub_task(sid, agent, description):
    return {"sub_task_id": sid, "description": description, "assigned_agent": agent, "dependencies": [], "constraints": {}}


class BoardroomStyleRunTests(AgentCase):
    """
    What a Tier 4 session does with a plan: parallel_executor runs each specialist as a sub-task through the REAL answer function (get_X_answer) and writes its finding on the shared whiteboard, where the
    synthesizer reads it. Faked: the model, retrieval and the kill switch. NOT run here: the Chief of Staff's planning, the synthesizer's model call and the COO gate (they are unchanged by this work).
    A specialist is asked its SUB-TASK, not the CEO's question: the sub-task text is the query the protocol reads.
    """

    NOVEL_TASKS = [sub_task("t1", "cao", "Assess the biological feasibility of marine tilapia culture over the next 10 years"),
                   sub_task("t2", "coo", "Assess the operational constraints of marine tilapia farming over the next 10 years"),
                   sub_task("t3", "cmo", "Assess the market outlook for marine tilapia over the next 10 years"),
                   sub_task("t4", "cto", "Assess the data and monitoring needs of a marine tilapia operation over the next 10 years"),
                   sub_task("t5", "cso", "Assess the disease and biosecurity risks of marine tilapia culture over the next 10 years")]

    def run_plan(self, tasks, sources=None):
        from app.orchestration.shared_context import SharedContext

        found = WEAK_SOURCES if sources is None else sources
        calls = {agent: [] for agent in AGENTS}
        context = SharedContext("user-1", "run-novel-1")

        async def no_kill(agent_ids):
            return {}

        for agent, (module, _) in AGENTS.items():
            async def fake_build(q, rag, *args, _module=module, **kwargs):
                return _module.BASE_SYSTEM_PROMPT, (list(found) if rag else [])

            async def fake_knowledge(system, *args, **kwargs):
                return system, []

            recorded = mock.AsyncMock(return_value=(5, SimpleNamespace(score=90, needs_review=False, findings=[])))
            for patcher in (mock.patch.object(module, "_client", fake_client(FRAMED, calls[agent])), mock.patch.object(module, "_build_system_prompt", fake_build),
                            mock.patch.object(module, "with_knowledge", fake_knowledge), mock.patch.object(module.audit_module, "record_response", recorded)):
                patcher.start()
                self.addCleanup(patcher.stop)
        with mock.patch.object(pe, "_killed_agents", no_kill):
            result = run(pe.execute_plan(tasks, user_tier="consultation", user_id="user-1", context=context))
        return result, calls, context

    def test_every_specialist_of_a_novel_session_is_given_the_block_for_its_own_sub_task(self):
        result, calls, _ = self.run_plan(self.NOVEL_TASKS)
        self.assertEqual((result["status"], result["completed_count"]), ("completed", 5))
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assertEqual(len(calls[agent]), 1)
                dynamic = self.blocks_after_prefix(agent, calls[agent][0]["system"])
                self.assertIn(BLOCK_HEAD, dynamic)
                self.assertIn("NUS_trial.pdf", dynamic)
                self.assertIn("no higher than 54%", dynamic)

    def test_the_findings_on_the_whiteboard_are_what_the_specialists_wrote_with_the_confidence_the_synthesizer_will_read(self):
        from app.orchestration import synthesizer

        result, _, context = self.run_plan(self.NOVEL_TASKS)
        items, gaps = synthesizer.contributions(run(context.get_all_findings()))
        self.assertEqual((len(items), gaps), (5, []))
        for item in items:
            self.assertIn("novel concept with limited direct historical literature", item["answer"])
            self.assertEqual((item["epistemic"]["confidence_pct"], item["epistemic"]["confidence_band"], item["truncated"]), (50, "Medium", False))
            self.assertLessEqual(item["epistemic"]["confidence_pct"], n.POLICY["ceiling_cap_pct"])  # nothing stated above the ceiling reaches the synthesizer as High

    def test_the_synthesizers_own_checks_leave_a_faithful_sentence_about_a_novelty_framed_finding_alone(self):
        from app.orchestration import synthesizer

        _, _, context = self.run_plan(self.NOVEL_TASKS)
        items, _ = synthesizer.contributions(run(context.get_all_findings()))
        findings = synthesizer._findings_by_agent(items)
        faithful = "The CAO treats this as a novel concept and reasons from analogous systems (NUS_trial.pdf), with a stated confidence of 50%."
        self.assertEqual(synthesizer.validate_and_correct_attributions(faithful, findings), faithful)
        inflated = "The CAO is certain of this, with a stated confidence of 95%."
        self.assertNotIn("95%", synthesizer.validate_and_correct_attributions(inflated, findings))  # the existing code check still catches a figure the specialist never stated

    def test_a_sub_task_with_no_novelty_wording_gets_no_block_which_is_the_known_limit(self):
        tasks = [sub_task("t1", "cao", "Assess the biological feasibility of the new species"), sub_task("t2", "cmo", "Assess the market for it")]
        result, calls, _ = self.run_plan(tasks)
        self.assertEqual(result["completed_count"], 2)
        for agent in ("cao", "cmo"):
            self.assertEqual(text_of(calls[agent][0]["system"]), AGENTS[agent][0].BASE_SYSTEM_PROMPT, agent)

    def test_a_standard_session_gets_no_block_for_any_specialist(self):
        tasks = [sub_task("t1", "cao", "Set the ideal pH range for tilapia grow-out"), sub_task("t2", "coo", "Plan the water-quality testing schedule")]
        _, calls, _ = self.run_plan(tasks, sources=[])
        for agent in ("cao", "coo"):
            self.assertEqual(text_of(calls[agent][0]["system"]), AGENTS[agent][0].BASE_SYSTEM_PROMPT, agent)


# ----------------------------------------------------------------------------------------------------------- TIER 4: the indicator alone fires it (the "weak retrieval trap")
# A live boardroom run retrieved generic marine-tilapia documents at 0.60 to 0.69, which is STRONG retrieval for this embedding model (a real match scores 0.41 to 0.45). The strict two-key rule
# therefore skipped the protocol, and the specialists guessed the specific constraints (Vietnam broodstock licensing) that no retrieved document covered.
MODERATE = {"ran": True, "sources": [src("Marine Tilapia_Aquaculture Asia Pacific.pdf", 0.69, "market_report"), src("Tilapia brackish culture.pdf", 0.64), src("Marine tilapia feed trial.pdf", 0.61)]}
VIETNAM_Q = "What is the 5-10 year outlook for marine tilapia broodstock in Vietnam, including licensing constraints?"


class Tier4RelaxedDetectionTests(unittest.TestCase):
    def test_a_consultation_question_with_moderate_scores_of_0_61_to_0_69_fires_the_protocol(self):
        self.assertFalse(NP.detect_novelty(VIETNAM_Q, MODERATE))  # the old, strict rule: skipped (this is the bug)
        self.assertFalse(NP.detect_novelty(VIETNAM_Q, MODERATE, "enterprise"))
        self.assertTrue(NP.detect_novelty(VIETNAM_Q, MODERATE, "consultation"))
        self.assertTrue(NP.detect_novelty(VIETNAM_Q, MODERATE, "internal"))  # the founder's console is the other boardroom tier

    def test_it_fires_whatever_the_retrieval_strength_even_very_strong_and_even_a_document_that_names_the_concept(self):
        for retrieved in (MODERATE, NAMING, {"ran": True, "sources": [src("Marine tilapia a.pdf", 0.99), src("Marine tilapia b.pdf", 0.98)]}, EMPTY, WEAK):
            self.assertTrue(NP.detect_novelty(NOVEL_Q, retrieved, "consultation"), retrieved)

    def test_it_fires_even_when_retrieval_did_not_run_for_a_boardroom_tier_and_the_block_says_nothing_was_retrieved(self):
        for retrieved in (None, {}, {"ran": False, "sources": WEAK_SOURCES}):
            self.assertTrue(NP.detect_novelty(NOVEL_Q, retrieved, "consultation"), repr(retrieved))
        record = NP.apply_protocol("cao", NOVEL_Q, {"retrieved": None, "user_tier": "consultation"})
        self.assertIn("No library documents were retrieved for this call", record["block"])
        self.assertEqual(record["analogous_systems"], [])

    def test_the_indicator_is_still_required_a_standard_question_never_fires_at_any_tier(self):
        for question in (STANDARD_Q, "Plan next quarter's pond maintenance", "How does our Sea Tilapia Strain perform?", "What did tilapia farming look like over the last 10 years?"):
            for retrieved in (MODERATE, EMPTY, WEAK, NAMING):
                self.assertFalse(NP.detect_novelty(question, retrieved, "consultation"), (question, retrieved))

    def test_the_strict_two_key_rule_is_unchanged_for_free_pro_enterprise_unknown_and_no_tier(self):
        for tier in ("free", "pro", "enterprise", "platinum", "", None, 4):
            self.assertFalse(NP.detect_novelty(VIETNAM_Q, MODERATE, tier), tier)  # moderate retrieval is not weak, so not novel
            self.assertFalse(NP.detect_novelty(NOVEL_Q, NAMING, tier), tier)
            self.assertTrue(NP.detect_novelty(NOVEL_Q, WEAK, tier), tier)  # weak retrieval + an indicator: still fires, as before
            self.assertFalse(NP.detect_novelty(NOVEL_Q, None, tier), tier)  # retrieval did not run: still never novelty

    def test_the_tier_is_read_case_and_padding_insensitively(self):
        for tier in ("Consultation", " CONSULTATION ", "consultation"):
            self.assertTrue(NP.detect_novelty(VIETNAM_Q, MODERATE, tier), tier)

    def test_the_record_says_why_it_fired(self):
        by_tier = NP.apply_protocol("cao", VIETNAM_Q, {"retrieved": MODERATE, "user_tier": "consultation"})
        strict = NP.apply_protocol("cao", NOVEL_Q, {"retrieved": WEAK, "user_tier": "pro"})
        thin = NP.apply_protocol("cao", NOVEL_Q, {"retrieved": WEAK, "user_tier": "consultation"})
        self.assertEqual((by_tier["fired_by"], strict["fired_by"], thin["fired_by"]), ("tier_policy", "retrieval", "retrieval"))  # weak retrieval is reported as the reason when it is the reason
        self.assertIsNone(NP.apply_protocol("cao", STANDARD_Q, {"retrieved": MODERATE, "user_tier": "consultation"})["fired_by"])


class Tier4BlockWordingTests(unittest.TestCase):
    def block(self, retrieved, tier="consultation"):
        return NP.apply_protocol("cao", VIETNAM_Q, {"retrieved": retrieved, "user_tier": tier})["block"]

    def test_with_documents_retrieved_the_block_does_not_claim_the_library_is_thin(self):
        block = self.block(MODERATE)
        self.assertNotIn("holds little direct literature", block)
        self.assertIn("retrieving a document does not show that it covers the specific constraints", block)
        self.assertIn("licensing, regulation, disease notification", block)
        self.assertIn("treat whatever they do not state as undocumented", block)

    def test_with_thin_retrieval_the_block_keeps_its_original_opening(self):
        self.assertIn("holds little direct literature on it", self.block(WEAK))

    def test_the_documents_listed_are_the_ones_retrieved_and_the_ceiling_comes_from_their_scores(self):
        record = NP.apply_protocol("cao", VIETNAM_Q, {"retrieved": MODERATE, "user_tier": "consultation"})
        self.assertEqual(record["analogous_systems"], ["Marine Tilapia_Aquaculture Asia Pacific.pdf", "Tilapia brackish culture.pdf", "Marine tilapia feed trial.pdf"])
        self.assertEqual(record["confidence_ceiling_pct"], 62)  # floor(100 x (0.30 + 0.50 x mean(0.69, 0.64, 0.61)))
        self.assertLess(record["confidence_ceiling_pct"], BAND_HIGH)

    def test_the_honesty_rule_forbids_presenting_an_undocumented_legal_licensing_or_notification_requirement_as_established(self):
        block = self.block(MODERATE)
        self.assertIn("a legal, licensing, regulatory or disease-notification requirement that no document or note given to you states must be reported as not documented", block)
        self.assertIn("never presented as established", block)

    def test_the_rules_are_still_numbered_without_a_gap_in_every_head_kind(self):
        for retrieved in (MODERATE, WEAK, None):
            numbers = [line.split(".")[0] for line in self.block(retrieved).splitlines()[1:]]
            self.assertEqual(numbers, [str(i) for i in range(1, len(numbers) + 1)])


class Tier4ReachesTheRealAgentsTests(AgentCase):
    """The tier arrives two ways: the agent's own ``user_tier`` (the founder's console) or the one the parallel executor sets for a boardroom sub-task (boardroom_memory.tier_scope). The second works
    with ENABLE_BOARDROOM_MEMORY_READ OFF (the default)."""

    def run_agent(self, agent, tier, sources, audit=True):
        from app.orchestration import boardroom_memory as bm

        module, fn = AGENTS[agent]
        calls = []

        async def fake_build(q, rag, *a, **k):
            return module.BASE_SYSTEM_PROMPT, list(sources) if rag else []

        async def fake_knowledge(system, *a, **k):
            return system, []

        patchers = [mock.patch.object(module, "_client", fake_client(FRAMED, calls)), mock.patch.object(module, "_build_system_prompt", fake_build), mock.patch.object(module, "with_knowledge", fake_knowledge),
                    mock.patch.object(module.audit_module, "record_response", mock.AsyncMock(return_value=(5, SimpleNamespace(score=90, needs_review=False, findings=[]))))]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        async def go():
            with bm.tier_scope(tier):
                return await getattr(module, fn)(VIETNAM_Q, None, use_rag=True, audit=audit, user_id="u1")

        run(go())
        return text_of(calls[0]["system"])

    def test_every_specialist_of_a_consultation_sub_task_gets_the_block_at_0_61_to_0_69(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                system = self.run_agent(agent, "consultation", MODERATE["sources"])
                self.assertIn(BLOCK_HEAD, system)
                self.assertIn("Marine Tilapia_Aquaculture Asia Pacific.pdf", system)
                self.assertNotIn("holds little direct literature", system)

    def test_the_same_question_at_the_enterprise_tier_gets_nothing_so_lower_tiers_still_save_the_compute(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assertEqual(self.run_agent(agent, "enterprise", MODERATE["sources"]), AGENTS[agent][0].BASE_SYSTEM_PROMPT)

    def test_a_sub_task_run_outside_any_scope_has_no_tier_and_keeps_the_strict_rule(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assertEqual(self.run_agent(agent, None, MODERATE["sources"]), AGENTS[agent][0].BASE_SYSTEM_PROMPT)

    def test_a_cross_check_still_gets_no_block_whatever_the_tier(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assertEqual(self.run_agent(agent, "consultation", MODERATE["sources"], audit=False), AGENTS[agent][0].BASE_SYSTEM_PROMPT)

    def test_a_real_boardroom_session_through_the_executor_fires_it_for_all_five_specialists(self):
        from app.orchestration.shared_context import SharedContext

        calls = {agent: [] for agent in AGENTS}
        tasks = [{"sub_task_id": f"t{i}", "description": f"Assess marine tilapia broodstock licensing in Vietnam over the next 10 years ({agent})", "assigned_agent": agent, "dependencies": [], "constraints": {}}
                 for i, agent in enumerate(AGENTS, 1)]
        for agent, (module, _) in AGENTS.items():
            async def fake_build(q, rag, *a, _m=module, **k):
                return _m.BASE_SYSTEM_PROMPT, list(MODERATE["sources"]) if rag else []

            async def fake_knowledge(system, *a, **k):
                return system, []

            for patcher in (mock.patch.object(module, "_client", fake_client(FRAMED, calls[agent])), mock.patch.object(module, "_build_system_prompt", fake_build), mock.patch.object(module, "with_knowledge", fake_knowledge),
                            mock.patch.object(module.audit_module, "record_response", mock.AsyncMock(return_value=(5, SimpleNamespace(score=90, needs_review=False, findings=[]))))):
                patcher.start()
                self.addCleanup(patcher.stop)
        with mock.patch.object(pe, "_killed_agents", mock.AsyncMock(return_value={})):
            result = run(pe.execute_plan(tasks, user_tier="consultation", user_id="u1", context=SharedContext("u1", "run-t4")))
        self.assertEqual(result["completed_count"], 5)
        for agent in AGENTS:
            with self.subTest(agent=agent):
                self.assertIn(BLOCK_HEAD, text_of(calls[agent][0]["system"]))

    def test_the_audit_line_names_the_reason_and_still_holds_no_text(self):
        record = NP.apply_protocol("cao", VIETNAM_Q, {"retrieved": MODERATE, "user_tier": "consultation"})
        with self.assertLogs("app.orchestration.novelty_protocol", level="INFO") as logs:
            n.log_audit("cao", record, FRAMED)
        self.assertIn("fired_by=tier_policy", logs.output[0])
        for secret in ("Vietnam", "licensing", "Marine Tilapia_Aquaculture", "slow ramp"):
            self.assertNotIn(secret, logs.output[0])


class TheAuditLineReachesTheOperatorTests(unittest.TestCase):
    """Nothing under app/ configures logging, so Python drops logger.info (the root logger is at WARNING). The live run had ZERO audit lines for that reason, which looked like the protocol never ran."""

    def record(self):
        return NP.apply_protocol("cao", NOVEL_Q, {"retrieved": WEAK})

    def test_the_line_is_printed_as_well_as_logged_so_render_shows_it(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertLogs("app.orchestration.novelty_protocol", level="INFO") as logs:
            n.log_audit("cao", self.record(), FRAMED)
        printed = [line for line in out.getvalue().splitlines() if line.startswith("novelty protocol:")]
        self.assertEqual(len(printed), 1)
        self.assertIn("role=cao", printed[0])
        self.assertEqual(logs.output[0].split(":", 2)[2].strip(), printed[0])  # the same line in both places

    def test_the_printed_line_holds_labels_and_numbers_only(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            n.log_audit("cao", self.record(), FRAMED)
        for secret in ("NUS_trial", "Biofloc", "Vietnam", "marine tilapia", "slow ramp", "staged entry"):
            self.assertNotIn(secret, out.getvalue())

    def test_nothing_is_printed_when_the_protocol_was_not_applied(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            n.log_audit("cao", None, FRAMED)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
