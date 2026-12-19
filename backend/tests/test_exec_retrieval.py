"""
PART 2 of the Gaussian RAG sweep (backlog B-071): the CAO, COO and CMO use the tuned retrieval arguments and leave a numbers-only retrieval record, behind ENABLE_GAUSSIAN_RAG_OPTIMIZATION
(app/agents/exec_retrieval.py, exec_tools.cos_meta / plan_execution_meta ``retrieval=``).

    cd backend; python -m unittest tests.test_exec_retrieval

Groups: (1) the cited-ratio extractor, pure; (2) the blend and the record builder, pure, and that no text can reach the record; (3) the helper agrees with the CTO's own copy and the shared
ceiling; (4) cos_meta with and without a record; (5) the three agents end to end on a scripted model: flag OFF is the old call and the old audit row, flag ON tunes and records;
(6) a record written by an agent is read back by the engine as an observation.

What these tests cannot show: that the real model cites excerpts as [n] (the prompts only ask it to), or how the tuned values behave on real traffic.
"""

import asyncio
import inspect
import json
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent, cto_agent, exec_retrieval as er, exec_tools  # noqa: E402
from app.orchestration import gaussian_optimizer as g  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from app.rag.retrieval import RetrievalResult, RetrievedSource  # noqa: E402

FLAG, MODE = g.GAUSSIAN_RAG_ENV, g.OPTIMIZER_MODE_ENV
QUERY = "what is the best stocking density for tilapia in biofloc tanks"
SCORES = (0.9, 0.7, 0.5, 0.3)  # mean 0.6; two of the four excerpts cited: ratio 0.5; blend 0.55


def sources(*scores):
    return [RetrievedSource(source_file=f"doc{i}.pdf", document_type="trial_data", page_number=i, section_heading="H", score=s) for i, s in enumerate(scores, 1)]


def ready_plan(**changes):
    plan = {"status": "ready", "query_type": "strategic", "user_tier": "enterprise", "rag_config": {"top_k": 7, "similarity_threshold": 0.2}, "constraints": {}}
    plan.update(changes)
    return plan


class Env(unittest.TestCase):
    """Every test starts with BOTH switches unset (the flag off, the optimizer on): no test depends on the machine's environment."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (FLAG, MODE):
            os.environ.pop(name, None)

    @staticmethod
    def flag(value):
        if value is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = value


class TheCitedRatioTests(unittest.TestCase):
    def test_distinct_numeric_citations_within_the_excerpt_count_are_counted(self):
        self.assertEqual(er.cited_ratio("It holds [1] and [2].", 4), 0.5)
        self.assertEqual(er.cited_ratio("(see [2])", 4), 0.25)
        self.assertEqual(er.cited_ratio("[1][2][3][4]", 4), 1.0)
        self.assertEqual(er.cited_ratio("[1] again [1] and again [1]", 4), 0.25)  # distinct: a repeat adds nothing

    def test_other_tags_and_out_of_range_numbers_are_ignored(self):
        for text in ("[K1] and [K2]", "[M1] noted", "[5] is not an excerpt", "[0] neither", "[A1][B2]", "[1.2]", "[ 1 ]", "[]"):
            self.assertIsNone(er.cited_ratio(text, 4), text)
        self.assertEqual(er.cited_ratio("[K1] but also [2]", 4), 0.25)  # a real citation next to a tag still counts, the tag does not

    def test_ambiguous_forms_are_not_guessed(self):
        for text in ("see [1](http://example.com)", "array[1] is a code index", "[1, 2] both", "[1-3]"):
            self.assertIsNone(er.cited_ratio(text, 4), text)

    def test_null_not_zero_when_nothing_valid_is_found_or_the_text_is_not_there(self):
        for text in ("", None, 5, b"[1]", ["[1]"], "no citation at all"):
            self.assertIsNone(er.cited_ratio(text, 4), repr(text))
        for count in (0, -1, None, True, 2.5, "4"):
            self.assertIsNone(er.cited_ratio("[1]", count), repr(count))

    def test_a_flood_of_citations_is_still_bounded_by_the_excerpt_count(self):
        self.assertEqual(er.cited_ratio("[1]" * 5000, 4), 0.25)
        self.assertEqual(er.cited_ratio(" ".join(f"[{n}]" for n in range(1, 200)), 4), 1.0)


class TheBlendAndTheRecordTests(unittest.TestCase):
    def test_the_blend_is_half_and_half_and_clamped(self):
        self.assertEqual(er.CITED_RATIO_WEIGHT, 0.5)
        self.assertEqual(er.blended_relevance(0.6, 0.5), 0.55)
        self.assertEqual(er.blended_relevance(0.9, 1.0), 0.95)
        self.assertEqual(er.blended_relevance(1.0, 1.0), 1.0)
        self.assertEqual(er.blended_relevance(0.0, 0.0), 0.0)

    def test_without_a_usable_ratio_it_is_the_mean_similarity_alone(self):
        for ratio in (None, "0.5", True, float("nan"), -0.1, 1.5):
            self.assertEqual(er.blended_relevance(0.6, ratio), 0.6, repr(ratio))
        self.assertEqual(er.blended_relevance(0.6), 0.6)

    def test_the_ratio_never_replaces_the_mean_similarity(self):
        self.assertIsNone(er.blended_relevance(None, 0.9))
        self.assertIsNone(er.retrieval_record([], 4000, {}, 0.9))
        self.assertIsNone(er.retrieval_record(sources(), 4000, {}, 0.9))

    def test_the_record_holds_the_params_used_the_blend_and_an_estimated_cost(self):
        record = er.retrieval_record(sources(*SCORES), 4000, {"top_k": 7, "similarity_threshold": 0.2}, 0.5)
        self.assertEqual(record, {"params": {"top_k": 7, "similarity_threshold": 0.2}, "relevance_score": 0.55, "token_cost": 1000, "mean_similarity": 0.6, "cited_ratio": 0.5})

    def test_a_null_ratio_is_stored_as_null_and_the_score_is_the_mean(self):
        record = er.retrieval_record(sources(*SCORES), 4000, {}, None)
        self.assertEqual((record["relevance_score"], record["mean_similarity"], record["cited_ratio"]), (0.6, 0.6, None))
        self.assertEqual(record["params"], {"top_k": 5, "similarity_threshold": 0.0})  # the defaults when nothing was tuned

    def test_bad_inputs_leave_no_record_and_never_raise(self):
        for bad in (None, "x", [None], [object()], [type("S", (), {"score": True})()], [type("S", (), {"score": float("nan")})()]):
            self.assertIsNone(er.retrieval_record(bad, 4000, {}), repr(bad))
        for chars in (None, "text", -1, True, 4.5):
            self.assertIsNone(er.retrieval_record(sources(0.5), chars, {}), repr(chars))

    def test_the_params_are_re_checked_against_the_shared_ceiling(self):
        self.assertEqual(er.retrieval_record(sources(0.5), 40, {"top_k": 11, "similarity_threshold": 5})["params"], {"top_k": 5, "similarity_threshold": 0.0})
        self.assertEqual(er.retrieval_record(sources(0.5), 40, {"top_k": 10})["params"]["top_k"], 10)

    def test_no_text_can_reach_the_record(self):
        self.assertEqual(list(inspect.signature(er.retrieval_record).parameters), ["sources", "prompt_chars", "retrieval_args", "cited_ratio"])  # no model_text, query or excerpt parameter exists
        record = er.retrieval_record(sources(*SCORES), 4000, {"top_k": 7}, 0.5)
        self.assertEqual(set(record), {"params", "relevance_score", "token_cost", "mean_similarity", "cited_ratio"})
        for value in (record["relevance_score"], record["token_cost"], record["mean_similarity"], record["cited_ratio"], *record["params"].values()):
            self.assertIsInstance(value, (int, float))
        source = Path(er.__file__).read_text(encoding="utf-8")
        for needle in ("import logging", "getLogger", "print("):
            self.assertNotIn(needle, source, needle)  # the helper logs and prints nothing, so no text can be logged from it


class TheHelperAgreesWithTheCtoAndTheSharedCeilingTests(unittest.TestCase):
    def test_one_ceiling_of_ten_for_every_agent(self):
        self.assertEqual(er.MAX_TUNED_TOP_K, 10)
        self.assertEqual(er.MAX_TUNED_TOP_K, cto_agent.MAX_TUNED_TOP_K)
        self.assertEqual(er.MAX_TUNED_TOP_K, max(policy["max_top_k"] for policy in g.TIER_POLICY.values()))  # the optimizer's widest tier

    def test_the_tuned_arguments_are_what_the_ctos_own_copy_says(self):
        plans = [ready_plan(), ready_plan(rag_config={"top_k": 10}), ready_plan(rag_config={"top_k": 11}), ready_plan(rag_config={"top_k": 0, "similarity_threshold": 0}),
                 ready_plan(rag_config={"top_k": True}), ready_plan(rag_config={"similarity_threshold": 1.0}), ready_plan(rag_config="x"), ready_plan(status="refused"),
                 {"status": "ready"}, None, "plan"]
        for plan in plans:
            self.assertEqual(er.tuned_retrieval(plan), cto_agent.tuned_retrieval(plan), repr(plan))

    def test_the_score_and_cost_without_a_ratio_are_what_the_ctos_record_says(self):
        ours = er.retrieval_record(sources(0.8, 0.6), 4000, {"top_k": 7, "similarity_threshold": 0.2})
        theirs = cto_agent.retrieval_record(sources(0.8, 0.6), "x" * 4000, {"top_k": 7, "similarity_threshold": 0.2})
        self.assertEqual({k: ours[k] for k in theirs}, theirs)



class TheFlagGatesTheHelperTests(Env):
    def test_flag_off_the_helper_returns_nothing_at_all(self):
        self.assertEqual(er.retrieval_args_for(ready_plan()), {})
        self.assertIsNone(er.retrieval_for_audit(ready_plan(), sources(*SCORES), "x" * 400, {}, "[1]"))

    def test_flag_on_the_ready_plans_tuned_values_and_a_record_come_back(self):
        self.flag("true")
        self.assertEqual(er.retrieval_args_for(ready_plan()), {"top_k": 7, "similarity_threshold": 0.2})
        record = er.retrieval_for_audit(ready_plan(), sources(*SCORES), "x" * 4000, {"top_k": 7, "similarity_threshold": 0.2}, "so [1] and [3]")
        self.assertEqual((record["relevance_score"], record["cited_ratio"], record["token_cost"]), (0.55, 0.5, 1000))

    def test_the_optimizer_off_keeps_the_extension_off_whatever_the_flag_says(self):
        self.flag("true")
        os.environ[MODE] = "off"
        self.assertEqual(er.retrieval_args_for(ready_plan()), {})
        self.assertIsNone(er.retrieval_for_audit(ready_plan(), sources(*SCORES), "x" * 400, {}, "[1]"))

    def test_a_record_needs_a_ready_plan_a_tier_a_query_type_and_excerpts(self):
        self.flag("true")
        self.assertIsNotNone(er.retrieval_for_audit(ready_plan(), sources(*SCORES), "x" * 400, {}, "[1]"))
        for plan in (None, "plan", {}, ready_plan(status="refused"), ready_plan(status=None), ready_plan(user_tier=None), ready_plan(user_tier=" "), ready_plan(query_type=None),
                     ready_plan(query_type=""), ready_plan(query_type=7)):
            self.assertIsNone(er.retrieval_for_audit(plan, sources(*SCORES), "x" * 400, {}, "[1]"), repr(plan))
        for found in ([], None, "text", (), [type("S", (), {"score": None})()]):
            self.assertIsNone(er.retrieval_for_audit(ready_plan(), found, "x" * 400, {}, "[1]"), repr(found))

    def test_no_model_text_gives_a_null_ratio_and_the_mean_similarity_alone(self):
        self.flag("true")
        for text in (None, "", 7):
            record = er.retrieval_for_audit(ready_plan(), sources(*SCORES), "x" * 400, {}, text)
            self.assertEqual((record["cited_ratio"], record["relevance_score"]), (None, 0.6), repr(text))


class ChiefOfStaffMetaTests(unittest.TestCase):
    def meta(self, **kwargs):
        return exec_tools.cos_meta("cao", ready_plan(), exec_tools.ExecOutcome("cao"), model_used="m", **kwargs)

    def test_with_no_retrieval_the_stored_record_is_byte_identical_to_what_it_was(self):
        plain = self.meta()
        self.assertNotIn("retrieval", plain["applied"])
        self.assertEqual(json.dumps(self.meta(retrieval=None), sort_keys=True), json.dumps(plain, sort_keys=True))
        legacy = exec_tools.plan_execution_meta("cao", ready_plan(), exec_tools.ExecOutcome("cao"), model_used="m")
        self.assertEqual(json.dumps(legacy, sort_keys=True), json.dumps({"chief_of_staff": plain}, sort_keys=True))

    def test_a_record_is_stored_under_applied_retrieval_and_nothing_else_changes(self):
        record = {"params": {"top_k": 7, "similarity_threshold": 0.2}, "relevance_score": 0.55, "token_cost": 100, "mean_similarity": 0.6, "cited_ratio": 0.5}
        with_record = self.meta(retrieval=record)
        self.assertEqual(with_record["applied"]["retrieval"], record)
        without = json.loads(json.dumps(with_record))
        del without["applied"]["retrieval"]
        self.assertEqual(without, json.loads(json.dumps(self.meta())))

    def test_no_plan_still_means_no_meta_even_with_a_record(self):
        self.assertIsNone(exec_tools.cos_meta("cao", None, exec_tools.ExecOutcome("cao"), model_used="m", retrieval={"params": {}}))
        self.assertIsNone(exec_tools.plan_execution_meta("cao", None, exec_tools.ExecOutcome("cao"), model_used="m", retrieval={"params": {}}))



# ================================================================================================ the three agents, end to end on a scripted model
EXCERPT_TEXT = "SECRET-EXCERPT-TEXT about stocking density"
MODEL_ANSWER = "Stock at the trial density, as the trial shows [1], and the second report agrees [3]. Recommendation for human review: your call."
POLISHED = "A plain-language rewrite that cites nothing. Recommendation for human review: your call."
CONTEXT = "\n\n".join(f"[{i}] doc{i}.pdf | type: trial_data\n{EXCERPT_TEXT} {i}" for i in range(1, 5))
AGENTS = {"cao": cao_agent, "coo": coo_agent, "cmo": cmo_agent}


def scripted_client(reply, calls=None):
    from types import SimpleNamespace

    async def create(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)], stop_reason="end_turn")

    return SimpleNamespace(messages=SimpleNamespace(create=create))


class TheAgentsTests(Env):
    def run_agent(self, role, plan, reply=MODEL_ANSWER, found=None):
        """One answer from ``role`` with a scripted model, a mocked library search and a captured audit write. Returns (fetch mock, the kwargs of record_response or None)."""
        module = AGENTS[role]
        found = RetrievalResult(context=CONTEXT, sources=sources(*SCORES)) if found is None else found
        fetch, record = mock.AsyncMock(return_value=found), mock.AsyncMock(return_value=(1, None))
        no_knowledge = mock.AsyncMock(side_effect=lambda system, agent, query, *a, **k: (system, []))
        polish = mock.AsyncMock(return_value=(POLISHED, "", "text"))  # the strategic layer rewrites the answer AFTER the model wrote it: the citations are gone from what the reader sees
        extra = {"images": False} if role == "cmo" else {"tools": False}
        with mock.patch("app.rag.retrieval.retrieve_context_with_sources", fetch), mock.patch.object(module, "_client", scripted_client(reply)), \
                mock.patch.object(module, "with_knowledge", no_knowledge), mock.patch.object(module.audit_module, "record_response", record), \
                mock.patch.object(module.strategic_layer, "polish_answer", polish), mock.patch("builtins.print"):
            asyncio.run(getattr(module, f"get_{role}_result")(QUERY, None, use_rag=True, audit=True, user_id="u", memory=False, execution_plan=plan, **extra))
        return fetch, (record.await_args.kwargs if record.await_args else None)

    def meta_of(self, kwargs):
        return (kwargs or {}).get("execution_meta")

    def test_flag_off_retrieval_is_called_exactly_as_it_always_was_and_the_row_is_unchanged(self):
        for role in AGENTS:
            fetch, kwargs = self.run_agent(role, ready_plan())
            self.assertEqual((fetch.await_args.args, fetch.await_args.kwargs), ((QUERY,), {}), role)
            module = AGENTS[role]
            old = exec_tools.plan_execution_meta(role, ready_plan(), exec_tools.ExecOutcome(role), model_used=module.resolve_model(None, getattr(module, f"{role.upper()}_MODEL")))
            self.assertEqual(json.dumps(self.meta_of(kwargs), sort_keys=True), json.dumps(old, sort_keys=True), role)
            self.assertNotIn("retrieval", self.meta_of(kwargs)["chief_of_staff"]["applied"], role)

    def test_flag_on_the_tuned_values_reach_the_search_and_a_record_is_stored(self):
        self.flag("true")
        for role in AGENTS:
            fetch, kwargs = self.run_agent(role, ready_plan())
            self.assertEqual((fetch.await_args.args, fetch.await_args.kwargs), ((QUERY,), {"top_k": 7, "similarity_threshold": 0.2}), role)
            record = self.meta_of(kwargs)["chief_of_staff"]["applied"]["retrieval"]
            self.assertEqual(record["params"], {"top_k": 7, "similarity_threshold": 0.2}, role)
            self.assertEqual((record["mean_similarity"], record["cited_ratio"], record["relevance_score"]), (0.6, 0.5, 0.55), role)  # [1] and [3] of four, from the MODEL's text
            self.assertGreater(record["token_cost"], 0, role)

    def test_the_ratio_comes_from_the_models_own_text_not_the_polished_one(self):
        self.flag("true")
        _, kwargs = self.run_agent("cao", ready_plan(), reply="Only an internal tag [K1] and a memory tag [M1]. Recommendation for human review: ok.")
        record = self.meta_of(kwargs)["chief_of_staff"]["applied"]["retrieval"]
        self.assertEqual((record["cited_ratio"], record["relevance_score"]), (None, 0.6))  # null, not zero: the score is the mean similarity alone
        self.assertNotIn("[", POLISHED)  # and the rewritten text the reader sees has no citation to count either way

    def test_the_record_is_numbers_only_no_query_no_answer_no_excerpt(self):
        self.flag("true")
        for role in AGENTS:
            _, kwargs = self.run_agent(role, ready_plan())
            stored = json.dumps(self.meta_of(kwargs)["chief_of_staff"]["applied"]["retrieval"])
            for text in (QUERY, EXCERPT_TEXT, "doc1.pdf", "trial density", "Recommendation", POLISHED):
                self.assertNotIn(text, stored, f"{role}: {text}")



class TheEngineReadsWhatTheAgentsWriteTests(Env):
    def test_a_record_an_agent_wrote_is_read_back_by_the_engine_as_an_observation(self):
        self.flag("true")
        for role in AGENTS:
            _, kwargs = TheAgentsTests.run_agent(self, role, ready_plan())
            meta = kwargs["execution_meta"]
            row = {"agentId": role, "timestamp": datetime(2026, 12, 19, 9, 0, 0).isoformat(), "executionMeta": json.dumps(meta), "humanAction": None}
            found = oe.retrieval_observation(row)
            self.assertIsNotNone(found, role)
            self.assertEqual((found["tier"], found["query_type"], found["params"]["top_k"], found["relevance_score"]), ("enterprise", "strategic", 7, 0.55), role)

    def test_with_no_flag_the_engine_finds_nothing_in_an_agents_row(self):
        for role in AGENTS:
            _, kwargs = TheAgentsTests.run_agent(self, role, ready_plan())
            row = {"agentId": role, "timestamp": datetime(2026, 12, 19, 9, 0, 0).isoformat(), "executionMeta": json.dumps(kwargs["execution_meta"]), "humanAction": None}
            self.assertIsNone(oe.retrieval_observation(row), role)


class TheScopeStaysTightTests(unittest.TestCase):
    """What Part 2 must NOT touch, pinned in source: the model's own tool, the CTO's copy, the other agents."""

    @staticmethod
    def source(module):
        return Path(module.__file__).read_text(encoding="utf-8")

    @staticmethod
    def imports(module, name):
        """True when the module's source has an import statement that names ``name`` (docstrings and comments do not count)."""
        import ast

        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(name in alias.name.split(".") for alias in node.names):
                return True
            if isinstance(node, ast.ImportFrom) and (name in (node.module or "").split(".") or any(alias.name == name for alias in node.names)):
                return True
        return False

    def test_the_helper_copies_the_ctos_logic_and_imports_nothing_from_it(self):
        self.assertFalse(self.imports(er, "cto_agent"))
        self.assertTrue(self.imports(cao_agent, "exec_retrieval"))  # and the helper really is imported where it is meant to be (a sanity check on this very check)

    def test_read_knowledge_base_stays_untuned(self):
        text = self.source(exec_tools)
        self.assertIn("result = await retrieve_context_with_sources(query[:500])", text)  # the model's own tool call, its own query, no tuned arguments
        self.assertFalse(self.imports(exec_tools, "exec_retrieval"))

    def test_the_three_agents_use_the_helper_and_dr_aqua_the_cso_and_the_ctos_path_do_not(self):
        from app.agents import cso_agent, dr_aqua

        for module in (cao_agent, coo_agent, cmo_agent):
            self.assertIn("exec_retrieval.retrieval_args_for(execution_plan)", self.source(module), module.__name__)
            self.assertIn("exec_retrieval.retrieval_for_audit(", self.source(module), module.__name__)
        for module in (cso_agent, dr_aqua, cto_agent):
            self.assertFalse(self.imports(module, "exec_retrieval"), module.__name__)

    def test_the_audit_helper_is_given_the_pre_rewrite_model_text(self):
        for module in (cao_agent, coo_agent, cmo_agent):
            self.assertIn("retrieval_args, model_text)", self.source(module), module.__name__)  # model_text: scored on the model's own words, before the guard and the strategic layer

    def test_the_flag_off_default_signature_of_the_prompt_builders_is_unchanged_for_old_callers(self):
        for module in (cao_agent, coo_agent, cmo_agent):
            self.assertEqual(list(inspect.signature(module._build_system_prompt).parameters), ["query", "use_rag", "retrieval_args"], module.__name__)
            self.assertIsNone(inspect.signature(module._build_system_prompt).parameters["retrieval_args"].default)


if __name__ == "__main__":
    unittest.main()

