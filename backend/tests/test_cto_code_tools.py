"""
Tests for draft_code_fix (app/agents/cto_code_tools.py), Step 2 of the CTO code-writing capability: Qwen-Coder writes the new code, difflib makes the patch, the existing hotfix workflow takes it from there.

    cd backend; python -m unittest tests.test_cto_code_tools

No network, no real model, no real database, and NOTHING is written to the real code or the real backend/emergency_fixes/: every test runs against the MINIATURE REPOSITORY and the fake AdminAuditLog of
tests/test_cto_hotfix_tools.py. Qwen-Coder is a scripted fake (qwen_generate_code is replaced); the compile check, difflib, the path rules and the patch reader are the REAL ones. What is proven:
  1. a valid request reads the file, sends it to the coder as context, and returns a real unified diff made by difflib that compiles, reads back exactly, and (with real git) passes ``git apply --check``;
  2. core infrastructure and every path outside backend/app and backend/scripts is refused BEFORE any read or model call, and the refusal is audited;
  3. a coder failure, an empty reply, code with a syntax error, an unchanged file, a secret and an unusable file all return success False with an error and an empty patch;
  4. several files are each drafted on their own, only changed files are listed, and one failure fails the whole request (all or nothing);
  5. every call writes ONE audit row that never holds the description, the code or the diff, and no audit means no patch;
  6. the patch goes through the REAL propose_hotfix and run_sandbox_tests unchanged;
  7. nothing real is written, and the CTO model is not (yet) offered the tool.
NOT proven here: the real Qwen-Coder service (no key was available): what it actually returns for a rewrite is untested.
"""

import asyncio
import difflib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cto_agent  # noqa: E402
from app.agents import cto_code_tools as ct  # noqa: E402
from app.agents import cto_emergency_tools as et  # noqa: E402
from app.agents import hotfix_io as hio  # noqa: E402
from app.agents import hotfix_support as hs  # noqa: E402
from app.governance import qwen_client  # noqa: E402
from tests.test_cto_hotfix_tools import FAKE_KEY, TARGET, WIDGET, FakeAdminDB, MiniRepo, incident_row  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
OTHER = "backend/app/agents/other.py"
OTHER_TEXT = "def f():\n    return 1\n"
STANDALONE = "backend/app/agents/standalone.py"
FIXED_WIDGET = WIDGET.replace("helo", "hello")
FIXED_OTHER = "def f():\n    return 2\n"
GOAL = "Fix the typo in greet() so it says hello."
SECRET_GOAL = "use the token " + FAKE_KEY


REAL_QWEN_GENERATE_CODE = qwen_client.qwen_generate_code  # captured at import, before any test replaces it


def run(coro):
    return asyncio.run(coro)


class FakeCoder:
    """Replaces qwen_generate_code: answers by the path named in the prompt (``replies``: path -> code, or an Exception to raise, or "" for a failure). Every call is recorded."""

    def __init__(self, replies=None, default=""):
        self.replies, self.default, self.calls = dict(replies or {}), default, []

    def __call__(self, prompt, context=None, max_tokens=4000):
        self.calls.append({"prompt": prompt, "context": context, "max_tokens": max_tokens})
        for path, reply in self.replies.items():
            if path in prompt:
                if isinstance(reply, Exception):
                    raise reply
                return reply
        return self.default


class DraftCase(unittest.TestCase):
    """A mini repository, a fake AdminAuditLog and a scripted coder; undone after each test."""

    def setUp(self):
        self.repo = MiniRepo().start()
        self.addCleanup(self.repo.stop)
        self.db = FakeAdminDB({22820: incident_row(22820)})
        for patcher in self.db.patchers():
            patcher.start()
            self.addCleanup(patcher.stop)
        self.coder = FakeCoder({TARGET: FIXED_WIDGET})
        patcher = mock.patch.object(qwen_client, "qwen_generate_code", self.coder)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict("os.environ", {"QWEN_API_KEY": "test-key", "QWEN_BASE_URL": "https://example.invalid/v1"})
        env.start()
        self.addCleanup(env.stop)

    def draft(self, description=GOAL, file_paths=(TARGET,)):
        return run(ct.draft_code_fix(description, list(file_paths) if isinstance(file_paths, tuple) else file_paths, now=NOW))

    def audit_rows(self):
        return self.db.audits(ct.AUDIT_ACTION)

    def real_text(self, rel=TARGET):
        return self.repo.real(rel).read_bytes().decode()

    def assertFailed(self, result, reason=None, words=()):
        self.assertFalse(result["success"])
        self.assertEqual((result["patch_content"], result["files_modified"]), ("", []))
        self.assertTrue(result["error_message"])
        for word in words:
            self.assertIn(word, result["error_message"])
        if reason:
            self.assertEqual(self.audit_rows()[-1]["details"]["reason"], reason)


def hunks_are_consistent(diff):
    """True when every @@ -a,b +c,d @@ header's counts match the lines under it (an independent check of difflib's output, not the project's own parser)."""
    for header, body in re.findall(r"(?m)^(@@ [^\n]*@@)\n((?:[ +\-\\][^\n]*\n)*)", diff):
        match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", header)
        old_n = int(match.group(2)) if match.group(2) is not None else 1
        new_n = int(match.group(4)) if match.group(4) is not None else 1
        lines = [ln for ln in body.splitlines() if not ln.startswith("\\")]
        if sum(1 for ln in lines if ln[0] in " -") != old_n or sum(1 for ln in lines if ln[0] in " +") != new_n:
            return False
    return True


class SuccessTests(DraftCase):
    def test_a_valid_request_returns_a_unified_diff_of_the_new_code(self):
        result = self.draft()
        self.assertTrue(result["success"], result["error_message"])
        self.assertEqual((result["files_modified"], result["error_message"], result["new_files"], result["warnings"]), ([TARGET], "", [], []))
        diff = result["patch_content"]
        self.assertTrue(diff.startswith(f"diff --git a/{TARGET} b/{TARGET}\n--- a/{TARGET}\n+++ b/{TARGET}\n@@ "), diff[:120])
        self.assertIn('-    return "helo " + name\n', diff)
        self.assertIn('+    return "hello " + name\n', diff)
        self.assertEqual(result["stats"], {TARGET: [1, 1]})
        self.assertEqual(result["diff_sha256"], hs.sha16(diff))

    def test_the_diff_is_what_difflib_makes_not_what_the_model_wrote(self):
        diff = self.draft()["patch_content"]
        expected = "".join(difflib.unified_diff(WIDGET.splitlines(True), FIXED_WIDGET.splitlines(True), fromfile=f"a/{TARGET}", tofile=f"b/{TARGET}", n=3))
        self.assertEqual(diff, f"diff --git a/{TARGET} b/{TARGET}\n" + expected)
        for call in self.coder.calls:  # the model was never asked for a diff
            self.assertNotIn("unified diff", call["prompt"].lower())
            self.assertNotIn("@@", call["prompt"])

    def test_the_diff_is_valid_and_reproduces_the_new_code_exactly(self):
        diff = self.draft()["patch_content"]
        self.assertTrue(hunks_are_consistent(diff))
        self.assertEqual(hs.apply_patch(diff, {TARGET: WIDGET}, [TARGET])[TARGET], FIXED_WIDGET)
        self.assertEqual(list(hs.parse_patch(diff)), [TARGET])

    def test_the_new_code_compiles_with_py_compile(self):
        with mock.patch.object(ct.py_compile, "compile", wraps=ct.py_compile.compile) as compiled:
            self.assertTrue(self.draft()["success"])
        compiled.assert_called_once()
        self.assertTrue(compiled.call_args.kwargs["doraise"])

    def test_the_compile_check_leaves_no_temporary_files_behind(self):
        before = set(Path(tempfile.gettempdir()).glob("draft_code_fix_*"))
        self.draft()
        self.coder.replies[TARGET] = "def broken(:\n"
        self.draft()
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("draft_code_fix_*")), before)

    def test_the_patch_applies_with_real_git(self):
        diff = self.draft()["patch_content"]
        work = Path(tempfile.mkdtemp(prefix="draft_git_"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        target = work / TARGET
        target.parent.mkdir(parents=True)
        target.write_bytes(WIDGET.encode())
        (work / "p.diff").write_bytes(diff.encode())

        def git(*args):  # autocrlf off: a Windows git would otherwise rewrite the line endings of the applied file
            return subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=work, capture_output=True, text=True)

        if git("--version").returncode != 0:
            self.skipTest("git is not available")
        checked = git("apply", "--check", "p.diff")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(git("apply", "p.diff").returncode, 0)
        self.assertEqual(target.read_bytes().decode(), FIXED_WIDGET)

    def test_the_coder_is_given_the_files_current_code_as_context_and_the_brief_prompt(self):
        self.draft()
        (call,) = self.coder.calls
        self.assertEqual(call["context"], WIDGET)
        self.assertEqual(call["prompt"], f"You are an expert Python developer. Here is the current code for {TARGET}. Please rewrite the entire file to achieve the following goal: {GOAL}. "
                                         "Maintain all existing functionality not mentioned in the goal. Return ONLY the complete, updated Python code, no explanations.")
        self.assertGreaterEqual(call["max_tokens"], 4000)

    def test_the_description_is_collapsed_to_one_line_in_the_prompt(self):
        self.draft("Fix the typo\n\nin greet().   Say hello.")
        self.assertIn("goal: Fix the typo in greet(). Say hello.. ", self.coder.calls[0]["prompt"])

    def test_the_real_code_is_not_touched_and_nothing_is_written_to_emergency_fixes(self):
        self.draft()
        self.assertEqual(self.real_text(), WIDGET)
        self.assertEqual(self.repo.fixes_listing(), [])

    def test_the_new_code_keeps_the_files_line_endings(self):
        crlf = WIDGET.replace("\n", "\r\n")
        self.repo.real(TARGET).write_bytes(crlf.encode())
        self.coder.replies[TARGET] = FIXED_WIDGET  # the model answered with plain newlines
        result = self.draft()
        self.assertTrue(result["success"], result["error_message"])
        self.assertEqual(hs.apply_patch(result["patch_content"], {TARGET: crlf}, [TARGET])[TARGET], FIXED_WIDGET.replace("\n", "\r\n"))
        self.assertEqual(result["stats"], {TARGET: [1, 1]})  # only the typo line differs, not every line

    def test_a_reply_without_a_final_newline_is_given_one_like_the_original(self):
        self.coder.replies[TARGET] = FIXED_WIDGET.rstrip("\n")  # the client strips the reply
        result = self.draft()
        self.assertTrue(result["success"])
        self.assertEqual(result["stats"], {TARGET: [1, 1]})
        self.assertNotIn("No newline", result["patch_content"])

    def test_a_file_that_has_no_final_newline_stays_that_way(self):
        self.repo.real(TARGET).write_bytes(WIDGET.rstrip("\n").encode())
        result = self.draft()
        self.assertTrue(result["success"], result["error_message"])
        self.assertEqual(result["stats"], {TARGET: [1, 1]})

    def test_the_next_step_names_the_rest_of_the_workflow(self):
        step = self.draft()["next_step"].lower()
        for word in ("propose_hotfix", "patch_content", "unchanged", "run_sandbox_tests", "nothing was deployed"):
            self.assertIn(word, step)

    def test_the_old_style_relative_path_is_accepted_and_reported_by_its_one_name(self):
        result = self.draft(file_paths=("app/agents/widget.py",))
        self.assertTrue(result["success"], result["error_message"])
        self.assertEqual(result["files_modified"], [TARGET])


class RefusalTests(DraftCase):
    CORE = ("backend/app/orchestration/chief_of_staff.py", "backend/app/orchestration/memory_controller.py", "backend/app/main.py", "backend/app/orchestration/agent_registry.py", "backend/app/memory/controller.py",
            "backend/app/agents/registry.py", "backend/app/agents/cto_emergency_tools.py", "backend/app/agents/hotfix_support.py", "backend/app/agents/sandbox_runner.py", "backend/app/agents/cto_code_tools.py",
            "backend/app/api/admin/agents/kill.py")
    ELSEWHERE = ("backend/app/governance/audit.py", "backend/app/governance/immune_guardrails.py", "backend/app/agents/tools.py", "backend/tests/test_widget.py", "backend/.env", "backend/app/secret_key.pem",
                 "backend/requirements.txt", "backend/app/data.json", "frontend/src/app/page.tsx", "render.yaml", ".github/workflows/ci.py", "backend/emergency_fixes/1_patch.diff", "backend/Dockerfile")
    ESCAPES = ("backend/app/../../etc/passwd", "/etc/passwd", "C:/Windows/system.py", "backend\\app\\x.py", "../outside.py", "backend/app/./agents/widget.py")

    def test_core_infrastructure_is_refused_audited_and_never_read_or_sent(self):
        for path in self.CORE:
            with self.subTest(path=path):
                self.coder.calls.clear()
                before = len(self.audit_rows())
                result = self.draft(file_paths=(path,))
                self.assertFailed(result, "path_refused")
                self.assertIn("core infrastructure", result["error_message"])
                self.assertEqual(self.coder.calls, [])
                self.assertEqual(len(self.audit_rows()), before + 1)
                row = self.audit_rows()[-1]["details"]
                self.assertEqual((row["outcome"], row["files"]), ("refused", [path]))

    def test_everything_outside_the_allowed_paths_is_refused_and_audited(self):
        for path in self.ELSEWHERE + self.ESCAPES:
            with self.subTest(path=path):
                self.coder.calls.clear()
                result = self.draft(file_paths=(path,))
                self.assertFailed(result, "path_refused")
                self.assertEqual(self.coder.calls, [])

    def test_the_named_core_files_are_each_refused_by_name(self):
        for name in ("chief_of_staff.py", "memory_controller.py", "main.py"):
            path = next(p for p in self.CORE if p.endswith(name))
            self.assertFailed(self.draft(file_paths=(path,)), "path_refused")

    def test_nothing_is_read_before_every_path_is_checked(self):
        with mock.patch.object(hio, "read_sources", wraps=hio.read_sources) as read:
            result = self.draft(file_paths=(TARGET, "backend/app/main.py"))
        self.assertFailed(result, "path_refused")
        read.assert_not_called()
        self.assertEqual(self.coder.calls, [])

    def test_one_bad_path_refuses_the_whole_request_even_after_good_ones(self):
        self.assertFailed(self.draft(file_paths=(TARGET, OTHER, "backend/app/orchestration/chief_of_staff.py")), "path_refused")
        self.assertEqual(self.coder.calls, [])

    def test_a_symlink_or_a_path_that_leaves_the_repository_is_not_read(self):
        link = self.repo.real("backend/app/agents/link.py")
        outside = self.repo.tmp / "outside.py"
        outside.write_text("x = 1\n", encoding="utf-8")
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.assertFailed(self.draft(file_paths=("backend/app/agents/link.py",)), "file_unusable")
        self.assertEqual(self.coder.calls, [])

    def test_a_bad_request_shape_is_refused_not_a_crash(self):
        for paths in ([], None, "backend/app/agents/widget.py", {}, 5, [None], [""], [5], [TARGET] * 1 + [f"backend/app/agents/f{i}.py" for i in range(hs.MAX_FILES)]):
            with self.subTest(paths=str(paths)[:40]):
                self.assertFailed(self.draft(file_paths=paths), "path_refused")
        for description in ("", "   ", None, 5, ["x"], "x" * (hs.MAX_FIELD_CHARS + 1)):
            with self.subTest(description=str(description)[:20]):
                self.assertFailed(self.draft(description=description), "invalid_request")
        self.assertEqual(self.coder.calls, [])

    def test_a_secret_in_the_description_is_refused_before_anything_is_sent(self):
        result = self.draft(SECRET_GOAL)
        self.assertFailed(result, "secret_detected")
        self.assertEqual(self.coder.calls, [])
        self.assertNotIn(FAKE_KEY, repr(self.db.inserted) + repr(result))

    def test_a_source_file_that_holds_a_secret_is_not_sent_to_the_model(self):
        self.repo.real(TARGET).write_bytes((WIDGET + f"KEY = '{FAKE_KEY}'\n").encode())
        result = self.draft()
        self.assertFailed(result, "secret_in_source")
        self.assertEqual(self.coder.calls, [])
        self.assertNotIn(FAKE_KEY, repr(self.db.inserted) + repr(result))

    def test_a_file_too_large_to_show_the_coder_whole_is_refused_not_clipped(self):
        big = "# filler\n" * (qwen_client.CODER_MAX_CONTEXT_CHARS // 9 + 50) + WIDGET
        self.repo.real(TARGET).write_bytes(big.encode())
        result = self.draft()
        self.assertFailed(result, "file_too_large", ("smaller file",))
        self.assertEqual(self.coder.calls, [])

    def test_a_file_that_is_not_utf8_is_refused(self):
        self.repo.real(TARGET).write_bytes(b"x = '\xff\xfe'\n")
        self.assertFailed(self.draft(), "file_unusable")
        self.assertEqual(self.coder.calls, [])


class CoderFailureTests(DraftCase):
    def test_a_coder_failure_returns_success_false_with_an_error_message(self):
        self.coder.replies[TARGET] = ""  # what qwen_generate_code returns on ANY failure
        result = self.draft()
        self.assertFailed(result, "qwen_no_code", ("Qwen-Coder returned no code", TARGET))
        self.assertEqual(len(self.coder.calls), 1)

    def test_a_coder_that_is_not_configured_says_so(self):
        self.coder.replies[TARGET] = ""
        with mock.patch.dict("os.environ", {}, clear=True):
            result = self.draft()
        self.assertFailed(result, "qwen_no_code", ("not configured", "QWEN_BASE_URL"))

    def test_blank_or_non_text_replies_are_failures(self):
        for reply in ("", "   \n  ", None, 5, ["code"]):
            with self.subTest(reply=repr(reply)):
                self.coder.replies[TARGET] = reply
                self.assertFailed(self.draft(), "qwen_no_code")

    def test_the_real_qwen_client_with_no_key_gives_a_clean_failure_through_the_tool(self):
        with mock.patch.object(qwen_client, "qwen_generate_code", REAL_QWEN_GENERATE_CODE), mock.patch.dict("os.environ", {}, clear=True):
            self.assertFailed(self.draft(), "qwen_no_code", ("not configured",))
        self.assertEqual(self.coder.calls, [])

    def test_code_with_a_syntax_error_is_caught_by_py_compile(self):
        for broken in ("def greet(name:\n    return 1\n", 'def greet(name):\n    return "unclosed\n', "def greet(name):\nreturn 1\n", "class X\n    pass\n", "x = = 1\n"):
            with self.subTest(code=broken[:20]):
                self.coder.replies[TARGET] = broken
                result = self.draft()
                self.assertFailed(result, "compile_failed", ("not valid Python", TARGET))
        self.assertEqual(self.real_text(), WIDGET)

    def test_a_syntax_error_message_says_where(self):
        self.coder.replies[TARGET] = "def greet(name):\n    return (1 +\n"
        self.assertRegex(self.draft()["error_message"], r"does not compile \(line \d+: ")

    def test_code_that_compiles_but_is_not_a_change_is_a_failure(self):
        self.coder.replies[TARGET] = WIDGET
        self.assertFailed(self.draft(), "no_change", ("unchanged",))
        self.coder.replies[TARGET] = WIDGET.rstrip("\n")  # only the client's stripped last newline differs: still no change
        self.assertFailed(self.draft(), "no_change")

    def test_code_that_holds_a_secret_is_discarded(self):
        self.coder.replies[TARGET] = FIXED_WIDGET + f"KEY = '{FAKE_KEY}'\n"
        result = self.draft()
        self.assertFailed(result, "secret_in_output")
        self.assertNotIn(FAKE_KEY, repr(self.db.inserted) + repr(result))

    def test_an_exception_from_the_coder_is_caught_never_raised(self):
        self.coder.replies[TARGET] = RuntimeError("SECRET boom")
        result = self.draft()
        self.assertFailed(result, "unexpected_error", ("RuntimeError",))
        self.assertNotIn("SECRET", repr(result) + repr(self.db.inserted))

    def test_a_patch_that_could_not_be_read_back_is_never_returned(self):
        with mock.patch.object(hs, "apply_patch", side_effect=hs.HotfixError("a hunk does not match")):
            self.assertFailed(self.draft(), "diff_invalid", ("could not be read back",))
        with mock.patch.object(hs, "apply_patch", return_value={TARGET: "x = 1\n"}):
            self.assertFailed(self.draft(), "diff_invalid", ("does not reproduce",))

    def test_the_coder_runs_off_the_event_loop(self):
        seen = []
        original = asyncio.to_thread

        async def spy(function, *args, **kwargs):
            seen.append(function)
            return await original(function, *args, **kwargs)

        with mock.patch.object(ct.asyncio, "to_thread", spy):
            self.assertTrue(self.draft()["success"])
        self.assertIn(self.coder, seen)  # (the audit write is run off the loop too, by the existing helper)


class MultipleFilesTests(DraftCase):
    def setUp(self):
        super().setUp()
        self.coder.replies[OTHER] = FIXED_OTHER

    def test_each_file_is_drafted_on_its_own_with_only_its_own_code_as_context(self):
        result = self.draft(file_paths=(TARGET, OTHER))
        self.assertTrue(result["success"], result["error_message"])
        self.assertEqual(len(self.coder.calls), 2)
        by_path = {path: call for path in (TARGET, OTHER) for call in self.coder.calls if f"current code for {path}." in call["prompt"]}
        self.assertEqual(by_path[TARGET]["context"], WIDGET)
        self.assertEqual(by_path[OTHER]["context"], OTHER_TEXT)
        self.assertNotIn("def f()", by_path[TARGET]["context"])
        self.assertNotIn("def greet", by_path[OTHER]["context"])
        self.assertNotIn(OTHER, by_path[TARGET]["prompt"])
        self.assertNotIn(TARGET, by_path[OTHER]["prompt"])

    def test_the_diff_holds_each_file_under_its_own_header_in_path_order(self):
        diff = self.draft(file_paths=(TARGET, OTHER))["patch_content"]
        self.assertEqual(re.findall(r"(?m)^diff --git a/(\S+) b/", diff), sorted([TARGET, OTHER]))
        self.assertEqual(sorted(hs.parse_patch(diff)), sorted([TARGET, OTHER]))
        self.assertTrue(hunks_are_consistent(diff))
        patched = hs.apply_patch(diff, {TARGET: WIDGET, OTHER: OTHER_TEXT}, [TARGET, OTHER])
        self.assertEqual((patched[TARGET], patched[OTHER]), (FIXED_WIDGET, FIXED_OTHER))

    def test_the_stats_and_the_files_are_per_file(self):
        result = self.draft(file_paths=(TARGET, OTHER))
        self.assertEqual(result["files_modified"], [TARGET, OTHER])
        self.assertEqual(result["stats"], {TARGET: [1, 1], OTHER: [1, 1]})

    def test_a_file_the_coder_left_unchanged_is_not_listed_or_in_the_diff(self):
        self.coder.replies[OTHER] = OTHER_TEXT
        result = self.draft(file_paths=(TARGET, OTHER))
        self.assertTrue(result["success"])
        self.assertEqual(result["files_modified"], [TARGET])
        self.assertNotIn(OTHER, result["patch_content"])

    def test_one_failing_file_fails_the_whole_request_and_returns_no_partial_patch(self):
        self.coder.replies[OTHER] = "def f(:\n"
        result = self.draft(file_paths=(TARGET, OTHER))
        self.assertFailed(result, "compile_failed", (OTHER,))
        self.assertNotIn(TARGET, result["error_message"])
        self.assertEqual(self.real_text(OTHER), OTHER_TEXT)

    def test_after_the_first_failure_no_more_files_are_sent_to_the_model(self):
        self.coder.replies[TARGET] = ""
        self.assertFailed(self.draft(file_paths=(TARGET, OTHER)), "qwen_no_code")
        self.assertEqual(len(self.coder.calls), 1)

    def test_a_file_that_is_refused_for_size_stops_the_request_before_any_model_call(self):
        self.repo.real(OTHER).write_bytes(("# filler\n" * (qwen_client.CODER_MAX_CONTEXT_CHARS // 9 + 50) + OTHER_TEXT).encode())
        self.assertFailed(self.draft(file_paths=(TARGET, OTHER)), "file_too_large", (OTHER,))
        self.assertEqual(self.coder.calls, [])

    def test_a_repeated_path_is_drafted_once(self):
        result = self.draft(file_paths=(TARGET, TARGET, "app/agents/widget.py"))
        self.assertTrue(result["success"])
        self.assertEqual((len(self.coder.calls), result["files_modified"]), (1, [TARGET]))

    def test_the_coder_gets_a_larger_answer_limit_for_a_larger_file(self):
        self.repo.real(OTHER).write_bytes(("# filler\n" * 2000 + OTHER_TEXT).encode())
        self.coder.replies[OTHER] = "# filler\n" * 2000 + FIXED_OTHER
        self.draft(file_paths=(TARGET, OTHER))
        limits = {("widget" in c["prompt"]): c["max_tokens"] for c in self.coder.calls}
        self.assertGreater(limits[False], limits[True])


class NewFileTests(DraftCase):
    NEW = "backend/app/agents/brand_new.py"
    NEW_CODE = "def hello() -> str:\n    return 'hi'\n"

    def test_a_path_that_does_not_exist_is_noted_as_a_new_file_and_drafted_from_nothing(self):
        self.coder.replies[self.NEW] = self.NEW_CODE
        result = self.draft(file_paths=(self.NEW,))
        self.assertTrue(result["success"], result["error_message"])
        self.assertEqual((result["files_modified"], result["new_files"]), ([self.NEW], [self.NEW]))
        self.assertIsNone(self.coder.calls[0]["context"])
        self.assertIn("does not exist yet", self.coder.calls[0]["prompt"])
        self.assertIn("--- /dev/null\n+++ b/" + self.NEW + "\n", result["patch_content"])
        self.assertIn("NEW file", " ".join(result["warnings"]))
        self.assertIn("propose_hotfix", " ".join(result["warnings"]))

    def test_propose_hotfix_really_does_refuse_a_new_file_patch_as_the_warning_says(self):
        self.coder.replies[self.NEW] = self.NEW_CODE
        patch = self.draft(file_paths=(self.NEW,))["patch_content"]
        refused = run(et.propose_hotfix("22820", "add a file", [self.NEW], patch, now=NOW))
        self.assertFalse(refused["ok"])
        self.assertIn("existing files only", refused["message"])
        self.assertEqual(self.repo.fixes_listing(), [])  # nothing was kept

    def test_a_new_file_and_an_existing_one_in_one_request(self):
        self.coder.replies[self.NEW] = self.NEW_CODE
        result = self.draft(file_paths=(TARGET, self.NEW))
        self.assertEqual((result["files_modified"], result["new_files"]), ([TARGET, self.NEW], [self.NEW]))


class AuditTests(DraftCase):
    def test_a_successful_call_writes_one_row_with_the_files_and_hashes_but_no_text(self):
        result = self.draft()
        (row,) = self.db.audits(ct.AUDIT_ACTION)
        self.assertEqual((row["actorId"], row["targetType"], row["action"]), ("ai_cto", "CodeDraft", "cto_draft_code_fix"))
        details = row["details"]
        self.assertEqual((details["outcome"], details["files_modified"], details["files"], details["new_files"]), ("ok", [TARGET], [TARGET], []))
        self.assertEqual((details["diff_sha256"], details["patch_chars"], details["stats"]), (result["diff_sha256"], len(result["patch_content"]), {TARGET: [1, 1]}))
        self.assertEqual((details["description_sha"], details["description_chars"]), (hs.sha16(GOAL), len(GOAL)))
        self.assertEqual(details["requested_at"], "2026-12-13T12:00:00+00:00")
        self.assertEqual(result["audit_id"], 5001)

    def test_no_row_ever_holds_the_description_the_code_or_the_diff(self):
        result = self.draft(GOAL + " MARKER_IN_GOAL")
        self.coder.replies[TARGET] = FIXED_WIDGET.replace("hello", "MARKER_IN_CODE")
        self.draft(GOAL + " MARKER_IN_GOAL")
        self.draft("MARKER_IN_GOAL", ("backend/app/main.py",))
        dump = json_dump(self.db.inserted)
        for marker in ("MARKER_IN_GOAL", "MARKER_IN_CODE", "helo", "def greet", "+++", "@@", FAKE_KEY):
            self.assertNotIn(marker, dump, marker)
        self.assertTrue(result["success"])

    def test_every_call_is_audited_refused_failed_and_ok(self):
        self.draft()  # ok
        self.draft(file_paths=("backend/app/main.py",))  # refused
        self.coder.replies[TARGET] = ""
        self.draft()  # failed
        rows = self.audit_rows()
        self.assertEqual([r["details"]["outcome"] for r in rows], ["ok", "refused", "failed"])
        self.assertEqual([r["details"].get("reason") for r in rows], [None, "path_refused", "qwen_no_code"])
        self.assertEqual(len({r["details"]["requested_at"] for r in rows}), 1)

    def test_a_refused_request_records_what_was_asked_so_it_is_as_visible_as_an_accepted_one(self):
        self.draft(file_paths=("backend/app/orchestration/chief_of_staff.py", TARGET))
        details = self.audit_rows()[-1]["details"]
        self.assertEqual(details["files"], ["backend/app/orchestration/chief_of_staff.py", TARGET])
        self.assertEqual(details["outcome"], "refused")

    def test_a_key_shaped_path_is_masked_in_the_row(self):
        self.draft(file_paths=(f"backend/app/{FAKE_KEY}.py",))
        self.assertNotIn(FAKE_KEY, json_dump(self.db.inserted))

    def test_no_audit_means_no_patch(self):
        self.db.fail_insert = True
        result = self.draft()
        self.assertFalse(result["success"])
        self.assertEqual((result["patch_content"], result["files_modified"], result["audit_id"]), ("", [], None))
        self.assertIn("no audit, no patch", result["error_message"])

    def test_no_database_means_no_patch(self):
        with mock.patch.object(et.db, "is_configured", return_value=False):
            result = self.draft()
        self.assertFalse(result["success"])
        self.assertEqual(result["patch_content"], "")

    def test_a_refusal_whose_audit_cannot_be_written_is_still_a_refusal_with_no_audit_id(self):
        self.db.fail_insert = True
        result = self.draft(file_paths=("backend/app/main.py",))
        self.assertFalse(result["success"])
        self.assertIsNone(result["audit_id"])
        self.assertIn("core infrastructure", result["error_message"])

    def test_the_audit_action_is_distinct_from_the_other_hotfix_actions(self):
        self.assertEqual(ct.AUDIT_ACTION, "cto_draft_code_fix")
        self.assertNotIn(ct.AUDIT_ACTION, (et.AUDIT_ACTION, et.HOTFIX_ACTION, et.SANDBOX_ACTION, et.PR_ACTION, et.ROLLBACK_ACTION))
        self.assertNotIn(ct.AUDIT_ACTION, et.INCIDENT_ACTIONS)  # a draft cannot open an incident

    def test_the_tool_never_raises_even_when_everything_fails(self):
        self.db.fail_insert = True
        self.coder.replies[TARGET] = RuntimeError("x")
        for args in ((GOAL, [TARGET]), (None, None), (5, [5]), ("", {})):
            self.assertFalse(run(ct.draft_code_fix(*args))["success"])


def json_dump(value):
    import json

    return json.dumps(value, default=str)


class WorkflowTests(DraftCase):
    """The patch goes on through the REAL propose_hotfix and run_sandbox_tests, unchanged."""

    def test_the_drafted_patch_is_accepted_unchanged_by_propose_hotfix(self):
        drafted = self.draft()
        proposed = run(et.propose_hotfix("22820", GOAL, drafted["files_modified"], drafted["patch_content"], root_cause="a typo", now=NOW))
        self.assertTrue(proposed["ok"], proposed.get("message"))
        self.assertEqual((proposed["status"], proposed["affected_files"]), ("pending_review", [TARGET]))
        stored = self.repo.fixes / "22820_patch.diff"
        self.assertEqual(stored.read_bytes().decode(), drafted["patch_content"])  # the canonical diff is byte for byte the drafted one
        self.assertEqual(proposed["diff_sha256"], drafted["diff_sha256"])
        self.assertEqual(self.real_text(), WIDGET)

    def test_a_multi_file_drafted_patch_is_accepted_by_propose_hotfix(self):
        self.coder.replies[OTHER] = FIXED_OTHER
        drafted = self.draft(file_paths=(TARGET, OTHER))
        proposed = run(et.propose_hotfix("22820", GOAL, drafted["files_modified"], drafted["patch_content"], now=NOW))
        self.assertTrue(proposed["ok"], proposed.get("message"))
        self.assertEqual(sorted(proposed["affected_files"]), sorted([TARGET, OTHER]))

    def test_the_drafted_patch_passes_run_sandbox_tests(self):
        drafted = self.draft()
        self.assertTrue(run(et.propose_hotfix("22820", GOAL, drafted["files_modified"], drafted["patch_content"], now=NOW))["ok"])
        tested = run(et.run_sandbox_tests("22820", "affected", now=NOW))
        self.assertTrue(tested["ok"], tested.get("message"))
        self.assertTrue(tested["passed_all"], tested.get("output_summary"))
        self.assertEqual(self.real_text(), WIDGET)  # the sandbox is a copy

    def test_a_draft_that_breaks_the_tests_is_caught_by_the_sandbox_not_by_the_draft(self):
        self.coder.replies[TARGET] = FIXED_WIDGET.replace('"bye "', '"later "')  # compiles, reads back, but breaks test_bye
        drafted = self.draft()
        self.assertTrue(drafted["success"])
        self.assertTrue(run(et.propose_hotfix("22820", GOAL, drafted["files_modified"], drafted["patch_content"], now=NOW))["ok"])
        self.assertFalse(run(et.run_sandbox_tests("22820", "affected", now=NOW))["passed_all"])

    def test_a_rewrite_that_drops_a_function_is_warned_about(self):
        self.coder.replies[TARGET] = 'def greet(name):\n    return "hello " + name\n'  # bye() is gone
        result = self.draft()
        self.assertTrue(result["success"])
        self.assertTrue(any("removed top-level definitions bye" in w for w in result["warnings"]), result["warnings"])

    def test_code_that_adds_what_propose_hotfix_refuses_is_warned_about(self):
        self.coder.replies[TARGET] = FIXED_WIDGET + "import subprocess\n"
        result = self.draft()
        self.assertTrue(any("propose_hotfix will refuse" in w for w in result["warnings"]), result["warnings"])
        refused = run(et.propose_hotfix("22820", GOAL, result["files_modified"], result["patch_content"], now=NOW))
        self.assertFalse(refused["ok"])

    def test_every_hotfix_path_rule_is_the_one_propose_hotfix_uses(self):
        for path in (TARGET, OTHER, "backend/app/orchestration/chief_of_staff.py", "backend/app/main.py", "backend/tests/test_widget.py", "backend/app/agents/cto_code_tools.py", "backend/app/governance/audit.py"):
            try:
                hs.check_fix_path(path)
                propose_allows = True
            except hs.HotfixError:
                propose_allows = False
            self.coder.replies[path] = FIXED_WIDGET if path == TARGET else FIXED_OTHER
            result = self.draft(file_paths=(path,))
            self.assertEqual(result["success"], propose_allows, path)  # the draft allows exactly what propose_hotfix allows
            if not propose_allows:
                self.assertEqual(self.audit_rows()[-1]["details"]["reason"], "path_refused", path)


class WiringAndSpecTests(unittest.TestCase):
    def test_the_spec_names_the_tool_and_requires_description_and_file_paths(self):
        self.assertEqual(ct.SPEC["name"], "draft_code_fix")
        self.assertEqual(ct.SPEC["input_schema"]["required"], ["description", "file_paths"])
        self.assertEqual(ct.SPEC["input_schema"]["properties"]["file_paths"]["items"], {"type": "string"})
        text = ct.SPEC["description"]
        for word in ("difflib", "propose_hotfix", "UNCHANGED", "audited", "NOT applied"):
            self.assertIn(word, text)

    def test_the_tool_is_async_and_takes_the_two_documented_arguments(self):
        import inspect

        self.assertTrue(inspect.iscoroutinefunction(ct.draft_code_fix))
        self.assertEqual(list(inspect.signature(ct.draft_code_fix).parameters)[:2], ["description", "file_paths"])

    def test_the_tool_cannot_be_used_to_rewrite_itself(self):
        self.assertTrue(any("cto_code_tools" in prefix for prefix in hs.CORE_INFRASTRUCTURE))

    def test_the_cto_model_is_not_offered_the_tool_yet(self):
        source = (BACKEND_DIR / "app" / "agents" / "cto_agent.py").read_text(encoding="utf-8")
        self.assertNotIn("cto_code_tools", source)
        self.assertNotIn("draft_code_fix", source)
        self.assertEqual(cto_agent.cto_emergency_tools.SPEC["name"], "emergency_fetch")

    def test_the_module_writes_no_real_file_and_runs_no_process_or_git(self):
        code = (BACKEND_DIR / "app" / "agents" / "cto_code_tools.py").read_text(encoding="utf-8").split('"""', 2)[2]  # the code, not the docstring
        for banned in ("subprocess", "os.system", "hotfix_git", "shutil", "hio.write", "hio.make_sandbox", "write_text", "open("):
            self.assertNotIn(banned, code, banned)
        self.assertEqual(re.findall(r"\.write_\w+\(", code), [".write_bytes("])  # the one write: the compile check's temporary file


if __name__ == "__main__":
    unittest.main()
