"""
ENGINE / DOMAIN PLUGIN: the plugin loader, the moved aquaculture content, and the engine's portability.

* The prompt text that moved to domains/aquaculture/prompts/*.md loads back byte for byte (the same sha-256 as the Python strings had), and the prompt modules still build the same full prompts.
* tools.yaml produces exactly the tool specs the code used to build; the JIT scope and the RAG namespace come from the plugin's YAML.
* engine/ holds no aquaculture wording, and imports nothing from app/ or domains/.
* A bad or hostile domain name cannot escape backend/domains/.
"""

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from engine import plugin  # noqa: E402

# sha-256 (first 16 hex) and length of each full prompt as it was BEFORE the move (recorded from origin/main).
BEFORE = {"cao": "b82ee007b287594c:21836", "coo": "112282631ac20b7a:25880", "cos": "35c359fc987cbe14:10588", "cso": "fded2d84e1722182:16761", "cto": "a64d627d53ac1923:25066"}
AQUA_WORDS = re.compile(r"(?i)aquacult|tilapia|shrimp|\bfish|hatcher|century aqua|deepaqua|pond|\bfarm")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] + f":{len(text)}"


class PromptFormatTests(unittest.TestCase):
    def test_sections_round_trip(self):
        sections = {"main": "line one\n\nline three", "extra": "x"}
        self.assertEqual(plugin.parse_sections(plugin.render_sections(sections, "# header\n\n")), sections)

    def test_a_file_with_no_marker_is_one_main_section(self):
        self.assertEqual(plugin.parse_sections("just text\n"), {"main": "just text\n"})

    def test_a_repeated_section_is_an_error(self):
        with self.assertRaises(plugin.DomainError):
            plugin.parse_sections("<!-- section: a -->\nx\n<!-- section: a -->\ny\n")

    def test_crlf_and_lf_files_load_the_same_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, newline in (("lf.md", "\n"), ("crlf.md", "\r\n")):
                with open(Path(tmp) / name, "w", encoding="utf-8", newline="") as handle:
                    handle.write(f"# h{newline}<!-- section: main -->{newline}a{newline}b{newline}")
            prompts = plugin.load_prompts(Path(tmp))
            self.assertEqual(prompts["lf"].get("main"), prompts["crlf"].get("main"))
            self.assertEqual(prompts["lf"].get("main"), "a\nb")

    def test_a_missing_section_names_what_exists(self):
        with self.assertRaisesRegex(plugin.DomainError, "main"):
            plugin.Prompt("p", {"main": "x"}).get("nope")


class AquacultureContentMovedIntactTests(unittest.TestCase):
    def test_the_full_prompts_are_byte_identical_to_before_the_move(self):
        from app.prompts import cao_prompt, coo_prompt, cos_prompt, cso_prompt, cto_prompt

        built = {"cao": cao_prompt.CAO_SYSTEM_PROMPT, "coo": coo_prompt.COO_SYSTEM_PROMPT, "cos": cos_prompt.COS_SYSTEM_PROMPT, "cso": cso_prompt.CSO_SYSTEM_PROMPT, "cto": cto_prompt.CTO_SYSTEM_PROMPT}
        for agent, expected in BEFORE.items():
            self.assertEqual(digest(built[agent]), expected, agent)

    def test_every_prompt_file_the_code_loads_exists_and_has_its_sections(self):
        wanted = {"cao": {"main"}, "coo": {"main"}, "cto": {"critical_rules", "main", "reasoning"}, "cos": {"framing", "main"},
                  "cso": {"role", "science", "format", "engineering_redirect"}, "dr_aqua": {"main", "airlock_suffix"}}
        prompts = plugin.load_prompts(plugin.domain_path("aquaculture") / "prompts")
        for name, sections in wanted.items():
            self.assertTrue(sections <= set(prompts[name].sections), name)

    def test_the_tool_specs_are_the_ones_the_code_built(self):
        from app.agents import exec_tools

        self.assertEqual(exec_tools.tool_names("cao"), ["read_farm_records", "read_knowledge_base", "diagnose_recommendation", "submit_plan_for_approval", "save_memory", "search_memory"])
        farm = next(s for s in exec_tools.SPECS["coo"] if s["name"] == "read_farm_records")
        self.assertEqual(farm["input_schema"]["properties"]["kind"]["enum"], ["inventory", "cost"])
        self.assertIn("(inventory, cost)", farm["description"])
        self.assertEqual(exec_tools.JIT_TOOL_SPEC["input_schema"]["required"], ["query", "domain"])

    def test_the_jit_scope_and_the_rag_namespace_come_from_the_plugin(self):
        from app.orchestration import jit_context, jit_fetcher
        from app.rag import knowledge_retriever

        self.assertEqual(jit_fetcher.pubmed_scope("fish_health"), "(fish OR aquaculture OR shrimp OR shellfish OR aquatic)")
        self.assertEqual(jit_fetcher.pubmed_scope("aquaculture_general"), "(aquaculture OR fish OR fisheries OR shrimp OR shellfish)")
        self.assertEqual(jit_fetcher.ARXIV_DOMAINS, ("aquaculture_technology",))
        self.assertEqual(jit_context.DOMAIN_BY_AGENT, {"cao": "aquaculture_general", "cso": "fish_health"})
        self.assertEqual(knowledge_retriever.KNOWLEDGE_NAMESPACE, "knowledge_base")

    def test_the_aquaculture_plugin_loads_and_its_tiers_match_the_codes_ladder(self):
        from app.shared.constants import TIERS

        loaded = plugin.load_domain("aquaculture")
        self.assertEqual(tuple(loaded.tiers), TIERS)
        self.assertEqual(loaded.config["budget"]["jit_daily_usd"], 2.0)


class MovedPromptsKeepTheirGuardsTests(unittest.TestCase):
    """The prompt wording moved from app/prompts/*.py to domains/<d>/prompts/*.md. Two guards only knew the old path; this pins that both know the new one."""

    MD = "backend/domains/aquaculture/prompts/cao.md"
    PY = "backend/app/prompts/cao_prompt.py"

    def test_the_small_change_allow_list_treats_a_plugin_prompt_as_prompt_wording(self):
        from app.agents import safe_to_implement

        self.assertEqual(safe_to_implement.kind_of(self.MD), "prompt wording")
        self.assertEqual(safe_to_implement.kind_of(self.PY), "prompt wording")
        self.assertIsNone(safe_to_implement.kind_of("backend/domains/aquaculture/tools/tools.yaml"), "only prompt files are on the list, not the tool definitions")
        self.assertIsNone(safe_to_implement.kind_of("backend/domains/aquaculture/prompts/../../../.env"))

    def test_the_refused_wording_check_runs_on_a_plugin_prompt(self):
        from app.agents import plan_checks

        refused = plan_checks.REFUSED_WORDING[0]
        text = f"You are an agent. Please keep {refused} in view."
        problems = plan_checks._file_problems(self.MD, text, None)
        self.assertTrue(any(refused in p and "refused" in p for p in problems), problems)
        self.assertTrue(any(refused in p for p in plan_checks._file_problems(self.PY, f'X = "{text}"', None)), "the old path is still checked")
        self.assertEqual(plan_checks._file_problems("docs/notes.md", text, None), [], "an ordinary document is not held to the prompt wording rule")
        self.assertEqual(plan_checks._file_problems(self.MD, "You are an agent. Answer plainly.", None), [])
        self.assertIn("no wording the real model has refused", plan_checks._what_ran(self.MD, False))


class PluginLoaderSafetyTests(unittest.TestCase):
    def test_a_hostile_domain_name_is_refused(self):
        for bad in ("../app", "..\\app", "a/b", "A", "x" * 100, "1abc", "a b", "a.b"):
            with self.assertRaises(plugin.DomainError, msg=bad):
                plugin.domain_name(bad)

    def test_an_unknown_domain_says_what_is_available(self):
        with self.assertRaisesRegex(plugin.DomainError, "aquaculture"):
            plugin.domain_path("no_such_domain")

    def test_the_environment_variable_picks_the_domain(self):
        old = os.environ.pop("DOMAIN", None)
        try:
            self.assertEqual(plugin.domain_name(), "aquaculture")
            os.environ["DOMAIN"] = "ironwall_mock"
            self.assertEqual(plugin.domain_name(), "ironwall_mock")
        finally:
            os.environ.pop("DOMAIN", None)
            if old is not None:
                os.environ["DOMAIN"] = old

    def test_config_validation_names_the_problem(self):
        good = {"name": "x", "domains": ["a"], "tiers": ["free"], "budget": {"daily_usd": 1}}
        plugin.validate_config(good)
        for key in ("name", "domains", "tiers", "budget"):
            with self.assertRaisesRegex(plugin.DomainError, key):
                plugin.validate_config({k: v for k, v in good.items() if k != key})
        for bad in ({**good, "tiers": []}, {**good, "tiers": ["a", "a"]}, {**good, "budget": {"daily_usd": -1}}, {**good, "budget": {"daily_usd": True}}, {**good, "budget": {}}):
            with self.assertRaises(plugin.DomainError):
                plugin.validate_config(bad)

    def test_a_tool_role_that_lists_an_undefined_tool_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tools.yaml"
            path.write_text("tools:\n  a: {description: x}\nroles:\n  r: [a, missing]\n", encoding="utf-8")
            with self.assertRaisesRegex(plugin.DomainError, "missing"):
                plugin.load_tools(path)

    def test_malformed_yaml_names_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.yaml"
            path.write_text("a: [unclosed\n", encoding="utf-8")
            with self.assertRaisesRegex(plugin.DomainError, "bad.yaml"):
                plugin.load_yaml(path)


class EngineIsDomainAgnosticTests(unittest.TestCase):
    def engine_files(self):
        return sorted((BACKEND_DIR / "engine").rglob("*.py"))

    def test_the_engine_has_no_aquaculture_wording_except_the_default_domain_name(self):
        offenders = []
        for path in self.engine_files():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if AQUA_WORDS.search(line):
                    offenders.append(f"{path.relative_to(BACKEND_DIR)}:{number}: {line.strip()[:90]}")
        # the ONE allowed line: the name of the default domain (aquaculture is the default behaviour)
        self.assertEqual([o.split(": ", 1)[1] for o in offenders], ['DEFAULT_DOMAIN = "aquaculture"'], offenders)

    def test_the_engine_imports_nothing_from_the_host_or_a_domain_except_the_handler_loader(self):
        offenders = []
        for path in self.engine_files():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.match(r"^\s*(from|import)\s+(app|domains)\b", line):
                    offenders.append(f"{path.relative_to(BACKEND_DIR)}:{number}")
        self.assertEqual(offenders, [])
        system_source = (BACKEND_DIR / "engine" / "system.py").read_text(encoding="utf-8")
        self.assertIn('importlib.import_module(f"domains.{plugin.name}.tools.tool_handlers.{module}")', system_source)  # the only way the engine reaches a domain's code: a name from its tools.yaml

    def test_the_engine_imports_without_the_app_package(self):
        code = "import sys; sys.modules['app'] = None; import engine.orchestration, engine.memory, engine.immune, engine.governance, engine.retrieval, engine.jit, engine.constitutional; print('ok')"
        done = subprocess.run([sys.executable, "-c", code], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.strip(), "ok", done.stderr[-300:])


if __name__ == "__main__":
    unittest.main()

