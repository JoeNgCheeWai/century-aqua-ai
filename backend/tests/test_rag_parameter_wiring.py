"""
DYNAMIC RAG PARAMETER INJECTION (DeepAqua Doctrine 4.4 and 7.2, backlog B-088): the knowledge search is sized by the END USER's tier and the Chief of Staff's query type, from the Gaussian Optimizer's
output when it is on and from the tier's static defaults otherwise (app/rag/knowledge_retriever.py: get_dynamic_rag_params, with_knowledge(tier=, query_type=), knowledge_args_for).

    cd backend; python -m unittest tests.test_rag_parameter_wiring

No network, no database, no model: Pinecone is a fake index (tests.test_knowledge_retriever.FakeKnowledgeIndex) or a mock of retrieve_knowledge, the embedding is a stub, the optimizer's state lives in a
temporary folder, and every agent runs on a scripted model.

Groups: (1) the tier policy agrees with the optimizer's caps; (2) ENTERPRISE + ANALYTICAL: the optimizer's exact values reach retrieval; (3) FREE: clamped to the cheap defaults whatever the optimizer says;
(4) an empty, broken or switched-off store falls back to the tier defaults; (5) the agents hand over the user's tier and the plan's query type.

What these tests cannot show: that the tuned values improve real answers (no real traffic has produced a tuned entry yet), or what production's flags are (ENABLE_GAUSSIAN_RAG_OPTIMIZATION ships off).
"""

import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent  # noqa: E402
from app.orchestration import gaussian_optimizer as g  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from app.rag import knowledge_retriever as kr  # noqa: E402
from app.rag.retrieval import RetrievalResult  # noqa: E402
from app.shared.constants import TIER_HIERARCHY  # noqa: E402
from tests.test_exec_retrieval import MODEL_ANSWER, POLISHED, SCORES, scripted_client, sources  # noqa: E402
from tests.test_knowledge_retriever import KnowledgeTestCase, chunk  # noqa: E402

FLAG, MODE = g.GAUSSIAN_RAG_ENV, g.OPTIMIZER_MODE_ENV
QUERY = "what is the best stocking density for tilapia in biofloc tanks"


def sized_chunk(chunk_id, score, size=100, agents=("cao",)):
    """A knowledge chunk of ``size`` characters of text that lists ``agents``."""
    return {"id": chunk_id, "score": score, "text": "x" * size, "metadata": {"document_name": f"{chunk_id}.docx", "chunk_index": 1, "chunk_count": 1, "agent_access_list": list(agents)}}


def longest_excerpt(system):
    """The length of the longest run of the test chunks' filler text ("x") in a prompt."""
    return max((len(run) for run in system.replace("\n", " ").split(" ") if run and set(run) == {"x"}), default=0)


class Env(unittest.TestCase):
    """Every test starts with the flag, the optimizer switch and the score floor unset, so no test depends on the machine's environment."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (FLAG, MODE, kr.MIN_SCORE_ENV):
            os.environ.pop(name, None)

    def flag_on(self, mode="on"):
        os.environ[FLAG] = "true"
        os.environ[MODE] = mode


class StoreCase(Env):
    """A real OptimizationEngine on a temporary params file, handed out by ``get_engine``. ``tuned(...)`` puts an ACTIVE, fresh entry in it, as the daily job would have."""

    def setUp(self):
        super().setUp()
        folder = Path(tempfile.mkdtemp())
        self.engine = oe.OptimizationEngine(store=oe.ParamStore(folder / "orchestration_params.json"), history=lambda: [], audit=lambda entry: None, claims=lambda: {},
                                            gaussian=g.GaussianOptimizer(folder / "gaussian_optimizer.json"))
        patcher = mock.patch.object(oe, "get_engine", return_value=self.engine)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tuned(self, tier, query_type, **params):
        stamp = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        data = self.engine.store.load()
        data["rag_config"].setdefault(tier, {})[query_type] = {"status": "active", "adopted_at": stamp, "renewed_at": stamp, "confidence": 0.95, "params": params}
        self.engine.store.save(data)


# ================================================================================================ 1. THE POLICY AGREES WITH THE OPTIMIZER
class TierPolicyTests(Env):
    def test_every_ceiling_is_the_optimizers_own_cap_and_free_is_the_smallest(self):
        for tier in g.OPTIMIZED_TIERS:
            self.assertEqual(kr.TIER_RAG_POLICY[tier]["max_top_k"], g.TIER_POLICY[tier]["max_top_k"], tier)
        self.assertEqual(kr.TIER_RAG_POLICY["internal"]["max_top_k"], g.INTERNAL_TIER_POLICY["max_top_k"])
        self.assertEqual(set(kr.TIER_RAG_POLICY), set(TIER_HIERARCHY))  # every rung of the ladder has a policy
        self.assertLessEqual(kr.TIER_RAG_POLICY["free"]["max_top_k"], 3)
        self.assertLess(kr.TIER_RAG_POLICY["free"]["top_k"], kr.TIER_RAG_POLICY["pro"]["top_k"])

    def test_a_default_never_exceeds_its_own_ceiling(self):
        for tier, policy in kr.TIER_RAG_POLICY.items():
            self.assertLessEqual(policy["top_k"], policy["max_top_k"], tier)
            self.assertLessEqual(policy["max_top_k"], kr.MAX_TOP_K, tier)

    def test_the_paid_tiers_defaults_are_exactly_what_the_code_always_did(self):
        for tier in ("pro", "enterprise", "consultation", "internal"):
            params = kr.static_rag_params(tier, "analytical")
            self.assertEqual((params["top_k"], params["similarity_threshold"], params["max_excerpt_chars"]), (kr.DEFAULT_TOP_K, kr.DEFAULT_MIN_SCORE, kr.MAX_EXCERPT_CHARS), tier)
            self.assertEqual(params["source"], "static_default")

    def test_an_unknown_or_missing_tier_is_treated_as_free_never_higher(self):
        free = kr.static_rag_params("free")
        for tier in (None, "", "platinum", 7, ["enterprise"]):
            self.assertEqual(kr.static_rag_params(tier), free, repr(tier))


# ================================================================================================ 2. ENTERPRISE + ANALYTICAL: THE OPTIMIZER'S VALUES REACH RETRIEVAL
class OptimizedEnterpriseTests(StoreCase):
    def test_the_optimizers_exact_values_are_returned_for_enterprise_and_analytical(self):
        self.tuned("enterprise", "analytical", top_k=6, chunk_size=640, similarity_threshold=0.31)
        self.flag_on()
        params = kr.get_dynamic_rag_params("enterprise", "analytical")
        self.assertEqual((params["top_k"], params["chunk_size"], params["similarity_threshold"], params["source"]), (6, 640, 0.31, "optimized"))

    def test_the_values_are_per_query_type_and_per_tier(self):
        self.tuned("enterprise", "analytical", top_k=6, chunk_size=640, similarity_threshold=0.31)
        self.tuned("enterprise", "factual", top_k=2, chunk_size=300, similarity_threshold=0.40)
        self.flag_on()
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", "factual")["top_k"], 2)
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", "strategic")["source"], "static_default")  # nothing tuned for it
        self.assertEqual(kr.get_dynamic_rag_params("consultation", "analytical")["source"], "static_default")  # another tier's entry is never borrowed

    def test_with_knowledge_asks_retrieval_for_exactly_those_values_and_applies_the_floor(self):
        self.tuned("enterprise", "analytical", top_k=6, chunk_size=640, similarity_threshold=0.31)
        self.flag_on()
        found = [sized_chunk("a", 0.50), sized_chunk("b", 0.32), sized_chunk("c", 0.30)]  # the 0.30 one clears the old 0.25 floor but not the tuned 0.31
        fetch = mock.Mock(return_value=found)
        with mock.patch.object(kr, "retrieve_knowledge", fetch), mock.patch("builtins.print"):
            system, kept = asyncio.run(kr.with_knowledge("BASE", "cao", QUERY, tier="enterprise", query_type="analytical"))
        fetch.assert_called_once_with("cao", QUERY, 6)
        self.assertEqual([c["id"] for c in kept], ["a", "b"])
        self.assertTrue(system.startswith("BASE"))

    def test_the_tuned_top_k_reaches_the_vector_index_itself(self):
        class Case(KnowledgeTestCase):
            def runTest(self):
                pass

        case = Case()
        case.setUp()
        try:
            self.tuned("enterprise", "analytical", top_k=6, chunk_size=640, similarity_threshold=0.31)
            self.flag_on()
            case.index.chunks = [chunk(f"c{i}", f"Feed note {i}", ["cao"], 0.9 - i * 0.01) for i in range(10)]
            with mock.patch("builtins.print"):
                _, kept = asyncio.run(kr.with_knowledge("BASE", "cao", QUERY, tier="enterprise", query_type="analytical"))
            self.assertEqual([call["top_k"] for call in case.index.calls], [6])  # what Pinecone was asked for
            self.assertEqual(len(kept), 6)
            self.assertEqual(case.index.calls[0]["filter"], {"agent_access_list": {"$in": ["cao"]}})  # the access lock is untouched
        finally:
            case.doCleanups()

    def test_a_hand_edited_store_cannot_push_a_tier_past_its_ceiling_or_below_its_floor(self):
        self.tuned("pro", "analytical", top_k=9999, chunk_size=99999, similarity_threshold=0.0)
        self.tuned("enterprise", "analytical", top_k=9999, chunk_size=1, similarity_threshold=-5)
        self.flag_on()
        pro = kr.get_dynamic_rag_params("pro", "analytical")
        self.assertEqual((pro["top_k"], pro["chunk_size"]), (kr.TIER_RAG_POLICY["pro"]["max_top_k"], kr.TIER_RAG_POLICY["pro"]["max_chunk_size"]))
        enterprise = kr.get_dynamic_rag_params("enterprise", "analytical")
        self.assertEqual(enterprise["top_k"], kr.TIER_RAG_POLICY["enterprise"]["max_top_k"])
        self.assertEqual(enterprise["chunk_size"], g.SPACE["chunk_size"][0])
        self.assertGreaterEqual(pro["similarity_threshold"], kr.DEFAULT_MIN_SCORE)  # the optimizer can raise the floor, never lower it below the system's own
        self.assertGreaterEqual(enterprise["similarity_threshold"], kr.DEFAULT_MIN_SCORE)

    def test_a_tuned_floor_above_the_optimizers_range_is_capped(self):
        self.tuned("enterprise", "analytical", top_k=4, chunk_size=500, similarity_threshold=0.99)
        self.flag_on()
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["similarity_threshold"], kr.MAX_FLOOR)

    def test_junk_values_in_the_store_are_ignored_value_by_value(self):
        self.tuned("enterprise", "analytical", top_k="lots", chunk_size=None, similarity_threshold=0.33)
        self.flag_on()
        params = kr.get_dynamic_rag_params("enterprise", "analytical")
        self.assertEqual((params["top_k"], params["chunk_size"], params["similarity_threshold"]), (kr.DEFAULT_TOP_K, 500, 0.33))



# ================================================================================================ 3. FREE: CLAMPED TO THE CHEAP DEFAULTS WHATEVER THE OPTIMIZER SAYS
class FreeTierClampTests(StoreCase):
    def test_free_gets_the_small_defaults_with_no_optimizer_at_all(self):
        params = kr.get_dynamic_rag_params("free", "analytical")
        self.assertEqual((params["top_k"], params["similarity_threshold"], params["max_excerpt_chars"], params["source"]), (2, 0.35, 1500, "static_default"))

    def test_an_optimizer_entry_for_free_is_clamped_to_the_free_ceiling(self):
        self.tuned("free", "analytical", top_k=10, chunk_size=800, similarity_threshold=0.0)  # the optimizer never tunes free; a store that holds this anyway must not matter
        self.flag_on()
        params = kr.get_dynamic_rag_params("free", "analytical")
        self.assertLessEqual(params["top_k"], 3)
        self.assertGreaterEqual(params["similarity_threshold"], 0.35)
        self.assertLessEqual(params["chunk_size"], kr.TIER_RAG_POLICY["free"]["max_chunk_size"])
        self.assertEqual(params["max_excerpt_chars"], 1500)

    def test_even_when_the_engine_answers_with_wide_values_free_stays_clamped(self):
        wide = {"rag": {"top_k": 10, "chunk_size": 800, "similarity_threshold": 0.0}, "memory": {}, "confidence": 0.99}
        self.flag_on()
        with mock.patch.object(self.engine, "gaussian_for", return_value=wide):  # an engine that (wrongly) tuned the free tier
            params = kr.get_dynamic_rag_params("free", "factual")
        self.assertEqual((params["top_k"], params["chunk_size"], params["max_excerpt_chars"]), (3, 300, 1500))
        self.assertEqual(params["similarity_threshold"], 0.35)

    def test_the_real_engine_never_tunes_the_free_tier_so_the_clamp_is_a_second_lock(self):
        self.tuned("free", "analytical", top_k=10, chunk_size=800, similarity_threshold=0.0)
        self.flag_on()
        self.assertIsNone(self.engine.gaussian_for("free", "analytical"))
        self.assertEqual(kr.get_dynamic_rag_params("free", "analytical")["source"], "static_default")

    def test_a_free_search_asks_for_two_excerpts_drops_weak_ones_and_cuts_long_ones(self):
        self.flag_on()
        found = [sized_chunk("a", 0.60, 3000), sized_chunk("b", 0.40, 3000), sized_chunk("c", 0.30, 100)]  # c clears the paid floor (0.25) but not Free's (0.35)
        fetch = mock.Mock(return_value=found)
        with mock.patch.object(kr, "retrieve_knowledge", fetch), mock.patch("builtins.print"):
            system, kept = asyncio.run(kr.with_knowledge("BASE", "dr_aqua", QUERY, tier="free", query_type="analytical"))
        fetch.assert_called_once_with("dr_aqua", QUERY, 2)
        self.assertEqual([c["id"] for c in kept], ["a", "b"])
        self.assertEqual(longest_excerpt(system), 1500)  # each excerpt cut at Free's cap, not 4000

    def test_the_same_search_for_enterprise_is_wider_and_keeps_more_of_each_excerpt(self):
        found = [sized_chunk("a", 0.60, 3000), sized_chunk("b", 0.40, 3000), sized_chunk("c", 0.30, 100)]
        fetch = mock.Mock(return_value=found)
        with mock.patch.object(kr, "retrieve_knowledge", fetch), mock.patch("builtins.print"):
            system, kept = asyncio.run(kr.with_knowledge("BASE", "cao", QUERY, tier="enterprise", query_type="analytical"))
        fetch.assert_called_once_with("cao", QUERY, kr.DEFAULT_TOP_K)
        self.assertEqual([c["id"] for c in kept], ["a", "b", "c"])
        self.assertEqual(longest_excerpt(system), 3000)

    def test_free_with_the_flag_on_and_the_optimizer_in_shadow_is_still_the_cheap_default(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.1)
        self.flag_on("shadow")
        self.assertEqual(kr.get_dynamic_rag_params("free", "analytical")["top_k"], 2)
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["source"], "static_default")  # shadow applies nothing



# ================================================================================================ 4. AN EMPTY, BROKEN OR SWITCHED-OFF STORE FALLS BACK TO THE TIER DEFAULTS
class FallbackTests(StoreCase):
    def test_an_empty_store_falls_back_to_the_tier_defaults_without_crashing(self):
        self.flag_on()
        for tier in kr.TIER_RAG_POLICY:
            for query_type in g.QUERY_TYPES:
                with self.subTest(tier=tier, query_type=query_type):
                    params = kr.get_dynamic_rag_params(tier, query_type)
                    self.assertEqual(params, kr.static_rag_params(tier, query_type))
                    self.assertEqual(params["source"], "static_default")

    def test_the_flag_off_ignores_a_full_store(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.5)
        for setting in (None, "false", "off", "0", "", "banana"):
            if setting is None:
                os.environ.pop(FLAG, None)
            else:
                os.environ[FLAG] = setting
            os.environ[MODE] = "on"
            self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["source"], "static_default", repr(setting))

    def test_the_optimizer_switch_off_or_in_shadow_applies_nothing_even_with_the_flag_on(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.5)
        for mode in ("off", "shadow", "typo"):
            self.flag_on(mode)
            self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["source"], "static_default", mode)

    def test_an_expired_entry_is_not_used(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.5)
        data = self.engine.store.load()
        data["rag_config"]["enterprise"]["analytical"].update(adopted_at="2020-01-01T00:00:00", renewed_at="2020-01-01T00:00:00")
        self.engine.store.save(data)
        self.flag_on()
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["source"], "static_default")

    def test_an_inactive_entry_is_not_used(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.5)
        data = self.engine.store.load()
        data["rag_config"]["enterprise"]["analytical"]["status"] = "reverted"
        self.engine.store.save(data)
        self.flag_on()
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["source"], "static_default")

    def test_a_missing_or_unknown_query_type_means_no_tuned_lookup(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.5)
        self.flag_on()
        for query_type in (None, "", "gossip", 5):
            self.assertEqual(kr.get_dynamic_rag_params("enterprise", query_type)["source"], "static_default", repr(query_type))
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", " Analytical ")["source"], "optimized")  # case and spaces are ignored

    def test_a_store_that_raises_is_logged_by_type_only_and_the_defaults_carry_the_request(self):
        self.flag_on()
        with mock.patch.object(self.engine, "gaussian_for", side_effect=RuntimeError("secret-dsn postgres://u:p@h/db")), self.assertLogs(kr.logger, level="WARNING") as logs:
            params = kr.get_dynamic_rag_params("enterprise", "analytical")
        self.assertEqual(params, kr.static_rag_params("enterprise", "analytical"))
        self.assertIn("RuntimeError", " ".join(logs.output))
        self.assertNotIn("secret-dsn", " ".join(logs.output))

    def test_an_engine_that_cannot_be_built_falls_back_too(self):
        self.flag_on()
        with mock.patch.object(oe, "get_engine", side_effect=OSError("disk gone")), self.assertLogs(kr.logger, level="WARNING"):
            self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["source"], "static_default")

    def test_a_corrupt_params_file_reads_as_nothing_learned(self):
        self.engine.store.path.write_text("{not json", encoding="utf-8")
        self.flag_on()
        self.assertEqual(kr.get_dynamic_rag_params("enterprise", "analytical")["source"], "static_default")


    def test_with_knowledge_still_answers_when_the_parameters_are_slow_or_broken(self):
        fetch = mock.Mock(return_value=[sized_chunk("a", 0.60)])
        for failure in (RuntimeError("boom"), asyncio.TimeoutError()):
            with mock.patch.object(kr, "get_dynamic_rag_params", side_effect=failure), mock.patch.object(kr, "retrieve_knowledge", fetch), mock.patch("builtins.print"), \
                    self.assertLogs(kr.logger, level="WARNING"):
                system, kept = asyncio.run(kr.with_knowledge("BASE", "cao", QUERY, tier="enterprise", query_type="analytical"))
            self.assertEqual([c["id"] for c in kept], ["a"], repr(failure))
        self.assertEqual(fetch.call_args.args[2], kr.DEFAULT_TOP_K)  # the tier's default top_k

    def test_the_dynamic_path_never_raises_for_any_tier_or_query_type_junk(self):
        self.flag_on()
        for tier in (None, 5, [], {}, "x" * 500, "\x00"):
            for query_type in (None, 5, [], {}, "x" * 500):
                self.assertIn(kr.get_dynamic_rag_params(tier, query_type)["source"], ("static_default", "optimized"))


class NoTierMeansTheOldCallTests(StoreCase):
    """With no tier, ``with_knowledge`` is exactly what it was: the caller's top_k and the KNOWLEDGE_MIN_SCORE floor, and the tuned store is never read."""

    def test_the_old_call_uses_the_callers_top_k_and_the_old_floor_and_never_reads_the_store(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.5)
        self.flag_on()
        fetch = mock.Mock(return_value=[sized_chunk("a", 0.30, 4500)])
        with mock.patch.object(kr, "retrieve_knowledge", fetch), mock.patch.object(kr, "get_dynamic_rag_params") as dynamic, mock.patch("builtins.print"):
            system, kept = asyncio.run(kr.with_knowledge("BASE", "cao", QUERY))
            asyncio.run(kr.with_knowledge("BASE", "cao", QUERY, 4, tier="  ", query_type="analytical"))
        dynamic.assert_not_called()
        self.assertEqual([call.args for call in fetch.call_args_list], [("cao", QUERY, kr.DEFAULT_TOP_K), ("cao", QUERY, 4)])
        self.assertEqual([c["id"] for c in kept], ["a"])  # 0.30 clears the old 0.25 floor
        self.assertEqual(longest_excerpt(system), kr.MAX_EXCERPT_CHARS)  # and the old 4000-character cut

    def test_knowledge_args_for_is_empty_without_a_tier_and_carries_the_plans_label_with_one(self):
        ready = {"status": "ready", "query_type": "Analytical"}
        self.assertEqual(kr.knowledge_args_for(None, ready), {})
        self.assertEqual(kr.knowledge_args_for("  ", ready), {})
        self.assertEqual(kr.knowledge_args_for("enterprise", ready), {"tier": "enterprise", "query_type": "analytical"})
        self.assertEqual(kr.knowledge_args_for("enterprise", {"status": "refused", "query_type": "analytical"}), {"tier": "enterprise", "query_type": None})
        self.assertEqual(kr.knowledge_args_for("enterprise", None), {"tier": "enterprise", "query_type": None})
        self.assertEqual(kr.knowledge_args_for("free", None, "factual"), {"tier": "free", "query_type": "factual"})
        for junk in (5, [], {}, object()):
            self.assertEqual(kr.knowledge_args_for(junk, ready), {})



# ================================================================================================ 5. THE AGENTS HAND OVER THE USER'S TIER AND THE PLAN'S QUERY TYPE
AGENTS = {"cao": cao_agent, "coo": coo_agent, "cmo": cmo_agent}
FOUND = RetrievalResult(context="[1] doc1.pdf | type: trial_data\nExcerpt", sources=sources(*SCORES))


def run_agent(role, user_tier, plan, search=None):
    """One answer from ``role`` on a scripted model, the library search mocked. ``search`` replaces with_knowledge (default: a stand-in that finds nothing). Returns that mock."""
    module = AGENTS[role]
    knowledge = search or mock.AsyncMock(side_effect=lambda system, agent, query, *a, **k: (system, []))
    polish = mock.AsyncMock(return_value=(POLISHED, "", "text"))
    extra = {"images": False} if role == "cmo" else {"tools": False}
    with mock.patch("app.rag.retrieval.retrieve_context_with_sources", mock.AsyncMock(return_value=FOUND)), mock.patch.object(module, "_client", scripted_client(MODEL_ANSWER)), \
            mock.patch.object(module, "with_knowledge", knowledge), mock.patch.object(module.audit_module, "record_response", mock.AsyncMock(return_value=(1, None))), \
            mock.patch.object(module.strategic_layer, "polish_answer", polish), mock.patch("builtins.print"):
        asyncio.run(getattr(module, f"get_{role}_result")(QUERY, None, use_rag=True, audit=True, user_id="u", memory=False, execution_plan=plan, user_tier=user_tier, **extra))
    return knowledge


class TheAgentsTests(Env):
    def test_each_executive_passes_the_users_tier_and_the_plans_query_type(self):
        plan = {"status": "ready", "query_type": "analytical", "user_tier": "enterprise", "constraints": {}}
        for role in AGENTS:
            knowledge = run_agent(role, "enterprise", plan)
            self.assertEqual((knowledge.await_args.args[1], knowledge.await_args.args[2]), (role, QUERY), role)
            self.assertEqual(knowledge.await_args.kwargs, {"tier": "enterprise", "query_type": "analytical"}, role)

    def test_the_callers_tier_sizes_the_search_never_the_plans(self):
        plan = {"status": "ready", "query_type": "strategic", "user_tier": "enterprise", "constraints": {}}  # a plan claiming more than the caller's own tier
        for role in AGENTS:
            self.assertEqual(run_agent(role, "free", plan).await_args.kwargs["tier"], "free", role)

    def test_with_no_tier_the_call_is_exactly_the_old_one(self):
        plan = {"status": "ready", "query_type": "analytical", "user_tier": "enterprise", "constraints": {}}
        for role in AGENTS:
            knowledge = run_agent(role, None, plan)
            self.assertEqual((len(knowledge.await_args.args), knowledge.await_args.kwargs), (3, {}), role)

    def test_a_refused_plan_carries_no_query_type_but_the_tier_still_sizes_the_search(self):
        for role in AGENTS:
            knowledge = run_agent(role, "pro", {"status": "refused", "query_type": "analytical", "constraints": {}})
            self.assertEqual(knowledge.await_args.kwargs, {"tier": "pro", "query_type": None}, role)


class EndToEndTests(StoreCase):
    """The real ``with_knowledge`` under a real agent: enterprise + analytical is searched with the optimizer's values, free with the cheap ones."""

    def search_args(self, tier):
        """The (agent, query, top_k) the knowledge search was really called with, for a CAO answer from ``tier`` on an analytical plan."""
        plan = {"status": "ready", "query_type": "analytical", "user_tier": tier, "constraints": {}}
        fetch = mock.Mock(return_value=[sized_chunk(f"c{i}", 0.9 - i * 0.05) for i in range(10)])
        with mock.patch.object(kr, "retrieve_knowledge", fetch):
            run_agent("cao", tier, plan, search=kr.with_knowledge)
        return fetch.call_args.args

    def test_enterprise_and_analytical_reach_the_search_with_the_optimizers_top_k(self):
        self.tuned("enterprise", "analytical", top_k=6, chunk_size=640, similarity_threshold=0.31)
        self.flag_on()
        self.assertEqual(self.search_args("enterprise"), ("cao", QUERY, 6))

    def test_free_is_searched_with_two_whatever_the_store_holds(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.1)
        self.flag_on()
        self.assertEqual(self.search_args("free"), ("cao", QUERY, 2))

    def test_with_the_flag_off_enterprise_is_searched_with_the_tier_default(self):
        self.tuned("enterprise", "analytical", top_k=8, chunk_size=800, similarity_threshold=0.1)
        self.assertEqual(self.search_args("enterprise"), ("cao", QUERY, kr.DEFAULT_TOP_K))


if __name__ == "__main__":
    unittest.main()

