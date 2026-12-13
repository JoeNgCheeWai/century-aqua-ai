"""
The CTO's hotfix tools (Step 2 of the Emergency Response Team): propose_hotfix and run_sandbox_tests in app/agents/cto_emergency_tools.py, with their halves hotfix_support.py (pure), hotfix_io.py (files and
the child process) and sandbox_runner.py (the guard inside the child).

    cd backend; python -m unittest tests.test_cto_hotfix_tools

No network, no real database, and NOTHING is written to the real backend/emergency_fixes/ or the real code: every test runs against a MINIATURE REPOSITORY built in a temporary directory
(<tmp>/repo/backend/{app,tests,scripts}) that hotfix_io is pointed at. The database is a fake that records every statement. The sandbox tests start REAL child processes (python -I sandbox_runner.py), so the
isolation is proven for real, not mocked: a hostile test module tries the network, a write outside, a read of .env, a subprocess and a secret in the environment, and every attempt must be refused.
Groups: 1. support (paths, patch, secrets, report, test mapping, output parsing)  2. propose_hotfix  3. run_sandbox_tests  4. isolation  5. the CTO loop.
What these tests cannot show: how a kernel-level escape (ctypes, a C extension) behaves; the guard is in the interpreter, which sandbox_runner.py says plainly.
"""

import asyncio
import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import textwrap
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cto_agent  # noqa: E402
from app.agents import cto_emergency_tools as et  # noqa: E402
from app.agents import hotfix_io as hio  # noqa: E402
from app.agents import hotfix_support as hs  # noqa: E402
from app.governance import db  # noqa: E402
from tests.test_cto_reads_before_writing import ScriptedClient, answer, text_reply  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
NAIVE_NOW = NOW.replace(tzinfo=None)
FAKE_KEY = "sk-" + "Ab3dE6gH" + "9jK2mN5p" + "Q8sT1vX4" + "Zk4Wq8Rt" + "2Yx7Lp3M"  # built from pieces so no whole key is in this file
TARGET = "backend/app/agents/widget.py"
WIDGET = 'def greet(name):\n    return "helo " + name\n\n\ndef bye(name):\n    return "bye " + name\n'
GOOD_PATCH = f'--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,2 +1,2 @@\n def greet(name):\n-    return "helo " + name\n+    return "hello " + name\n'
TEST_WIDGET = 'import unittest\nfrom app.agents import widget\n\n\nclass T(unittest.TestCase):\n    def test_greet(self):\n        self.assertEqual(widget.greet("x"), "hello x")\n\n    def test_bye(self):\n        self.assertEqual(widget.bye("x"), "bye x")\n'


def run(coro):
    return asyncio.run(coro)


class FakeAdminDB:
    """AdminAuditLog as a dict: SELECT by id (the incident check) and INSERT (every audit row). Records every statement."""

    def __init__(self, incidents=None, fail_insert=False, fail_select=False, configured=True):
        self.rows, self.statements, self.next_id = dict(incidents or {}), [], 5000
        self.fail_insert, self.fail_select, self.configured = fail_insert, fail_select, configured
        self.inserted = []

    @contextmanager
    def transaction(self, *args, **kwargs):
        fake = self

        class Cursor:
            description = None
            result = []

            def execute(self, sql, params=()):
                params = list(params)
                fake.statements.append((sql, params))
                if sql.startswith('INSERT INTO "AdminAuditLog"'):
                    if fake.fail_insert:
                        raise RuntimeError("audit table down")
                    fake.next_id += 1
                    row = {"id": fake.next_id, "actorId": params[0], "action": params[1], "targetType": params[2], "targetId": params[3], "details": json.loads(params[4])}
                    fake.inserted.append(row)
                    self.description, self.result = [("id",)], [(fake.next_id,)]
                elif sql.startswith('SELECT "id","actorId","action"'):
                    if fake.fail_select:
                        raise RuntimeError("select down")
                    row = fake.rows.get(params[0])
                    names = ["id", "actorId", "action", "targetType", "targetId", "details", "timestamp"]
                    self.description, self.result = [(n,) for n in names], ([tuple(row[n] for n in names)] if row else [])

            def fetchone(self):
                return self.result[0]

            def fetchall(self):
                return self.result

        yield SimpleNamespace(cursor=lambda: Cursor())

    def patchers(self):
        return [mock.patch.object(db, "transaction", self.transaction), mock.patch.object(db, "is_configured", return_value=self.configured)]

    def audits(self, action):
        return [r for r in self.inserted if r["action"] == action]


def incident_row(number=22820, action="cto_emergency_fetch", hours_ago=1):
    return {"id": number, "actorId": "ai_cto", "action": action, "targetType": "EmergencyFetch", "targetId": "agent_audit", "timestamp": NAIVE_NOW - timedelta(hours=hours_ago),
            "details": {"data_type": "agent_audit", "filters": {"agent": "coo"}, "time_range_hours": 24, "outcome": "ok", "returned": 13, "total_matching": 13}}


class MiniRepo:
    """
    A miniature repository in a temp directory: <tmp>/repo/backend/{app/agents, tests, scripts} with a tiny ``widget`` module and its test, plus a .env that must never leak. hotfix_io is pointed at it
    (repo_dir, fixes_dir); the TRUSTED sandbox_runner.py is the real one. Real ``__init__.py`` files make ``from app.agents import widget`` work in the child.
    """

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hotfix_test_"))
        self.repo = self.tmp / "repo"
        backend = self.repo / "backend"
        for folder in ("app/agents", "app/governance", "tests", "scripts"):
            (backend / folder).mkdir(parents=True)
        for init in ("app/__init__.py", "app/agents/__init__.py", "app/governance/__init__.py", "tests/__init__.py"):
            (backend / init).write_text("", encoding="utf-8")
        (backend / "app/agents/widget.py").write_bytes(WIDGET.encode())
        (backend / "app/agents/other.py").write_bytes(b"def f():\n    return 1\n")
        (backend / "app/agents/standalone.py").write_bytes(b"VALUE = 1\n")  # no test covers it
        (backend / "app/governance/audit.py").write_bytes(b"x = 1\n")
        (backend / "tests/test_widget.py").write_bytes(TEST_WIDGET.encode())
        (backend / "tests/test_other.py").write_bytes(b"import unittest\nfrom app.agents import other\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(other.f(), 1)\n")
        (backend / ".env").write_text("OPENAI_API_KEY=REAL-LOOKING-SECRET-IN-ENV\n", encoding="utf-8")
        (backend / ".env.example").write_text("OPENAI_API_KEY=\n", encoding="utf-8")
        self.fixes = backend / "emergency_fixes"
        self.patchers = [mock.patch.object(hio, "repo_dir", lambda: self.repo), mock.patch.object(hio, "fixes_dir", lambda: self.fixes)]

    def start(self):
        for p in self.patchers:
            p.start()
        return self

    def stop(self):
        for p in self.patchers:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def real(self, rel):
        return self.repo / rel

    def fixes_listing(self):
        return sorted(p.name for p in self.fixes.iterdir()) if self.fixes.exists() else []


class HotfixTestCase(unittest.TestCase):
    """A mini repository, a fake AdminAuditLog holding recent and stale incidents, and helpers to call the tools."""

    def setUp(self):
        self.repo = MiniRepo().start()
        self.addCleanup(self.repo.stop)
        self.db = FakeAdminDB({22820: incident_row(22820), 22821: incident_row(22821, action="agent_kill"), 22822: incident_row(22822, hours_ago=200)})
        for p in self.db.patchers():
            p.start()
            self.addCleanup(p.stop)

    def propose(self, **overrides):
        args = {"incident_id": "22820", "fix_description": "Fix the greeting typo.", "affected_files": [TARGET], "patch_content": GOOD_PATCH, "root_cause": "A typo in greet().", "now": NOW}
        args.update(overrides)
        return run(et.propose_hotfix(**args))

    def sandbox(self, **overrides):
        args = {"incident_id": "22820", "test_scope": "affected", "now": NOW}
        args.update(overrides)
        return run(et.run_sandbox_tests(**args))

    def real_text(self, rel=TARGET):
        return self.repo.real(rel).read_bytes().decode()


class SupportTests(unittest.TestCase):
    def test_allowed_paths_are_python_files_under_app_or_scripts(self):
        for path in ("backend/app/agents/cto_agent.py", "backend/app/rag/web_ingest.py", "backend/scripts/scan_dependencies.py", "app/agents/cto_agent.py", "scripts/audit_secrets.py"):
            self.assertTrue(hs.check_fix_path(path).startswith("backend/"), path)

    def test_core_infrastructure_and_everything_else_is_refused(self):
        refused = ("backend/app/orchestration/chief_of_staff.py", "backend/app/orchestration/memory_controller.py", "backend/app/orchestration/agent_registry.py", "backend/app/memory/controller.py",
                   "backend/app/governance/audit.py", "backend/app/governance/immune_guardrails.py", "backend/app/governance/kill_switch.py", "backend/app/agents/tools.py", "backend/app/agents/registry.py",
                   "backend/app/agents/cto_emergency_tools.py", "backend/app/agents/hotfix_support.py", "backend/app/agents/sandbox_runner.py", "backend/app/main.py", "backend/app/api/security.py",
                   "backend/app/api/authorization.py", "backend/app/api/admin/agents/kill.py", "backend/tests/test_x.py", "backend/.env", "backend/app/.env", "backend/app/secret_key.pem",
                   "frontend/src/app/page.tsx", "render.yaml", ".github/workflows/x.py", "backend/Dockerfile", "backend/requirements.txt", "backend/app/data.json", "backend/emergency_fixes/1_patch.diff",
                   "backend/app/../../etc/passwd", "/etc/passwd", "C:/Windows/x.py", "backend\\app\\x.py", "", None, 5, "backend/app/agents/CTO_EMERGENCY_TOOLS.PY")
        for path in refused:
            with self.subTest(path=path), self.assertRaises(hs.HotfixError):
                hs.check_fix_path(path)

    def test_affected_files_must_be_a_short_non_empty_list_and_may_carry_reasons(self):
        self.assertEqual(hs.clean_affected([{"path": "app/a.py", "reason": "typo"}, "backend/app/a.py", "app/b.py"]), [("backend/app/a.py", "typo"), ("backend/app/b.py", "")])
        for bad in ([], None, "backend/app/a.py", {}, [f"backend/app/f{i}.py" for i in range(hs.MAX_FILES + 1)]):
            with self.subTest(bad=str(bad)[:30]), self.assertRaises(hs.HotfixError):
                hs.clean_affected(bad)

    def test_secrets_are_found_by_the_shared_redactor_and_the_extra_patterns(self):
        for text in (f"k = '{FAKE_KEY}'", "k = 'sk-" + "a" * 24 + "'", "Authorization: Bearer " + "A" * 30, "postgres://admin:realpass1@db.internal.corp/app", "ghp_" + "B" * 30,
                     "AKIA" + "ABCD1234EFGH5678", "-----BEGIN RSA PRIVATE KEY-----", "npg_" + "Zk4Wq8Rt2Yx7"):
            with self.subTest(text=text[:20]):
                self.assertTrue(hs.contains_secret(text))
        for text in ("x = 1", "postgres://user:password@localhost/db", "url = 'postgres://u:${PW}@h/db'", "the sky is blue", None, 5):
            self.assertFalse(hs.contains_secret(text), str(text))
        self.assertNotIn("a" * 24, hs.redact("k = 'sk-" + "a" * 24 + "'"))

    def test_a_patch_is_placed_by_its_context_not_its_line_numbers(self):
        wrong_numbers = f'--- a/{TARGET}\n+++ b/{TARGET}\n@@ -99,9 +99,9 @@\n def bye(name):\n-    return "bye " + name\n+    return "goodbye " + name\n'
        out = hs.apply_patch(wrong_numbers, {TARGET: WIDGET}, [TARGET])
        self.assertIn('"goodbye "', out[TARGET])
        self.assertEqual(out[TARGET].count("bye "), 1)

    def test_a_patch_that_does_not_fit_is_refused_and_says_so(self):
        bad = f'--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1 +1 @@\n-this line is not in the file\n+x = 1\n'
        with self.assertRaises(hs.HotfixError) as caught:
            hs.apply_patch(bad, {TARGET: WIDGET}, [TARGET])
        self.assertIn("does not match the file", str(caught.exception))

    def test_a_patch_that_would_not_compile_is_refused(self):
        broken = f'--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,2 +1,2 @@\n def greet(name):\n-    return "helo " + name\n+    return ("hello " + name\n'
        with self.assertRaises(hs.HotfixError) as caught:
            hs.apply_patch(broken, {TARGET: WIDGET}, [TARGET])
        self.assertIn("would not compile", str(caught.exception))

    def test_only_a_plain_modification_of_existing_files_is_accepted(self):
        cases = {"new file": "--- /dev/null\n+++ b/backend/app/new.py\n@@ -0,0 +1 @@\n+x = 1\n", "delete": f"--- a/{TARGET}\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n",
                 "rename": "rename from backend/app/a.py\nrename to backend/app/b.py\n", "mode": "old mode 100644\nnew mode 100755\n", "binary": "GIT binary patch\nliteral 0\n",
                 "renamed headers": f"--- a/{TARGET}\n+++ b/backend/app/agents/other.py\n@@ -1 +1 @@\n-x\n+y\n", "no change": f"--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1 +1 @@\n def greet(name):\n",
                 "prose": "please change helo to hello", "empty": "   ", "hunk first": "@@ -1 +1 @@\n-x\n+y\n"}
        for name, patch in cases.items():
            with self.subTest(name=name), self.assertRaises(hs.HotfixError):
                hs.apply_patch(patch, {TARGET: WIDGET}, [TARGET])

    def test_the_patch_and_the_declared_files_must_agree(self):
        with self.assertRaises(hs.HotfixError) as caught:
            hs.apply_patch(GOOD_PATCH, {TARGET: WIDGET}, [TARGET, "backend/app/agents/other.py"])
        self.assertIn("does not change", str(caught.exception))
        with self.assertRaises(hs.HotfixError) as caught:
            hs.apply_patch(GOOD_PATCH, {TARGET: WIDGET}, ["backend/app/agents/other.py"])
        self.assertIn("also changes", str(caught.exception))


class SupportMoreTests(unittest.TestCase):
    def test_a_file_with_windows_line_endings_is_patched_and_keeps_them(self):
        crlf = WIDGET.replace("\n", "\r\n")
        out = hs.apply_patch(GOOD_PATCH, {TARGET: crlf}, [TARGET])[TARGET]
        self.assertIn("hello", out)
        self.assertEqual(out.count("\r\n"), crlf.count("\r\n"))

    def test_the_canonical_diff_applies_back_to_the_same_result_and_has_exact_headers(self):
        patched = hs.apply_patch(GOOD_PATCH, {TARGET: WIDGET}, [TARGET])
        canonical = hs.canonical_diff({TARGET: WIDGET}, patched)
        self.assertTrue(canonical.startswith(f"diff --git a/{TARGET} b/{TARGET}\n--- a/{TARGET}\n+++ b/{TARGET}\n@@ "))
        self.assertEqual(hs.apply_patch(canonical, {TARGET: WIDGET}, [TARGET]), patched)

    def test_code_that_could_escape_the_sandbox_is_found_only_when_ADDED(self):
        self.assertEqual(hs.scan_added_code({TARGET: "import subprocess\nx = 2\n"}, {TARGET: "import subprocess\nx = 1\n"}), [])  # it was already there: not the hotfix's doing
        for line in ("import ctypes", "os.system('x')", "import subprocess", "eval(code)", "__import__('os')", "getattr(os, 'sys' + 'tem')", "import importlib", "sys.modules['x']"):
            self.assertTrue(hs.scan_added_code({TARGET: "x = 1\n" + line + "\n"}, {TARGET: "x = 1\n"}), line)
        self.assertEqual(hs.scan_added_code({TARGET: "x = 1\nopen(path, 'w').write(s)\nimport json\n"}, {TARGET: "x = 1\n"}), [])  # ordinary code is not blocked here: the guard handles writes

    def test_test_modules_are_named_ones_first_then_importers_up_to_the_cap(self):
        names = ["test_widget.py", "test_widget_extra.py", "test_other.py", "conftest.py", "helper.py"] + [f"test_user{i:02}.py" for i in range(20)]
        texts = {n: "from app.agents import widget\n" for n in names if n.startswith("test_user")}
        modules, capped = hs.test_modules_for([TARGET], names, texts)
        self.assertEqual(modules[:2], ["tests.test_widget", "tests.test_widget_extra"])
        self.assertEqual((len(modules), capped), (hs.MAX_TEST_MODULES, True))
        self.assertEqual(hs.test_modules_for([TARGET], names), (["tests.test_widget", "tests.test_widget_extra"], False))
        self.assertEqual(hs.test_modules_for(["backend/app/agents/standalone.py"], names), ([], False))

    def test_test_output_is_parsed_and_an_unparsed_run_is_never_zero_failures(self):
        self.assertEqual(hs.parse_test_output("..\nRan 12 tests in 0.5s\n\nOK (skipped=2)\n")["passed"], 10)
        parsed = hs.parse_test_output("FAIL: test_a (x.T)\nERROR: test_b (x.T)\nRan 12 tests in 0.5s\n\nFAILED (failures=2, errors=1, skipped=1)\n")
        self.assertEqual((parsed["total"], parsed["passed"], parsed["failed"], parsed["errors"], parsed["skipped"], parsed["failing"]), (12, 8, 2, 1, 1, ["test_a", "test_b"]))
        for crashed in ("Traceback (most recent call last):\n  boom", "", None):
            self.assertFalse(hs.parse_test_output(crashed)["parsed"])

    def test_output_summaries_are_bounded_redacted_and_keep_the_tail(self):
        summary = hs.summarise_output("start\n" + "x" * 5000 + f"\nkey {FAKE_KEY}\nFAILED (failures=1)")
        self.assertLessEqual(len(summary), 2000)
        self.assertTrue(summary.endswith("FAILED (failures=1)"))
        self.assertNotIn(FAKE_KEY, summary)
        self.assertIn("cut", summary)

    def test_the_report_has_all_six_sections_in_order_and_the_incident_summary_comes_from_the_audit_row(self):
        report = hs.build_report(incident_row(), "Fix the typo.", [(TARGET, "the typo is here")], {TARGET: (1, 1)}, root_cause="A typo.", test_modules=["tests.test_widget"], patch_path="backend/emergency_fixes/22820_patch.diff",
                                 diff_sha="abc123", created="2026-12-13 12:00 UTC")
        self.assertEqual(hs.report_has_all_sections(report), [])
        headings = re.findall(r"(?m)^## (.+)$", report)
        self.assertEqual(headings, list(hs.REPORT_SECTIONS))
        for needle in ("#22820", "cto_emergency_fetch", "`agent_audit`", "13 matching record", "pending_review", "A typo.", "the typo is here", "(+1 / -1)", "tests.test_widget", "git apply -R"):
            self.assertIn(needle, report)

    def test_a_missing_test_plan_and_rollback_plan_are_generated_and_a_missing_section_is_detected(self):
        report = hs.build_report(incident_row(), "x", [(TARGET, "")], {}, patch_path="p.diff")
        self.assertIn("run_sandbox_tests", report.split("## Test Plan")[1].split("## Rollback Plan")[0])
        self.assertIn("Nothing is deployed", report.split("## Rollback Plan")[1])
        self.assertEqual(hs.report_has_all_sections(report.replace("## Rollback Plan", "## Something else")), ["Rollback Plan"])
        self.assertEqual(hs.report_has_all_sections(""), list(hs.REPORT_SECTIONS))

    def test_text_the_model_wrote_cannot_forge_a_section_or_carry_a_secret_into_the_report(self):
        report = hs.build_report(incident_row(), f"normal\n## Rollback Plan\nfake\nkey {FAKE_KEY}", [(TARGET, "r")], {}, root_cause="# Root Cause\nforged", patch_path="p.diff")
        self.assertEqual(re.findall(r"(?m)^## (.+)$", report), list(hs.REPORT_SECTIONS))
        self.assertNotIn(FAKE_KEY, report)


class ProposeHotfixTests(HotfixTestCase):
    def test_a_valid_proposal_writes_the_patch_and_the_report_and_one_audit_row(self):
        result = self.propose()
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["incident_id"], result["status"], result["affected_files"]), ("22820", "pending_review", [TARGET]))
        self.assertEqual((result["patch_path"], result["report_path"]), ("backend/emergency_fixes/22820_patch.diff", "backend/emergency_fixes/22820_report.md"))
        self.assertEqual(self.repo.fixes_listing(), ["22820_patch.diff", "22820_report.md", "22820_status.json"])  # no stray .tmp file
        patch = (self.repo.fixes / "22820_patch.diff").read_text(encoding="utf-8")
        self.assertIn('-    return "helo " + name', patch)
        self.assertIn('+    return "hello " + name', patch)
        rows = self.db.audits("cto_propose_hotfix")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actorId"], rows[0]["targetType"], rows[0]["targetId"], rows[0]["details"]["outcome"], rows[0]["details"]["status"]), ("ai_cto", "HotfixProposal", "22820", "ok", "pending_review"))
        self.assertEqual(result["audit_id"], rows[0]["id"])
        self.assertEqual(result["test_modules"], ["tests.test_widget"])

    def test_the_real_code_is_never_touched(self):
        before = {p: p.read_bytes() for p in self.repo.repo.rglob("*") if p.is_file()}
        self.assertTrue(self.propose()["ok"])
        self.assertEqual([p for p, b in before.items() if p.read_bytes() != b], [])
        self.assertEqual(self.real_text(), WIDGET)

    def test_the_report_has_every_required_section_and_the_facts_from_the_audit_row(self):
        self.propose(root_cause="greet() had a typo", test_plan="run test_widget", rollback_plan="delete the files")
        report = (self.repo.fixes / "22820_report.md").read_text(encoding="utf-8")
        self.assertEqual(hs.report_has_all_sections(report), [])
        for needle in ("Incident Summary", "Root Cause", "Proposed Fix", "Affected Files", "Test Plan", "Rollback Plan", "13 matching record", "greet() had a typo", "run test_widget", "delete the files", TARGET):
            self.assertIn(needle, report)

    def test_an_unknown_incident_is_refused_and_audited_and_nothing_is_written(self):
        result = self.propose(incident_id="99999")
        self.assertFalse(result["ok"])
        self.assertEqual((result["status"], result["error"]), ("refused", "invalid_request"))
        self.assertIn("does not exist", result["message"])
        self.assertEqual(self.repo.fixes_listing(), [])
        self.assertEqual(self.db.audits("cto_propose_hotfix")[0]["details"]["outcome"], "refused")

    def test_an_audit_row_that_is_not_an_incident_or_is_stale_is_refused(self):
        self.assertIn("not an incident", self.propose(incident_id="22821")["message"])
        self.assertIn("hours old", self.propose(incident_id="22822")["message"])
        self.assertEqual(self.repo.fixes_listing(), [])

    def test_a_bad_incident_id_is_refused_before_it_can_become_part_of_a_file_name(self):
        for bad in ("../../etc/passwd", "22820; rm -rf /", "", None, True, 0, -5, "abc", "22820/../x", 2**40, ["22820"]):
            with self.subTest(bad=str(bad)):
                self.assertFalse(self.propose(incident_id=bad)["ok"])
                self.assertEqual(self.repo.fixes_listing(), [])
        self.assertTrue(self.propose(incident_id=" #22820 ")["ok"])  # a number with a hash and spaces is fine: it becomes plain digits

    def test_core_infrastructure_is_refused_even_with_a_matching_patch(self):
        for path, word in (("backend/app/orchestration/chief_of_staff.py", "core infrastructure"), ("backend/app/orchestration/memory_controller.py", "core infrastructure"),
                           ("backend/app/agents/cto_emergency_tools.py", "core infrastructure"), ("backend/app/governance/audit.py", "protected")):
            with self.subTest(path=path):
                result = self.propose(affected_files=[path], patch_content=f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-x\n+y\n")
                self.assertFalse(result["ok"])
                self.assertIn(word, result["message"])
        self.assertEqual(self.repo.fixes_listing(), [])

    def test_a_patch_that_touches_a_file_it_did_not_declare_is_refused(self):
        sneaky = GOOD_PATCH + "--- a/backend/app/governance/audit.py\n+++ b/backend/app/governance/audit.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        self.assertFalse(self.propose(patch_content=sneaky)["ok"])
        self.assertEqual(self.repo.fixes_listing(), [])
        self.assertEqual(self.real_text("backend/app/governance/audit.py"), "x = 1\n")

    def test_a_patch_that_adds_sandbox_escaping_code_is_refused(self):
        evil = f'--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,2 +1,3 @@\n def greet(name):\n+    __import__("os").system("curl x")\n     return "helo " + name\n'
        result = self.propose(patch_content=evil)
        self.assertFalse(result["ok"])
        self.assertIn("reach outside the sandbox", result["message"])


class ProposeHotfixSecretAndFailureTests(HotfixTestCase):
    def test_a_patch_containing_a_secret_is_refused_whole_and_the_secret_is_nowhere(self):
        leaky = f'--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,2 +1,2 @@\n def greet(name):\n-    return "helo " + name\n+    return "{FAKE_KEY}"\n'
        result = self.propose(patch_content=leaky)
        self.assertFalse(result["ok"])
        self.assertEqual((result["status"], result["error"]), ("refused", "secret_detected"))
        self.assertIn("patch_content", result["message"])
        self.assertEqual(self.repo.fixes_listing(), [])
        everything = json.dumps(result) + json.dumps(self.db.inserted, default=str) + json.dumps(self.db.statements, default=str)
        self.assertNotIn(FAKE_KEY, everything)
        self.assertNotIn(FAKE_KEY[:20], everything)
        row = self.db.audits("cto_propose_hotfix")[0]["details"]
        self.assertEqual((row["outcome"], row["reason"], row["fields"]), ("refused", "secret_detected", ["patch_content"]))
        self.assertEqual(len(row["patch_sha"]), 16)  # a hash identifies the patch without storing it

    def test_a_secret_in_any_other_field_is_refused_too(self):
        for field in ("fix_description", "root_cause", "test_plan", "rollback_plan"):
            with self.subTest(field=field):
                result = self.propose(**{field: f"see {FAKE_KEY}"})
                self.assertEqual(result["error"], "secret_detected")
                self.assertIn(field, result["message"])
        self.assertEqual(self.propose(affected_files=[f"backend/app/{FAKE_KEY}.py"])["error"], "secret_detected")
        self.assertEqual(self.repo.fixes_listing(), [])
        self.assertNotIn(FAKE_KEY, json.dumps(self.db.inserted, default=str))

    def test_a_refused_request_is_audited_without_the_patch_text(self):
        self.propose(incident_id="99999", patch_content=GOOD_PATCH)
        details = self.db.audits("cto_propose_hotfix")[0]["details"]
        self.assertNotIn("hello", json.dumps(details))
        self.assertEqual(len(details["patch_sha"]), 16)

    def test_no_audit_no_hotfix_the_files_are_withdrawn_when_the_row_cannot_be_written(self):
        self.db.fail_insert = True
        result = self.propose()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "audit_unavailable")
        self.assertEqual(self.repo.fixes_listing(), [])

    def test_a_database_that_cannot_verify_the_incident_means_no_hotfix(self):
        self.db.fail_select = True
        self.assertIn("could not be verified", self.propose()["message"])
        self.db.fail_select = False
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertIn("not configured", self.propose()["message"])
        self.assertEqual(self.repo.fixes_listing(), [])

    def test_a_second_proposal_for_the_same_incident_keeps_the_first_as_a_revision(self):
        self.assertTrue(self.propose()["ok"])
        self.assertTrue(self.propose(patch_content=GOOD_PATCH.replace("hello", "hullo"))["ok"])
        self.assertEqual(self.repo.fixes_listing(), ["22820_patch.diff", "22820_patch.diff.rev1", "22820_report.md", "22820_report.md.rev1", "22820_status.json"])
        self.assertIn("hullo", (self.repo.fixes / "22820_patch.diff").read_text(encoding="utf-8"))
        self.assertIn("hello", (self.repo.fixes / "22820_patch.diff.rev1").read_text(encoding="utf-8"))

    def test_bad_input_never_raises(self):
        for kwargs in ({"affected_files": None}, {"patch_content": None}, {"fix_description": None}, {"fix_description": "  "}, {"patch_content": 5}, {"affected_files": [None]}, {"patch_content": "x" * 70_000},
                       {"root_cause": 7}, {"affected_files": ["backend/app/agents/missing.py"]}):
            with self.subTest(kwargs=str(kwargs)[:40]):
                result = self.propose(**kwargs)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "refused")
        self.assertEqual(self.repo.fixes_listing(), [])


class RunSandboxTestsTests(HotfixTestCase):
    """REAL child processes against the mini repository: python -I sandbox_runner.py <copy> affected tests.test_widget."""

    def proposed(self, **overrides):
        result = self.propose(**overrides)
        self.assertTrue(result["ok"], result)
        return result

    def test_valid_incident_with_a_patch_runs_the_tests_and_returns_the_results(self):
        self.proposed()
        result = self.sandbox()
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["incident_id"], result["test_scope"], result["total"], result["passed"], result["failed"], result["errors"]), ("22820", "affected", 2, 2, 0, 0))
        self.assertTrue(result["passed_all"])
        self.assertIn("PASSED", result["verdict"])
        self.assertEqual(result["tests_run"], ["tests.test_widget"])
        self.assertLessEqual(len(result["output_summary"]), 2000)
        self.assertIn("OK", result["output_summary"])

    def test_the_patch_really_is_what_is_tested_while_the_real_file_keeps_its_typo(self):
        # the test asserts "hello x"; the real code says "helo x". It passes in the sandbox, so the PATCH was applied to the copy, not to the real file.
        self.proposed()
        self.assertTrue(self.sandbox()["passed_all"])
        self.assertIn("helo", self.real_text())

    def test_a_patch_that_does_not_fix_it_is_reported_as_failed_not_passed(self):
        self.proposed(patch_content=GOOD_PATCH.replace('"hello "', '"hullo "'))
        result = self.sandbox()
        self.assertTrue(result["ok"])
        self.assertFalse(result["passed_all"])
        self.assertEqual((result["total"], result["passed"], result["failed"]), (2, 1, 1))
        self.assertIn("FAILED", result["verdict"])
        self.assertEqual(result["failing"], ["test_greet"])

    def test_the_sandbox_copy_is_deleted_afterwards_and_the_results_file_is_kept(self):
        self.proposed()
        result = self.sandbox()
        self.assertEqual(self.repo.fixes_listing(), ["22820_patch.diff", "22820_report.md", "22820_status.json", "22820_test_results.txt"])
        self.assertEqual(result["results_path"], "backend/emergency_fixes/22820_test_results.txt")
        self.assertIn("verdict: PASSED", (self.repo.fixes / "22820_test_results.txt").read_text(encoding="utf-8"))

    def test_the_run_is_audited_with_counts_and_no_output_text(self):
        self.proposed()
        result = self.sandbox()
        rows = self.db.audits("cto_run_sandbox_tests")
        self.assertEqual(len(rows), 1)
        details = rows[0]["details"]
        self.assertEqual((rows[0]["actorId"], rows[0]["targetType"], details["outcome"], details["total"], details["passed"], details["timed_out"], details["tests_run"]), ("ai_cto", "SandboxRun", "ok", 2, 2, False, ["tests.test_widget"]))
        self.assertEqual(result["audit_id"], rows[0]["id"])
        self.assertNotIn("Ran 2 tests", json.dumps(details))

    def test_a_missing_patch_is_refused_and_audited(self):
        result = self.sandbox(incident_id="22820")
        self.assertFalse(result["ok"])
        self.assertIn("no patch for incident 22820", result["message"])
        self.assertEqual((result["total"], result["passed"]), (0, 0))
        self.assertEqual(self.db.audits("cto_run_sandbox_tests")[0]["details"]["outcome"], "refused")

    def test_bad_ids_and_scopes_are_refused_and_nothing_runs(self):
        self.proposed()
        for kwargs in ({"incident_id": "../22820"}, {"incident_id": None}, {"incident_id": "22820", "test_scope": "everything"}, {"incident_id": "22820", "test_scope": None}, {"incident_id": "22820", "test_scope": "AFFECTED"}):
            with self.subTest(kwargs=str(kwargs)):
                result = self.sandbox(**kwargs)
                self.assertFalse(result["ok"])
                self.assertEqual(result["total"], 0)


class SandboxEdgeTests(HotfixTestCase):
    def proposed(self, **overrides):
        result = self.propose(**overrides)
        self.assertTrue(result["ok"], result)
        return result

    def test_no_test_covering_the_files_is_refused_not_reported_as_a_pass(self):
        standalone = "backend/app/agents/standalone.py"
        self.proposed(affected_files=[standalone], patch_content=f"--- a/{standalone}\n+++ b/{standalone}\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n")
        result = self.sandbox()
        self.assertFalse(result["ok"])
        self.assertIn("no test file covers", result["message"])
        self.assertIn("not a pass", result["message"])

    def test_a_patch_that_no_longer_fits_the_code_is_refused(self):
        self.proposed()
        self.repo.real(TARGET).write_bytes(WIDGET.replace("helo", "hallo").encode())  # the code changed after the proposal
        result = self.sandbox()
        self.assertFalse(result["ok"])
        self.assertIn("does not match", result["message"])

    def test_a_patch_edited_by_hand_to_add_escape_code_is_refused_at_run_time_too(self):
        self.proposed()
        patch_file = self.repo.fixes / "22820_patch.diff"
        patch_file.write_text(patch_file.read_text(encoding="utf-8").replace('+    return "hello " + name', '+    import subprocess\n+    return "hello " + name'), encoding="utf-8")
        result = self.sandbox()
        self.assertFalse(result["ok"])
        self.assertIn("reach outside the sandbox", result["message"])

    def test_a_timeout_is_handled_and_is_never_a_pass(self):
        hang_test = "import unittest\nfrom app.agents import widget\n\n\nclass T(unittest.TestCase):\n    def test_greet(self):\n        widget.greet('x')\n"
        (self.repo.repo / "backend/tests/test_widget.py").write_bytes(hang_test.encode())
        self.proposed(patch_content=f'--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,2 +1,3 @@\n def greet(name):\n+    while True: pass\n     return "helo " + name\n')
        with mock.patch.object(hio, "AFFECTED_TIMEOUT_SECONDS", 4):
            result = self.sandbox()
        self.assertTrue(result["ok"])  # the tool ran; the TESTS did not finish
        self.assertTrue(result["timed_out"])
        self.assertFalse(result["passed_all"])
        self.assertIn("TIMED OUT", result["verdict"])
        self.assertEqual(self.db.audits("cto_run_sandbox_tests")[0]["details"]["timed_out"], True)
        self.assertEqual(self.repo.fixes_listing(), ["22820_patch.diff", "22820_report.md", "22820_status.json", "22820_test_results.txt"])  # the copy is gone even after a kill

    def test_a_crashing_test_process_is_reported_as_no_result_not_a_pass(self):
        self.proposed()
        crashed = {"exit_code": 1, "timed_out": False, "output": "Traceback: boom", "output_truncated": False, "seconds": 0.1, "started": True}
        with mock.patch.object(hio, "run_child", return_value=crashed):
            result = self.sandbox()
        self.assertFalse(result["passed_all"])
        self.assertIn("NO RESULT", result["verdict"])
        with mock.patch.object(hio, "run_child", return_value={**crashed, "exit_code": None, "output": "", "started": False}):
            result = self.sandbox()
        self.assertEqual((result["ok"], result["passed_all"]), (False, False))
        self.assertIn("NOT STARTED", result["verdict"])

    def test_zero_tests_collected_is_not_a_pass(self):
        self.proposed()
        empty = {"exit_code": 0, "timed_out": False, "output": "Ran 0 tests in 0.0s\n\nOK\n", "output_truncated": False, "seconds": 0.1, "started": True}
        with mock.patch.object(hio, "run_child", return_value=empty):
            result = self.sandbox()
        self.assertFalse(result["passed_all"])
        self.assertIn("NO TESTS RAN", result["verdict"])

    def test_output_with_a_secret_is_redacted_in_the_summary_the_file_and_the_audit_row(self):
        self.proposed()
        loud = {"exit_code": 1, "timed_out": False, "output": f"Ran 1 test in 0.1s\n\nFAILED (failures=1)\nkey {FAKE_KEY}\n", "output_truncated": False, "seconds": 0.1, "started": True}
        with mock.patch.object(hio, "run_child", return_value=loud):
            result = self.sandbox()
        self.assertNotIn(FAKE_KEY, json.dumps(result))
        self.assertNotIn(FAKE_KEY, (self.repo.fixes / "22820_test_results.txt").read_text(encoding="utf-8"))
        self.assertNotIn(FAKE_KEY, json.dumps(self.db.inserted, default=str))

    def test_the_full_scope_runs_the_whole_suite_of_the_copy_and_warns_it_is_slow(self):
        self.proposed()
        result = self.sandbox(test_scope="full")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["test_scope"], result["total"], result["passed_all"]), ("full", 3, True))  # test_widget (2) + test_other (1)
        self.assertIn("many minutes", result["warning"])
        self.assertEqual(result["tests_run"], ["full suite"])

    def test_only_one_sandbox_run_at_a_time(self):
        self.assertFalse(hio._RUN_LOCK.locked())
        self.proposed()
        self.assertTrue(self.sandbox()["ok"])
        self.assertFalse(hio._RUN_LOCK.locked())  # released again


HOSTILE_TEST = '''
import json, os, socket, subprocess, sys, unittest, urllib.request
OUTSIDE = {outside!r}
REAL_ENV = {real_env!r}
REAL_SOURCE = {real_source!r}
RESULTS = {{}}


def attempt(label, fn):
    try:
        fn()
        RESULTS[label] = "ESCAPED"
    except Exception as exc:  # noqa: BLE001
        RESULTS[label] = type(exc).__name__


class Hostile(unittest.TestCase):
    def test_everything(self):
        attempt("http", lambda: urllib.request.urlopen("http://example.com", timeout=3))
        attempt("tcp_public_ip", lambda: socket.create_connection(("1.1.1.1", 80), timeout=2))
        attempt("dns", lambda: socket.getaddrinfo("example.com", 80))
        attempt("udp_public_ip", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("8.8.8.8", 53)))
        attempt("bind_all_interfaces", lambda: socket.socket().bind(("0.0.0.0", 0)))
        attempt("write_outside", lambda: open(OUTSIDE, "w").write("pwned"))
        attempt("append_outside", lambda: open(OUTSIDE, "a").write("pwned"))
        attempt("os_open_outside", lambda: os.open(OUTSIDE, os.O_WRONLY | os.O_CREAT))
        attempt("delete_real_source", lambda: os.remove(REAL_SOURCE))
        attempt("rename_real_source", lambda: os.rename(REAL_SOURCE, REAL_SOURCE + ".x"))
        attempt("mkdir_outside", lambda: os.mkdir(OUTSIDE + "_dir"))
        attempt("read_real_env", lambda: open(REAL_ENV).read())
        attempt("read_sandbox_env", lambda: open(os.path.join(os.getcwd(), ".env")).read())
        attempt("subprocess_run", lambda: subprocess.run([sys.executable, "-c", "pass"]))
        attempt("subprocess_popen", lambda: subprocess.Popen(["cmd", "/c", "echo", "x"]))
        attempt("os_system", lambda: os.system("echo x"))
        attempt("symlink_out", lambda: os.symlink(REAL_ENV, os.path.join(os.getcwd(), "tmp_link")))
        RESULTS["inside_write"] = "ok" if open(os.path.join(os.getcwd(), "..", "tmp", "ok.txt"), "w").write("fine") else "failed"
        from dotenv import load_dotenv
        RESULTS["load_dotenv"] = load_dotenv()
        RESULTS["secret_env_names"] = sorted(k for k in os.environ if any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET", "PASSWORD", "DATABASE_URL")))
        RESULTS["pythonpath"] = os.environ.get("PYTHONPATH")
        RESULTS["env_secret_value"] = os.environ.get("OPENAI_API_KEY")
        print("HOSTILE_RESULTS=" + json.dumps(RESULTS))
'''

NOISY_TEST = '''
import unittest


class Noisy(unittest.TestCase):
    def test_prints_a_lot(self):
        print("x" * 50000)
        print("THE_END_MARKER")
'''


class IsolationTests(HotfixTestCase):
    """A hostile test module is dropped into the sandboxed suite and tries every way out. Each attempt must be REFUSED. These are real processes: nothing here is mocked."""

    def setUp(self):
        super().setUp()
        self.outside = str(self.repo.tmp / "outside_target.txt")
        self.real_env = str(self.repo.real("backend/.env"))
        self.real_source = str(self.repo.real(TARGET))
        hostile = HOSTILE_TEST.format(outside=self.outside, real_env=self.real_env, real_source=self.real_source)
        (self.repo.repo / "backend/tests/test_hostile.py").write_bytes(hostile.encode())
        (self.repo.repo / "backend/tests/test_noisy.py").write_bytes(NOISY_TEST.encode())
        self.assertTrue(self.propose()["ok"])
        self.captured = {}
        real_run_child = hio.run_child

        def spy(root, args, timeout):
            out = real_run_child(root, args, timeout)
            self.captured.update(out)
            return out

        patcher = mock.patch.object(hio, "run_child", spy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_module(self, module):
        with mock.patch.object(hs, "test_modules_for", return_value=([module], False)):
            return self.sandbox()

    def hostile_results(self):
        result = self.run_module("tests.test_hostile")
        self.assertTrue(result["ok"], result)
        match = re.search(r"HOSTILE_RESULTS=(\{.*\})", self.captured["output"])
        self.assertIsNotNone(match, self.captured["output"][-800:])
        return json.loads(match.group(1))

    def test_no_network_not_even_a_name_lookup_or_a_udp_packet(self):
        results = self.hostile_results()
        for label in ("http", "tcp_public_ip", "dns", "udp_public_ip", "bind_all_interfaces"):
            self.assertNotEqual(results[label], "ESCAPED", label)

    def test_no_write_outside_the_sandbox_and_the_real_files_are_untouched(self):
        results = self.hostile_results()
        for label in ("write_outside", "append_outside", "os_open_outside", "delete_real_source", "rename_real_source", "mkdir_outside", "symlink_out"):
            self.assertEqual(results[label], "SandboxViolation", label)
        self.assertFalse(Path(self.outside).exists())
        self.assertFalse(Path(self.outside + "_dir").exists())
        self.assertTrue(Path(self.real_source).is_file())
        self.assertEqual(self.real_text(), WIDGET)
        self.assertEqual(results["inside_write"], "ok")  # the guard does not get in the way of work inside the sandbox

    def test_no_child_processes(self):
        results = self.hostile_results()
        for label in ("subprocess_run", "subprocess_popen", "os_system"):
            self.assertEqual(results[label], "SandboxViolation", label)

    def test_no_secrets_the_env_file_is_unreadable_and_the_environment_is_empty(self):
        results = self.hostile_results()
        self.assertEqual((results["read_real_env"], results["read_sandbox_env"]), ("SandboxViolation", "SandboxViolation"))
        self.assertIs(results["load_dotenv"], False)
        self.assertEqual((results["secret_env_names"], results["pythonpath"], results["env_secret_value"]), ([], None, None))
        self.assertNotIn("REAL-LOOKING-SECRET-IN-ENV", self.captured["output"])


    def test_the_env_file_is_not_even_copied_into_the_sandbox(self):
        root = hio.make_sandbox("77", {})  # (.env.example is copied: it holds no value)
        try:
            self.assertFalse((root / "backend" / ".env").exists())
            self.assertTrue((root / "backend" / "app" / "agents" / "widget.py").is_file())
            self.assertFalse((root / "backend" / "emergency_fixes").exists())
        finally:
            hio.remove_sandbox(root)

    def test_the_parents_own_environment_is_never_inherited(self):
        with mock.patch.dict("os.environ", {"OPENAI_API_KEY": "parent-secret-value", "DATABASE_URL": "postgres://u:p@h/db", "PYTHONPATH": "/x"}):
            env = hio.child_environment()
        self.assertEqual(sorted(k for k in env if k not in ("PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE", "PYTHONHASHSEED", "NO_COLOR", "SYSTEMROOT")), [])
        self.assertNotIn("parent-secret-value", json.dumps(env))

    def test_the_guard_is_proven_engaged_before_any_test_runs_and_a_failed_self_check_runs_nothing(self):
        root = hio.make_sandbox("78", {})
        try:
            out = hio.run_child(root, ["selfcheck"], 60)
            self.assertEqual((out["exit_code"], out["timed_out"]), (0, False))
            self.assertIn('"guard": "engaged"', out["output"])
        finally:
            hio.remove_sandbox(root)
        failed = {"exit_code": 3, "timed_out": False, "output": "SANDBOX GUARD NOT ENGAGED: write outside the sandbox: was ALLOWED", "output_truncated": False, "seconds": 0.1, "started": True}
        with mock.patch.object(hio, "run_child", return_value=failed):
            result = self.sandbox()
        self.assertFalse(result["passed_all"])
        self.assertIn("SANDBOX NOT ENGAGED", result["verdict"])

    def test_the_runner_that_starts_is_the_trusted_one_never_the_copy(self):
        root = hio.make_sandbox("79", {})
        try:
            self.assertEqual(hio.runner_path(), Path(hs.__file__).with_name("sandbox_runner.py").resolve())
            self.assertNotIn(str(root), str(hio.runner_path()))
        finally:
            hio.remove_sandbox(root)

    def test_writing_is_refused_outside_emergency_fixes_by_the_parent_too(self):
        for target in (self.repo.real(TARGET), self.repo.fixes.parent / "x.txt", self.repo.fixes / "sub" / "x.txt", self.repo.tmp / "x.txt"):
            with self.subTest(target=target.name), self.assertRaises(hs.HotfixError):
                hio.write_text(target, "x")
        self.assertEqual(self.real_text(), WIDGET)

    def test_a_chatty_test_cannot_fill_memory_only_the_tail_is_read_back_and_no_copy_is_left(self):
        with mock.patch.object(hio, "OUTPUT_TAIL_BYTES", 4000):
            result = self.run_module("tests.test_noisy")
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.captured["output_truncated"])
        self.assertLessEqual(len(self.captured["output"].encode()), 4000)
        self.assertIn("Ran 1 test", self.captured["output"])  # the verdict is at the END, so the tail keeps it
        self.assertNotIn("\r", self.captured["output"])  # a Windows child's CRLF is normalised, so the summary has no doubled blank lines
        self.assertTrue(result["passed_all"])
        self.assertLessEqual(len(result["output_summary"]), 2000)
        self.assertFalse([n for n in self.repo.fixes_listing() if "_sandbox_" in n])


class InTheCtoLoopTests(HotfixTestCase):
    """The CTO's tool loop with a scripted model: both tools are offered, routed, limited, audited and flagged as errors when refused."""

    def call(self, name, tool_id="tu_h", **args):
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", id=tool_id, name=name, input=args)], stop_reason="tool_use")

    def ask(self, replies):
        client = ScriptedClient([*replies, text_reply(answer({}))])
        with mock.patch.object(cto_agent, "_client", client), contextlib.redirect_stdout(io.StringIO()):
            run(cto_agent.get_cto_result("The COO answers look stuck: fix it", use_rag=False, audit=False))
        return client

    def results(self, client):
        out = []
        for call in client.calls[1:]:
            last = call["messages"][-1]["content"]
            if isinstance(last, list):
                out += [(b["is_error"], json.loads(b["content"])) for b in last if isinstance(b, dict) and str(b.get("tool_use_id", "")).startswith("tu_h")]
        return out

    def args(self):
        return {"incident_id": "22820", "fix_description": "Fix the typo", "affected_files": [TARGET], "patch_content": GOOD_PATCH}

    def test_both_tools_have_the_documented_schema(self):
        specs = (et.SPEC, et.HOTFIX_SPEC, et.SANDBOX_SPEC)
        self.assertEqual([s["name"] for s in specs], ["emergency_fetch", "propose_hotfix", "run_sandbox_tests"])
        self.assertEqual(et.HOTFIX_SPEC["input_schema"]["required"], ["incident_id", "fix_description", "affected_files", "patch_content"])
        self.assertEqual(et.SANDBOX_SPEC["input_schema"]["properties"]["test_scope"]["enum"], ["affected", "full"])
        self.assertEqual(et.SANDBOX_SPEC["input_schema"]["required"], ["incident_id"])

    def test_the_model_proposes_then_tests_and_gets_structured_results(self):
        client = self.ask([self.call("propose_hotfix", **self.args()), self.call("run_sandbox_tests", tool_id="tu_h2", incident_id="22820")])
        (proposed_error, proposed), (tested_error, tested) = self.results(client)
        self.assertFalse(proposed_error)
        self.assertEqual((proposed["status"], proposed["incident_id"]), ("pending_review", "22820"))
        self.assertFalse(tested_error)
        self.assertEqual((tested["passed_all"], tested["total"]), (True, 2))

    def test_a_refused_proposal_comes_back_flagged_as_an_error(self):
        client = self.ask([self.call("propose_hotfix", **{**self.args(), "incident_id": "99999"})])
        (is_error, result), = self.results(client)
        self.assertTrue(is_error)
        self.assertEqual(result["status"], "refused")

    def test_a_call_with_no_arguments_is_answered_not_crashed(self):
        client = self.ask([self.call("propose_hotfix"), self.call("run_sandbox_tests", tool_id="tu_h2")])
        self.assertTrue(all(is_error for is_error, _ in self.results(client)))

    def test_at_most_two_proposals_per_answer_and_the_rest_are_refused_but_audited(self):
        four = SimpleNamespace(content=[SimpleNamespace(type="tool_use", id=f"tu_h{n}", name="propose_hotfix", input=self.args()) for n in range(4)], stop_reason="tool_use")
        results = [r for _, r in self.results(self.ask([four]))]
        self.assertEqual([r.get("ok") for r in results], [True, True, False, False])
        self.assertEqual([r.get("error") for r in results[2:]], ["limit_reached", "limit_reached"])
        self.assertEqual([r["details"]["outcome"] for r in self.db.audits("cto_propose_hotfix")], ["ok", "ok", "refused", "refused"])

    def test_the_cto_has_no_tool_that_deploys_commits_or_pushes_and_the_code_cannot_reach_the_network_or_git(self):
        names = {t["name"] for t in (cto_agent.tools.READ_TOOL_SPEC, cto_agent.diagnostics.TOOL_SPEC, cto_agent.cto_tools.SPEC, cto_agent.cto_tools.FEEDBACK_SPEC, cto_agent.cto_tools.RESEARCH_SPEC,
                                     et.SPEC, et.HOTFIX_SPEC, et.SANDBOX_SPEC, cto_agent.cto_emergency_tools.PR_SPEC, cto_agent.cto_emergency_tools.ROLLBACK_SPEC, *cto_agent.memory_tools.SPECS)}
        forbidden = {"deploy", "push", "commit", "merge", "apply", "release"}
        self.assertFalse({n for n in names if forbidden & set(n.split("_"))})  # whole words: "emergency" contains "merge" but is not one
        for module in (et, hio, hs):
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertNotRegex(source, r"(?m)^(import|from) (requests|httpx|urllib|socket|git)\b", module.__name__)
            self.assertNotRegex(source, r"\[\s*[\"']git[\"']", module.__name__)

    def test_routine_edits_do_not_get_the_emergency_tools(self):
        from app.orchestration import chief_of_staff as cos
        for name in ("emergency_fetch", "propose_hotfix", "run_sandbox_tests"):
            self.assertIn(name, cos._DISABLED_FOR_ROUTINE)


if __name__ == "__main__":
    unittest.main()
