"""
THE FOUR MEMORY LAYERS ARE ACTIVE (Item 3 of 6 of the 2026-12-23 audit, backlog B-082): semantic, episodic, epistemic and predictive memory, each shown to be wired into an agent's
reasoning, switched the way the owner decided, and returning data.

    python -m unittest tests.test_memory_layers_activation   (from backend/)

  1. FLAGS      what render.yaml (both services) and the code defaults say about each layer's switch. Pinned so a silent change fails a test. The owner's decision is recorded
                here too: the Gaussian optimizer and scenario modelling stay OFF in production until the owner turns them on (B-071, B-082).
  2. SEMANTIC   every library-reading executive calls the knowledge base with its own agent name; tier-tuned top_k and similarity_threshold are applied only with the flag on, and are
                clamped; Dr. Aqua reads it too (public chunks only).
  3. EPISODIC   the agents hold the memory tools (the full proof is tests/test_agent_memory_tool_usage.py and tests/test_cso_memory_tools.py); the nightly job distils the POOL only
                (ownerId NULL): a user's own notes are never distilled into a rule served to everyone.
  4. EPISTEMIC  every note a search serves carries a handle, a confidence and a band; an answer's citations are counted; the daily job moves a source's weight after a miss; and the
                learned weight now reaches the model at the moment it forecasts (prediction_tools.reliability_note).
  5. PREDICTIVE the CAO and COO log a forecast on Enterprise and Consultation only, the stated confidence is tagged, and the 24 h job resolves it against farm data and settles the weight.
  6. JOB        the scheduler is started by the app, set in render.yaml, and runs the memory step that resolves, weights and distils.

No test reaches Pinecone, OpenAI, Anthropic or a database: each is a fake. HONEST LIMITS: these prove code wiring. They do not prove a real model chooses to call a tool, that the
24 h job has run in production, or that production has the flags this file reads from render.yaml (Render applies render.yaml only if the service is Blueprint-linked).
"""

import asyncio
import contextlib
import json
import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

from app.agents import cao_agent, cmo_agent, coo_agent, cto_agent, dr_aqua, exec_retrieval, memory_tools, prediction_tools  # noqa: E402
from app.governance import db  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from app.orchestration import gaussian_optimizer as gauss  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from app.orchestration import scenario_modeler  # noqa: E402
from app.rag import knowledge_retriever  # noqa: E402
from app.rag.retrieval import RetrievalResult, RetrievedSource  # noqa: E402
from tests.test_memory_controller import T0, McHarness, mem_mode  # noqa: E402
from tests.test_prediction_tools import Scripted, block, final_answer, future, good, text_reply, tool_reply  # noqa: E402

LAYER_FLAGS = ("ENABLE_GAUSSIAN_RAG_OPTIMIZATION", "ENABLE_SCENARIO_MODELING", "ORCHESTRATION_OPTIMIZER", "ORCHESTRATION_OPTIMIZER_SCHEDULE", "ORCHESTRATION_MEMORY",
               "ORCHESTRATION_MEMORY_ARCHIVE", "MEMORY_CONTROLLER_MODE", "ENABLE_CHIEF_OF_STAFF", "ENABLE_INTERNAL_RAG", "KNOWLEDGE_MIN_SCORE")
NO_KEYS = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY", "COO_AUTO_APPROVAL")


def run(coro):
    return asyncio.run(coro)


def clean_env(**extra):
    """The environment with no database or vector-store keys, every layer flag removed (so a developer's .env cannot decide a test), the strategic layer and the Chief of Staff off, plus ``extra``."""
    kept = {k: v for k, v in os.environ.items() if k not in NO_KEYS and k not in LAYER_FLAGS}
    kept.update({"ENABLE_STRATEGIC_LAYER": "off", "ENABLE_CHIEF_OF_STAFF": "off", "ANTHROPIC_API_KEY": "test"})
    kept.update(extra)
    return mock.patch.dict(os.environ, kept, clear=True)


# ================================================================================================ 1. FLAGS
@unittest.skipIf(yaml is None, "PyYAML is not installed")
class FlagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        doc = yaml.safe_load((REPO_DIR / "render.yaml").read_text(encoding="utf-8"))
        cls.services = {s["name"]: {v["key"]: v.get("value") for v in s["envVars"]} for s in doc["services"] if s["type"] == "web"}

    def test_the_episodic_gate_is_enforcing_on_both_services(self):
        for env in self.services.values():
            self.assertEqual(str(env["MEMORY_CONTROLLER_MODE"]).lower(), "enforce")

    def test_the_daily_learning_job_is_scheduled_on_both_services(self):
        for env in self.services.values():
            self.assertEqual(str(env["ORCHESTRATION_OPTIMIZER_SCHEDULE"]).lower(), "true")

    def test_the_chief_of_staff_that_carries_the_tuned_parameters_is_on_for_the_four_executive_endpoints(self):
        for env in self.services.values():
            for key in ("ENABLE_CHIEF_OF_STAFF", "ENABLE_CHIEF_OF_STAFF_CAO", "ENABLE_CHIEF_OF_STAFF_COO", "ENABLE_CHIEF_OF_STAFF_CMO", "ENABLE_CHIEF_OF_STAFF_CSO"):
                self.assertEqual(str(env[key]).lower(), "true", key)

    def test_the_gaussian_optimizer_is_off_by_the_owners_decision_and_scenario_modelling_is_on_by_his_later_one(self):
        for env in self.services.values():
            self.assertNotIn("ENABLE_GAUSSIAN_RAG_OPTIMIZATION", env)  # unset = off: the owner decided to turn it on himself (backlog B-082)
            # ENABLE_SCENARIO_MODELING was DECLARED "false" since the Tier 4 wiring (B-092) and pinned there as the owner's decision. On 2026-12-29 the owner decided the core boardroom flags run on by default,
            # because a dashboard-only change was reset by every deploy: it is now "true" in render.yaml on both services (SYSTEM_MANUAL 8.19). The Gaussian optimizer above is a different decision and is unchanged.
            self.assertEqual(str(env.get("ENABLE_SCENARIO_MODELING")).lower(), "true")  # env maps each variable to its value
            self.assertNotIn("ORCHESTRATION_MEMORY_ARCHIVE", env)  # raw episodes are never archived unless the owner says so

    def test_the_orchestration_policy_layer_is_not_in_render_yaml_so_its_code_default_applies(self):
        for env in self.services.values():
            self.assertNotIn("ORCHESTRATION_MEMORY", env)
            self.assertNotIn("ORCHESTRATION_OPTIMIZER", env)

    def test_the_two_services_use_different_memory_namespaces(self):
        for name, env in self.services.items():
            self.assertIn("PINECONE_NAMESPACE", env, name)
        self.assertNotEqual(self.services["caip-backend"]["PINECONE_NAMESPACE"], self.services["caip-backend-staging"]["PINECONE_NAMESPACE"])


class CodeDefaultTests(unittest.TestCase):
    def test_with_nothing_set_the_orchestration_layers_default_on_the_executive_gate_to_shadow_and_the_extensions_off(self):
        with clean_env():
            self.assertEqual((mc.mode(), oe.mode(), ctl.mode()), ("on", "on", "shadow"))
            self.assertFalse(gauss.rag_flag_on())
            self.assertFalse(scenario_modeler.enabled())
            self.assertFalse(mc.archive_enabled())
            self.assertFalse(oe.schedule_enabled())

    def test_a_typo_never_switches_a_layer_on_or_the_executive_gate_to_enforce(self):
        with clean_env(MEMORY_CONTROLLER_MODE="enforse", ORCHESTRATION_MEMORY="onn", ORCHESTRATION_OPTIMIZER="yes please", ENABLE_GAUSSIAN_RAG_OPTIMIZATION="tru",
                       ENABLE_SCENARIO_MODELING="enabled", ORCHESTRATION_MEMORY_ARCHIVE="ture"):
            self.assertEqual((ctl.mode(), mc.mode(), oe.mode()), ("shadow", "off", "off"))
            self.assertFalse(gauss.rag_flag_on())
            self.assertFalse(scenario_modeler.enabled())
            self.assertFalse(mc.archive_enabled())

    def test_the_gaussian_flag_is_an_additional_gate_on_top_of_the_optimizer_switch(self):
        with clean_env(ENABLE_GAUSSIAN_RAG_OPTIMIZATION="true"):
            self.assertTrue(gauss.rag_flag_on())
        with clean_env(ENABLE_GAUSSIAN_RAG_OPTIMIZATION="true", ORCHESTRATION_OPTIMIZER="off"):
            self.assertFalse(gauss.rag_flag_on())

    def test_the_env_example_documents_every_layer_flag_with_the_shipped_default(self):
        text = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        for line in ("ENABLE_GAUSSIAN_RAG_OPTIMIZATION=false", "ENABLE_SCENARIO_MODELING=false", "ORCHESTRATION_MEMORY=on", "ORCHESTRATION_MEMORY_ARCHIVE=false",
                     "MEMORY_CONTROLLER_MODE=shadow", "ORCHESTRATION_OPTIMIZER=on", "ORCHESTRATION_OPTIMIZER_SCHEDULE=false"):
            self.assertIn(line, text, line)


# ================================================================================================ 2. SEMANTIC MEMORY (the library)
class SemanticAgentTests(unittest.TestCase):
    """The executives' own library search is called with the tuned arguments only while the Gaussian flag is on, and they are clamped."""

    AGENTS = {"cao": cao_agent, "coo": coo_agent, "cmo": cmo_agent}
    PLAN = {"status": "ready", "rag_config": {"top_k": 7, "similarity_threshold": 0.2}}

    def ask(self, module, plan=None, **env):
        found = RetrievalResult(context="[1] guide-1.pdf\nExcerpt 1", sources=[RetrievedSource("guide-1.pdf", "guide", 1, "", 0.8)])
        fetch = mock.AsyncMock(return_value=found)
        with clean_env(**env), mock.patch("app.rag.retrieval.retrieve_context_with_sources", fetch):
            args = exec_retrieval.retrieval_args_for(plan)
            run(module._build_system_prompt("what feed rate for tilapia", True, args) if args else module._build_system_prompt("what feed rate for tilapia", True))
        return fetch

    def test_each_library_executive_searches_the_library_for_its_question(self):
        for name, module in self.AGENTS.items():
            fetch = self.ask(module)
            self.assertEqual((fetch.await_args.args, fetch.await_args.kwargs), (("what feed rate for tilapia",), {}), name)

    def test_the_tuned_arguments_are_handed_over_only_with_the_flag_on(self):
        for name, module in self.AGENTS.items():
            on = self.ask(module, self.PLAN, ENABLE_GAUSSIAN_RAG_OPTIMIZATION="true")
            self.assertEqual(on.await_args.kwargs, {"top_k": 7, "similarity_threshold": 0.2}, name)
            off = self.ask(module, self.PLAN)
            self.assertEqual(off.await_args.kwargs, {}, name)  # flag off: the call it always made

    def test_a_tuned_value_outside_the_ceiling_or_the_range_is_dropped_not_applied(self):
        for bad in ({"top_k": exec_retrieval.MAX_TUNED_TOP_K + 1}, {"top_k": 0}, {"top_k": True}, {"similarity_threshold": 0.0}, {"similarity_threshold": 1.5}):
            with clean_env(ENABLE_GAUSSIAN_RAG_OPTIMIZATION="true"):
                self.assertEqual(exec_retrieval.retrieval_args_for({"status": "ready", "rag_config": bad}), {}, bad)
        with clean_env(ENABLE_GAUSSIAN_RAG_OPTIMIZATION="true"):
            self.assertEqual(exec_retrieval.retrieval_args_for({"status": "refused", "rag_config": {"top_k": 5}}), {})

    def test_the_cto_applies_the_same_tuned_arguments_through_its_own_copy(self):
        self.assertEqual(cto_agent.tuned_retrieval(self.PLAN), {"top_k": 7, "similarity_threshold": 0.2})
        self.assertEqual(cto_agent.MAX_TUNED_TOP_K, exec_retrieval.MAX_TUNED_TOP_K)

    def test_the_optimizer_caps_top_k_by_tier_and_tunes_the_three_paid_tiers(self):
        self.assertEqual(gauss.OPTIMIZED_TIERS, ("pro", "enterprise", "consultation"))
        caps = {tier: gauss.TIER_POLICY[tier]["max_top_k"] for tier in gauss.OPTIMIZED_TIERS}
        self.assertEqual(caps, {"pro": 5, "enterprise": 8, "consultation": 10})
        for tier, cap in caps.items():
            self.assertLessEqual(gauss.normalize_params({"top_k": 10}, tier)["top_k"], cap, tier)
        with clean_env():
            self.assertEqual(gauss.active_tiers(), gauss.OPTIMIZED_TIERS)  # `internal` joins only with the flag on

    def test_a_retrieval_record_is_left_for_the_optimizer_only_with_the_flag_on(self):
        sources = [SimpleNamespace(score=0.8), SimpleNamespace(score=0.6)]
        plan = {"status": "ready", "query_type": "strategic", "user_tier": "enterprise", "constraints": {}}
        with clean_env(ENABLE_GAUSSIAN_RAG_OPTIMIZATION="true"):
            record = exec_retrieval.retrieval_for_audit(plan, sources, "x" * 4000, {"top_k": 7}, "see [1]")
        self.assertEqual((record["params"]["top_k"], record["mean_similarity"], record["token_cost"]), (7, 0.7, 1000))
        with clean_env():
            self.assertIsNone(exec_retrieval.retrieval_for_audit(plan, sources, "x" * 4000, {"top_k": 7}, "see [1]"))


class SemanticReadTests(unittest.TestCase):
    """with_knowledge: chunks come back for the agent, weak ones are dropped, the rest are fenced into the prompt AFTER the cached prefix."""

    @staticmethod
    def chunk(n, score):
        return {"id": f"k{n}", "score": score, "text": f"Feed guide {n}", "metadata": {"document_name": f"Guide {n}", "chunk_index": 1, "chunk_count": 2}}

    def read(self, agent, chunks, system="BASE PROMPT"):
        with clean_env(), mock.patch.object(knowledge_retriever, "retrieve_knowledge", mock.Mock(return_value=chunks)) as fetch, mock.patch("builtins.print"):
            out = run(knowledge_retriever.with_knowledge(system, agent, "what feed rate for tilapia"))
        return out, fetch

    def test_a_strong_chunk_is_added_after_the_prompt_and_a_weak_one_is_dropped(self):
        (system, kept), fetch = self.read("cao", [self.chunk(1, 0.8), self.chunk(2, 0.01)])
        self.assertTrue(system.startswith("BASE PROMPT"))
        self.assertEqual([c["id"] for c in kept], ["k1"])
        self.assertIn("Feed guide 1", system)
        self.assertNotIn("Feed guide 2", system)
        self.assertEqual(fetch.call_args.args[0], "cao")  # the agent's own id decides which chunks it may see

    def test_nothing_found_leaves_the_prompt_unchanged(self):
        (system, kept), _ = self.read("cao", [])
        self.assertEqual((system, kept), ("BASE PROMPT", []))

    def test_every_library_reader_asks_for_its_own_library(self):
        for agent in ("cao", "coo", "cmo", "cto", "cso", "dr_aqua"):
            _, fetch = self.read(agent, [self.chunk(1, 0.8)])
            self.assertEqual(fetch.call_args.args[0], agent, agent)

    def test_dr_aqua_reads_the_public_library_in_both_modes(self):
        for airlock in (True, False):
            seen = []

            async def fake_with_knowledge(system, agent, query, **kw):
                seen.append(agent)
                return system, []

            reply = SimpleNamespace(content=[SimpleNamespace(type="text", text="A short answer. Confidence: 90%")], stop_reason="end_turn")
            client = SimpleNamespace(messages=SimpleNamespace(create=mock.AsyncMock(return_value=reply)))
            with clean_env(), mock.patch.object(dr_aqua, "with_knowledge", fake_with_knowledge), mock.patch.object(dr_aqua, "_client", client), mock.patch("builtins.print"):
                run(dr_aqua.get_aquaculture_answer("What is a safe ammonia level for tilapia?", [], airlock=airlock))
            self.assertEqual(seen, ["dr_aqua"], airlock)

    def test_the_library_namespace_is_not_the_memory_namespace(self):
        self.assertNotEqual(knowledge_retriever.KNOWLEDGE_NAMESPACE, memory_tools.NAMESPACE)


# ================================================================================================ 3. EPISODIC MEMORY
class FakeConn:
    """Records the SQL of one transaction and answers with ``rows``; ``fail_scoped`` makes a statement that names ownerId fail with Postgres 42703 (the migration is not applied)."""

    def __init__(self, rows=(), fail_scoped=False, columns=("vectorId", "role", "title", "insight", "context", "createdAt")):
        self.statements, self.rows, self.fail_scoped = [], list(rows), fail_scoped
        self.description = [(c,) for c in columns]

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        self.statements.append((sql, tuple(params)))
        if self.fail_scoped and "ownerId" in sql:
            raise RuntimeError({"C": "42703", "M": 'column "ownerId" does not exist'})

    def fetchall(self):
        return [tuple(row.get(c[0]) for c in self.description) for row in self.rows]


def transactions(*conns):
    queue = list(conns)

    @contextlib.contextmanager
    def transaction(*args, **kwargs):
        yield queue.pop(0)

    return transaction


class EpisodicTests(unittest.TestCase):
    def test_every_executive_with_a_tool_loop_holds_both_memory_tools(self):
        self.assertEqual(memory_tools.ROLES, ("cao", "coo", "cmo", "cto", "cso"))
        self.assertEqual(memory_tools.TOOL_NAMES, ("save_memory", "search_memory"))
        self.assertNotIn("dr_aqua", memory_tools.ROLES)  # B-080: stateless by decision

    def test_the_executives_read_past_approvals_before_answering_each_through_the_controller(self):
        for module in (cao_agent, coo_agent, cmo_agent, cto_agent):
            source = (BACKEND_DIR / "app" / "agents" / f"{module.__name__.split('.')[-1]}.py").read_text(encoding="utf-8")
            self.assertIn("memory_controller.with_memory(", source, module.__name__)
            self.assertIn("memory_controller.set_user_tier(user_tier)", source, module.__name__)

    def test_the_csos_read_is_its_own_enforcing_block(self):
        self.assertTrue(hasattr(__import__("app.agents.cso_agent", fromlist=["x"]), "_memory_block"))

    def test_the_nightly_job_reads_only_the_pools_rows(self):
        conn = FakeConn(rows=[{"vectorId": "mem-1", "role": "CAO"}])
        with mock.patch.object(db, "transaction", transactions(conn)):
            rows = mc._pool_episodes_sync()
        sql, params = conn.statements[0]
        self.assertIn('"ownerId" IS NULL', sql)
        self.assertEqual((len(rows), params[:2]), (1, ("active", "user_interaction")))
        self.assertEqual(sql.count("%s"), len(params))

    def test_before_the_owner_migration_it_falls_back_to_the_unscoped_read_which_is_then_the_same_set(self):
        failing, working = FakeConn(fail_scoped=True), FakeConn(rows=[{"vectorId": "mem-1", "role": "CAO"}])
        with mock.patch.object(db, "transaction", transactions(failing, working)):
            rows = mc._pool_episodes_sync()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("ownerId", working.statements[0][0])

    def test_any_other_database_error_is_raised_and_the_wrapper_turns_it_into_no_episodes(self):
        class Boom(FakeConn):
            def execute(self, sql, params=()):
                raise RuntimeError("connection reset")

        with mock.patch.object(db, "transaction", transactions(Boom())), mock.patch.object(db, "is_configured", return_value=True):
            with self.assertLogs("app.orchestration.memory_controller", level="ERROR"):
                self.assertEqual(mc.fetch_pool_episodes(mc.POOL_USER_ID), [])

    def test_only_the_pool_owner_has_an_episode_source(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(mc, "_pool_episodes_sync", mock.Mock(return_value=[{"vectorId": "x"}])) as read:
            self.assertEqual(mc.fetch_pool_episodes("user-42"), [])
            read.assert_not_called()

    def test_the_job_distils_a_cluster_into_a_rule_and_leaves_the_raw_episodes_unless_archiving_is_on(self):
        episodes = [dict(vectorId=f"mem-{n:032x}", role="CAO", title="Pond 3 ammonia spike after evening feed", context="", createdAt=T0 - timedelta(days=30 - n),
                         insight="Pond 3 ammonia spikes after the evening feed and an aeration fix resolved it") for n in range(3)]
        h = McHarness(episodes=episodes)
        self.addCleanup(h.close)
        with mem_mode("on"):  # archive switch not set: the code default is off
            h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)
        self.assertEqual(h.archived, [])
        rules = h.controller.rules_for("enterprise")
        self.assertEqual(len(rules), 1)
        self.assertEqual(h.controller.rules_for("pro"), [])  # rules are served to Enterprise and Consultation only
        with mem_mode("on", archive="on"):
            h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)
        self.assertEqual(len(h.archived), 3)  # soft archive, only once the rule exists and the owner has switched archiving on

    def test_a_coo_merge_is_wired_and_leaves_the_csos_notes_to_the_ceo(self):
        self.assertEqual(ctl._coo_roles(), ["CAO", "CMO", "CTO"])
        self.assertIn("consolidate_memories", __import__("app.agents.coo_tools", fromlist=["x"]).TOOL_NAMES)


# ================================================================================================ 4. EPISTEMIC MEMORY
ROW = {"sourceType": "peer_reviewed", "reliability": "verified", "createdAt": None, "calibrationScore": 0}


class EpistemicTests(unittest.TestCase):
    def test_a_note_gets_a_confidence_a_whole_number_and_a_band_from_its_source_and_age(self):
        fresh = dict(ROW, createdAt=__import__("datetime").datetime.now(__import__("datetime").timezone.utc).replace(tzinfo=None))
        pct = ctl.confidence_pct(ctl.confidence(fresh))
        self.assertGreaterEqual(pct, 75)
        self.assertEqual(ctl.confidence_band(pct), "High")
        blog = dict(fresh, sourceType="blog", reliability="disputed")
        self.assertEqual(ctl.confidence_band(ctl.confidence_pct(ctl.confidence(blog))), "Low")
        self.assertEqual(ctl.confidence_band(None), "unknown")

    def test_a_source_type_nobody_listed_counts_as_a_chat_remark_never_as_better(self):
        self.assertEqual(ctl.source_rules("made-up"), ctl.source_rules(ctl.POLICY["epistemic"]["default_source"]))

    def test_a_served_note_carries_a_citation_handle_a_confidence_and_a_band(self):
        hooks = ctl._Hooks(True, SimpleNamespace(memory_handles={}))
        hit = {"id": "mem-1", "role": "CAO", "title": "t", "insight": "i", "score": 0.9, "created_at": "2026-12-20T00:00:00+00:00"}
        row = dict(ROW, id="id-1", createdAt=__import__("datetime").datetime(2026, 12, 20), recallCount=0)
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ctl, "_statuses_sync", lambda ids: {i: "active" for i in ids}), \
                mock.patch.object(ctl, "_epistemic_sync", lambda ids: {i: row for i in ids}), mock.patch.object(ctl, "_recall_sync", mock.MagicMock()):
            (served,) = run(hooks.on_hits("cao", [hit]))
        self.assertEqual(served["handle"], "M1")
        self.assertIsInstance(served["confidence_pct"], int)
        self.assertIn(served["confidence_band"], ("High", "Medium", "Low"))
        text = memory_tools.render_hits([served])
        self.assertIn("[M1]", text)
        self.assertIn("confidence", text)

    def test_only_a_handle_issued_for_this_answer_is_counted_when_the_answer_cites_it(self):
        counted = mock.MagicMock()
        outcome = SimpleNamespace(memory_handles={"M1": {"memory_id": "id-1", "vector_id": "mem-1"}}, cited_handles=set())
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ctl, "_citation_sync", counted), mock.patch.object(ctl, "_log", mock.AsyncMock()):
            result = run(ctl.record_citations(outcome, "Based on [M1] and also [M9].", "cao"))
        self.assertEqual((result["cited"], result["counted"]), (["M1"], 1))
        counted.assert_called_once_with(["id-1"])

    def test_every_executive_counts_the_notes_its_answer_cites(self):
        for name in ("cao_agent", "coo_agent", "cmo_agent", "cto_agent", "cso_agent"):
            source = (BACKEND_DIR / "app" / "agents" / f"{name}.py").read_text(encoding="utf-8")
            self.assertIn("memory_controller.record_citations(", source, name)

    def test_a_missed_forecast_lowers_the_sources_weight_and_a_downgrade_shows_the_effect(self):
        h = McHarness()
        self.addCleanup(h.close)
        with mem_mode():
            for n in range(3):
                h.controller.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise", prediction_id=f"pred-{n}")
        factor = h.controller.source_factor("Blog X")
        self.assertLess(factor, 0.75)
        self.assertGreaterEqual(factor, mc.FACTOR_MIN)
        after = mc.downgrade_claim(90, factor)
        self.assertEqual((after["band_before"], after["band_after"], after["downgraded"]), ("High", "Medium", True))

    def test_the_weight_only_discounts_and_is_bounded(self):
        self.assertEqual((mc.FACTOR_MIN, mc.FACTOR_MAX), (0.7, 1.0))
        self.assertLessEqual(mc.adjusted_factor(1.0, 1.0, 90), 1.0)
        self.assertGreaterEqual(mc.adjusted_factor(0.7, 0.0, 100), 0.7)


class LearnedWeightReachesTheForecastTests(unittest.TestCase):
    """B-082 fix: the weight the 24 h job learned is no longer stored and left unread. prediction_tools.reliability_note tells the model, at the moment it forecasts from that source."""

    def setUp(self):
        self.h = McHarness()
        self.addCleanup(self.h.close)

    def note(self, source="Blog X"):
        with mock.patch.object(prediction_tools, "_controller", return_value=self.h.controller):
            return run(prediction_tools.reliability_note(source))

    def test_a_source_with_no_history_or_a_good_one_adds_nothing(self):
        self.assertEqual(self.note("Unknown Doc"), "")
        with mem_mode():
            self.h.controller.update_epistemic_weight("Good Doc", 1.0, confidence_pct=90, tier="enterprise", prediction_id="p-1")
        self.assertEqual(self.note("Good Doc"), "")

    def test_a_source_that_missed_before_is_flagged_with_its_factor_and_what_80_percent_is_now_worth(self):
        with mem_mode():
            for n in range(3):
                self.h.controller.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise", prediction_id=f"p-{n}")
        text = self.note()
        factor = self.h.controller.source_factor("Blog X")
        self.assertIn("Blog X", text)
        self.assertIn(f"{factor:.2f}", text)
        self.assertIn(f"about {mc.downgrade_claim(80, factor)['effective_pct']}%", text)
        self.assertNotIn("<<<", text)

    def test_blank_or_non_text_sources_and_a_broken_controller_never_raise(self):
        for bad in (None, "", "   ", 5, ["x"]):
            self.assertEqual(self.note(bad), "")
        with mock.patch.object(prediction_tools, "_controller", side_effect=RuntimeError("boom")), self.assertLogs("app.agents.prediction_tools", level="ERROR"):
            self.assertEqual(run(prediction_tools.reliability_note("Blog X")), "")


# ================================================================================================ 5. PREDICTIVE MEMORY (through the real CAO and COO loops, a scripted model, a fake prediction store)
class PredictiveTests(unittest.TestCase):
    def setUp(self):
        self.h = McHarness()
        self.addCleanup(self.h.close)
        for patcher in (mem_mode(), mock.patch.object(prediction_tools, "_controller", return_value=self.h.controller)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def stored(self):
        return {pid: row.context for pid, row in self.h.predictions.rows.items()}

    def ask(self, role, replies, tier="enterprise", **env):
        module, getter = (cao_agent, cao_agent.get_cao_result) if role == "cao" else (coo_agent, coo_agent.get_coo_result)
        client = Scripted(replies)
        with clean_env(**env), mock.patch.object(module, "_client", client), mock.patch("builtins.print"):  # clean_env clears the layer flags, so a mode is passed THROUGH it
            result = run(getter("Will ammonia stay under control in pond 3?", use_rag=False, audit=False, memory=False, user_id="u1", user_tier=tier))
        return result, client

    def test_the_cao_and_coo_are_offered_the_forecast_tool_on_enterprise_and_consultation_only(self):
        for role in ("cao", "coo"):
            for tier, offered in (("enterprise", True), ("consultation", True), ("pro", False), ("free", False), (None, False)):
                _, client = self.ask(role, [text_reply(final_answer())], tier=tier)
                names = [t["name"] for t in client.calls[0].get("tools", [])]
                self.assertEqual("record_prediction" in names, offered, (role, tier))

    def test_the_cmo_cto_cso_and_dr_aqua_are_never_offered_it(self):
        self.assertEqual(prediction_tools.ROLES, ("cao", "coo"))
        for role in ("cmo", "cto", "cso", "dr_aqua"):
            self.assertEqual(prediction_tools.offered(role, "enterprise"), [], role)

    def test_a_forecast_in_the_loop_is_stored_with_the_users_tier_the_agent_and_the_stated_confidence(self):
        result, client = self.ask("cao", [tool_reply(block(**good())), text_reply(final_answer(confidence=72))])
        (saved,) = self.stored().values()
        self.assertEqual((saved["status"], saved["agent_id"], saved["user_id"], saved["tier"], saved["confidence_pct"]), ("open", "cao", "u1", "enterprise", 72))
        self.assertEqual(saved["resolution_date"][:10], future())
        self.assertFalse(client.calls[1]["messages"][-1]["content"][0]["is_error"])
        self.assertIn("Recommendation for human review", result.reply)

    def test_a_forecast_on_a_pro_account_is_refused_and_nothing_is_stored(self):
        _, client = self.ask("cao", [tool_reply(block(**good())), text_reply(final_answer())], tier="pro")
        self.assertEqual(self.stored(), {})
        self.assertTrue(client.calls[1]["messages"][-1]["content"][0]["is_error"])

    def test_the_controller_off_means_the_tool_is_not_offered_and_nothing_is_stored(self):
        _, client = self.ask("cao", [text_reply(final_answer())], ORCHESTRATION_MEMORY="off")
        self.assertNotIn("record_prediction", [t["name"] for t in client.calls[0].get("tools", [])])

    def test_a_model_forecasting_from_a_source_that_missed_before_is_told_so_in_the_tool_result(self):
        for n in range(3):
            self.h.controller.update_epistemic_weight("general knowledge", 0.0, confidence_pct=90, tier="enterprise", prediction_id=f"old-{n}")
        _, client = self.ask("cao", [tool_reply(block(**good())), text_reply(final_answer())])
        told = client.calls[1]["messages"][-1]["content"][0]["content"]
        self.assertIn("Prediction logged", told)
        self.assertIn("learned reliability factor", told)

    def test_with_a_clean_source_the_tool_result_is_exactly_what_it_always_was(self):
        _, client = self.ask("cao", [tool_reply(block(**good())), text_reply(final_answer())])
        self.assertNotIn("learned reliability", client.calls[1]["messages"][-1]["content"][0]["content"])

    def test_scenario_modelling_is_offered_to_the_cao_and_coo_only_while_its_flag_is_on(self):
        with clean_env():
            self.assertEqual(scenario_modeler.tool_offered("cao", "enterprise"), [])
        with clean_env(ENABLE_SCENARIO_MODELING="true"):
            self.assertEqual([t["name"] for t in scenario_modeler.tool_offered("cao", "enterprise")], ["model_scenarios"])
            self.assertEqual(scenario_modeler.tool_offered("cao", "pro"), [])
            self.assertEqual(scenario_modeler.tool_offered("cmo", "enterprise"), [])


# ================================================================================================ 6. THE 24 h JOB: resolve, weight, distil
class LearningJobTests(unittest.TestCase):
    def test_the_app_starts_and_stops_the_job_in_its_lifecycle_hooks(self):
        # A comment that merely repeats the call must not satisfy this: read the parsed code, and find a real Call to each, inside a startup or shutdown hook.
        import ast

        tree = ast.parse((BACKEND_DIR / "app" / "main.py").read_text(encoding="utf-8"))
        calls = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    func = inner.func if isinstance(inner, ast.Call) else getattr(getattr(inner, "value", None), "func", None) if isinstance(inner, ast.Await) else None
                    if isinstance(func, ast.Attribute) and func.attr in ("start_learning_job", "stop_learning_job"):
                        calls[func.attr] = [d.func.attr for d in node.decorator_list if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)]
        self.assertEqual(calls.get("start_learning_job"), ["on_event"])
        self.assertEqual(calls.get("stop_learning_job"), ["on_event"])
        decorated = {d.args[0].value for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for d in node.decorator_list
                     if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "on_event" and d.args}
        self.assertEqual(decorated & {"startup", "shutdown"}, {"startup", "shutdown"})

    def test_the_job_starts_only_when_scheduled_and_the_optimizer_is_not_off(self):
        async def start(**env):
            with clean_env(**env):
                task = oe.start_learning_job()
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                oe._job = None
                return task is not None

        self.assertFalse(run(start()))
        self.assertTrue(run(start(ORCHESTRATION_OPTIMIZER_SCHEDULE="true")))
        self.assertFalse(run(start(ORCHESTRATION_OPTIMIZER_SCHEDULE="true", ORCHESTRATION_OPTIMIZER="off")))

    def test_the_daily_cycle_resolves_a_due_forecast_from_farm_data_moves_the_weight_and_never_twice(self):
        h = McHarness()
        self.addCleanup(h.close)
        with mem_mode(), mock.patch.object(prediction_tools, "_controller", return_value=h.controller):
            outcome = SimpleNamespace(user_tier="enterprise", user_id="u1", predictions=[], memory_handles={}, answer_id="ans-1", rag_sources=["Cycle Doc"], reads=[],
                                      read_targets=set(), kb_sources=["Cycle Doc"])
            text, ok = run(prediction_tools.handle("cao", good(measurable_outcome="Ammonia < 1.0 mg/L"), outcome))
            self.assertTrue(ok, text)
            run(prediction_tools.finalize(outcome, 90))
        (pid,) = h.predictions.rows
        due = mc.naive_utc(h.predictions.rows[pid].context["resolution_date"])
        controller = mc.MemoryController(store=h.store, outcome=lambda p: 2.5 if p["id"] == pid else None, audit=h.audit.append, episodes=lambda owner: [], predictions=h.predictions)
        engine = oe.OptimizationEngine(store=h.store, history=lambda: [], audit=h.audit.append, claims=lambda: {}, memory=controller)
        with mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: "on"}):
            early = engine.learn(now=due - timedelta(hours=2))
            self.assertEqual((early["memory"]["due"], h.predictions.rows[pid].status), (0, "open"))
            summary = engine.learn(now=due + timedelta(days=1))
            self.assertEqual((summary["memory"]["resolved"], summary["memory"]["weights_updated"]), (1, 1))
            self.assertEqual(h.predictions.rows[pid].status, "resolved_incorrect")
            weight = controller.source_factor("Cycle Doc")
            self.assertLess(weight, 1.0)
            engine.learn(now=due + timedelta(days=2))
            self.assertEqual(controller.source_factor("Cycle Doc"), weight)

    def test_with_the_orchestration_memory_in_shadow_or_off_the_cycle_resolves_and_changes_nothing(self):
        h = McHarness()
        self.addCleanup(h.close)
        engine = oe.OptimizationEngine(store=h.store, history=lambda: [], audit=h.audit.append, claims=lambda: {}, memory=h.controller)
        for value in ("shadow", "off"):
            with mock.patch.dict(os.environ, {oe.MODE_ENV: "on", mc.MODE_ENV: value}):
                summary = engine.learn(now=T0)
            self.assertEqual((summary["memory"]["resolved"], summary["memory"]["weights_updated"], summary["memory"]["consolidation"]), (0, 0, None), value)

    def test_the_job_never_archives_a_raw_episode_without_the_second_switch(self):
        self.assertFalse(mc.DEFAULT_MODE == "off")
        with clean_env():
            self.assertFalse(mc.archive_enabled())


if __name__ == "__main__":
    unittest.main()
