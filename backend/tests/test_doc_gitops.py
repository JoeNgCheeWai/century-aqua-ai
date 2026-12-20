"""
THE AUDITED DOCUMENTATION AUTOMATOR, PART 3 (backlog B-073): the GitOps step (orchestration/doc_gitops.py), the narrow branch exception and size limit in agents/tools.py, and the ``doc_update_committed`` row.

    cd backend; python -m unittest tests.test_doc_gitops

Groups: (1) the newline helpers, pure (ensure_crlf is a normalization utility only: the commit path preserves each file's own line ending, LF on main); (2) the branch rule and the size limit in tools.py: docs/auto-sync-pr-<n> is allowed ONLY with doc_sync=True, everything else stays refused;
(3) applying the CTO's additions to the real text: anchors checked, additions only; (4) the whole GitHub sequence against a fake GitHub, including the exact BYTES of every committed file;
(5) every failure step; (6) the background step: success, failure, the audit row, the draft's status; (7) audit visibility and scope pins.

No test reaches GitHub, a database or a model: ``requests.request`` is replaced by an in-memory GitHub (a new branch inherits the main branch's files, an overwrite needs the file's sha, like the real one).
What these tests cannot show: that the real token has Contents and Pull requests read/write, that GitHub accepts a 190 KB write through the contents API, or how the real COO and CTO behave.
"""

import ast
import asyncio
import base64
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.agents import tools  # noqa: E402
from app.governance import admin_store  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestration import doc_automator as da  # noqa: E402
from app.orchestration import doc_gitops as gitops  # noqa: E402
from app.orchestration import doc_proposal_store as store  # noqa: E402
from tests.test_doc_automator import ADMIN_KEY, Env, event_payload  # noqa: E402
from tests.test_tools import OWNER, REPO, TOKEN, FakeGitHub, FakeResponse  # noqa: E402

MANUAL = ("# Manual\n\n## 8. Governance\n\n### 8.7 Audited Documentation Automator, Parts 1 and 2 (B-073)\n\nIntro text.\n\n- bullet a\n\n## 9. Variables\n\n"
          "### 9.4 Feature flags and kill switches\n\n| Flag | Meaning |\n|---|---|\n| `A` | a |\n\n## 10. Cost\n\nEnd.\n")
BACKLOG = "# Backlog\n\n## 🚀 Current Sprint\n\n- item\n\n## 📜 Changelog\n\nNewest first.\n\n- **2026-12-18**: old entry\n"
CHANGES = [
    {"file": "SYSTEM_MANUAL.md", "section": "9.4 Feature flags and kill switches", "operation": "append_to_section", "text": "- `ENABLE_X`: switches X on."},
    {"file": "docs/BACKLOG.md", "section": "Changelog", "operation": "insert_after_heading", "text": "- **2026-12-20**: B-099 done in code."}]
COO_WORDS = "Matches the diff. ENABLE_X is the only flag; GITHUB_PAT is untouched."


def run(coro):
    return asyncio.run(coro)


def make_draft(pr=101, changes=None, approve=True):
    """A draft as the store holds it after the COO's decision (approved by default)."""
    made = store.create_draft(pr_number=pr, pr_title="feat: add X", commit_hash="a" * 40, changes=CHANGES if changes is None else changes, summary="Document the new flag ENABLE_X.", reasoning="r")
    return store.decide_draft(made["draft_id"], "approved", "ai_coo", COO_WORDS) if approve else made


class RawResponse(FakeResponse):
    def __init__(self, status, body=None, content=b""):
        super().__init__(status, body)
        self.content, self.headers = content, {}


class DocGitHub(FakeGitHub):
    """tests/test_tools.FakeGitHub plus what Part 3 needs: raw reads (Accept: raw), a new branch that inherits the default branch's files, and the exact bytes of every PUT."""

    def __init__(self):
        super().__init__()
        self.payloads = []

    def put_main(self, path, text):
        self.files[(self.default, path)] = text

    def __call__(self, method, url, headers=None, timeout=None, params=None, json=None, **kw):
        path = url.replace(tools.API, "")
        found = re.fullmatch(rf"/repos/{OWNER}/{REPO}/contents/(.+)", path)
        if method == "GET" and found and "raw" in (headers or {}).get("Accept", ""):
            self.calls.append({"method": method, "path": path, "headers": headers, "timeout": timeout, "json": json, "params": params})
            for key, outcome in self.fail.items():
                verb, pattern = key.split(" ", 1)
                if verb == method and re.search(pattern, path):
                    return FakeResponse(outcome, {"message": "forced failure"})
            ref = params["ref"]
            branch = self.default if ref == self.sha else ref if ref in self.branches else None  # the commit sha the code reads at is the default branch's tip
            text = self.files.get((branch, found.group(1)))
            return RawResponse(404, {"message": "Not Found"}) if text is None else RawResponse(200, content=text.encode("utf-8"))
        response = super().__call__(method, url, headers=headers, timeout=timeout, params=params, json=json, **kw)
        if method == "POST" and path.endswith("/git/refs") and response.status_code == 201:
            name = json["ref"].replace("refs/heads/", "")
            for (branch, file_path), text in list(self.files.items()):
                if branch == self.default:
                    self.files[(name, file_path)] = text  # a new branch starts as a copy of the default branch
        if method == "PUT" and found and response.status_code in (200, 201):
            self.payloads.append((json["branch"], found.group(1), base64.b64decode(json["content"]), json["message"]))
        return response

    def sent(self, path):
        """The bytes of the LAST commit of ``path`` that was sent to GitHub."""
        return [data for _, file_path, data, _ in self.payloads if file_path == path][-1]


class DocCase(unittest.TestCase):
    """The token set, the fake GitHub in place of ``requests.request`` (any real network call fails the test), both documents on the default branch, an empty store."""

    manual, backlog = MANUAL, BACKLOG

    def setUp(self):
        self.gh = DocGitHub()
        self.gh.put_main("SYSTEM_MANUAL.md", self.manual)
        self.gh.put_main("docs/BACKLOG.md", self.backlog)
        for patcher in (mock.patch.dict(os.environ, {"GITHUB_PAT": TOKEN, "GITHUB_OWNER": "", "GITHUB_REPO": ""}), mock.patch.object(requests, "request", self.gh),
                        mock.patch("requests.sessions.Session.request", side_effect=AssertionError("a test reached the real network")), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        store.reset_store()
        self.addCleanup(store.reset_store)

    def methods(self):
        return [call["method"] for call in self.gh.calls]


# ================================================================================================ 1. LINE ENDINGS (pure)
class NewlineTests(unittest.TestCase):
    # ensure_crlf is a normalization utility: these tests cover the utility itself. The GitOps commit path does NOT call it; it preserves the native LF line endings (see group 4).
    def test_ensure_crlf_utility_normalizes_lf_crlf_and_a_mix_to_strict_crlf(self):
        for text in ("a\nb\nc\n", "a\r\nb\r\nc\r\n", "a\nb\r\nc\n", "a\rb\rc\r", "a\r\n\nb\n\r\nc\r"):
            out = gitops.ensure_crlf(text)
            self.assertNotRegex(out, r"(?<!\r)\n|\r(?!\n)", repr(text))  # no bare LF and no bare CR is left
            self.assertEqual(out.count("\r\n"), out.count("\n"))
        self.assertEqual(gitops.ensure_crlf("a\nb\r\nc\n"), "a\r\nb\r\nc\r\n")
        once = gitops.ensure_crlf("x\ny\n")
        self.assertEqual((once, gitops.ensure_crlf(once)), ("x\r\ny\r\n", "x\r\ny\r\n"))  # idempotent: CRLF is never doubled into CRCRLF
        self.assertNotIn("\r\r", gitops.ensure_crlf("a\r\r\nb"))

    def test_ensure_crlf_utility_keeps_the_text_and_the_empty_string(self):
        self.assertEqual((gitops.ensure_crlf(""), gitops.ensure_crlf("no newline")), ("", "no newline"))
        text = "héllo ✓ 🚀\n`code`\n"
        self.assertEqual(gitops.ensure_crlf(text).replace("\r\n", "\n"), text)  # only the line endings change
        self.assertEqual(gitops.ensure_crlf("a\n\n\nb").count("\r\n"), 3)  # blank lines are kept, not merged

    def test_to_newline_goes_both_ways_and_is_lossless(self):
        crlf = "one\r\ntwo\r\n\r\nthree"
        self.assertEqual(gitops.to_newline(crlf, "\n"), "one\ntwo\n\nthree")
        self.assertEqual(gitops.to_newline(gitops.to_newline(crlf, "\n"), "\r\n"), crlf)

    def test_detect_newline_names_the_one_ending_and_refuses_a_mixed_file(self):
        self.assertEqual((gitops.detect_newline("a\nb\n"), gitops.detect_newline("a\r\nb\r\n"), gitops.detect_newline("no newline")), ("\n", "\r\n", "\n"))
        for mixed in ("a\r\nb\n", "a\nb\r\n", "a\rb\n"):
            with self.assertRaises(gitops.GitOpsError) as caught:
                gitops.detect_newline(mixed)
            self.assertEqual(caught.exception.step, "newlines")


# ================================================================================================ 2. THE BRANCH RULE AND THE SIZE LIMIT (agents/tools.py)
class BranchRuleTests(DocCase):
    GOOD = "docs/auto-sync-pr-123"

    def test_is_doc_sync_branch_is_an_exact_match(self):
        for good in ("docs/auto-sync-pr-1", "docs/auto-sync-pr-123", "docs/auto-sync-pr-999999999"):
            self.assertTrue(tools.is_doc_sync_branch(good), good)
        for bad in ("docs/auto-sync-pr-123-sneaky", "docs/auto-sync-pr-", "docs/auto-sync-pr-12a", "docs/auto-sync-pr-1234567890", "docs/auto-sync-pr-123\n", "docs/auto-sync-pr- 1",
                    "docs/auto-sync-pr-١٢٣", "docs/auto-sync-pr-12/../main", "Docs/auto-sync-pr-123", "docs/auto-sync-pr-123/x", "xdocs/auto-sync-pr-123", "main", "master", "agent/x", "", None, 123, ["docs/auto-sync-pr-1"]):
            self.assertFalse(tools.is_doc_sync_branch(bad), repr(bad))

    def test_the_doc_branch_is_refused_by_every_helper_unless_doc_sync_is_set(self):
        for result in (tools.github_create_branch(OWNER, REPO, self.GOOD), tools.github_write_file(OWNER, REPO, self.GOOD, "SYSTEM_MANUAL.md", "x", "m"),
                       tools.github_open_pr(OWNER, REPO, self.GOOD, "t", "b")):
            self.assertFalse(result.ok)  # exactly as before this change: only agent/ branches
            self.assertIn("agent/", result.message)
        self.assertEqual(self.gh.calls, [])  # refused before any request

    def test_with_doc_sync_the_exact_branch_is_allowed_and_everything_else_stays_blocked(self):
        self.assertTrue(tools.github_create_branch(OWNER, REPO, self.GOOD, doc_sync=True).ok)
        for bad in ("docs/auto-sync-pr-123-sneaky", "docs/auto-sync-pr-", "main", "master", "agent/x", "feature/x", "docs/auto-sync-pr-1/../main", "", None):
            for result in (tools.github_create_branch(OWNER, REPO, bad, doc_sync=True), tools.github_write_file(OWNER, REPO, bad, "SYSTEM_MANUAL.md", "x", "m", doc_sync=True),
                           tools.github_open_pr(OWNER, REPO, bad, "t", "b", doc_sync=True)):
                self.assertFalse(result.ok, repr(bad))
        self.assertNotIn("docs/auto-sync-pr-123-sneaky", self.gh.branches)

    def test_the_agent_rule_is_unchanged_with_doc_sync_off(self):
        for branch in ("main", "master", "feature/x", "agent", "", None, "agent/../main", "Agent/x", "agent/x.lock"):
            self.assertFalse(tools.github_create_branch(OWNER, REPO, branch).ok, branch)
        self.assertTrue(tools.github_create_branch(OWNER, REPO, "agent/ok").ok)
        self.assertFalse(tools.github_create_branch(OWNER, REPO, "agent/ok", doc_sync=True).ok)  # the two rule sets never mix: doc_sync does not widen agent/ either

    def test_a_default_branch_called_like_the_doc_branch_is_still_protected(self):
        self.gh.default = self.GOOD
        self.gh.branches = {self.GOOD: self.gh.sha}
        self.assertFalse(tools.github_create_branch(OWNER, REPO, self.GOOD, doc_sync=True).ok)
        self.assertEqual(self.gh.branches, {self.GOOD: self.gh.sha})

    def test_a_doc_branch_may_carry_only_the_two_documents_and_never_a_protected_file(self):
        tools.github_create_branch(OWNER, REPO, self.GOOD, doc_sync=True)
        for path in ("render.yaml", "backend/app/agents/tools.py", ".github/workflows/pr-check.yml", "backend/app/governance/admin_store.py", "frontend/src/app/page.tsx", "README.md",
                     "docs/OTHER.md", "SYSTEM_MANUAL.md.bak", "system_manual.md", ".env"):
            result = tools.github_write_file(OWNER, REPO, self.GOOD, path, "x", "m", doc_sync=True)
            self.assertFalse(result.ok, path)
        self.assertEqual(self.gh.payloads, [])
        self.assertTrue(tools.github_write_file(OWNER, REPO, self.GOOD, "docs/BACKLOG.md", "# ok\n", "m", doc_sync=True).ok)

    def test_the_size_limit_only_rises_for_the_two_documents_on_the_doc_branch(self):
        big = "x" * 150_000
        self.assertFalse(tools.github_write_file(OWNER, REPO, "agent/a", "frontend/a.ts", big, "m").ok)  # the default limit (40 KB) is unchanged
        self.assertFalse(tools.github_write_file(OWNER, REPO, "agent/a", "frontend/a.ts", big, "m", max_bytes=400_000).ok)  # a larger limit is refused outside doc_sync, not honoured
        tools.github_create_branch(OWNER, REPO, self.GOOD, doc_sync=True)
        self.assertFalse(tools.github_write_file(OWNER, REPO, self.GOOD, "SYSTEM_MANUAL.md", big, "m", doc_sync=True).ok)  # doc_sync alone does not raise it
        self.assertTrue(tools.github_write_file(OWNER, REPO, self.GOOD, "SYSTEM_MANUAL.md", big, "m", doc_sync=True, max_bytes=400_000).ok)
        for limit in (400_001, 10**9, 0, -1, True, "400000", 1.5):
            self.assertFalse(tools.github_write_file(OWNER, REPO, self.GOOD, "SYSTEM_MANUAL.md", "x", "m", doc_sync=True, max_bytes=limit).ok, repr(limit))  # a hard ceiling
        self.assertFalse(tools.github_write_file(OWNER, REPO, self.GOOD, "SYSTEM_MANUAL.md", "x" * 400_001, "m", doc_sync=True, max_bytes=400_000).ok)

    def test_a_key_in_a_document_is_still_refused_on_the_doc_branch(self):
        tools.github_create_branch(OWNER, REPO, self.GOOD, doc_sync=True)
        leaked = "# doc\nkey: " + "sk-ant-" + "a1b2c3d4e5f6g7h8i9" + "\n"
        result = tools.github_write_file(OWNER, REPO, self.GOOD, "SYSTEM_MANUAL.md", leaked, "m", doc_sync=True, max_bytes=400_000)
        self.assertFalse(result.ok)
        self.assertEqual(self.gh.payloads, [])


# ================================================================================================ 3. APPLYING THE ADDITIONS (pure)
class ApplyChangesTests(unittest.TestCase):
    def test_append_to_section_adds_the_text_at_the_end_of_that_section_only(self):
        out = gitops.apply_changes(MANUAL, [CHANGES[0]])
        self.assertIn("| `A` | a |\n\n- `ENABLE_X`: switches X on.\n\n## 10. Cost", out)  # after the table, before the next heading
        self.assertEqual(out.count("ENABLE_X"), 1)

    def test_a_list_or_a_table_continues_without_a_blank_line(self):
        out = gitops.apply_changes(MANUAL, [{**CHANGES[0], "text": "| `B` | b |"}])
        self.assertIn("| `A` | a |\n| `B` | b |\n", out)
        out = gitops.apply_changes(MANUAL, [{**CHANGES[0], "section": "8.7 Audited Documentation Automator, Parts 1 and 2 (B-073)", "text": "- bullet b"}])
        self.assertIn("- bullet a\n- bullet b\n\n## 9. Variables", out)

    def test_insert_after_heading_puts_the_text_right_under_the_heading(self):
        out = gitops.apply_changes(BACKLOG, [CHANGES[1]])
        self.assertIn("## 📜 Changelog\n\n- **2026-12-20**: B-099 done in code.\n\nNewest first.", out)

    def test_every_original_line_survives_in_order_and_only_additions_are_made(self):
        out = gitops.apply_changes(MANUAL, [CHANGES[0], {**CHANGES[0], "section": "10. Cost", "text": "Added line."}])
        before, after = MANUAL.split("\n"), out.split("\n")
        self.assertTrue(gitops._only_additions(before, after))
        self.assertGreater(len(after), len(before))
        self.assertFalse(gitops._only_additions(before, [line for line in after if line != "Intro text."]))  # the check itself notices a removed line
        self.assertFalse(gitops._only_additions(["a", "b"], ["b", "a", "x"]))  # and a moved one

    def test_an_anchor_that_is_missing_or_ambiguous_refuses_the_whole_draft(self):
        for section in ("Nonexistent section", "", "Cost and more", "#"):
            with self.assertRaises(gitops.GitOpsError) as caught:
                gitops.apply_changes(MANUAL, [{**CHANGES[0], "section": section}])
            self.assertEqual(caught.exception.step, "anchor", section)
        twice = MANUAL + "\n### 9.4 Feature flags and kill switches\n\nagain\n"
        with self.assertRaises(gitops.GitOpsError) as caught:
            gitops.apply_changes(twice, [CHANGES[0]])
        self.assertIn("ambiguous", str(caught.exception))
        with self.assertRaises(gitops.GitOpsError):  # one good change and one bad one: nothing is kept
            gitops.apply_changes(MANUAL, [CHANGES[0], {**CHANGES[0], "section": "Nope"}])

    def test_anchors_match_loosely_but_never_by_guessing(self):
        self.assertIn("ENABLE_X", gitops.apply_changes(MANUAL, [{**CHANGES[0], "section": "9.4 Feature flags"}]))  # a shortened heading: ONE heading starts with it
        self.assertIn("B-099", gitops.apply_changes(BACKLOG, [{**CHANGES[1], "section": "changelog"}]))  # case and the leading emoji are ignored
        with self.assertRaises(gitops.GitOpsError):
            gitops.apply_changes(MANUAL, [{**CHANGES[0], "section": "9"}])  # "9" starts "9. Variables" and "9.4 ...": two headings, so refused as ambiguous

    def test_a_heading_inside_a_code_fence_is_not_an_anchor(self):
        text = "# T\n\n## Real\n\n```\n## Fake heading\n```\n"
        with self.assertRaises(gitops.GitOpsError):
            gitops.apply_changes(text, [{**CHANGES[0], "section": "Fake heading"}])
        self.assertIn("added", gitops.apply_changes(text, [{**CHANGES[0], "section": "Real", "text": "added"}]))

    def test_the_files_own_line_ending_is_kept_lf_stays_lf_and_crlf_stays_crlf(self):
        lf = gitops.apply_changes(MANUAL, [CHANGES[0]])
        self.assertNotIn("\r", lf)
        crlf = gitops.apply_changes(MANUAL.replace("\n", "\r\n"), [CHANGES[0]])
        self.assertEqual(crlf.count("\r\n"), crlf.count("\n"))  # strict CRLF in, strict CRLF out, the new lines included
        self.assertEqual(crlf.replace("\r\n", "\n"), lf)  # and the same text
        with self.assertRaises(gitops.GitOpsError) as caught:  # a mixed file is refused, not silently converted
            gitops.apply_changes("# T\r\n\r\n## S\n\ntext\r\n", [{**CHANGES[0], "section": "S"}])
        self.assertEqual(caught.exception.step, "newlines")

    def test_text_that_arrives_with_crlf_is_written_in_the_files_ending(self):
        out = gitops.apply_changes(MANUAL, [{**CHANGES[0], "text": "line one\r\nline two\r\n"}])
        self.assertNotIn("\r", out)
        self.assertIn("line one\nline two\n", out)

    def test_nothing_to_add_binary_text_and_a_bad_operation_are_refused(self):
        for bad in ({**CHANGES[0], "text": "  \n "}, {**CHANGES[0], "operation": "replace_section"}, {**CHANGES[0], "operation": None}):
            with self.assertRaises(gitops.GitOpsError):
                gitops.apply_changes(MANUAL, [bad])
        with self.assertRaises(gitops.GitOpsError):
            gitops.apply_changes("bin\x00ary", [CHANGES[0]])
        with self.assertRaises(gitops.GitOpsError):
            gitops.apply_changes(MANUAL, [])  # an update that changes nothing is not a pull request


# ================================================================================================ 4. THE GITHUB SEQUENCE AND THE BYTES THAT ARE COMMITTED
class SequenceTests(DocCase):
    def test_the_success_flow_creates_the_branch_commits_both_files_and_opens_the_pr(self):
        done = gitops.run_gitops(make_draft(101))
        self.assertEqual(done["branch"], "docs/auto-sync-pr-101")
        self.assertEqual(done["files"], ["SYSTEM_MANUAL.md", "docs/BACKLOG.md"])
        self.assertEqual(done["doc_pr_url"], f"https://github.com/{OWNER}/{REPO}/pull/1")
        self.assertEqual(done["commit_hash"], "c" * 40)
        self.assertIn("docs/auto-sync-pr-101", self.gh.branches)
        self.assertEqual([(b, p) for b, p, _, _ in self.gh.payloads], [("docs/auto-sync-pr-101", "SYSTEM_MANUAL.md"), ("docs/auto-sync-pr-101", "docs/BACKLOG.md")])
        self.assertEqual({m for _, _, _, m in self.gh.payloads}, {"docs: auto-sync documentation for PR #101"})  # the commit message, exactly
        (pr,) = self.gh.prs
        self.assertEqual((pr["title"], pr["head"], pr["base"]), ("docs: auto-sync documentation for PR #101", "docs/auto-sync-pr-101", "main"))

    def test_the_default_branch_itself_is_never_written(self):
        gitops.run_gitops(make_draft(101))
        self.assertEqual(self.gh.branches["main"], "a" * 40)
        self.assertEqual({b for b, _, _, _ in self.gh.payloads}, {"docs/auto-sync-pr-101"})
        self.assertEqual(set(self.methods()) - {"GET", "POST", "PUT"}, set())  # no DELETE, no PATCH: nothing is merged, removed or forced
        self.assertEqual(self.gh.files[("main", "SYSTEM_MANUAL.md")], MANUAL)  # main still holds the original text

    def test_the_committed_bytes_are_the_original_plus_the_additions_with_the_files_own_line_endings(self):
        gitops.run_gitops(make_draft(101))
        manual, backlog = self.gh.sent("SYSTEM_MANUAL.md"), self.gh.sent("docs/BACKLOG.md")
        self.assertEqual(manual.decode("utf-8"), gitops.apply_changes(MANUAL, [CHANGES[0]]))
        self.assertEqual(backlog.decode("utf-8"), gitops.apply_changes(BACKLOG, [CHANGES[1]]))
        for payload in (manual, backlog):
            self.assertNotIn(b"\r", payload)  # LF files stay LF: not one line was rewritten
            self.assertTrue(payload.endswith(b"\n"))
        self.assertEqual(len(manual.split(b"\n")) - len(MANUAL.split("\n")), 2)  # exactly the two new lines (a blank and the bullet)

    def test_a_crlf_file_preserves_its_own_crlf_ending_with_the_new_lines_in_crlf_too(self):  # preserved, not forced: the same rule that keeps LF files LF
        self.gh.put_main("SYSTEM_MANUAL.md", MANUAL.replace("\n", "\r\n"))
        self.gh.put_main("docs/BACKLOG.md", BACKLOG.replace("\n", "\r\n"))
        gitops.run_gitops(make_draft(101))
        for path in ("SYSTEM_MANUAL.md", "docs/BACKLOG.md"):
            payload = self.gh.sent(path)
            self.assertEqual(payload.count(b"\r\n"), payload.count(b"\n"), path)  # every LF is the end of a CRLF
            self.assertNotRegex(payload, rb"\r(?!\n)")
        self.assertIn(b"- `ENABLE_X`: switches X on.\r\n", self.gh.sent("SYSTEM_MANUAL.md"))
        self.assertEqual(gitops.ensure_crlf(gitops.apply_changes(MANUAL, [CHANGES[0]])).encode(), self.gh.sent("SYSTEM_MANUAL.md"))  # equals what the normalization utility makes from the LF text, but the commit path did not call it: it kept the file's own CRLF

    def test_a_file_the_draft_does_not_touch_is_not_committed(self):
        gitops.run_gitops(make_draft(101, changes=[CHANGES[0]]))
        self.assertEqual([p for _, p, _, _ in self.gh.payloads], ["SYSTEM_MANUAL.md"])
        listed = [line for line in self.gh.prs[0]["body"].splitlines() if line.startswith("Files changed:")]
        self.assertEqual(len(listed), 1)
        self.assertIn("`SYSTEM_MANUAL.md`", listed[0])
        self.assertNotIn("docs/BACKLOG.md", listed[0])  # the "Files changed" line names only what was committed (the static checklist may name both allowed files)

    def test_the_files_are_read_raw_at_the_tips_sha_so_no_masked_copy_is_ever_committed(self):
        self.gh.put_main("SYSTEM_MANUAL.md", MANUAL + "\nA fake token `ghp_" + "A" * 24 + "` is quoted here.\n")
        with self.assertRaises(gitops.GitOpsError) as caught:  # the content check refuses the commit: the text is NOT redacted-and-committed
            gitops.run_gitops(make_draft(101))
        self.assertEqual(caught.exception.step, "write")
        self.assertEqual([p for _, p, _, _ in self.gh.payloads], [])
        reads = [c for c in self.gh.calls if c["method"] == "GET" and "contents" in c["path"]]
        self.assertTrue(reads and all(c["params"]["ref"] == "a" * 40 for c in reads))  # pinned to the tip's sha, not to a moving branch name

    def test_the_pull_request_body_links_the_original_pr_and_quotes_the_coo(self):
        gitops.run_gitops(make_draft(101))
        body = self.gh.prs[0]["body"]
        self.assertIn(f"https://github.com/{OWNER}/{REPO}/pull/101", body)
        self.assertIn(f"> {COO_WORDS}", body)  # the COO's reasoning, with the variable NAMES intact
        self.assertIn("> Document the new flag ENABLE_X.", body)  # the CTO's summary
        self.assertIn("- [x] Each file keeps the line endings it already had", body)
        self.assertIn("- [x] The text was checked for key and token patterns", body)
        self.assertIn("- [ ] A person has read the diff and merges it", body)
        self.assertNotIn(TOKEN, body)
        self.assertLessEqual(len(body), gitops.MAX_BODY_CHARS)


# ================================================================================================ 5. EVERY FAILURE STEP STOPS THE RUN
class FailureTests(DocCase):
    def fails_at(self, step, **forced):
        self.gh.fail.update(forced)
        with self.assertRaises(gitops.GitOpsError) as caught:
            gitops.run_gitops(make_draft(101))
        self.assertEqual(caught.exception.step, step)
        self.assertNotIn(TOKEN, str(caught.exception))  # a message never carries the token
        return caught.exception

    def test_no_token_stops_at_the_first_read_and_writes_nothing(self):
        with mock.patch.dict(os.environ, {"GITHUB_PAT": ""}):
            with self.assertRaises(gitops.GitOpsError):
                gitops.run_gitops(make_draft(101))
        self.assertEqual((self.gh.calls, self.gh.payloads, self.gh.prs), ([], [], []))

    def test_the_tip_cannot_be_read(self):
        self.fails_at("tip", **{"GET /git/ref/heads": 500})
        self.assertEqual((self.gh.payloads, self.gh.prs), ([], []))

    def test_a_document_cannot_be_read_so_no_branch_is_created(self):
        self.fails_at("read", **{"GET /contents/docs/BACKLOG.md": 404})
        self.assertEqual(set(self.gh.branches), {"main"})  # nothing was written: no stray branch

    def test_an_anchor_that_is_not_in_the_real_file_refuses_before_anything_is_written(self):
        draft = make_draft(101, changes=[{**CHANGES[0], "section": "A section that does not exist"}])
        with self.assertRaises(gitops.GitOpsError) as caught:
            gitops.run_gitops(draft)
        self.assertEqual(caught.exception.step, "anchor")
        self.assertEqual((set(self.gh.branches), self.gh.payloads, self.gh.prs), ({"main"}, [], []))

    def test_a_file_outside_the_two_documents_is_refused_before_anything_is_written(self):
        draft = make_draft(101, changes=[*CHANGES, {**CHANGES[0], "file": "render.yaml"}])
        with self.assertRaises(gitops.GitOpsError) as caught:
            gitops.run_gitops(draft)
        self.assertEqual(caught.exception.step, "verify")
        self.assertEqual((set(self.gh.branches), self.gh.payloads, self.gh.prs), ({"main"}, [], []))

    def test_the_branch_cannot_be_created_and_nothing_after_it_runs(self):
        self.fails_at("branch", **{"POST /git/refs": 422})
        self.assertEqual((self.gh.payloads, self.gh.prs), ([], []))

    def test_a_branch_that_already_exists_is_not_overwritten_or_reused(self):
        self.gh.branches["docs/auto-sync-pr-101"] = "b" * 40
        error = self.fails_at("branch")
        self.assertIn("422", str(error))
        self.assertEqual((self.gh.branches["docs/auto-sync-pr-101"], self.gh.payloads, self.gh.prs), ("b" * 40, [], []))

    def test_a_commit_that_fails_stops_the_run_and_no_pr_is_opened(self):
        self.fails_at("write", **{"PUT /contents/SYSTEM_MANUAL.md": 409})
        self.assertEqual((self.gh.payloads, self.gh.prs), ([], []))

    def test_the_second_commit_failing_leaves_no_pr_and_says_which_file(self):
        error = self.fails_at("write", **{"PUT /contents/docs/BACKLOG.md": 403})
        self.assertIn("docs/BACKLOG.md", str(error))
        self.assertEqual([p for _, p, _, _ in self.gh.payloads], ["SYSTEM_MANUAL.md"])
        self.assertEqual(self.gh.prs, [])

    def test_the_pull_request_cannot_be_opened(self):
        self.fails_at("pull_request", **{"POST /pulls": 422})
        self.assertEqual(len(self.gh.payloads), 2)  # the commits exist on the branch; a person finishes or deletes it

    def test_a_default_branch_that_moved_while_preparing_stops_the_run_before_any_commit(self):
        real = tools.github_create_branch

        def moved(owner, repo, branch, **kw):
            self.gh.branches["main"] = "e" * 40  # someone merged between our read and our branch
            return real(owner, repo, branch, **kw)

        with mock.patch.object(tools, "github_create_branch", moved):
            error = self.fails_at("stale_base")
        self.assertIn("nothing was committed", str(error))
        self.assertEqual((self.gh.payloads, self.gh.prs), ([], []))

    def test_a_timeout_or_a_network_error_is_a_gitops_error_not_a_crash(self):
        for outcome in (requests.Timeout(), requests.ConnectionError("boom " + TOKEN)):
            self.gh.fail = {"GET /git/ref/heads": outcome}
            with mock.patch.object(tools.logger, "error"):
                with self.assertRaises(gitops.GitOpsError) as caught:
                    gitops.run_gitops(make_draft(101))
            self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual((self.gh.payloads, self.gh.prs), ([], []))

    def test_a_bad_pr_number_is_refused(self):
        for number in (0, -1, True, "101", None):
            draft = make_draft(101)
            draft["pr_number"] = number
            with self.assertRaises(gitops.GitOpsError):
                gitops.run_gitops(draft)
        self.assertEqual(self.gh.calls, [])


# ================================================================================================ 6. THE BACKGROUND STEP (commit_draft): success, failure, the audit row, the draft's status
class CommitDraftTests(Env):
    def approved_draft(self, pr=101):
        made = store.create_draft(pr_number=pr, pr_title="feat: add X", commit_hash="a" * 40, changes=CHANGES, summary="s", reasoning="r")
        return store.decide_draft(made["draft_id"], "approved", "ai_coo", COO_WORDS)

    def commit(self, draft_id, number=101):
        pr, reason = da.parse_event("pull_request", event_payload(number=number))
        self.assertIsNotNone(pr, reason)
        return run(da.commit_draft(pr, draft_id))

    def test_success_writes_doc_update_committed_with_the_agreed_payload_and_marks_the_draft_committed(self):
        draft = self.approved_draft()
        result = self.commit(draft["draft_id"])
        self.assertEqual(result["outcome"], "committed")
        (row,) = self.audit_db.rows
        self.assertEqual((row["action"], row["actorId"], row["targetType"], row["targetId"]), ("doc_update_committed", "doc_automator", "DocUpdate", "pr-101"))
        self.assertEqual(row["details"], {"original_pr_number": 101, "doc_pr_url": "https://github.com/example/repo/pull/1101", "commit_hash": "d" * 40})
        kept = store.get_draft(draft["draft_id"])
        self.assertEqual((kept["status"], kept["doc_pr_url"], kept["commit_hash"], kept["branch"]), ("committed", "https://github.com/example/repo/pull/1101", "d" * 40, "docs/auto-sync-pr-101"))
        self.assertEqual(kept["history"][-1]["event"], "committed_by_doc_automator")

    def test_a_gitops_failure_marks_the_draft_failed_logs_the_error_and_does_not_raise_or_write_a_row(self):
        for error in (gitops.GitOpsError("write", "SYSTEM_MANUAL.md: GitHub 403: the token may lack permission"), RuntimeError("boom " + "SECRET-LIB-TEXT")):
            store.reset_store()
            self.gitops.error = error
            draft = self.approved_draft()
            with self.assertLogs("app.orchestration.doc_automator", level="ERROR") as logs:
                result = self.commit(draft["draft_id"])
            self.assertEqual(result["outcome"], "gitops_failed")
            kept = store.get_draft(draft["draft_id"])
            self.assertEqual(kept["status"], "failed")
            self.assertEqual(kept["failed_step"], "write" if isinstance(error, gitops.GitOpsError) else "unexpected")
            self.assertIn("GitOps failed", "\n".join(logs.output))
            self.assertNotIn("SECRET-LIB-TEXT", "\n".join(logs.output) + json.dumps(kept))  # an unexpected error logs its TYPE only
            self.assertEqual(self.audit_db.rows, [])  # nothing was committed, so no doc_update_committed row

    def test_the_pipeline_survives_a_gitops_failure_and_ends_cleanly(self):
        self.gitops.error = gitops.GitOpsError("branch", "GitHub 422: the branch already exists")
        with self.assertLogs("app.orchestration.doc_automator", level="ERROR"):
            result = self.run_pr(number=101)
        self.assertEqual((result["outcome"], result["failed_step"], result["coo_outcome"]), ("gitops_failed", "branch", "approved"))
        self.assertEqual(self.audit_db.actions(), ["doc_automator_triggered", "cto_draft_doc_update", "coo_approve_doc_update"])  # no doc_update_committed
        self.assertEqual(da._in_flight, set())

    def test_only_an_approved_draft_is_ever_sent_to_github(self):
        pending = store.create_draft(pr_number=101, pr_title="t", commit_hash="a" * 40, changes=CHANGES, summary="s", reasoning="r")
        rejected = store.create_draft(pr_number=101, pr_title="t", commit_hash="a" * 40, changes=CHANGES, summary="s", reasoning="r")
        store.decide_draft(rejected["draft_id"], "rejected", "ai_coo", "no")
        done = self.approved_draft()
        self.commit(done["draft_id"])  # now committed: a second attempt must refuse
        with self.assertLogs("app.orchestration.doc_automator", level="ERROR"):
            for draft_id in (pending["draft_id"], rejected["draft_id"], done["draft_id"], "no-such-draft", None):
                self.assertEqual(self.commit(draft_id)["outcome"], "not_approved", draft_id)
        self.assertEqual(len(self.gitops.drafts), 1)  # only the approved one, once
        self.assertEqual(self.audit_db.actions(), ["doc_update_committed"])

    def test_if_the_audit_row_cannot_be_written_after_the_pr_exists_the_outcome_says_so(self):
        self.audit_db.refuse.add("doc_update_committed")
        draft = self.approved_draft()
        with self.assertLogs("app.orchestration.doc_automator", level="ERROR") as logs:
            result = self.commit(draft["draft_id"])
        self.assertEqual(result["outcome"], "committed_unaudited")
        self.assertEqual(store.get_draft(draft["draft_id"])["status"], "committed")  # the PR exists: the draft must not be committed twice
        self.assertIn("a person must record it", "\n".join(logs.output))
        self.assertIn("pull/1101", "\n".join(logs.output))

    def test_a_rejected_draft_never_reaches_the_gitops_step(self):
        self.coo.action = "reject"
        self.assertEqual(self.run_pr()["outcome"], "rejected")
        self.assertEqual((self.gitops.drafts, "doc_update_committed" in self.audit_db.actions()), ([], False))

    def test_the_gitops_step_runs_in_a_worker_thread_so_the_event_loop_is_not_blocked(self):
        seen = {}

        def probe(draft):
            import threading

            seen["thread"] = threading.current_thread() is not threading.main_thread()
            return self.gitops(draft)

        with mock.patch.object(da.doc_gitops, "run_gitops", probe):
            self.run_pr()
        self.assertTrue(seen["thread"])


# ================================================================================================ 7. AUDIT VISIBILITY AND SCOPE PINS
class AuditAndScopeTests(Env):
    def test_the_new_event_is_on_the_allow_list_with_exactly_the_agreed_keys_and_no_free_text(self):
        self.assertEqual(admin_store.DETAIL_KEYS["doc_update_committed"], ("original_pr_number", "doc_pr_url", "commit_hash"))
        free_text = ("note", "reason", "reasoning", "query", "response", "text", "insight", "context", "memo", "title", "explanation")
        self.assertFalse(set(admin_store.DETAIL_KEYS["doc_update_committed"]) & set(free_text))  # no new guard exemption is needed

    def test_the_event_is_visible_through_the_admin_audit_endpoint_with_its_payload(self):
        self.run_pr(number=101)
        rows = [{"id": r["id"], "actorId": r["actorId"], "action": r["action"], "targetType": r["targetType"], "targetId": r["targetId"], "details": r["details"], "ipAddress": r["ipAddress"],
                 "timestamp": None} for r in self.audit_db.rows]

        async def fake_list(**kw):
            return rows, len(rows), None

        with mock.patch.object(admin_store, "list_admin_audit", fake_list):
            items = TestClient(app).get("/api/admin/audit", headers={"X-Internal-Admin-Key": ADMIN_KEY}).json()["items"]
        (committed,) = [i for i in items if i["action"] == "doc_update_committed"]
        self.assertFalse(committed["details_redacted"])
        self.assertEqual(committed["details"], {"original_pr_number": 101, "doc_pr_url": "https://github.com/example/repo/pull/1101", "commit_hash": "d" * 40})

    def test_an_extra_key_is_dropped_from_the_committed_row(self):
        shown, redacted = admin_store.present_details("doc_update_committed", {"original_pr_number": 1, "doc_pr_url": "u", "commit_hash": "c", "diff": "SECRET-DIFF", "reasoning": "x"})
        self.assertEqual((redacted, set(shown)), (False, {"original_pr_number", "doc_pr_url", "commit_hash"}))

    def test_the_guard_exemption_is_still_exactly_the_three_reasoning_pairs(self):
        free_text = ("note", "reason", "reasoning", "query", "response", "text", "insight", "context", "memo", "title", "explanation")
        found = {(a, k) for a, keys in admin_store.DETAIL_KEYS.items() for k in keys if k in free_text}
        self.assertEqual(found, {("cto_draft_doc_update", "reasoning"), ("coo_approve_doc_update", "reasoning"), ("coo_reject_doc_update", "reasoning")})

    def test_doc_gitops_imports_nothing_from_the_rag_the_governance_store_or_a_model(self):
        tree = ast.parse(Path(gitops.__file__).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        for forbidden in ("internal_rag", "app.rag", "app.governance", "pinecone", "anthropic", "openai", "subprocess", "doc_automator"):
            self.assertFalse(any(forbidden in name for name in names), forbidden)

    def test_no_new_token_or_variable_exists(self):
        root = BACKEND_DIR.parent
        text = "\n".join((root / name).read_text(encoding="utf-8") for name in ("render.yaml", "backend/.env.example"))
        self.assertNotIn("GITHUB_DOC_PAT", text)
        for path in (Path(gitops.__file__), Path(da.__file__), Path(tools.__file__)):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("GITHUB_DOC_PAT", source)
            self.assertNotRegex(source, r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")
        self.assertEqual(Path(gitops.__file__).read_text(encoding="utf-8").count("os.getenv"), 0)  # doc_gitops reads no environment variable itself: the token stays in tools.py

    def test_the_branch_name_the_automator_ignores_is_the_branch_tools_allows(self):
        self.assertEqual(da.OWN_BRANCH_PREFIX, tools.DOC_SYNC_PREFIX)  # one name in two places: a PR from it never starts a draft (no loop)
        self.assertEqual(gitops.ALLOWED_FILES, da.ALLOWED_FILES)

    def test_the_internal_rag_workflow_and_its_review_tool_are_untouched(self):
        from app.agents import internal_rag_tools as irt

        self.assertEqual(irt.tools_for("coo"), ("query_internal_rag", "review_internal_document"))
        self.assertEqual(irt.SPECS[irt.TOOL_REVIEW]["input_schema"]["properties"]["action"]["enum"], ["list", "view", "approve", "reject"])


if __name__ == "__main__":
    unittest.main()

