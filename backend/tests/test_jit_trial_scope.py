"""
JIT FETCH, INTERNAL TRIAL: THE SCOPE AND THE FOUR GATES (a companion to tests/test_jit_integration.py, which keeps its own 49 tests).

    cd backend; python -m unittest tests.test_jit_trial_scope

PROVEN, with no network, no model and no database:
  * SCOPE: the CAO and the CSO are the ONLY agents whose source calls jit_context, and the only keys in DOMAIN_BY_AGENT. The COO and the CMO, run for real on a weak library result as an
    Enterprise user with the switch ON, fetch nothing and add no JIT text to what the model is sent. The CAO, in the same setup, does fetch (the control).
  * THE THRESHOLD is exactly 0.6.
  * GATE 1, THE KILL SWITCH: the committed render.yaml sets ENABLE_JIT_FETCH to "true" on caip-backend (the internal trial) and "false" on staging (and .env.example says false), and with nothing set the code is off.
  * GATE 2, THE TIER: free, pro-minus and unknown tiers are refused by the tool; pro, enterprise, internal and consultation pass.
  * GATE 3, THE BUDGET: the default is 2.0 dollars a day, and a spent budget stops the pipeline.
  * GATE 4, THE AUDIT: the tool's real writer inserts into "AdminAuditLog" with the question's HASH and never its words (the SQL is read from the real function with a recording cursor).
  * THE MODEL IS NEVER OFFERED THE TOOL: in no role's list, and not in a CAO call's request to the model.
  * THE QUALIFIER: /api/cso refuses free and pro before the CSO runs, so the CSO's upgrade note is reachable only through the CAO endpoint.
  * READ-ONLY AND EPHEMERAL: a real CAO turn that fetches papers calls NO function that writes the library (Pinecone upsert, embedding, ingestion, the tech-literature store, the ingestion audit) or a
    memory; the only SQL it runs is the one AdminAuditLog insert; the model is not offered save_memory on that turn and a save_memory call it makes anyway is refused; the prompt tells the model the papers are
    transient session data, not Century Aqua RAG data; and the two JIT modules import nothing that writes.
NOT PROVEN: that a real database accepts the insert, or what a real model does with the block.
"""

import ast
import contextlib
import inspect
import json
import os
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cao_agent, cmo_agent, coo_agent, cso_agent, exec_tools  # noqa: E402
from app.agents import memory_tools  # noqa: E402
from app.api import cso as cso_api  # noqa: E402
from app.governance import cost_governance as cg  # noqa: E402
from app.governance import db, ingestion_audit_store, tech_literature_store  # noqa: E402
from app.orchestration import jit_context as jc  # noqa: E402
from app.orchestration import jit_fetcher  # noqa: E402
from app.rag import embeddings, vector_db, web_ingest  # noqa: E402
from tests.test_jit_integration import CAO_REPLY, CSO_REPLY, GOOD, LIBRARY_BLOCK, QUERY, Env, ScriptedLlm, chunks, run  # noqa: E402

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

REAL_JIT_AUDIT = exec_tools._jit_audit  # taken at import time, before any test replaces it
AGENTS_DIR = BACKEND_DIR / "app" / "agents"
IMPORTS_JIT_CONTEXT = re.compile(r"^\s*(from app\.orchestration import [^\n]*\bjit_context\b|from app\.orchestration\.jit_context import|import app\.orchestration\.jit_context)", re.MULTILINE)


class ScopeTests(unittest.TestCase):
    def test_only_the_cao_and_the_cso_import_the_integration_layer(self):
        importers = sorted(p.name for p in (BACKEND_DIR / "app").rglob("*.py") if p.name != "jit_context.py" and IMPORTS_JIT_CONTEXT.search(p.read_text(encoding="utf-8")))
        self.assertEqual(importers, ["cao_agent.py", "cso_agent.py"])

    def test_no_other_agent_file_mentions_a_jit_fetch_at_all(self):
        for name in ("coo_agent.py", "cmo_agent.py", "cto_agent.py", "cos_agent.py", "dr_aqua.py", "ceo_agent.py"):
            text = (AGENTS_DIR / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"jit_context|jit_fetcher|fetch_literature_on_demand|\[JIT", name)

    def test_the_two_agents_call_it_once_each_right_after_their_library_search(self):
        for module in (cao_agent, cso_agent):
            source = inspect.getsource(module)
            self.assertEqual(source.count("jit_context.with_jit("), 1, module.__name__)
            self.assertRegex(source, r"system, kb_chunks = await with_knowledge\([^\n]*\n(?:\s*#[^\n]*\n)*\s*system, jit = await jit_context\.with_jit\(", module.__name__)

    def test_the_domain_table_holds_exactly_the_two_agents(self):
        self.assertEqual(sorted(jc.DOMAIN_BY_AGENT), ["cao", "cso"])
        from app.orchestration import domain_registry

        for domain in jc.DOMAIN_BY_AGENT.values():
            self.assertIn(domain, domain_registry.DOMAINS)

    def test_the_trigger_is_exactly_point_six(self):
        self.assertEqual(jc.CONFIDENCE_THRESHOLD, 0.6)

    def test_the_future_cost_plan_is_noted_in_the_module_and_does_not_overclaim(self):
        text = inspect.getdoc(jc) or ""
        for needle in ("COST NOTE AND MIGRATION POINTS (Qwen / DeepSeek)", "Claude placeholders", "Sonnet", "0.7 threshold", "NOTHING of that exists yet", "READ-ONLY AND EPHEMERAL"):
            self.assertIn(needle, text, needle)

    def test_jit_fetcher_keeps_its_threshold_and_its_code_names_no_second_model(self):
        """The migration comments in jit_fetcher.py mention Qwen and DeepSeek on purpose; its CODE (every name, attribute and import) must not."""
        source = (BACKEND_DIR / "app" / "orchestration" / "jit_fetcher.py").read_text(encoding="utf-8")
        self.assertIn("RELEVANCE_THRESHOLD = 0.7", source)
        self.assertEqual(len(re.findall(r"MIGRATION POINT [123]", source)), 3)
        identifiers = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
            elif isinstance(node, ast.alias):
                identifiers.add(node.name)
            elif isinstance(node, ast.ImportFrom):
                identifiers.add(node.module or "")
        self.assertEqual([i for i in identifiers if re.search(r"(?i)qwen|deepseek", i)], [])


class OtherAgentsNeverFetchTests(Env):
    """The COO and the CMO, for real, as an Enterprise user, with the switch ON and a WEAK library: nothing is fetched and the model is sent no JIT text."""

    def setUp(self):
        super().setUp()
        self.fetch_calls = []

        async def fake_fetch(query, domain, max_papers=3, **kw):
            self.fetch_calls.append((query, domain))
            return dict(GOOD)

        patcher = mock.patch.object(jit_fetcher, "fetch_papers", fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, module, getter, **kw):
        llm = ScriptedLlm(CAO_REPLY)
        library = mock.AsyncMock(side_effect=lambda system, agent, query, **k: (f"{system}\n\n{LIBRARY_BLOCK}", chunks(0.31, 0.28, 0.22)))
        base = mock.AsyncMock(return_value=("BASE PROMPT", []))
        with mock.patch.object(module, "_client", llm), mock.patch.object(module, "with_knowledge", library), mock.patch.object(module, "_build_system_prompt", base), \
                mock.patch.object(module.audit_module, "record_response", mock.AsyncMock(return_value=(1, None))):
            run(getter(QUERY, None, use_rag=True, audit=True, user_id="u1", memory=False, user_tier="enterprise", **kw))
        return llm

    def test_the_coo_with_a_weak_library_fetches_nothing(self):
        llm = self.ask(coo_agent, coo_agent.get_coo_result)
        self.assertEqual((self.fetch_calls, self.audit_rows), ([], []))
        self.assertNotIn("JIT", llm.system())
        self.assertNotIn("LIVE LITERATURE", llm.system())
        self.assertIn("Library1.pdf", llm.system())  # its own library excerpts are untouched

    def test_the_cmo_with_a_weak_library_fetches_nothing(self):
        llm = self.ask(cmo_agent, cmo_agent.get_cmo_result, images=False)
        self.assertEqual((self.fetch_calls, self.audit_rows), ([], []))
        self.assertNotIn("JIT", llm.system())
        self.assertNotIn("LIVE LITERATURE", llm.system())

    def test_the_same_weak_library_for_the_cao_does_fetch(self):
        """The control: the setup that makes the COO and CMO fetch nothing makes the CAO fetch, so the two results above are the scope and not a broken harness."""
        llm = ScriptedLlm(CAO_REPLY)
        library = mock.AsyncMock(side_effect=lambda system, agent, query, **k: (f"{system}\n\n{LIBRARY_BLOCK}", chunks(0.31, 0.28, 0.22)))
        base = mock.AsyncMock(return_value=("BASE PROMPT", []))
        with mock.patch.object(cao_agent, "_client", llm), mock.patch.object(cao_agent, "with_knowledge", library), mock.patch.object(cao_agent, "_build_system_prompt", base), \
                mock.patch.object(cao_agent.audit_module, "record_response", mock.AsyncMock(return_value=(1, None))):
            run(cao_agent.get_cao_result(QUERY, None, use_rag=True, audit=True, user_id="u1", memory=False, user_tier="enterprise"))
        self.assertEqual(self.fetch_calls, [(QUERY, "aquaculture_general")])
        self.assertIn(jc.MARKER, llm.system())



class GateTests(unittest.TestCase):
    """The four gates, read from the committed files and the real code."""

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_gate_1_render_yaml_ships_the_switch_on_in_production_and_off_in_staging(self):
        doc = yaml.safe_load((REPO_DIR / "render.yaml").read_text(encoding="utf-8"))
        web = [s for s in doc["services"] if s["type"] == "web"]
        self.assertEqual(len(web), 2)
        for service in web:
            env = {v["key"]: v.get("value") for v in service["envVars"]}
            self.assertEqual(env["ENABLE_JIT_FETCH"], "true" if service["name"] == "caip-backend" else "false", service["name"])
            self.assertEqual(env["JIT_FETCH_DAILY_BUDGET_USD"], "2.0", service["name"])

    def test_gate_1_env_example_ships_it_off_and_the_code_is_off_with_nothing_set(self):
        lines = [line.strip() for line in (BACKEND_DIR / ".env.example").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([line for line in lines if line.startswith("ENABLE_JIT_FETCH")], ["ENABLE_JIT_FETCH=false"])
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(jit_fetcher.enabled())

    def test_gate_2_the_tier_check_passes_the_four_paying_tiers_only(self):
        for tier in ("pro", "enterprise", "internal", "consultation"):
            self.assertTrue(jc.tier_allows(tier), tier)
        for tier in ("free", "", None, "platinum", "pro+", 4):
            self.assertFalse(jc.tier_allows(tier), repr(tier))
        self.assertEqual(exec_tools.JIT_MIN_TIER, 2)  # the tool's own gate: free is 1

    def test_gate_3_the_budget_default_is_two_dollars_a_day(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cg.JitFetchBudget.limit(), 2.0)

    def test_gate_4_the_real_audit_writer_inserts_into_the_admin_audit_log_with_a_hash_and_no_question(self):
        statements = []

        class Cursor:
            def execute(self, sql, params=()):
                statements.append((sql, params))

            def fetchone(self):
                return (41,)

        class Conn:
            def cursor(self):
                return Cursor()

        @contextlib.contextmanager
        def fake_transaction(*a, **k):
            yield Conn()

        details = {"query_hash": jit_fetcher.query_hash(QUERY), "outcome": "fetched", "papers_fetched": 2, "cost_usd": 0.0015}
        with mock.patch.object(db, "transaction", fake_transaction), mock.patch.object(db, "is_configured", return_value=True), mock.patch("builtins.print"):
            row_id = run(REAL_JIT_AUDIT(details))
        self.assertEqual(row_id, 41)
        self.assertEqual(len(statements), 1)
        sql, params = statements[0]
        self.assertIn('INSERT INTO "AdminAuditLog"', sql)
        self.assertEqual(params[:3], ("ai_jit_fetch", "jit_fetch", "JitFetch"))
        self.assertEqual(json.loads(params[4]), details)
        self.assertNotIn("streptococcosis", repr(params))  # the question's words are nowhere in the row

    def test_the_model_is_never_offered_the_tool(self):
        for role in ("cao", "coo", "cmo", "cto", "cso", "cos", "dr_aqua"):
            self.assertNotIn(exec_tools.JIT_TOOL_NAME, exec_tools.tool_names(role), role)
        self.assertNotIn(exec_tools.JIT_TOOL_NAME, [spec["name"] for spec in memory_tools.SPECS])

    def test_the_cso_endpoint_refuses_free_and_pro_so_its_upgrade_note_is_reachable_only_through_the_cao(self):
        for tier in ("free", "pro", "", None, "platinum"):
            self.assertIsNotNone(cso_api.tier_refusal(tier), repr(tier))
        for tier in ("enterprise", "consultation", "internal"):
            self.assertIsNone(cso_api.tier_refusal(tier), tier)



# ================================================================================================ READ-ONLY AND EPHEMERAL: nothing a fetched paper touches is ever written
WRITERS = (
    (vector_db, "upsert_chunks"),  # the library AND the executive-memory namespace both go through this one function
    (embeddings, "generate_embedding"),
    (embeddings, "generate_embeddings_batch"),
    (web_ingest, "ingest_to_rag"),
    (tech_literature_store, "upsert_vector"),
    (ingestion_audit_store, "record"),
    (ingestion_audit_store, "record_async"),
    (memory_tools, "save"),
    (memory_tools, "save_memory"),
)
class Tripwire:
    """Replaces every function in the repo that writes the library, a memory or the ingestion tables with one that RECORDS the call and raises, so a write can neither go unnoticed nor be swallowed."""

    def __init__(self):
        self.calls = []
        self.stack = contextlib.ExitStack()

    def _trap(self, module, name):
        label = f"{module.__name__}.{name}"

        def hit():
            self.calls.append(label)
            raise AssertionError(f"a JIT turn tried to write: {label}")

        if inspect.iscoroutinefunction(getattr(module, name)):
            async def tripped_async(*args, **kwargs):
                hit()

            return tripped_async

        def tripped(*args, **kwargs):
            hit()

        return tripped

    def __enter__(self):
        for module, name in WRITERS:
            self.stack.enter_context(mock.patch.object(module, name, self._trap(module, name)))
        return self

    def __exit__(self, *exc):
        self.stack.close()
        return False


class StaticReadOnlyTests(unittest.TestCase):
    """The two JIT modules and the tool do not even NAME a write path."""

    def imports_of(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names |= {f"{node.module}.{a.name}" if node.module else a.name for a in node.names}
        return names

    def test_the_two_jit_modules_import_nothing_that_writes(self):
        for name in ("jit_fetcher.py", "jit_context.py"):
            imports = self.imports_of(BACKEND_DIR / "app" / "orchestration" / name)
            for forbidden in ("memory_tools", "vector_db", "embeddings", "web_ingest", "tech_literature_store", "ingestion_audit_store", "memory.controller", "ingestion"):
                self.assertFalse([i for i in imports if forbidden in i], f"{name} imports {forbidden}")

    def test_the_two_jit_modules_never_call_a_write_function_by_name(self):
        for name in ("jit_fetcher.py", "jit_context.py"):
            code = (BACKEND_DIR / "app" / "orchestration" / name).read_text(encoding="utf-8")
            tree = ast.parse(code)
            called = {(n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")) for n in ast.walk(tree) if isinstance(n, ast.Call)}
            for write in ("upsert_chunks", "upsert_vector", "generate_embedding", "generate_embeddings_batch", "ingest_to_rag", "save_memory", "record_async", "embed_and_upsert", "build_chunks"):
                self.assertNotIn(write, called, f"{name} calls {write}")

    def test_the_only_sql_in_the_jit_flow_is_the_one_audit_insert(self):
        code = (BACKEND_DIR / "app" / "agents" / "exec_tools.py").read_text(encoding="utf-8")
        block = code[code.index("def _jit_audit_sync"): code.index("async def fetch_literature_on_demand")]
        self.assertEqual(len(re.findall(r"cur\.execute\(", block)), 1)
        self.assertIn('INSERT INTO "AdminAuditLog"', block)
        for jit_module in ("jit_fetcher.py", "jit_context.py"):
            self.assertNotRegex((BACKEND_DIR / "app" / "orchestration" / jit_module).read_text(encoding="utf-8"), r"(?i)\b(INSERT|UPDATE|DELETE)\s+(INTO|FROM)?\b")

    def test_save_memory_is_the_one_withheld_tool_and_the_constant_matches_the_real_name(self):
        self.assertEqual(jc.WITHHELD_TOOLS, frozenset({memory_tools.SAVE_TOOL}))
        self.assertEqual(jc.withheld_tools({"jit_papers": [{"title": "t"}]}), {"save_memory"})
        for none in ({"jit_papers": []}, {}, None, "x", 5):
            self.assertEqual(jc.withheld_tools(none), set(), repr(none))

    def test_the_prompt_tells_the_model_the_papers_are_transient_session_data_not_library_data(self):
        text = jc.format_jit_block([{"title": "A title", "summary": "A summary.", "published_date": "2023", "source": "PubMed", "relevance": 0.9}])
        for needle in ("TRANSIENT", "session data", "not part of Century Aqua's permanent library", "stored nothing", "save_memory", "approval", "Citation first", jc.MARKER):
            self.assertIn(needle, text, needle)



class SaveMemoryCall:
    """A model turn that wants to call save_memory (after it has been shown the papers)."""

    def __init__(self):
        self.id, self.name, self.type = "tu_1", "save_memory", "tool_use"
        self.input = {"title": "Oral vaccine for tilapia", "insight": "An oral vaccine protected tilapia in a challenge trial.", "context": "from the fetched paper"}


class Sequenced(ScriptedLlm):
    """A model that returns a list of replies in order (so it can ask for a tool, then answer)."""

    def __init__(self, replies):
        super().__init__("")
        self.replies = list(replies)

    async def _create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def tool_use_reply(block):
    return SimpleNamespace(content=[block], stop_reason="tool_use")


def text_reply(text):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn")


class FlowCase(Env):
    """The REAL CAO and CSO turns with the library search, the model and the audit row stubbed, the PubMed/Haiku pipeline stubbed, and every write function in the repo replaced by a tripwire."""

    def setUp(self):
        super().setUp()
        self.fetch_calls = []
        self.sql, self.params = [], []

        async def fake_fetch(query, domain, max_papers=3, **kw):
            self.fetch_calls.append((query, domain))
            return dict(GOOD)

        # Env replaces the audit writer with a recorder; here the REAL one runs, through a recording transaction, so the turn's SQL is what production would send.
        for patcher in (mock.patch.object(jit_fetcher, "fetch_papers", fake_fetch), mock.patch.object(db, "transaction", self._recording_transaction),
                        mock.patch.object(exec_tools, "_jit_audit", REAL_JIT_AUDIT)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _recording_transaction(self, *a, **k):
        sql, params_seen = self.sql, self.params

        class Cursor:
            def execute(self, statement, params=()):
                sql.append(statement)
                params_seen.append(params)

            def fetchone(self):
                return (1,)

        class Conn:
            def cursor(self):
                return Cursor()

        @contextlib.contextmanager
        def manager():
            yield Conn()

        return manager()

    @staticmethod
    async def _run_sync(function, *args, **kwargs):
        return function(*args, **kwargs)

    def cao_turn(self, tier="enterprise", scores=(0.31, 0.28, 0.22), replies=None):
        llm = Sequenced(replies) if replies is not None else ScriptedLlm(CAO_REPLY)
        library = mock.AsyncMock(side_effect=lambda system, agent, query, **k: (f"{system}\n\n{LIBRARY_BLOCK}", chunks(*scores)))
        base = mock.AsyncMock(return_value=("BASE PROMPT", []))
        with Tripwire() as wire, mock.patch.object(cao_agent, "_client", llm), mock.patch.object(cao_agent, "with_knowledge", library), mock.patch.object(cao_agent, "_build_system_prompt", base), \
                mock.patch.object(cao_agent.audit_module, "record_response", mock.AsyncMock(return_value=(1, None))), \
                mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", self._run_sync):
            result = run(cao_agent.get_cao_result(QUERY, None, use_rag=True, audit=True, user_id="u1", memory=True, user_tier=tier))
        return result, llm, wire



class EphemeralFlowTests(FlowCase):
    def test_a_real_cao_turn_that_fetches_papers_writes_nothing_to_the_library_or_to_memory(self):
        result, llm, wire = self.cao_turn()
        self.assertEqual(self.fetch_calls, [(QUERY, "aquaculture_general")])  # the fetch really ran...
        self.assertIn(jc.MARKER, llm.system())  # ...the papers really reached the model...
        self.assertIn("Oral vaccination of tilapia against Streptococcus agalactiae (2023, PubMed)", result.sources)
        self.assertEqual(wire.calls, [])  # ...and no write function was called, not even one that would have been caught and swallowed

    def writes(self):
        """Every INSERT, UPDATE or DELETE the turn ran, as (table, statement)."""
        found = []
        for statement in self.sql:
            match = re.match(r'\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"?(\w+)"?', statement, re.IGNORECASE)
            if match:
                found.append((match.group(1), statement))
        return found

    def jit_rows(self):
        return [p for p in self.params if "jit_fetch" in repr(p)]

    def test_the_turns_only_writes_go_to_the_audit_log_and_exactly_one_of_them_is_the_jit_row(self):
        self.cao_turn()
        self.assertEqual({table for table, _ in self.writes()} - {"AdminAuditLog"}, set())  # no ExecutiveMemory, IngestionAudit, IngestedSource, TechLiterature...
        self.assertEqual(len(self.jit_rows()), 1)
        self.assertEqual(json.loads(self.jit_rows()[0][4])["query_hash"], jit_fetcher.query_hash(QUERY))

    def test_save_memory_is_not_offered_on_a_turn_that_carries_papers_but_is_on_a_turn_that_does_not(self):
        _, llm, _ = self.cao_turn()  # weak library: papers fetched
        offered = [t["name"] for t in llm.calls[0]["tools"]]
        self.assertNotIn("save_memory", offered)
        self.assertIn("search_memory", offered)  # reading memory is still allowed
        _, llm, _ = self.cao_turn(scores=(0.72, 0.69, 0.65))  # strong library: no papers
        self.assertIn("save_memory", [t["name"] for t in llm.calls[0]["tools"]])

    def test_a_save_memory_call_the_model_makes_anyway_is_refused_and_nothing_is_written(self):
        result, llm, wire = self.cao_turn(replies=[tool_use_reply(SaveMemoryCall()), text_reply(CAO_REPLY)])
        self.assertEqual(wire.calls, [])
        told = llm.calls[1]["messages"][-1]["content"][0]  # what the model was told about its call
        self.assertTrue(told["is_error"])
        self.assertIn("switched off", told["content"])
        self.assertTrue(result.reply)  # and the answer was still given

    def test_control_without_papers_the_same_call_is_not_refused_by_the_jit_hold(self):
        """On a turn WITHOUT papers the call is offered and routed on (to the memory controller, which the tripwire then catches), so a quiet tripwire above means 'refused', not 'broken'."""
        _, llm, wire = self.cao_turn(scores=(0.72, 0.69, 0.65), replies=[tool_use_reply(SaveMemoryCall()), text_reply(CAO_REPLY)])
        self.assertIn("save_memory", [t["name"] for t in llm.calls[0]["tools"]])
        told = llm.calls[1]["messages"][-1]["content"][0]["content"]
        self.assertNotIn("switched off for this request", told)  # not the orchestration-style refusal the JIT hold uses

    def test_the_papers_are_in_one_turns_prompt_only_never_in_the_next_turns(self):
        _, first, _ = self.cao_turn()
        self.assertIn(jc.MARKER, first.system())
        _, second, _ = self.cao_turn(scores=(0.72, 0.69, 0.65))
        self.assertNotIn(jc.MARKER, second.system())
        self.assertNotIn("An oral vaccine protected tilapia", second.system())

    def test_a_cso_turn_writes_nothing_and_does_not_offer_save_memory_while_it_carries_papers(self):
        llm = ScriptedLlm(CSO_REPLY)
        library = mock.AsyncMock(side_effect=lambda system, agent, query, **k: (f"{system}\n\n{LIBRARY_BLOCK}", chunks(0.31, 0.28, 0.22)))
        base = mock.AsyncMock(return_value=("BASE PROMPT", []))
        with Tripwire() as wire, mock.patch.object(cso_agent, "_client", llm), mock.patch.object(cso_agent, "with_knowledge", library), mock.patch.object(cso_agent, "_build_system_prompt", base), \
                mock.patch.object(cso_agent.audit_module, "record_response", mock.AsyncMock(return_value=(7, None))), mock.patch.object(db, "is_configured", return_value=True), \
                mock.patch.object(db, "run", self._run_sync):
            result = run(cso_agent.get_cso_result(QUERY, use_rag=True, user_id="u1", memory=True, user_tier="enterprise"))
        self.assertEqual(self.fetch_calls, [(QUERY, "fish_health")])
        self.assertIn(jc.MARKER, llm.system())
        self.assertEqual(wire.calls, [])
        self.assertNotIn("save_memory", [t["name"] for t in llm.calls[0].get("tools", [])])
        self.assertEqual({table for table, _ in self.writes()} - {"AdminAuditLog"}, set())
        self.assertEqual(len(self.jit_rows()), 1)
        self.assertTrue(result.reply)

    def test_a_cso_save_memory_call_made_anyway_on_a_turn_with_papers_is_refused_by_the_handler(self):
        """The second lock: save_memory is not offered, but if the model names it anyway the CSO's handler refuses it and nothing is written."""
        llm = Sequenced([tool_use_reply(SaveMemoryCall()), text_reply(CSO_REPLY)])
        library = mock.AsyncMock(side_effect=lambda system, agent, query, **k: (f"{system}\n\n{LIBRARY_BLOCK}", chunks(0.31, 0.28, 0.22)))
        base = mock.AsyncMock(return_value=("BASE PROMPT", []))
        with Tripwire() as wire, mock.patch.object(cso_agent, "_client", llm), mock.patch.object(cso_agent, "with_knowledge", library), mock.patch.object(cso_agent, "_build_system_prompt", base), \
                mock.patch.object(cso_agent.audit_module, "record_response", mock.AsyncMock(return_value=(7, None))), mock.patch.object(db, "is_configured", return_value=True), \
                mock.patch.object(db, "run", self._run_sync):
            result = run(cso_agent.get_cso_result(QUERY, use_rag=True, user_id="u1", memory=True, user_tier="enterprise"))
        self.assertEqual(wire.calls, [])
        told = llm.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(told["is_error"])
        self.assertIn("switched off", told["content"])
        self.assertTrue(result.reply)

    def test_the_free_tier_turn_writes_nothing_either(self):
        result, llm, wire = self.cao_turn(tier="free")
        self.assertEqual((wire.calls, self.fetch_calls, self.jit_rows()), ([], [], []))  # no fetch, so no JIT audit row either
        self.assertEqual({table for table, _ in self.writes()} - {"AdminAuditLog"}, set())
        self.assertIn("Pro plan or higher", llm.system())


if __name__ == "__main__":
    unittest.main()

